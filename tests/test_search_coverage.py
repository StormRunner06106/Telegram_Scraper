"""Coverage regressions for location scope, crowded searches and API timeouts."""

from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from githubscraper import core


def item(number):
    return {"id": number, "login": f"user{number}", "html_url": f"https://github.com/user{number}"}


@pytest.mark.parametrize("location,expected", [
    ("Dallas, Texas, United States", 'location:"Dallas"'),
    ("Dallas, TX", 'location:"Dallas"'),
    ("Minneapolis, MN", 'location:"Minneapolis"'),
    ("Salt Lake City, Utah, United States", 'location:"Salt Lake City"'),
    ("United States", 'location:"United States"'),
    ("United Kingdom", 'location:"United Kingdom"'),
])
def test_one_location_qualifier_prevents_statewide_or_matches(location, expected):
    assert core.build_location_query(location) == expected


def test_reads_every_page_once_with_explicit_sort(monkeypatch):
    pages = []

    def request(url, headers):
        query = parse_qs(urlparse(url).query)
        page = int(query["page"][0])
        assert query["sort"] == ["joined"]
        assert query["order"] == ["asc"]
        pages.append(page)
        begin = (page - 1) * 100
        return {"total_count": 205, "items": [item(i) for i in range(begin, min(begin + 100, 205))]}, {}

    monkeypatch.setattr(core, "request_json_response", request)
    users, incomplete = core.search_github_users_single_query("Dallas", "")
    assert pages == [1, 2, 3]
    assert len(users) == 205
    assert not incomplete


def test_capped_parent_does_not_waste_ten_pages_before_splitting(monkeypatch):
    calls = []

    def request(url, headers):
        calls.append(url)
        return {"total_count": 5000, "items": [item(i) for i in range(100)]}, {}

    monkeypatch.setattr(core, "request_json_response", request)
    users, incomplete = core.search_github_users_single_query("Dallas", "")
    assert len(calls) == 1
    assert len(users) == 100
    assert incomplete


@pytest.mark.parametrize("total,items", [(0, []), (10, [item(1)])])
def test_incomplete_results_are_retried_then_reported(monkeypatch, total, items):
    attempts = []

    def request(url, headers):
        attempts.append(url)
        return {"total_count": total, "items": items, "incomplete_results": True}, {}

    monkeypatch.setattr(core, "request_json_response", request)
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    _, incomplete = core.search_github_users_single_query("Dallas", "")
    assert len(attempts) == 3
    assert incomplete


def test_truncated_and_duplicate_pages_cannot_be_declared_complete(monkeypatch):
    def request(url, headers):
        return {"total_count": 150, "items": [item(i) for i in range(100)]}, {}

    monkeypatch.setattr(core, "request_json_response", request)
    users, incomplete = core.search_github_users_single_query("Dallas", "")
    assert len(users) == 100
    assert incomplete


def test_crowded_single_day_is_split_by_time_without_losing_boundaries(monkeypatch):
    day = core.DateRange(date(2026, 11, 1), date(2026, 11, 1))
    partitions = []
    monkeypatch.setattr(core, "created_date_ranges", lambda: [day])
    monkeypatch.setattr(core.time, "sleep", lambda _: None)

    def search(location, filters, token):
        partitions.append(filters)
        if not filters:
            return core.SearchUsers(total_count=2), True
        if "T" not in filters:
            return [], True
        return [{"username": filters, "github_url": filters}], False

    monkeypatch.setattr(core, "search_github_users_single_query", search)
    users, incomplete = core.search_github_users("Dallas")
    assert len(users) == 2
    assert not incomplete
    assert any("T00:00:00+00:00..2026-11-01T11:59:59+00:00" in part for part in partitions)
    assert any("T12:00:00+00:00..2026-11-01T23:59:59+00:00" in part for part in partitions)


def test_second_precision_split_has_no_overlap_or_gap():
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    left, right = core.split_search_range(core.TimeRange(start, start + timedelta(seconds=2)))
    assert left.start == start
    assert right.end == start + timedelta(seconds=2)
    assert right.start - left.end == timedelta(seconds=1)
    assert core.split_search_range(core.TimeRange(start, start)) is None


def test_exhausted_partition_dimensions_report_incomplete(monkeypatch):
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(core, "created_date_ranges", lambda: [core.TimeRange(start, start)])
    monkeypatch.setattr(core, "search_github_users_single_query", lambda *args: (core.SearchUsers(total_count=0), True))
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    users, incomplete = core.search_github_users("Dallas")
    assert not users
    assert incomplete


@pytest.mark.parametrize("recover", [False, True])
def test_overall_count_shortfall_retries_and_never_claims_false_completion(monkeypatch, recover):
    day = core.DateRange(date(2020, 1, 1), date(2020, 1, 1))
    monkeypatch.setattr(core, "created_date_ranges", lambda: [day])
    monkeypatch.setattr(core.time, "sleep", lambda _: None)
    queries = []
    partition_calls = 0

    def request(url, headers):
        nonlocal partition_calls
        params = parse_qs(urlparse(url).query)
        query = params["q"][0]
        queries.append(query)
        if "created:" not in query:
            return {"total_count": 1001, "items": [item(1)]}, {}
        partition_calls += int(params["page"][0] == "1")
        count = 1000 if recover and partition_calls > 1 else 999
        start = (int(params["page"][0]) - 1) * 100 + 2
        return {"total_count": count, "items": [item(i) for i in range(start, min(start + 100, count + 2))]}, {}

    monkeypatch.setattr(core, "request_json_response", request)
    users, incomplete = core.search_github_users("Minneapolis, MN")
    assert queries[0] == 'location:"Minneapolis"'
    assert partition_calls == 2
    assert users.total_count == 1001
    assert len(users) == (1001 if recover else 1000)
    assert incomplete is (not recover)


def test_small_search_needs_no_partitioning_and_keeps_organizations(monkeypatch):
    monkeypatch.setattr(core, "request_json_response", lambda *a, **kw: ({
        "total_count": 2, "items": [{**item(1), "type": "User"}, {**item(2), "type": "Organization"}],
    }, {}))
    monkeypatch.setattr(core, "created_date_ranges", lambda: pytest.fail("No subdivision needed"))
    users, incomplete = core.search_github_users("Minneapolis")
    assert len(users) == users.total_count == 2
    assert not incomplete
    assert users[1]["type"] == "Organization"
    monkeypatch.setattr(core, "get_github_profile", lambda *a, **kw: pytest.fail("Organization is already identified"))
    outcome = core.validate_user_in_gate(1, 1, users[1], 1, 0, None)
    assert outcome.reason == "account_type"
    assert outcome.contact is None


def test_minneapolis_sized_search_discovers_every_identity_once(monkeypatch):
    total = 12800
    start = date(2020, 1, 1)
    monkeypatch.setattr(core, "created_date_ranges", lambda: [core.DateRange(start, start + timedelta(days=15))])
    monkeypatch.setattr(core.time, "sleep", lambda _: None)

    def request(url, headers):
        params = parse_qs(urlparse(url).query)
        query = params["q"][0]
        begin, end = 0, total
        if "created:" in query:
            left, right = query.split("created:")[1].split("..")
            begin = (date.fromisoformat(left) - start).days * 800
            end = ((date.fromisoformat(right) - start).days + 1) * 800
        offset = (int(params["page"][0]) - 1) * 100
        return {"total_count": end - begin, "items": [
            {**item(i + 1), "type": "Organization" if i >= 12172 else "User"}
            for i in range(begin + offset, min(begin + offset + 100, end))
        ]}, {}

    monkeypatch.setattr(core, "request_json_response", request)
    users, incomplete = core.search_github_users("Minneapolis, MN")
    assert len(users) == users.total_count == total
    assert len({user["id"] for user in users}) == total
    assert sum(user["type"] == "User" for user in users) == 12172
    assert not incomplete
