"""Regression tests for GitHub search partition handling."""

import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from githubscraper.core import DateRange, SearchUsers, search_github_users


def _fake_users(count: int, prefix: str) -> list[dict[str, str]]:
    return [
        {"username": f"{prefix}{index}", "github_url": f"https://github.com/{prefix}{index}"}
        for index in range(count)
    ]


def test_capped_partition_users_are_kept_before_splitting() -> None:
    """Users from a capped partition must not be dropped when the date range splits."""
    crowded_range = DateRange(start=date(2015, 6, 1), end=date(2015, 6, 2))
    quiet_range = DateRange(start=date(2014, 1, 1), end=date(2014, 1, 1))

    def fake_single_query(location: str, additional_filters: str, token=None):
        if not additional_filters:
            return SearchUsers(total_count=1050), True
        if "created:2015-06-01..2015-06-02" in additional_filters:
            return _fake_users(1000, "crowded"), True
        if "created:2014-01-01..2014-01-01" in additional_filters:
            return _fake_users(50, "quiet"), False
        return [], False

    with patch("githubscraper.core.FOLLOWER_RANGES", ["followers:0"]):
        with patch("githubscraper.core.created_date_ranges", return_value=[crowded_range, quiet_range]):
            with patch("githubscraper.core.search_github_users_single_query", side_effect=fake_single_query):
                with patch("githubscraper.core.time.sleep"):
                    users, has_more = search_github_users("Austin, Texas", max_results=10_000)

    usernames = {user["username"] for user in users}
    assert any(username.startswith("crowded") for username in usernames), "capped partition users were discarded"
    assert any(username.startswith("quiet") for username in usernames)
    assert len(usernames) == 1050
    assert has_more is False


def test_requested_limit_returns_stable_prefix_and_reports_more() -> None:
    first_range = DateRange(start=date(2015, 1, 1), end=date(2015, 1, 1))
    second_range = DateRange(start=date(2016, 1, 1), end=date(2016, 1, 1))

    def fake_single_query(location: str, additional_filters: str, token=None):
        if not additional_filters:
            return SearchUsers(total_count=8), True
        if "created:2016-01-01" in additional_filters:
            return _fake_users(4, "newer"), False
        return _fake_users(4, "older"), False

    with patch("githubscraper.core.FOLLOWER_RANGES", ["followers:0"]):
        with patch("githubscraper.core.created_date_ranges", return_value=[first_range, second_range]):
            with patch("githubscraper.core.search_github_users_single_query", side_effect=fake_single_query):
                with patch("githubscraper.core.time.sleep"):
                    first_batch, first_has_more = search_github_users("Austin, Texas", max_results=3)
                    larger_batch, larger_has_more = search_github_users("Austin, Texas", max_results=6)

    assert first_batch == larger_batch[:3]
    assert first_has_more is True
    assert larger_has_more is True


def test_unlimited_search_walks_every_partition() -> None:
    first_range = DateRange(start=date(2015, 1, 1), end=date(2015, 1, 1))
    second_range = DateRange(start=date(2016, 1, 1), end=date(2016, 1, 1))

    def fake_single_query(location: str, additional_filters: str, token=None):
        if not additional_filters:
            return SearchUsers(total_count=8), True
        if "created:2016-01-01" in additional_filters:
            return _fake_users(4, "newer"), False
        return _fake_users(4, "older"), False

    with patch("githubscraper.core.FOLLOWER_RANGES", ["followers:0"]):
        with patch("githubscraper.core.created_date_ranges", return_value=[first_range, second_range]):
            with patch("githubscraper.core.search_github_users_single_query", side_effect=fake_single_query):
                with patch("githubscraper.core.time.sleep"):
                    users, has_more = search_github_users("Canada", max_results=None)

    assert len(users) == 8
    assert {user["username"] for user in users} == {
        "newer0", "newer1", "newer2", "newer3",
        "older0", "older1", "older2", "older3",
    }
    assert has_more is False


def test_partition_failure_is_not_silently_treated_as_exhaustion() -> None:
    only_range = DateRange(start=date(2015, 1, 1), end=date(2015, 1, 1))

    with patch("githubscraper.core.FOLLOWER_RANGES", ["followers:0"]):
        with patch("githubscraper.core.created_date_ranges", return_value=[only_range]):
            with patch(
                "githubscraper.core.search_github_users_single_query",
                side_effect=ConnectionError("network interrupted"),
            ):
                with patch("githubscraper.core.time.sleep"):
                    try:
                        search_github_users("Canada", max_results=None)
                    except ConnectionError as error:
                        assert str(error) == "network interrupted"
                    else:
                        raise AssertionError("partition failure was silently ignored")
