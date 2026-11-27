"""Real Ray processes: exclusive assignments, durable resume and worker failure."""

import json
from collections import Counter
from concurrent.futures import wait

import pytest

from githubscraper import core, ray_runner


@pytest.fixture(scope="module")
def ray_runtime():
    ray = pytest.importorskip("ray")
    started_here = not ray.is_initialized()
    if started_here:
        # Five network workers must also work on a one-CPU Ray runtime.
        ray.init(num_cpus=1, include_dashboard=False, log_to_driver=False)
    yield ray
    if started_here:
        ray.shutdown()


def test_five_ray_processes_check_distinct_ids_and_resume_only_unresolved(
    ray_runtime, monkeypatch, tmp_path,
):
    monkeypatch.setattr(core, "REGION_STATE_DIR", tmp_path / "states")
    monkeypatch.setattr(core, "STATE_FILE", tmp_path / "legacy.json")
    monkeypatch.setattr(ray_runner, "LOG_DIR", tmp_path / "logs")
    candidates = [{"id": str(i), "username": f"user{i}", "github_url": f"https://github.com/user{i}"}
                  for i in range(1, 18)]
    # Same account with a renamed login must not reach a second worker.
    candidates.insert(1, {"id": "1", "username": "renamed", "github_url": "https://github.com/renamed"})
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (
        core.SearchUsers(candidates, total_count=17), False,
    ))
    evidence = str(tmp_path)

    def validate(index, gate, user, *args):
        import os
        from pathlib import Path
        import time
        from githubscraper.core import Contact, ValidationOutcome

        with (Path(evidence) / f"calls-{os.getpid()}.jsonl").open("a") as output:
            output.write(json.dumps({"id": user["id"], "gate": gate}) + "\n")
        time.sleep(0.03)
        failed = user["id"] == "3" and not (Path(evidence) / "retry").exists()
        contact = None if failed else Contact(user["github_url"], "", "@" + user["username"], "", 10, "", "matched")
        return ValidationOutcome(index, gate, user["username"], user["github_url"], contact,
                                 "Checked", "retryable" if failed else "",
                                 "request_error" if failed else "qualified")

    monkeypatch.setattr(core, "validate_user_in_gate", validate)
    output = tmp_path / "region.csv"
    assert core.scrape_region(12, output, delay_seconds=0,
                              executor_factory=ray_runner.RayValidationExecutor) == 16
    evidence_files = list(tmp_path.glob("calls-*.jsonl"))
    assert len(evidence_files) == 5  # Five distinct operating-system processes.
    calls = [json.loads(line) for path in evidence_files for line in path.read_text().splitlines()]
    assert Counter(call["id"] for call in calls) == Counter(str(i) for i in range(1, 18))
    status_path = tmp_path / ".scraper-state/region.status.json"
    status = json.loads(status_path.read_text())
    assert status["pending_profiles"] == 1
    assert status["resolved_profiles"] == 16
    assert not status["validation_complete"]

    (tmp_path / "retry").touch()
    assert core.scrape_region(12, output, delay_seconds=0,
                              executor_factory=ray_runner.RayValidationExecutor) == 1
    calls = [json.loads(line) for path in tmp_path.glob("calls-*.jsonl") for line in path.read_text().splitlines()]
    expected = Counter(str(i) for i in range(1, 18))
    expected["3"] += 1
    assert Counter(call["id"] for call in calls) == expected
    assert len(core.load_contact_family(output)) == 17
    assert core.get_region_state(12).is_end
    status = json.loads(status_path.read_text())
    assert status["github_search_total"] == status["resolved_profiles"] == 17
    assert status["pending_profiles"] == 0


def test_worker_crash_surfaces_without_automatic_duplicate_execution(ray_runtime, monkeypatch, tmp_path):
    monkeypatch.setattr(ray_runner, "LOG_DIR", tmp_path / "logs")
    evidence = str(tmp_path / "attempts.txt")

    def crash(index, gate):
        import os
        from pathlib import Path
        with Path(evidence).open("a") as output:
            output.write("attempt\n")
        os._exit(1)

    executor = ray_runner.RayValidationExecutor(1, "crash-test")
    try:
        future = executor.submit(crash, 0, 1)
        done, pending = wait([future], timeout=30)
        assert done and not pending
        with pytest.raises(ray_runtime.exceptions.RayActorError):
            future.result()
        assert (tmp_path / "attempts.txt").read_text().splitlines() == ["attempt"]
    finally:
        executor.shutdown(cancel_futures=True)
