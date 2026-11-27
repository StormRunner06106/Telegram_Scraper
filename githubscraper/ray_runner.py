"""Location coordinators distributing distinct candidates to Ray processes."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from concurrent.futures import Executor, Future
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterable

from githubscraper.core import (
    DEFAULT_VALIDATION_GATES,
    LOGGER,
    LOG_DIR,
    get_region_by_id,
    get_region_state,
    load_contact_family,
    load_contacts,
    region_output_path,
    scrape_region,
    setup_logging,
    write_contacts,
)
from githubscraper.progress import read_replacement_progress


class _ValidationWorker:
    """One serial profile validator. Shared persistence belongs to its coordinator."""

    def __init__(self, log_path: str):
        setup_logging(Path(log_path))

    def run(self, function, *args):
        return function(*args)


class RayValidationExecutor(Executor):
    """Adapt a fixed Ray actor pool to the coordinator's bounded future queue."""

    def __init__(self, max_workers: int, thread_name_prefix: str):
        import ray

        self.ray = ray
        self.workers = []
        self.closed = False
        # Network-bound actors are bounded explicitly, without reserving CPUs
        # that could deadlock nested workers on an existing smaller cluster.
        worker = ray.remote(num_cpus=0, max_restarts=0, max_task_retries=0)(_ValidationWorker)
        try:
            for gate_id in range(1, max_workers + 1):
                log_path = LOG_DIR / "regions" / f"{thread_name_prefix}-{gate_id}.txt"
                self.workers.append(worker.remote(str(log_path)))
        except BaseException:
            self.shutdown()
            raise

    def submit(self, fn, /, *args, **kwargs) -> Future:
        if self.closed:
            raise RuntimeError("Validation pool is closed.")
        if kwargs:
            raise TypeError("Validation tasks use positional arguments.")
        # The coordinator assigns at most one in-flight candidate per gate.
        # Actor/task retries are disabled: failed work stays pending in the
        # durable journal and may be retried on a subsequent run.
        gate_id = args[1]
        reference = self.workers[gate_id - 1].run.remote(fn, *args)
        return reference.future()

    def shutdown(self, wait=True, *, cancel_futures=False):
        if self.closed:
            return
        self.closed = True
        for worker in self.workers:
            self.ray.kill(worker, no_restart=True)


@dataclass(frozen=True)
class WorkerResult:
    region_id: int
    region_name: str
    output_path: str
    added: int
    processed: int
    completed: bool
    error: str = ""
    search_total: int | None = None
    resolved: int | None = None
    staged: int | None = None
    pending: int | None = None
    recovery_error: str = ""


def _read_worker_progress(output: Path) -> tuple[dict, str]:
    try:
        coverage = read_replacement_progress(output)
    except (OSError, sqlite3.Error, ValueError) as error:
        # A stale JSON snapshot must not override unreadable recovery data.
        return {}, f"Could not read recovery counts: {type(error).__name__}: {error}"
    if coverage:
        return coverage, ""
    status_path = output.parent / ".scraper-state" / f"{output.stem}.status.json"
    try:
        return json.loads(status_path.read_text(encoding="utf-8")), ""
    except (OSError, ValueError):
        return {}, ""


def merge_contact_files(paths: Iterable[Path], destination: Path) -> int:
    """Explicit export helper; scraping never merges location files automatically."""
    contacts_by_link = {contact.link.casefold(): contact for contact in load_contacts(destination)}
    for path in paths:
        for contact in load_contact_family(path):
            contacts_by_link[contact.link.casefold()] = contact

    contacts = list(contacts_by_link.values())
    write_contacts(destination, contacts)
    return len(contacts)


def merge_worker_outputs(
    results: Iterable[WorkerResult],
    destination: Path,
) -> int:
    """Merge saved output even when a worker reports a recoverable failure."""
    return merge_contact_files((Path(result.output_path) for result in results), destination)


def _run_region_worker(
    region_id: int,
    output_path: str,
    max_results: int | None,
    delay_seconds: float,
    token: str | None,
    validation_gates: int = DEFAULT_VALIDATION_GATES,
) -> dict[str, Any]:
    """Execute one region inside a Ray worker process."""
    setup_logging(LOG_DIR / "regions" / f"region_{region_id}.txt")
    region = get_region_by_id(region_id)
    region_name = str(region.get("name")) if region else f"Region {region_id}"
    starting_links = {
        contact.link.casefold() for contact in load_contact_family(Path(output_path))
    }
    try:
        added = scrape_region(
            region_id=region_id,
            output_path=Path(output_path),
            max_results=max_results,
            delay_seconds=delay_seconds,
            token=token,
            resume=True,
            validation_gates=validation_gates,
            executor_factory=RayValidationExecutor,
        )
        state = get_region_state(region_id)
        coverage, recovery_error = _read_worker_progress(Path(output_path))
        result = WorkerResult(
            region_id=region_id,
            region_name=region_name,
            output_path=output_path,
            added=added,
            processed=state.total_processed,
            completed=state.is_end,
            search_total=coverage.get("github_search_total"),
            resolved=coverage.get("resolved_profiles"),
            staged=coverage.get("staged_contacts"),
            pending=coverage.get("pending_profiles"),
            recovery_error=recovery_error,
        )
    except Exception as error:  # Ray must return other workers' results if one location fails.
        LOGGER.exception("Region failed; inspecting preserved recovery journal region_id=%s", region_id)
        coverage, recovery_error = _read_worker_progress(Path(output_path))
        try:
            processed = get_region_state(region_id).total_processed
        except (OSError, ValueError):
            # The checkpoint itself may be the failed file. Report durable
            # account decisions instead of failing again while reporting it.
            processed = coverage.get("resolved_profiles", 0)
        current_links = {
            contact.link.casefold() for contact in load_contact_family(Path(output_path))
        }
        result = WorkerResult(
            region_id=region_id,
            region_name=region_name,
            output_path=output_path,
            added=len(current_links - starting_links),
            processed=processed,
            completed=False,
            error=f"{type(error).__name__}: {error}",
            search_total=coverage.get("github_search_total"),
            resolved=coverage.get("resolved_profiles"),
            staged=coverage.get("staged_contacts"),
            pending=coverage.get("pending_profiles"),
            recovery_error=recovery_error,
        )
    return asdict(result)


def run_parallel_scrape(
    region_ids: list[int],
    max_results: int | None = None,
    delay_seconds: float = 1.0,
    token: str | None = None,
    validation_gates: int = DEFAULT_VALIDATION_GATES,
) -> tuple[list[WorkerResult], int]:
    """Return worker results and a unique contact count, keeping CSVs separate."""
    if not region_ids:
        raise ValueError("Select at least one region.")
    if len(region_ids) != len(set(region_ids)):
        raise ValueError("Each Ray process must use a different region.")
    if max_results is not None and max_results < 1:
        raise ValueError("max_results must be at least 1.")
    if delay_seconds < 0:
        raise ValueError("delay_seconds cannot be negative.")
    if validation_gates < 1:
        raise ValueError("validation_gates must be at least 1.")

    regions = [get_region_by_id(region_id) for region_id in region_ids]
    if any(region is None for region in regions):
        raise ValueError("One or more selected region IDs do not exist.")

    try:
        import ray
    except ImportError as error:
        raise RuntimeError("Ray is not installed. Run: pip install -r requirements.txt") from error

    started_here = not ray.is_initialized()
    if started_here:
        ray.init(
            num_cpus=len(region_ids),
            include_dashboard=False,
            log_to_driver=True,
        )

    remote_worker = ray.remote(num_cpus=0, max_retries=0)(_run_region_worker)
    references = []
    for region in regions:
        assert region is not None
        output_path = region_output_path(region)
        references.append(
            remote_worker.remote(
                int(region["id"]),
                str(output_path),
                max_results,
                delay_seconds,
                token,
                validation_gates,
            )
        )

    try:
        payloads = ray.get(references)
    except KeyboardInterrupt:
        for reference in references:
            ray.cancel(reference, force=True)
        raise
    finally:
        if started_here:
            ray.shutdown()

    results = [WorkerResult(**payload) for payload in payloads]
    saved_links = {
        contact.link.casefold()
        for result in results
        for contact in load_contact_family(Path(result.output_path))
    }
    return results, len(saved_links)
