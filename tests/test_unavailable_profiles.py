"""Stale GitHub search entries must not hold a completed CSV replacement hostage."""

import json
from urllib.error import HTTPError, URLError

import pytest

from githubscraper import core
from githubscraper.progress import read_replacement_progress


def candidate(name="old", account_id="42"):
    user = {"username": name, "github_url": f"https://github.com/{name}"}
    if account_id:
        user["id"] = account_id
    return user


def http_error(code):
    return HTTPError("https://api.github.com/users/old", code, "failure", {}, None)


def fail(error):
    def request(*args, **kwargs):
        raise error
    return request


@pytest.mark.parametrize("account_id", ["42", None])
def test_missing_public_profile_is_resolved_without_a_contact(monkeypatch, account_id):
    monkeypatch.setattr(core, "get_github_profile", fail(http_error(404)))
    requests = []

    def missing_by_id(url, headers):
        requests.append(url)
        raise http_error(404)

    monkeypatch.setattr(core, "request_json", missing_by_id)
    outcome = core.validate_user_in_gate(0, 1, candidate(account_id=account_id), 3, 0, None)
    assert outcome.reason == "profile_unavailable"
    assert outcome.contact is None
    assert not outcome.error_message
    assert requests == (["https://api.github.com/user/42"] if account_id else [])


@pytest.mark.parametrize("reassigned", [False, True])
def test_id_recovery_validates_current_username_and_never_the_reassigned_account(monkeypatch, reassigned):
    monkeypatch.setattr(core, "get_github_profile",
                        (lambda *a, **kw: {"id": 99, "login": "old"}) if reassigned else fail(http_error(404)))
    monkeypatch.setattr(core, "request_json", lambda *a, **kw: {
        "id": 42, "login": "renamed", "type": "User", "created_at": "2015-01-01T00:00:00Z",
    })
    monkeypatch.setattr(core, "github_account_age_years", lambda *_: 10)
    checked = []
    monkeypatch.setattr(core, "count_github_badges", lambda name: checked.append(("badges", name)) or 4)
    monkeypatch.setattr(core, "telegram_account_exists", lambda name: (checked.append(("telegram", name)) or True, ""))
    outcome = core.validate_user_in_gate(0, 1, candidate(), 3, 0, None)
    assert outcome.reason == "qualified"
    assert outcome.contact.link == "https://github.com/renamed"
    assert outcome.contact.telegramId == "@renamed"
    assert checked == [("badges", "renamed"), ("telegram", "renamed")]


@pytest.mark.parametrize("via_id", [False, True])
@pytest.mark.parametrize("error", [http_error(401), http_error(403), http_error(500), URLError("offline")])
def test_authentication_and_transient_failures_remain_retryable(monkeypatch, via_id, error):
    monkeypatch.setattr(core, "get_github_profile", fail(http_error(404) if via_id else error))
    monkeypatch.setattr(core, "request_json", fail(error))
    outcome = core.validate_user_in_gate(0, 1, candidate(), 3, 0, None)
    assert outcome.reason == "request_error"
    assert outcome.error_message
    assert outcome.contact is None


@pytest.mark.parametrize("max_results", [None, 1])
def test_complete_discovery_resumes_only_pending_profiles_and_publishes_staged_contacts(tmp_path, monkeypatch, max_results):
    monkeypatch.setattr(core, "REGION_STATE_DIR", tmp_path / "states")
    monkeypatch.setattr(core, "STATE_FILE", tmp_path / "legacy.json")
    output = tmp_path / "03_new_york_ny.csv"
    users = core.SearchUsers([
        candidate("qualified", "1"), candidate("missing", "2"), candidate("saved_tail", "3"),
    ], total_count=3)
    monkeypatch.setattr(core, "search_github_users", lambda *a, **kw: (users, False))
    monkeypatch.setattr(core, "github_account_age_years", lambda *_: 10)
    monkeypatch.setattr(core, "count_github_badges", lambda *_: 4)
    monkeypatch.setattr(core, "telegram_account_exists", lambda *_: (True, ""))
    calls = []

    def profile(name, token=None):
        calls.append(name)
        if name == "missing":
            raise http_error(500)
        return {"login": name, "id": 1 if name == "qualified" else 3, "created_at": "2015-01-01T00:00:00Z"}

    monkeypatch.setattr(core, "get_github_profile", profile)
    assert core.scrape_region(3, output, delay_seconds=0) == 2
    assert not core.get_region_state(3).is_end
    assert core.load_contact_family(output) == []
    assert read_replacement_progress(output)["staged_contacts"] == 2

    # Reproduce an older run's unresolved 404s without redoing discovery or
    # touching the already qualified contact. The current lookup confirms 404
    # by both login and ID before resolving the stale search entry.
    calls.clear()
    monkeypatch.setattr(core, "search_github_users", fail(AssertionError("must reuse completed discovery")))

    def missing(name, token=None):
        calls.append(name)
        raise http_error(404)

    monkeypatch.setattr(core, "get_github_profile", missing)
    monkeypatch.setattr(core, "request_json", fail(http_error(404)))
    assert core.scrape_region(3, output, delay_seconds=0, max_results=max_results) == 0
    assert calls == ["missing"]
    assert core.get_region_state(3).is_end
    assert {row.telegramId for row in core.load_contact_family(output)} == {"@qualified", "@saved_tail"}
    status = json.loads((tmp_path / ".scraper-state/03_new_york_ny.status.json").read_text())
    assert status["pending_profiles"] == 0
    assert status["saved_contacts"] == 2
    assert status["checked_this_run"] == 1
    assert status["outcomes_this_run"] == {"profile_unavailable": 1}
    assert read_replacement_progress(output)["replacement_published"]
