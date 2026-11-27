#!/usr/bin/env python3
"""Interactive onboarding for multi-location Ray scraping."""

from __future__ import annotations

import os
import sys
import argparse
from collections.abc import Callable

from githubscraper.core import (
    OUTPUT_DIR,
    DEFAULT_VALIDATION_GATES,
    LOGGER,
    load_env_file,
    load_regions,
    log_environment_status,
    setup_logging,
)
from githubscraper.ray_runner import run_parallel_scrape


def show_banner() -> None:
    print("=" * 68)
    print("GitHub Location Scraper - Ray multi-process mode")
    print(f"Each location has one search coordinator and {DEFAULT_VALIDATION_GATES} Ray profile workers.")
    print("=" * 68)


def input_process_count(
    available_locations: int,
    input_fn: Callable[[str], str] = input,
) -> int | None:
    """Ask for the number of unique locations before other onboarding."""
    while True:
        try:
            raw_value = input_fn(
                f"How many locations do you want to run? (1-{available_locations}, or q to quit): "
            ).strip()
        except EOFError:
            return None
        if raw_value.lower() == "q":
            return None
        try:
            process_count = int(raw_value)
        except ValueError:
            print("Enter a whole number.")
            continue
        if not 1 <= process_count <= available_locations:
            print(f"Choose a number from 1 to {available_locations}.")
            continue
        return process_count


def select_regions_for_processes(
    process_count: int,
    input_fn: Callable[[str], str] = input,
) -> list[int] | None:
    """Select distinct locations, hiding prior choices."""
    remaining = load_regions()
    selected: list[int] = []

    for process_number in range(1, process_count + 1):
        while True:
            print(f"\nLocation {process_number} of {process_count}")
            print(f"{'ID':<5} {'Location':<38} {'Country':<20}")
            print("-" * 68)
            for region in remaining:
                print(
                    f"{int(region['id']):<5} "
                    f"{str(region['name']):<38} "
                    f"{str(region.get('country', 'United States')):<20}"
                )

            try:
                raw_value = input_fn("Select a location ID (or q to quit): ").strip()
            except EOFError:
                return None
            if raw_value.lower() == "q":
                return None
            try:
                region_id = int(raw_value)
            except ValueError:
                print("Enter one of the displayed location IDs.")
                continue

            chosen = next((region for region in remaining if int(region["id"]) == region_id), None)
            if chosen is None:
                print("That location is unavailable or already selected.")
                continue

            selected.append(region_id)
            remaining.remove(chosen)
            print(f"Location {process_number}: {chosen['name']}")
            break

    return selected


def _nonnegative_float_environment(name: str, default: float) -> float:
    raw_value = os.getenv(name, str(default))
    try:
        value = float(raw_value)
    except ValueError as error:
        raise ValueError(f"{name} must be a number.") from error
    if value < 0:
        raise ValueError(f"{name} cannot be negative.")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=f"Replace location CSVs using {DEFAULT_VALIDATION_GATES} Ray profile workers each.",
    )
    parser.parse_args(argv)
    load_env_file()
    log_path = setup_logging()
    log_environment_status("ray_interactive_agent")
    show_banner()
    print(f"Log file: {log_path.resolve()}")

    regions = load_regions()
    if not regions:
        print("No locations are configured.", file=sys.stderr)
        return 1

    try:
        process_count = input_process_count(len(regions))
        if process_count is None:
            return 0

        region_ids = select_regions_for_processes(process_count)
        if region_ids is None:
            return 0

        delay_seconds = _nonnegative_float_environment("SCRAPE_DELAY_SECONDS", 1.0)
        token = os.getenv("GITHUB_TOKEN") or None

        print("\nStarting Ray workers...")
        print("Candidate limit: none (processing until search partitions are exhausted)")
        print(f"Ray profile workers per location: {DEFAULT_VALIDATION_GATES}")
        print(f"Location CSV folder: {OUTPUT_DIR}")
        print("Output mode: replace existing CSV data after a complete scan; reuse existing filenames.")
        if not token:
            print("Warning: GITHUB_TOKEN is not set; GitHub permits much lower API quotas.")

        results, saved_count = run_parallel_scrape(
            region_ids=region_ids,
            delay_seconds=delay_seconds,
            token=token,
        )
    except KeyboardInterrupt:
        print("\nStopped. Each worker saves region progress as it runs.", file=sys.stderr)
        return 130
    except (RuntimeError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        LOGGER.exception("Interactive Ray run failed")
        return 1

    print("\nRay worker summary")
    print("-" * 68)
    failed = False
    for result in results:
        if result.error:
            failed = True
            print(f"{result.region_name}: FAILED - {result.error}")
        else:
            status = "complete" if result.completed else "progress saved"
            resolved = result.resolved if result.resolved is not None else result.processed
            total = result.search_total if result.search_total is not None else "unknown"
            print(
                f"{result.region_name}: {result.added} contacts validated for replacement, "
                f"{resolved} accounts resolved; GitHub search total: {total} ({status})"
            )
        if result.recovery_error:
            print(result.recovery_error)
        if not result.completed:
            if result.staged is not None:
                resolved = result.resolved if result.resolved is not None else "unknown"
                pending = result.pending if result.pending is not None else "unknown"
                total = result.search_total if result.search_total is not None else "unknown"
                print(
                    f"Recovery journal: {result.staged} qualified contacts preserved for replacement; "
                    f"{resolved} accounts resolved; {pending} pending; GitHub search total: {total}."
                )
            else:
                print("Recovery counts unavailable; existing recovery files have been retained.")
            print("Rerun gscraper and select this location to resume saved work.")
    print(f"{saved_count} unique contacts currently in location CSVs under {OUTPUT_DIR}")
    if any(not result.completed for result in results):
        print("Unpublished contacts are counted in the recovery journals above; "
              "CSV replacement waits for a complete scan.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
