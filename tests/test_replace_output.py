"""Replacement reruns keep filenames and publish only complete fresh results."""

from dataclasses import replace
import json
from unittest.mock import MagicMock

import pytest

from githubscraper import agent, core, ray_runner


def contact(name):
    return core.Contact(f"https://github.com/{name}", f"{name}@new.example", "@" + name,
                        "", 10, "", "matched")


def candidates(*names):
    return [{"username": name, "github_url": contact(name).link} for name in names]


@pytest.fixture
def replacement_run(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "REGION_STATE_DIR", tmp_path / "states")
    monkeypatch.setattr(core, "STATE_FILE", tmp_path / "legacy.json")
    base = tmp_path / "19_minneapolis_mn.csv"
    target = core.contact_shard_path(base, 1)
    core.write_contacts(target, [contact("stale"), replace(contact("retained"), email="old@example.com")])
    calls = []

    def validate(index, gate, user, *args):
        name = user["username"]
        calls.append(name)
        return core.ValidationOutcome(index, gate, name, user["github_url"], contact(name),
                                      "Qualified", reason="qualified")

    monkeypatch.setattr(core, "validate_user_in_gate", validate)
    return base, target, calls, validate


def test_replaces_same_csv_rechecks_prior_decisions_and_preserves_other_regions(replacement_run, monkeypatch):
    base, target, calls, validate = replacement_run
    unrelated = base.parent / "05_boston_ma_1.csv"
    core.write_contacts(unrelated, [contact("boston")])
    untouched = unrelated.read_bytes()
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates("retained", "rejected"), False))
    monkeypatch.setattr(core, "validate_user_in_gate", lambda *args: replace(validate(*args), contact=None, reason="achievements"))
    core.scrape_region(19, base, delay_seconds=0, replace_output=False)
    calls.clear()
    monkeypatch.setattr(core, "validate_user_in_gate", validate)
    assert core.scrape_region(19, base, delay_seconds=0) == 2
    assert set(calls) == {"retained", "rejected"}
    assert {row.link for row in core.load_contacts(target)} == {contact("retained").link, contact("rejected").link}
    assert next(row for row in core.load_contacts(target) if row.telegramId == "@retained").email == "retained@new.example"
    assert sorted(path.name for path in base.parent.glob("*.csv")) == [unrelated.name, target.name]
    assert unrelated.read_bytes() == untouched

    # The next ordinary run also starts a fresh replacement.
    calls.clear()
    assert core.scrape_region(19, base, delay_seconds=0) == 2
    assert set(calls) == {"retained", "rejected"}


def test_incomplete_discovery_never_replaces_current_csv(replacement_run, monkeypatch):
    base, target, calls, _ = replacement_run
    original = target.read_bytes()
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates("new"), True))
    core.scrape_region(19, base, delay_seconds=0)
    assert target.read_bytes() == original
    assert not core.get_region_state(19).is_end
    assert list(base.parent.glob("*.csv")) == [target]

    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates("new", "last"), False))
    calls.clear()
    core.scrape_region(19, base, delay_seconds=0)
    assert calls == ["last"]
    assert {row.telegramId for row in core.load_contacts(target)} == {"@new", "@last"}


def test_failed_validation_resumes_staged_results_without_touching_old_csv(replacement_run, monkeypatch):
    base, target, calls, validate = replacement_run
    original = target.read_bytes()
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates("new", "retry"), False))

    def fail_one(*args):
        result = validate(*args)
        return replace(result, contact=None, reason="request_error", error_message="network") if result.username == "retry" else result

    monkeypatch.setattr(core, "validate_user_in_gate", fail_one)
    core.scrape_region(19, base, delay_seconds=0)
    assert target.read_bytes() == original
    status = json.loads((base.parent / ".scraper-state/19_minneapolis_mn.status.json").read_text())
    assert status["output_mode"] == "replace"
    assert status["contacts_staged"]
    assert status["saved_contacts"] == 2
    assert status["staged_contacts"] == 1
    assert not status["validation_complete"]
    calls.clear()
    monkeypatch.setattr(core, "validate_user_in_gate", validate)
    core.scrape_region(19, base, delay_seconds=0)
    assert calls == ["retry"]
    assert {row.telegramId for row in core.load_contacts(target)} == {"@new", "@retry"}


def test_empty_results_replace_stale_rows_with_header_only_csv(replacement_run, monkeypatch):
    base, target, _, _ = replacement_run
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: ([], False))
    core.scrape_region(19, base, delay_seconds=0)
    assert core.load_contacts(target) == []
    assert core.read_csv(target)[0] == core.CSV_FIELDNAMES
    assert list(base.parent.glob("*.csv")) == [target]


@pytest.mark.parametrize("legacy", [False, True])
def test_replacement_keeps_exact_filename_even_above_shard_limit(replacement_run, monkeypatch, legacy):
    base, target, _, _ = replacement_run
    if legacy:
        target.replace(base)
        target = base
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates(*(f"user{i}" for i in range(501))), False))
    core.scrape_region(19, base, delay_seconds=0)
    assert len(core.load_contacts(target)) == 501
    assert list(base.parent.glob("*.csv")) == [target]


def test_multiple_existing_files_are_reused_and_stale_overflow_is_cleared(replacement_run, monkeypatch):
    base, first, _, _ = replacement_run
    second = core.contact_shard_path(base, 2)
    core.write_contacts(second, [contact("stale_overflow")])
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates("only"), False))
    core.scrape_region(19, base, delay_seconds=0)
    assert [row.telegramId for row in core.load_contacts(first)] == ["@only"]
    assert core.load_contacts(second) == []
    assert set(base.parent.glob("*.csv")) == {first, second}


def test_locked_replacement_retries_same_file_without_creating_another(replacement_run, monkeypatch):
    base, target, _, _ = replacement_run
    original = target.read_bytes()
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (candidates("new"), False))
    write = core._write_contacts_once
    attempts = []

    def locked_once(path, contacts):
        attempts.append(path)
        if len(attempts) == 1:
            assert target.read_bytes() == original
            raise PermissionError("locked")
        return write(path, contacts)

    monkeypatch.setattr(core, "_write_contacts_once", locked_once)
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    core.scrape_region(19, base, delay_seconds=0)
    assert attempts == [target, target]
    assert list(base.parent.glob("*.csv")) == [target]


def test_plain_command_uses_replacement_and_ten_ray_workers(monkeypatch, tmp_path):
    monkeypatch.setattr(agent, "load_env_file", lambda: None)
    monkeypatch.setattr(agent, "setup_logging", lambda: tmp_path / "test.log")
    monkeypatch.setattr(agent, "log_environment_status", lambda *a: None)
    monkeypatch.setattr(agent, "input_process_count", lambda *a: 1)
    monkeypatch.setattr(agent, "select_regions_for_processes", lambda *a: [19])
    run = MagicMock(return_value=([], 0))
    monkeypatch.setattr(agent, "run_parallel_scrape", run)
    assert agent.main([]) == 0
    assert "replace_output" not in run.call_args.kwargs
    assert run.call_args.kwargs["region_ids"] == [19]

    monkeypatch.setattr(core.sys, "argv", ["github_scraper.py", "region", "19"])
    assert not hasattr(core.parse_args(), "replace")
    monkeypatch.setattr(ray_runner, "setup_logging", lambda *a: None)
    scrape = MagicMock(return_value=0)
    monkeypatch.setattr(ray_runner, "scrape_region", scrape)
    monkeypatch.setattr(ray_runner, "get_region_state", lambda *_: core.RegionState(19, 0, False, 0))
    ray_runner._run_region_worker(19, str(tmp_path / "region.csv"), None, 0, None)
    assert "replace_output" not in scrape.call_args.kwargs
    assert scrape.call_args.kwargs["validation_gates"] == 10


def test_replace_argument_is_removed_from_both_commands(monkeypatch):
    with pytest.raises(SystemExit) as failure:
        agent.main(["--replace"])
    assert failure.value.code == 2
    monkeypatch.setattr(core.sys, "argv", ["github_scraper.py", "region", "19", "--replace"])
    with pytest.raises(SystemExit) as failure:
        core.parse_args()
    assert failure.value.code == 2
