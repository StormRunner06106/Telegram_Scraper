"""Windows checkpoint locks must preserve staged work and report durable counts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
import os
from pathlib import Path

import pytest

from githubscraper import agent, core, ray_runner, state_storage
from githubscraper.progress import ValidationJournal, read_replacement_progress


@pytest.mark.parametrize("kind", ["checkpoint", "status"])
def test_progress_replace_retries_without_destroying_previous_snapshot(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(core, "REGION_STATE_DIR", tmp_path)
    journal = ValidationJournal(tmp_path / "region.csv", "{}", replacement=True)
    path = tmp_path / "region_20.json" if kind == "checkpoint" else journal.status_path
    path.write_text('{"previous": true}', encoding="utf-8")
    original = path.read_bytes()
    replace = Path.replace
    attempts = []
    delays = []

    def locked_replace(source, destination):
        assert destination == path
        attempts.append(source)
        if len(attempts) <= 8:
            raise PermissionError(5, "Access is denied", str(destination))
        return replace(source, destination)

    def retry_sleep(delay):
        assert path.read_bytes() == original
        assert not list(path.parent.glob("*.tmp"))
        delays.append(delay)

    monkeypatch.setattr(Path, "replace", locked_replace)
    monkeypatch.setattr(state_storage.time, "sleep", retry_sleep)
    try:
        payload = {"region_id": 20, "index": 6392}
        if kind == "checkpoint":
            core.save_state([payload])
        else:
            journal.write_status(payload)
        assert json.loads(path.read_text())["index"] == 6392
        assert delays == [1, 2, 4, 8, 16, 30, 30, 30]
        assert len(set(attempts)) == 9
        assert not list(path.parent.glob("*.tmp"))
    finally:
        journal.close()


@pytest.mark.parametrize("operation", ["create", "flush"])
def test_permission_error_before_replace_also_retries_and_cleans_temp(tmp_path, monkeypatch, operation):
    path = tmp_path / "state.json"
    target = state_storage.tempfile if operation == "create" else state_storage.os
    name = "mkstemp" if operation == "create" else "fsync"
    original = getattr(target, name)
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError("temporarily locked")
        return original(*args, **kwargs)

    monkeypatch.setattr(target, name, fail_once)
    monkeypatch.setattr(state_storage.time, "sleep", lambda _: None)
    state_storage.write_json_atomic(path, {"resolved": 6392})
    assert attempts == 2
    assert json.loads(path.read_text()) == {"resolved": 6392}
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(os.name != "nt", reason="Windows file-lock behavior")
def test_real_windows_reader_lock_is_retried_until_handle_is_released(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    path.write_text('{"resolved": 1}', encoding="utf-8")
    delays = []
    with path.open("r", encoding="utf-8") as locked_file:
        def release_lock(delay):
            delays.append(delay)
            assert json.loads(locked_file.read()) == {"resolved": 1}
            locked_file.close()

        monkeypatch.setattr(state_storage.time, "sleep", release_lock)
        state_storage.write_json_atomic(path, {"resolved": 2})
    assert delays == [1]
    assert json.loads(path.read_text()) == {"resolved": 2}
    assert not list(tmp_path.glob("*.tmp"))


@pytest.fixture
def recovery_run(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "REGION_STATE_DIR", tmp_path / "states")
    monkeypatch.setattr(core, "STATE_FILE", tmp_path / "legacy.json")
    monkeypatch.setattr(ray_runner, "setup_logging", lambda *_: None)
    monkeypatch.setattr(ray_runner, "RayValidationExecutor", ThreadPoolExecutor)
    users = core.SearchUsers([
        {"id": str(i), "username": name, "github_url": f"https://github.com/{name}"}
        for i, name in enumerate(["first", "last"], 1)
    ], total_count=2)
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (users, False))
    calls = []

    def validate(index, gate, user, *args):
        calls.append(user["id"])
        contact = core.Contact(user["github_url"], "", "@" + user["username"], "", 10, "", "matched")
        return core.ValidationOutcome(index, gate, user["username"], user["github_url"],
                                      contact, "Qualified", reason="qualified")

    monkeypatch.setattr(core, "validate_user_in_gate", validate)
    core.update_region_state(20, 0, False, 0)
    output = tmp_path / "20_nashville_tn.csv"
    target = core.contact_shard_path(output, 1)
    core.write_contacts(target, [core.Contact("https://github.com/old", "", "@old", "", 10, "", "matched")])
    return output, target, calls


def test_interrupting_checkpoint_retry_preserves_work_and_resume_skips_saved_accounts(recovery_run, monkeypatch):
    output, target, calls = recovery_run
    original_csv = target.read_bytes()
    checkpoint = core.REGION_STATE_DIR / "region_20.json"
    original_state = checkpoint.read_bytes()
    replace = Path.replace
    checkpoint_locked = False
    waits = []

    def deny_progress(source, destination):
        nonlocal checkpoint_locked
        if destination == checkpoint:
            checkpoint_locked = True
        if checkpoint_locked and destination.suffix == ".json":
            raise PermissionError(5, "Access is denied", str(destination))
        return replace(source, destination)

    def interrupt(delay):
        waits.append(delay)
        raise KeyboardInterrupt

    with monkeypatch.context() as locked:
        locked.setattr(Path, "replace", deny_progress)
        locked.setattr(state_storage.time, "sleep", interrupt)
        with pytest.raises(KeyboardInterrupt):
            core.scrape_region(20, output, delay_seconds=0, validation_gates=1)

    assert waits == [1]  # Cleanup must not enter a new retry loop on Ctrl+C.
    assert checkpoint.read_bytes() == original_state
    assert target.read_bytes() == original_csv
    progress = read_replacement_progress(output)
    assert progress["staged_contacts"] == progress["resolved_profiles"] == 1
    assert progress["pending_profiles"] == 1
    assert calls == ["1"]

    assert core.scrape_region(20, output, delay_seconds=0, validation_gates=1) == 1
    assert calls == ["1", "2"]
    assert {row.telegramId for row in core.load_contacts(target)} == {"@first", "@last"}
    assert list(output.parent.glob("*.csv")) == [target]
    progress = read_replacement_progress(output)
    assert progress["replacement_published"]
    assert progress["staged_contacts"] == progress["pending_profiles"] == 0
    assert progress["resolved_profiles"] == 2


def test_failed_worker_reports_journal_despite_stale_status_and_unreadable_checkpoint(recovery_run, monkeypatch, capsys):
    output, target, calls = recovery_run
    original_csv = target.read_bytes()
    checkpoint = core.REGION_STATE_DIR / "region_20.json"
    replace = Path.replace
    failed = False

    def fail_checkpoint(source, destination):
        nonlocal failed
        if destination == checkpoint:
            failed = True
            raise OSError("checkpoint device error")
        if failed and destination.suffix == ".json":
            raise PermissionError("status also locked")
        return replace(source, destination)

    def inaccessible_checkpoint(*_):
        raise PermissionError("checkpoint cannot be read")

    with monkeypatch.context() as locked:
        locked.setattr(Path, "replace", fail_checkpoint)
        locked.setattr(ray_runner, "get_region_state", inaccessible_checkpoint)
        payload = ray_runner._run_region_worker(20, str(output), None, 0, None, validation_gates=1)

    assert "checkpoint device error" in payload["error"]
    assert not payload["completed"]
    assert payload["resolved"] == payload["staged"] == payload["pending"] == 1
    assert payload["search_total"] == 2
    assert payload["added"] == 0
    assert target.read_bytes() == original_csv
    stale_status = json.loads((output.parent / ".scraper-state/20_nashville_tn.status.json").read_text())
    assert stale_status["resolved_profiles"] == stale_status["staged_contacts"] == 0

    monkeypatch.setattr(agent, "load_env_file", lambda: None)
    monkeypatch.setattr(agent, "setup_logging", lambda: output.parent / "test.log")
    monkeypatch.setattr(agent, "log_environment_status", lambda *_: None)
    monkeypatch.setattr(agent, "input_process_count", lambda *_: 1)
    monkeypatch.setattr(agent, "select_regions_for_processes", lambda *_: [20])
    monkeypatch.setattr(agent, "run_parallel_scrape", lambda **kw: ([ray_runner.WorkerResult(**payload)], 1))
    capsys.readouterr()
    assert agent.main([]) == 1
    summary = capsys.readouterr().out
    assert "1 qualified contacts preserved for replacement; 1 accounts resolved; 1 pending" in summary
    assert "1 unique contacts currently in location CSVs" in summary
    assert "Rerun gscraper" in summary
    assert "0 new contacts" not in summary

    assert core.scrape_region(20, output, delay_seconds=0, validation_gates=1) == 1
    assert calls == ["1", "2"]
    assert len(core.load_contacts(target)) == 2


def test_recovery_inspection_is_read_only_and_counts_contact_saved_before_decision(tmp_path):
    output = tmp_path / "region.csv"
    assert read_replacement_progress(output) == {}
    assert not list(tmp_path.iterdir())
    journal = ValidationJournal(output, "{}", replacement=True)
    try:
        users = core.SearchUsers([
            {"id": "1", "github_url": "https://github.com/saved"},
            {"id": "1", "github_url": "https://github.com/renamed"},
            {"id": "2", "github_url": "https://github.com/filtered"},
            {"id": "3", "github_url": "https://github.com/pending"},
        ], total_count=3)
        journal.save_candidates(users, False)
        contact = core.Contact(users[0]["github_url"], "", "@saved", "", 10, "", "matched")
        journal.stage_contacts([asdict(contact)])
        with journal.connection:
            journal.connection.execute("INSERT INTO decisions VALUES ('id:2', '', 'achievements')")
        original = journal.path.read_bytes()
        progress = read_replacement_progress(output)
        assert progress["resolved_profiles"] == 2
        assert progress["pending_profiles"] == progress["staged_contacts"] == 1
        assert progress["discovered_profiles"] == progress["github_search_total"] == 3
        assert journal.path.read_bytes() == original
    finally:
        journal.close()


def test_corrupt_recovery_does_not_report_stale_zero_as_current_progress(tmp_path):
    output = tmp_path / "region.csv"
    directory = tmp_path / ".scraper-state"
    directory.mkdir()
    (directory / "region.replacement.sqlite3").write_bytes(b"invalid database")
    (directory / "region.status.json").write_text('{"staged_contacts": 0}', encoding="utf-8")
    coverage, error = ray_runner._read_worker_progress(output)
    assert coverage == {}
    assert "Could not read recovery counts" in error


def test_region_checkpoint_read_ignores_other_regions_files(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "REGION_STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "STATE_FILE", tmp_path / "legacy.json")
    (tmp_path / "region_19.json").write_text("invalid JSON", encoding="utf-8")
    (tmp_path / "legacy.json").write_text('[{"region_id": 20, "index": 50}]', encoding="utf-8")
    assert core.get_region_state(20).index == 50
    core.update_region_state(20, 6392, False, 6392)
    assert core.get_region_state(20).total_processed == 6392
