#!/usr/bin/env python3
"""Find GitHub users by location and keep contacts with matching Telegram usernames."""

from __future__ import annotations

import argparse
from collections import Counter, deque
import csv
import json
import logging
import os
import re
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Executor, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from http.client import HTTPException
from html import unescape
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from ssl import SSLError
from threading import Lock, get_ident
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from githubscraper.csv_storage import csv_lock, read_csv, read_flag, write_csv
from githubscraper.progress import ValidationJournal, candidate_key, validation_policy
from githubscraper.state_storage import write_json_atomic


DEFAULT_COUNTRY = "United States"
GITHUB_SEARCH_RESULT_LIMIT = 1000
MIN_GITHUB_BADGES = 3
MIN_GITHUB_YEARS = 6
MAX_GITHUB_YEARS = 20
DEFAULT_VALIDATION_GATES = 10
CONTACTS_PER_REGION_SHARD = 500
CSV_PERMISSION_RETRY_MAX_SECONDS = 30
GITHUB_PROFILE_URL_TEMPLATE = "https://github.com/{username}"
GITHUB_SEARCH_URL = "https://api.github.com/search/users"
GITHUB_USER_URL_TEMPLATE = "https://api.github.com/users/{username}"
TELEGRAM_URL_TEMPLATE = "https://t.me/{username}"
USER_AGENT = "GithubScraper/0.1"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"
DATA_DIR = PROJECT_ROOT / "data"
OUTPUT_DIR = PROJECT_ROOT / "new_output"
STATE_DIR = DATA_DIR / "state"
REGION_STATE_DIR = STATE_DIR / "regions"
LOG_DIR = DATA_DIR / "logs"
LOG_FILE = LOG_DIR / "github_scraper.txt"
CSV_FIELDNAMES = ["link", "email", "telegramId", "blog", "years", "company", "nameMatch", "is_read"]
REGIONS_FILE = CONFIG_DIR / "regions.json"
STATE_FILE = STATE_DIR / "state.json"
SEARCH_START_YEAR = 2008
TRANSIENT_RETRY_MAX_SECONDS = 60
TRANSIENT_HTTP_STATUSES = {408, 425, 429, 500, 502, 503, 504}
FOLLOWER_RANGES = [
    "followers:>=1000",
    "followers:500..999",
    "followers:100..499",
    "followers:50..99",
    "followers:10..49",
    "followers:1..9",
    "followers:0",
]

NORMAL_BIG_COMPANIES = {
    "apple", "google", "microsoft", "amazon", "meta", "facebook", "netflix", "nvidia",
    "tesla", "spacex", "twitter", "x corp", "uber", "lyft", "airbnb", "stripe",
    "salesforce", "oracle", "ibm", "intel", "amd", "qualcomm", "cisco", "adobe",
    "paypal", "square", "shopify", "spotify", "snap", "pinterest", "reddit",
    "dropbox", "slack", "zoom", "atlassian", "github", "gitlab", "docker",
    "vmware", "dell", "hp", "samsung", "sony", "tencent", "alibaba", "baidu",
    "bytedance", "tiktok", "huawei", "xiaomi", "lenovo", "asus", "acer",
}

LOGGER = logging.getLogger("githubscraper")
_CSV_FAMILY_LOCKS: dict[str, Lock] = {}
_CSV_FAMILY_LOCKS_GUARD = Lock()


def setup_logging(log_path: Path | None = None) -> Path:
    """Configure the shared rotating text logger once per process."""
    path = log_path or LOG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    resolved_path = path.resolve()

    for handler in LOGGER.handlers:
        if isinstance(handler, RotatingFileHandler) and Path(handler.baseFilename) == resolved_path:
            return path

    handler = RotatingFileHandler(
        resolved_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(module)s.%(funcName)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    LOGGER.setLevel(logging.INFO)
    LOGGER.addHandler(handler)
    LOGGER.propagate = False
    LOGGER.info("Logger initialized path=%s", resolved_path)
    return path


def log_environment_status(source: str) -> None:
    """Log configuration readiness without writing any secret values."""
    LOGGER.info(
        "Environment status source=%s github_token_loaded=%s",
        source,
        bool(os.getenv("GITHUB_TOKEN")),
    )


def load_env_file(path: Path | None = None) -> bool:
    """Load simple KEY=VALUE entries without overwriting exported variables."""
    env_path = path or (PROJECT_ROOT / ".env")
    if not env_path.exists():
        LOGGER.warning("Environment file not found path=%s", env_path)
        return False

    with env_path.open("r", encoding="utf-8") as file:
        for raw_line in file:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if key and value:
                os.environ.setdefault(key, value)
    LOGGER.info("Environment file loaded path=%s", env_path.resolve())
    return True


@dataclass(frozen=True)
class Contact:
    link: str
    email: str
    telegramId: str
    blog: str
    years: int
    company: str
    nameMatch: str
    is_read: bool = False


@dataclass
class RegionState:
    region_id: int
    index: int
    is_end: bool
    total_processed: int


def load_regions() -> list[dict[str, Any]]:
    """Load configured regions."""
    regions_path = Path(REGIONS_FILE)
    if not regions_path.exists():
        return []
    
    with regions_path.open("r", encoding="utf-8") as file:
        return json.load(file)


def get_region_by_id(region_id: int) -> dict[str, Any] | None:
    """Get region by ID."""
    regions = load_regions()
    for region in regions:
        if region.get("id") == region_id:
            return region
    return None


def get_region_location(region: dict[str, Any]) -> str:
    """Return the GitHub location query configured for a region."""
    configured_location = str(region.get("location") or "").strip()
    if configured_location:
        return configured_location

    parts = [
        str(region.get("city") or "").strip(),
        str(region.get("state") or "").strip(),
        str(region.get("country") or DEFAULT_COUNTRY).strip(),
    ]
    return ", ".join(part for part in parts if part)


def region_output_path(region: dict[str, Any], output_dir: Path | None = None) -> Path:
    """Build the logical base path for one region's numbered CSV family."""
    destination = output_dir or OUTPUT_DIR
    slug = re.sub(r"[^a-z0-9]+", "_", str(region.get("name") or "region").lower()).strip("_")
    return destination / f"{int(region['id']):02d}_{slug}.csv"


def location_output_path(location: str, output_dir: Path | None = None) -> Path:
    """Keep each custom location in its own safely named CSV."""
    slug = re.sub(r"[^\w]+", "_", location.casefold()).strip("_")
    if not slug:
        raise ValueError("Location must contain letters or numbers.")
    return (output_dir or OUTPUT_DIR) / f"{slug}.csv"


def load_state() -> list[dict[str, Any]]:
    """Load all scraper progress, including legacy single-file state."""
    states_by_region: dict[int, dict[str, Any]] = {}
    state_path = Path(STATE_FILE)
    if state_path.exists():
        with state_path.open("r", encoding="utf-8") as file:
            for state in json.load(file):
                states_by_region[int(state["region_id"])] = state

    region_state_dir = Path(REGION_STATE_DIR)
    if region_state_dir.exists():
        for region_path in sorted(region_state_dir.glob("region_*.json")):
            with region_path.open("r", encoding="utf-8") as file:
                state = json.load(file)
            states_by_region[int(state["region_id"])] = state

    return [states_by_region[region_id] for region_id in sorted(states_by_region)]


def save_state(states: list[dict[str, Any]]) -> None:
    """Save progress in independent files so Ray workers cannot clobber peers."""
    for state in states:
        region_id = int(state["region_id"])
        state_path = Path(REGION_STATE_DIR) / f"region_{region_id}.json"
        write_json_atomic(state_path, state)


def get_region_state(region_id: int) -> RegionState:
    """Get state for a specific region."""
    state_path = Path(REGION_STATE_DIR) / f"region_{region_id}.json"
    if state_path.exists():
        states = [json.loads(state_path.read_text(encoding="utf-8"))]
    elif Path(STATE_FILE).exists():
        states = json.loads(Path(STATE_FILE).read_text(encoding="utf-8"))
    else:
        states = []
    for state in states:
        if state.get("region_id") == region_id:
            return RegionState(
                region_id=state.get("region_id", region_id),
                index=state.get("index", 0),
                is_end=state.get("is_end", False),
                total_processed=state.get("total_processed", 0),
            )
    
    return RegionState(region_id=region_id, index=0, is_end=False, total_processed=0)


def update_region_state(region_id: int, index: int, is_end: bool, total_processed: int) -> None:
    """Update state for a specific region."""
    save_state([
        {
            "region_id": region_id,
            "index": index,
            "is_end": is_end,
            "total_processed": total_processed,
        }
    ])
    LOGGER.info(
        "Region state saved region_id=%s index=%s total_processed=%s completed=%s",
        region_id,
        index,
        total_processed,
        is_end,
    )


def list_regions() -> None:
    """Print all available regions."""
    regions = load_regions()
    if not regions:
        print(f"No regions found in {REGIONS_FILE}")
        return
    
    print("Available regions:")
    print(f"{'ID':<5} {'Name':<38} {'Country':<20}")
    print("-" * 65)
    for region in regions:
        region_id = region.get("id", "?")
        name = region.get("name", "Unknown")
        country = region.get("country", DEFAULT_COUNTRY)
        print(f"{region_id:<5} {name:<38} {country:<20}")
    
    # Show state info
    print("\nRegion progress:")
    states = load_state()
    if not states:
        print("No progress saved yet.")
    else:
        print(f"{'ID':<5} {'Index':<10} {'Processed':<12} {'Status':<10}")
        print("-" * 40)
        for state in states:
            region_id = state.get("region_id", "?")
            index = state.get("index", 0)
            total = state.get("total_processed", 0)
            status = "completed" if state.get("is_end", False) else "in progress"
            print(f"{region_id:<5} {index:<10} {total:<12} {status:<10}")


class GitHubRateLimitError(Exception):
    def __init__(
        self,
        reset_at: int | None = None,
        retry_after: int | None = None,
        resource: str | None = None,
        secondary: bool = False,
    ) -> None:
        self.reset_at = reset_at
        self.retry_after = retry_after
        self.resource = resource
        self.secondary = secondary
        super().__init__(self.message)

    @property
    def message(self) -> str:
        resource_text = f" for the {self.resource} resource" if self.resource else ""
        retry_text = ""
        if self.reset_at:
            retry_text = f" Retry after {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(self.reset_at))}."
        elif self.retry_after:
            retry_text = f" Retry after {self.retry_after} seconds."
        limit_kind = "secondary rate limit" if self.secondary else "rate limit"
        return f"GitHub API {limit_kind} exceeded{resource_text}.{retry_text}"


def github_rate_limit_error(error: HTTPError, response_body: str = "") -> GitHubRateLimitError | None:
    """Convert GitHub primary and secondary rate responses into a retryable error."""
    if error.code not in (403, 429):
        return None

    remaining = error.headers.get("X-RateLimit-Remaining")
    retry_header = error.headers.get("Retry-After")
    response_message = response_body.lower()
    secondary = "secondary rate limit" in response_message or "abuse detection" in response_message
    is_rate_limit = error.code == 429 or remaining == "0" or retry_header is not None or secondary
    if not is_rate_limit:
        return None

    reset_header = error.headers.get("X-RateLimit-Reset")
    reset_at = int(reset_header) if reset_header and reset_header.isdigit() else None
    retry_after = int(retry_header) if retry_header and retry_header.isdigit() else None
    resource = error.headers.get("X-RateLimit-Resource")
    return GitHubRateLimitError(
        reset_at=reset_at,
        retry_after=retry_after,
        resource=resource,
        secondary=secondary,
    )


_GITHUB_RATE_GATES: dict[str, int] = {}
_GITHUB_RATE_GATES_LOCK = Lock()


def _set_github_rate_gate(resource: str | None, reset_at: int | None) -> None:
    """Publish the latest cooldown without letting one gate shorten another's."""
    if not resource or reset_at is None:
        return
    with _GITHUB_RATE_GATES_LOCK:
        current_reset = _GITHUB_RATE_GATES.get(resource, 0)
        _GITHUB_RATE_GATES[resource] = max(current_reset, reset_at)


def _clear_github_rate_gate(resource: str | None, observed_reset: int | None) -> None:
    """Clear only the cooldown that this caller actually waited for."""
    if not resource or observed_reset is None:
        return
    with _GITHUB_RATE_GATES_LOCK:
        if _GITHUB_RATE_GATES.get(resource) == observed_reset:
            _GITHUB_RATE_GATES.pop(resource, None)


def github_resource_for_url(url: str) -> str | None:
    if not url.startswith("https://api.github.com/"):
        return None
    if "/search/" in url:
        return "search"
    return "core"


def github_rate_limit_wait_seconds(error: GitHubRateLimitError) -> int:
    """Return a safe wait based on GitHub's response headers."""
    if error.retry_after is not None:
        return max(1, error.retry_after)
    if error.reset_at is not None:
        return max(1, int(error.reset_at - time.time()) + 2)
    return 60


def wait_for_github_rate_gate(resource: str | None) -> None:
    if not resource:
        return
    while True:
        with _GITHUB_RATE_GATES_LOCK:
            reset_at = _GITHUB_RATE_GATES.get(resource)
        if reset_at is None:
            return
        wait_seconds = max(0, int(reset_at - time.time()) + 2)
        if wait_seconds > 0:
            print(f"GitHub {resource} quota exhausted; waiting {wait_seconds} seconds for reset...")
            LOGGER.warning("GitHub quota exhausted resource=%s wait_seconds=%s", resource, wait_seconds)
            time.sleep(wait_seconds)
        _clear_github_rate_gate(resource, reset_at)

        with _GITHUB_RATE_GATES_LOCK:
            if resource not in _GITHUB_RATE_GATES:
                return


def update_github_rate_gate(headers: dict[str, str]) -> None:
    resource = headers.get("x-ratelimit-resource")
    remaining = headers.get("x-ratelimit-remaining")
    reset_header = headers.get("x-ratelimit-reset")
    if resource and remaining == "0" and reset_header and reset_header.isdigit():
        _set_github_rate_gate(resource, int(reset_header))


def normalize_location(location: str) -> str:
    """Normalize a country or `city, state[, country]` location."""
    parts = [part.strip() for part in location.split(",") if part.strip()]
    if not parts:
        raise ValueError("Location cannot be empty.")
    if len(parts) == 2:
        parts.append(DEFAULT_COUNTRY)
    return ", ".join(parts)


def transient_retry_wait_seconds(failure_count: int) -> int:
    """Return a capped exponential delay for an interrupted network response."""
    return min(2 ** min(max(1, failure_count), 6), TRANSIENT_RETRY_MAX_SECONDS)


def wait_for_transient_retry(
    url: str,
    error: Exception,
    failure_count: int,
    wait_seconds: int | None = None,
) -> None:
    """Wait before retrying the same request after a transient transport failure."""
    effective_wait = wait_seconds or transient_retry_wait_seconds(failure_count)
    print(
        f"Transient network error while reading {url}: {error}. "
        f"Retrying in {effective_wait} seconds...",
        file=sys.stderr,
    )
    LOGGER.warning(
        "Transient request failure url=%s error_type=%s failure_count=%s wait_seconds=%s",
        url,
        type(error).__name__,
        failure_count,
        effective_wait,
    )
    time.sleep(effective_wait)


def request_json_response(url: str, headers: dict[str, str] | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    resource = github_resource_for_url(url)
    transient_failures = 0
    while True:
        wait_for_github_rate_gate(resource)
        print(url)
        LOGGER.debug("GitHub API request resource=%s url=%s", resource, url)
        request = Request(url, headers=headers or {})
        try:
            with urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8"))
                response_headers = {key.lower(): value for key, value in response.headers.items()}
                update_github_rate_gate(response_headers)
                return data, response_headers
        except HTTPError as error:
            try:
                response_body = error.read().decode("utf-8", errors="ignore")
            except (HTTPException, URLError, TimeoutError, ConnectionError, SSLError) as read_error:
                transient_failures += 1
                wait_for_transient_retry(url, read_error, transient_failures)
                continue
            rate_limit_error = github_rate_limit_error(error, response_body)
            if not rate_limit_error:
                if error.code in TRANSIENT_HTTP_STATUSES:
                    transient_failures += 1
                    wait_for_transient_retry(url, error, transient_failures)
                    continue
                LOGGER.exception("GitHub API request failed resource=%s url=%s", resource, url)
                raise

            wait_seconds = github_rate_limit_wait_seconds(rate_limit_error)
            gate_resource = rate_limit_error.resource or resource
            gate_reset_at = (
                rate_limit_error.reset_at
                if rate_limit_error.reset_at is not None
                else int(time.time()) + wait_seconds
            )
            _set_github_rate_gate(gate_resource, gate_reset_at)
            print(f"{rate_limit_error} Waiting {wait_seconds} seconds, then retrying...", file=sys.stderr)
            LOGGER.warning(
                "GitHub rate limit encountered resource=%s status=%s wait_seconds=%s secondary=%s",
                rate_limit_error.resource or resource,
                error.code,
                wait_seconds,
                rate_limit_error.secondary,
            )
            time.sleep(wait_seconds)
            _clear_github_rate_gate(gate_resource, gate_reset_at)
        except (HTTPException, URLError, TimeoutError, ConnectionError, SSLError, json.JSONDecodeError) as error:
            transient_failures += 1
            wait_for_transient_retry(url, error, transient_failures)


def request_json(url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    data, _ = request_json_response(url, headers=headers)
    return data


def request_text(url: str, headers: dict[str, str] | None = None) -> str:
    transient_failures = 0
    while True:
        request = Request(url, headers=headers or {})
        try:
            with urlopen(request, timeout=20) as response:
                return response.read().decode("utf-8", errors="ignore")
        except HTTPError as error:
            if error.code in TRANSIENT_HTTP_STATUSES:
                transient_failures += 1
                retry_header = error.headers.get("Retry-After")
                retry_after = int(retry_header) if retry_header and retry_header.isdigit() else None
                wait_for_transient_retry(url, error, transient_failures, retry_after)
                continue
            raise
        except (HTTPException, URLError, TimeoutError, ConnectionError, SSLError) as error:
            transient_failures += 1
            wait_for_transient_retry(url, error, transient_failures)


def github_headers(token: str | None = None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def parse_github_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def github_account_age_years(created_at: str, now: datetime | None = None) -> int:
    created = parse_github_datetime(created_at)
    current = now or datetime.now(timezone.utc)
    years = current.year - created.year
    if (current.month, current.day) < (created.month, created.day):
        years -= 1
    return years


def account_age_is_within_required_year_range(account_age_years: int) -> bool:
    return MIN_GITHUB_YEARS <= account_age_years <= MAX_GITHUB_YEARS


def account_is_within_required_year_range(created_at: str) -> bool:
    return account_age_is_within_required_year_range(github_account_age_years(created_at))


def account_is_older_than_required_years(created_at: str) -> bool:
    """Backward-compatible alias for the current account-age range filter."""
    return account_is_within_required_year_range(created_at)


def parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None

    for link in link_header.split(","):
        url_part, _, rel_part = link.strip().partition(";")
        if 'rel="next"' not in rel_part:
            continue
        if url_part.startswith("<") and url_part.endswith(">"):
            return url_part[1:-1]

    return None


def count_github_badges(username: str) -> int:
    html = request_text(
        GITHUB_PROFILE_URL_TEMPLATE.format(username=username),
        headers={"User-Agent": USER_AGENT},
    )

    achievement_names = set(re.findall(r"achievement=([a-zA-Z0-9_-]+)", html))
    achievement_names.update(re.findall(r"/achievements/([a-zA-Z0-9_-]+)", html))
    return len(achievement_names)


def build_location_query(location: str) -> str:
    """Search the city (or country), without OR-ing it with the entire state.

    Repeated GitHub location qualifiers are alternatives, not intersections.
    A single city term includes profiles spelling the state as TX or Texas,
    and profiles that only supply the city. Locations are self-reported text.
    """
    parts = [part.strip() for part in location.split(",") if part.strip()]
    if not parts or any(char in parts[0] for char in '"\r\n'):
        raise ValueError("Location must be nonempty text without quotes or newlines.")
    return f'location:"{parts[0]}"'


class SearchUsers(list[dict[str, str]]):
    """Candidates with the search total, kept separate from validated contacts."""

    def __init__(self, users=(), *, total_count: int, count_incomplete: bool = False):
        super().__init__(users)
        self.total_count = total_count
        self.count_incomplete = count_incomplete


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date

    @property
    def query(self) -> str:
        return f"created:{self.start.isoformat()}..{self.end.isoformat()}"

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


@dataclass(frozen=True)
class TimeRange:
    start: datetime
    end: datetime

    @property
    def query(self) -> str:
        return f"created:{self.start:%Y-%m-%dT%H:%M:%S+00:00}..{self.end:%Y-%m-%dT%H:%M:%S+00:00}"


def search_github_users_single_query(location: str, additional_filters: str, token: str | None = None) -> tuple[SearchUsers, bool]:
    """Read a partition; report caps, timeouts and short/duplicate pages honestly.

    Crowded parents only need their first page: their children will cover the
    full range. Stable sorting helps pagination, but resume never relies on it.
    """
    headers = github_headers(token)
    query = build_location_query(location)
    if additional_filters:
        query = f"{query} {additional_filters}"
    users: dict[str, dict[str, str]] = {}

    def fetch_page(page: int) -> tuple[dict[str, Any], bool]:
        params = urlencode({"q": query, "per_page": 100, "page": page,
                            "sort": "joined", "order": "asc"})
        for attempt in range(3):
            data, _ = request_json_response(f"{GITHUB_SEARCH_URL}?{params}", headers=headers)
            for item in data.get("items", []):
                if item.get("login") and item.get("html_url"):
                    user = {"username": item["login"], "github_url": item["html_url"]}
                    if item.get("id") is not None:
                        user["id"] = str(item["id"])
                    if item.get("type"):
                        user["type"] = item["type"]
                    users[candidate_key(user)] = user
            if not data.get("incomplete_results", False):
                return data, False
            if attempt < 2:
                time.sleep(2 ** (attempt + 1))
        return data, True

    first_data, incomplete = fetch_page(1)
    total_count = int(first_data.get("total_count") or 0)
    capped = total_count > GITHUB_SEARCH_RESULT_LIMIT
    LOGGER.info("Search partition query=%s total=%s capped=%s incomplete=%s",
                query, total_count, capped, incomplete)
    if capped or incomplete:
        return SearchUsers(users.values(), total_count=total_count,
                           count_incomplete=incomplete), True

    for page in range(2, (total_count + 99) // 100 + 1):
        data, page_incomplete = fetch_page(page)
        incomplete |= page_incomplete or int(data.get("total_count", total_count)) != total_count
    # Changed search indexes, duplicate pages, or a missing page must trigger a
    # narrower search instead of silently declaring this partition complete.
    incomplete |= len(users) != total_count
    return SearchUsers(users.values(), total_count=total_count,
                       count_incomplete=incomplete), incomplete


def years_ago(current: datetime, years: int) -> date:
    current_date = current.date()
    try:
        return current_date.replace(year=current_date.year - years)
    except ValueError:
        return current_date.replace(year=current_date.year - years, day=28)


def created_date_ranges(now: datetime | None = None) -> list[DateRange]:
    """Cover all creation dates, including pre-launch accounts and recent users.

    Contact age filtering belongs to validation, not candidate discovery.
    The first range covers all early accounts without dozens of empty queries.
    """
    today = (now or datetime.now(timezone.utc)).date()
    first_end = min(date(SEARCH_START_YEAR, 12, 31), today)
    ranges = [DateRange(date(1970, 1, 1), first_end)]
    for year in range(SEARCH_START_YEAR + 1, today.year + 1):
        ranges.append(DateRange(date(year, 1, 1), min(date(year, 12, 31), today)))
    return ranges


def split_date_range(date_range: DateRange) -> tuple[DateRange, DateRange] | None:
    """Split a date range in half for GitHub partitions that still exceed 1000 results."""
    if date_range.days <= 1:
        return None

    midpoint = date_range.start + timedelta(days=(date_range.days // 2) - 1)
    return (
        DateRange(date_range.start, midpoint),
        DateRange(midpoint + timedelta(days=1), date_range.end),
    )


def split_search_range(
    partition: DateRange | TimeRange,
) -> tuple[DateRange, DateRange] | tuple[TimeRange, TimeRange] | None:
    """Split crowded days down to seconds, using GitHub's documented syntax."""
    if isinstance(partition, DateRange):
        dates = split_date_range(partition)
        if dates:
            return dates
        start = datetime.combine(partition.start, datetime.min.time(), timezone.utc)
        partition = TimeRange(start, start + timedelta(days=1, seconds=-1))
    seconds = int((partition.end - partition.start).total_seconds())
    if seconds == 0:
        return None
    midpoint = partition.start + timedelta(seconds=seconds // 2)
    return (TimeRange(partition.start, midpoint),
            TimeRange(midpoint + timedelta(seconds=1), partition.end))


def search_github_users(
    location: str,
    max_results: int | None = None,
    token: str | None = None,
) -> tuple[SearchUsers, bool]:
    """Enumerate all public location matches through adaptive date partitions.

    A True second result means coverage is incomplete; it is never disguised
    as successful exhaustion. Rate limits and transport errors are retried by
    the request layer. No contact qualification filters apply here.
    """
    if max_results is not None and max_results < 1:
        raise ValueError("max_results must be at least 1.")
    print(f"Discovering all public profiles matching {build_location_query(location)}...")
    # Match the web query before subdividing. Its total includes organizations;
    # qualification happens later, so discovery never silently excludes them.
    initial, incomplete = search_github_users_single_query(location, "", token)
    expected_total = initial.total_count
    print(f"GitHub search total: {expected_total} accounts (personal and organization).")
    all_users = {candidate_key(user): user for user in initial}

    def result(has_more: bool) -> tuple[SearchUsers, bool]:
        users = list(all_users.values())
        if max_results is not None:
            has_more |= len(users) > max_results
            users = users[:max_results]
        return SearchUsers(users, total_count=expected_total), has_more

    if not incomplete or (max_results is not None and len(all_users) >= max_results):
        return result(incomplete)

    # Reconcile twice at most: GitHub's search index is mutable, and even
    # individually complete partitions can disagree with the overall count.
    for discovery_pass in range(2):
        pending = deque((partition, "") for partition in created_date_ranges())
        has_more = False
        while pending:
            partition, follower_filter = pending.popleft()
            filters = f"{follower_filter} {partition.query}".strip()
            users, incomplete = search_github_users_single_query(location, filters, token)
            for user in users:
                all_users[candidate_key(user)] = user
            print(f"  {filters}: {len(users)} profiles; {len(all_users)} unique discovered")
            if max_results is not None and len(all_users) >= max_results:
                return result(True)
            if incomplete:
                children = split_search_range(partition)
                if children:
                    pending.extendleft((child, follower_filter) for child in reversed(children))
                elif not follower_filter:
                    pending.extendleft((partition, followers) for followers in FOLLOWER_RANGES)
                else:
                    has_more = True
                    LOGGER.warning("Unresolved search partition location=%s filters=%s", location, filters)
                    print(f"  INCOMPLETE: GitHub still limits or truncates {filters}", file=sys.stderr)
            time.sleep(0.5)

        latest, _ = search_github_users_single_query(location, "", token)
        expected_total = max(expected_total, latest.total_count)
        for user in latest:
            all_users[candidate_key(user)] = user
        count_missing = max(0, expected_total - len(all_users))
        has_more |= latest.count_incomplete or bool(count_missing)
        if not count_missing:
            break
        print(f"Search coverage shortfall: {count_missing} accounts; "
              + ("retrying discovery." if discovery_pass == 0 else "coverage remains incomplete."))

    print(f"Discovered {len(all_users)}/{expected_total} unique public accounts; "
          f"search complete={not has_more}.")
    return result(has_more)


def get_github_profile(username: str, token: str | None = None) -> dict[str, Any]:
    profile = request_json(
        GITHUB_USER_URL_TEMPLATE.format(username=username),
        headers=github_headers(token),
    )
    LOGGER.info("GitHub profile fetched username=%s", username)
    return profile


def get_candidate_github_profile(user: dict[str, str], token: str | None = None) -> dict[str, Any]:
    """Resolve stale search logins by account ID before declaring them unavailable."""
    account_id = user.get("id")
    try:
        profile = get_github_profile(user["username"], token=token)
    except HTTPError as error:
        if error.code != 404 or not account_id:
            raise
    else:
        if not account_id or str(profile.get("id", account_id)) == str(account_id):
            return profile
        # A former username can now belong to a different account.
    return request_json(
        f"https://api.github.com/user/{account_id}", headers=github_headers(token),
    )


def normalize_name(name: str) -> str:
    """Normalize name for comparison by removing extra spaces and converting to lowercase."""
    if not name:
        return ""
    return " ".join(name.lower().strip().split())


def is_big_company(company: str | None) -> str:
    """Check if company is in the big companies list and return it, otherwise empty string."""
    if not company:
        return ""
    
    normalized = company.lower().strip()
    for big_company in NORMAL_BIG_COMPANIES:
        if big_company in normalized:
            return company
    
    return ""


def extract_telegram_full_name(username: str) -> str:
    """Extract full name from Telegram profile page."""
    try:
        html = request_text(
            TELEGRAM_URL_TEMPLATE.format(username=username),
            headers={"User-Agent": USER_AGENT},
        )
        
        # Look for <span dir="auto">Full Name</span> pattern
        match = re.search(r'<span[^>]*dir="auto"[^>]*>([^<]+)</span>', html)
        if match:
            return match.group(1).strip()
        
        # Fallback: look for tgme_page_title
        match = re.search(r'<div[^>]*class="[^"]*tgme_page_title[^"]*"[^>]*>([^<]+)</div>', html)
        if match:
            return match.group(1).strip()
        
        return ""
    except (HTTPError, URLError, TimeoutError):
        return ""


def telegram_account_exists(username: str) -> tuple[bool, str]:
    """Require a public profile card displaying the exact requested handle."""
    if not re.fullmatch(r"[A-Za-z0-9_]+", username):
        return False, ""
    try:
        html = request_text(
            TELEGRAM_URL_TEMPLATE.format(username=username),
            headers={"User-Agent": USER_AGENT},
        )
    except HTTPError as error:
        if error.code == 404:
            return False, ""
        raise

    def profile_field(class_name: str) -> str:
        match = re.search(
            r'<div\b[^>]*\bclass=["\'][^"\']*\b' + re.escape(class_name)
            + r'\b[^"\']*["\'][^>]*>(.*?)</div>', html, re.IGNORECASE | re.DOTALL,
        )
        return unescape(re.sub(r"<[^>]*>", "", match.group(1))).strip() if match else ""

    title = profile_field("tgme_page_title")
    handle = profile_field("tgme_page_extra")
    matches = re.search(r"(?<![\w@])@" + re.escape(username) + r"(?![\w])", handle, re.IGNORECASE)
    # Generic "you can contact @..." landing pages also exist for unavailable
    # usernames. Neither that wording nor an unrelated profile is confirmation.
    return (True, title) if title and matches else (False, "")


def _permission_retry_delay(attempt: int) -> int:
    return min(2 ** min(max(0, attempt - 1), 5), CSV_PERMISSION_RETRY_MAX_SECONDS)


def load_contacts(path: Path, retry_on_permission: bool = True) -> list[Contact]:
    """Load one CSV, waiting instead of crashing when another program locks it."""
    if not path.exists():
        return []

    attempt = 0
    while True:
        try:
            with path.open("r", encoding="utf-8-sig", newline="") as file:
                reader = csv.DictReader(file)
                contacts = []
                for row in reader:
                    if not row.get("link"):
                        continue
                    contacts.append(
                        Contact(
                            link=row.get("link", ""),
                            email=row.get("email", ""),
                            telegramId=row.get("telegramId", ""),
                            blog=row.get("blog", ""),
                            years=int(row.get("years") or 0),
                            company=row.get("company", ""),
                            nameMatch=row.get("nameMatch", ""),
                            is_read=read_flag(row.get("is_read", "")),
                        )
                    )
                return contacts
        except PermissionError as error:
            if not retry_on_permission:
                raise
            attempt += 1
            wait_seconds = _permission_retry_delay(attempt)
            print(
                f"CSV is locked and cannot be read: {path}. Retrying in "
                f"{wait_seconds} seconds...",
                file=sys.stderr,
            )
            LOGGER.warning(
                "CSV read blocked path=%s attempt=%s wait_seconds=%s error=%s",
                path,
                attempt,
                wait_seconds,
                error,
            )
            time.sleep(wait_seconds)


def _write_contacts_once(path: Path, contacts: list[Contact]) -> None:
    """Keep UI edits when an active worker rewrites its cached contacts."""
    with csv_lock(path):
        fields, existing, has_bom = read_csv(path) if path.exists() else ([], [], False)
        previous = {row.get("link", "").casefold(): row for row in existing}
        output_fields = [*CSV_FIELDNAMES, *(field for field in fields if field not in CSV_FIELDNAMES)]
        rows = []
        for contact in contacts:
            old = previous.get(contact.link.casefold(), {})
            row = {**old, **asdict(contact)}
            # Both checked and manually unchecked values on disk are authoritative.
            row["is_read"] = "true" if read_flag(old.get("is_read", contact.is_read)) else "false"
            rows.append(row)
        write_csv(path, output_fields, rows, has_bom)


def write_contacts(
    path: Path,
    contacts: list[Contact],
    retry_on_permission: bool = True,
) -> None:
    """Write one CSV atomically and keep retrying a locked final destination."""
    attempt = 0
    while True:
        try:
            _write_contacts_once(path, contacts)
            return
        except PermissionError as error:
            if not retry_on_permission:
                raise
            attempt += 1
            wait_seconds = _permission_retry_delay(attempt)
            print(
                f"CSV is locked and cannot be replaced: {path}. Retrying in "
                f"{wait_seconds} seconds; press Ctrl+C to stop...",
                file=sys.stderr,
            )
            LOGGER.warning(
                "CSV write blocked path=%s attempt=%s wait_seconds=%s error=%s",
                path,
                attempt,
                wait_seconds,
                error,
            )
            time.sleep(wait_seconds)


def contact_shard_path(base_path: Path, shard_number: int) -> Path:
    """Return ``name_1.csv``, ``name_2.csv``, and so on for a logical base."""
    if shard_number < 1:
        raise ValueError("shard_number must be at least 1.")
    return base_path.with_name(f"{base_path.stem}_{shard_number}{base_path.suffix}")


def contact_shard_paths(base_path: Path) -> list[Path]:
    """Discover a contact family in numeric order without matching temp files."""
    if not base_path.parent.exists():
        return []
    pattern = re.compile(
        rf"^{re.escape(base_path.stem)}_(\d+){re.escape(base_path.suffix)}$",
        re.IGNORECASE,
    )
    matches: list[tuple[int, Path]] = []
    for candidate in base_path.parent.iterdir():
        if not candidate.is_file():
            continue
        match = pattern.fullmatch(candidate.name)
        if match:
            matches.append((int(match.group(1)), candidate))
    return [path for _, path in sorted(matches, key=lambda item: item[0])]


def failed_contact_temp_paths(base_path: Path) -> list[Path]:
    """Find complete atomic-write temps left by the older writer after a lock."""
    if not base_path.parent.exists():
        return []
    prefix = f".{base_path.name}."
    return sorted(
        path
        for path in base_path.parent.iterdir()
        if path.is_file() and path.name.startswith(prefix) and path.name.endswith(".tmp")
    )


def load_contact_family(base_path: Path) -> list[Contact]:
    """Load and deduplicate a logical region across legacy, temp, and shard files."""
    paths: list[Path] = []
    if base_path.exists():
        paths.append(base_path)
    paths.extend(contact_shard_paths(base_path))
    paths.extend(failed_contact_temp_paths(base_path))

    contacts_by_link: dict[str, Contact] = {}
    for path in paths:
        try:
            contacts = load_contacts(path)
        except (csv.Error, TypeError, ValueError) as error:
            print(f"Ignoring unreadable contact recovery file {path}: {error}", file=sys.stderr)
            LOGGER.warning("Contact CSV ignored path=%s error=%s", path, error)
            continue
        for contact in contacts:
            contacts_by_link[contact.link.casefold()] = contact
    return list(contacts_by_link.values())


def _archive_contact_file(path: Path) -> bool:
    """Move a superseded file into a recoverable archive without stopping work."""
    if not path.exists():
        return True
    archive_dir = path.parent / "legacy"
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        destination = archive_dir / path.name
        suffix = 1
        while destination.exists():
            destination = archive_dir / f"{path.name}.{suffix}"
            suffix += 1
        path.replace(destination)
        return True
    except OSError as error:
        print(
            f"Could not archive legacy CSV {path}; it will be ignored through "
            f"link deduplication and retried next run: {error}",
            file=sys.stderr,
        )
        LOGGER.warning("Legacy contact CSV archive deferred path=%s error=%s", path, error)
        return False


def migrate_contact_file_to_shards(
    base_path: Path,
    shard_size: int = CONTACTS_PER_REGION_SHARD,
) -> list[Path]:
    """Crash-safely split a legacy region family and archive superseded files."""
    if shard_size < 1:
        raise ValueError("shard_size must be at least 1.")

    original_shards = contact_shard_paths(base_path)
    recovery_temps = failed_contact_temp_paths(base_path)
    contacts = load_contact_family(base_path)
    desired_paths: list[Path] = []
    for offset in range(0, len(contacts), shard_size):
        shard_number = (offset // shard_size) + 1
        shard_path = contact_shard_path(base_path, shard_number)
        write_contacts(shard_path, contacts[offset : offset + shard_size])
        desired_paths.append(shard_path)

    desired_names = {path.name.casefold() for path in desired_paths}
    for extra_shard in original_shards:
        if extra_shard.name.casefold() not in desired_names:
            _archive_contact_file(extra_shard)

    # Numbered shards are durable before any source is moved. A lock on the
    # legacy file therefore cannot lose data or terminate the scraper.
    if base_path.exists():
        _archive_contact_file(base_path)
    for recovery_path in recovery_temps:
        _archive_contact_file(recovery_path)

    return desired_paths


def ensure_region_contact_shards(
    base_path: Path,
    shard_size: int = CONTACTS_PER_REGION_SHARD,
) -> list[Path]:
    """Finish an interrupted legacy migration when numbered coverage is missing."""
    shards = contact_shard_paths(base_path)
    legacy_paths = ([base_path] if base_path.exists() else []) + failed_contact_temp_paths(base_path)
    oversized = any(len(load_contacts(path)) > shard_size for path in shards)
    if not legacy_paths and not oversized:
        return shards

    shard_links = {
        contact.link.casefold()
        for shard_path in shards
        for contact in load_contacts(shard_path)
    }
    legacy_links = {
        contact.link.casefold()
        for legacy_path in legacy_paths
        for contact in load_contacts(legacy_path)
    }
    if oversized or not shards or not legacy_links.issubset(shard_links):
        return migrate_contact_file_to_shards(base_path, shard_size)

    for legacy_path in legacy_paths:
        _archive_contact_file(legacy_path)
    return shards


@dataclass
class _ContactShard:
    number: int
    path: Path
    contacts: list[Contact]
    sealed: bool = False


class RegionContactCsvStore:
    """Single-writer, deduplicated storage for one region's numbered CSVs."""

    def __init__(
        self,
        base_path: Path,
        shard_size: int = CONTACTS_PER_REGION_SHARD,
    ) -> None:
        if shard_size < 1:
            raise ValueError("shard_size must be at least 1.")
        self.base_path = base_path
        self.shard_size = shard_size
        ensure_region_contact_shards(base_path, shard_size)
        self._shards = [
            _ContactShard(
                number=int(path.stem.rsplit("_", 1)[1]),
                path=path,
                contacts=load_contacts(path),
            )
            for path in contact_shard_paths(base_path)
        ]
        self._contacts_by_link = {
            contact.link.casefold(): contact for contact in load_contact_family(base_path)
        }

    @property
    def link_keys(self) -> set[str]:
        return set(self._contacts_by_link)

    @property
    def contacts(self) -> list[Contact]:
        return list(self._contacts_by_link.values())

    @property
    def shard_paths(self) -> list[Path]:
        return [shard.path for shard in self._shards]

    def _active_shard(self) -> _ContactShard:
        if (
            not self._shards
            or self._shards[-1].sealed
            or len(self._shards[-1].contacts) >= self.shard_size
        ):
            next_number = self._shards[-1].number + 1 if self._shards else 1
            self._shards.append(
                _ContactShard(
                    number=next_number,
                    path=contact_shard_path(self.base_path, next_number),
                    contacts=[],
                )
            )
        return self._shards[-1]

    def append_unique(self, contacts: list[Contact]) -> set[str]:
        """Durably append unique contacts, rotating away from an Excel lock."""
        pending: list[Contact] = []
        pending_keys: set[str] = set()
        for contact in contacts:
            link_key = contact.link.casefold()
            if link_key in self._contacts_by_link or link_key in pending_keys:
                continue
            pending.append(contact)
            pending_keys.add(link_key)

        persisted_keys: set[str] = set()
        fresh_shard_attempt = 0
        while pending:
            shard = self._active_shard()
            capacity = self.shard_size - len(shard.contacts)
            portion = pending[:capacity]
            proposed_contacts = [*shard.contacts, *portion]
            target_existed = shard.path.exists()
            try:
                write_contacts(
                    shard.path,
                    proposed_contacts,
                    retry_on_permission=False,
                )
            except PermissionError as error:
                if target_existed:
                    shard.sealed = True
                    fresh_shard_attempt = 0
                    print(
                        f"Region CSV is open or locked: {shard.path}. Continuing in "
                        "the next numbered CSV without stopping the scraper.",
                        file=sys.stderr,
                    )
                    LOGGER.warning(
                        "Locked region shard sealed path=%s rows=%s error=%s",
                        shard.path,
                        len(shard.contacts),
                        error,
                    )
                    continue

                # A brand-new destination failing indicates a broader filesystem
                # problem. Retrying preserves the pending lead and state cursor.
                fresh_shard_attempt += 1
                wait_seconds = _permission_retry_delay(fresh_shard_attempt)
                print(
                    f"Cannot create new region CSV {shard.path}: {error}. Retrying in "
                    f"{wait_seconds} seconds; press Ctrl+C to stop...",
                    file=sys.stderr,
                )
                LOGGER.warning(
                    "New region shard write blocked path=%s attempt=%s wait_seconds=%s error=%s",
                    shard.path,
                    fresh_shard_attempt,
                    wait_seconds,
                    error,
                )
                time.sleep(wait_seconds)
                continue

            fresh_shard_attempt = 0
            shard.contacts = proposed_contacts
            for contact in portion:
                link_key = contact.link.casefold()
                self._contacts_by_link[link_key] = contact
                persisted_keys.add(link_key)
            del pending[: len(portion)]

        return persisted_keys


class ReplacementContactCsvStore:
    """Stage refreshed contacts in SQLite, then reuse the existing CSV names."""

    def __init__(self, base_path: Path, journal: ValidationJournal):
        self.base_path = base_path
        self.journal = journal
        self.shard_paths = ([base_path] if base_path.exists() else []) + contact_shard_paths(base_path)
        if not self.shard_paths:
            self.shard_paths = [contact_shard_path(base_path, 1)]
        self._contacts = {
            row["link"].casefold(): Contact(**row) for row in journal.replacement_contacts()
        }

    @property
    def link_keys(self) -> set[str]:
        return set(self._contacts)

    def append_unique(self, contacts: list[Contact]) -> set[str]:
        fresh = {contact.link.casefold(): contact for contact in contacts
                 if contact.link.casefold() not in self._contacts}
        self.journal.stage_contacts([asdict(contact) for contact in fresh.values()])
        self._contacts.update(fresh)
        return set(fresh)

    def publish(self) -> None:
        contacts = list(self._contacts.values())
        for index, path in enumerate(self.shard_paths):
            # Existing families keep their filenames. The last file can grow
            # past 500 rows so replacement never needs an additional CSV.
            start = index * CONTACTS_PER_REGION_SHARD
            end = start + CONTACTS_PER_REGION_SHARD if index < len(self.shard_paths) - 1 else None
            write_contacts(path, contacts[start:end])
        # Old recovery temps must not resurrect superseded contacts on resume.
        for path in failed_contact_temp_paths(self.base_path):
            path.unlink(missing_ok=True)
        self.journal.publish_decisions(self.base_path)


def upsert_contact(path: Path, contacts: list[Contact], contact: Contact) -> list[Contact]:
    updated_contacts = []
    replaced = False
    for existing_contact in contacts:
        if existing_contact.link.lower() == contact.link.lower():
            updated_contacts.append(contact)
            replaced = True
        else:
            updated_contacts.append(existing_contact)

    if not replaced:
        updated_contacts.append(contact)

    write_contacts(path, updated_contacts)
    return updated_contacts


def build_contact(
    username: str,
    account_age_years: int,
    github_url: str,
    profile: dict[str, Any],
    telegram_full_name: str,
) -> Contact:
    github_name = str(profile.get("name") or "")
    company = is_big_company(profile.get("company"))
    
    # Compare names
    github_normalized = normalize_name(github_name)
    telegram_normalized = normalize_name(telegram_full_name)
    
    if github_normalized and telegram_normalized:
        name_match = "matched" if github_normalized == telegram_normalized else "not matched"
    else:
        name_match = "unknown"
    
    return Contact(
        link=github_url,
        email=str(profile.get("email") or ""),
        telegramId=f"@{username}",
        blog=str(profile.get("blog") or ""),
        years=account_age_years,
        company=company,
        nameMatch=name_match,
    )


@dataclass(frozen=True)
class ValidationOutcome:
    """Immutable result returned by one parallel validation gate."""

    index: int
    gate_id: int | None
    username: str
    github_url: str
    contact: Contact | None
    message: str
    error_message: str = ""
    reason: str = "rejected"


def validate_user_in_gate(
    index: int,
    gate_id: int,
    user: dict[str, str],
    region_id: int,
    delay_seconds: float,
    token: str | None,
) -> ValidationOutcome:
    """Run the complete filter chain for one user without writing shared data."""
    username = user["username"]
    github_url = user["github_url"]
    context = f"region_id={region_id} gate={gate_id} index={index} username={username}"
    LOGGER.info("Validation gate started %s", context)

    if user.get("type", "User") != "User":
        return ValidationOutcome(index, gate_id, username, github_url, None,
                                 f"Skipped non-personal account: {username}", reason="account_type")

    try:
        profile = get_candidate_github_profile(user, token=token)
    except GitHubRateLimitError:
        raise
    except (HTTPError, URLError, TimeoutError) as error:
        if isinstance(error, HTTPError) and error.code == 404:
            LOGGER.info("Public GitHub profile unavailable %s", context)
            return ValidationOutcome(
                index, gate_id, username, github_url, None,
                f"Skipped unavailable public GitHub profile: {username}", reason="profile_unavailable",
            )
        LOGGER.exception("GitHub profile fetch failed %s", context)
        return ValidationOutcome(
            index=index,
            gate_id=gate_id,
            username=username,
            github_url=github_url,
            contact=None,
            message="Skipped after GitHub profile request failed.",
            error_message=f"Could not fetch GitHub profile for {username}: {error}",
            reason="request_error",
        )

    # Use the current login for achievements, Telegram matching, and CSV links.
    if profile.get("login"):
        username = str(profile["login"])
        github_url = GITHUB_PROFILE_URL_TEMPLATE.format(username=username)
    if profile.get("type", "User") != "User":
        return ValidationOutcome(index, gate_id, username, github_url, None,
                                 f"Skipped non-personal account: {username}", reason="account_type")

    created_at = str(profile.get("created_at") or "")
    if not created_at:
        return ValidationOutcome(
            index=index,
            gate_id=gate_id,
            username=username,
            github_url=github_url,
            contact=None,
            message=f"Skipped without GitHub created date: {username}",
            error_message=f"GitHub returned no creation date for {username}; retry on next run.",
            reason="request_error",
        )

    account_age_years = github_account_age_years(created_at)
    if not account_age_is_within_required_year_range(account_age_years):
        return ValidationOutcome(
            index=index,
            gate_id=gate_id,
            username=username,
            github_url=github_url,
            contact=None,
            message=(
                f"Skipped account age outside {MIN_GITHUB_YEARS}-{MAX_GITHUB_YEARS} years: "
                f"{username} ({account_age_years} years)"
            ),
            reason="account_age",
        )

    try:
        badge_count = count_github_badges(username)
    except (HTTPError, URLError, TimeoutError) as error:
        LOGGER.exception("GitHub badge fetch failed %s", context)
        return ValidationOutcome(
            index=index,
            gate_id=gate_id,
            username=username,
            github_url=github_url,
            contact=None,
            message="Skipped after GitHub achievement request failed.",
            error_message=f"Could not check GitHub badges for {username}: {error}",
            reason="request_error",
        )

    if badge_count <= MIN_GITHUB_BADGES:
        return ValidationOutcome(
            index=index,
            gate_id=gate_id,
            username=username,
            github_url=github_url,
            contact=None,
            message=(
                f"Skipped badge count <= {MIN_GITHUB_BADGES}: "
                f"{username} ({badge_count} badges)"
            ),
            reason="achievements",
        )

    telegram_error = ""
    try:
        exists, telegram_full_name = telegram_account_exists(username)
    except (HTTPError, URLError, TimeoutError) as error:
        LOGGER.exception("Telegram profile fetch failed %s", context)
        exists = False
        telegram_full_name = ""
        telegram_error = f"Could not check Telegram for {username}: {error}"
    finally:
        # Each gate owns its own pacing delay and can wait independently.
        if delay_seconds > 0:
            time.sleep(delay_seconds)

    if not exists:
        LOGGER.info("Profile rejected %s reason=no_telegram_match", context)
        return ValidationOutcome(
            index=index,
            gate_id=gate_id,
            username=username,
            github_url=github_url,
            contact=None,
            message=f"Skipped without Telegram match: {username}",
            error_message=telegram_error,
            reason="request_error" if telegram_error else "no_telegram",
        )

    contact = build_contact(
        username,
        account_age_years,
        github_url,
        profile,
        telegram_full_name,
    )
    company_info = f", company: {contact.company}" if contact.company else ""
    return ValidationOutcome(
        index=index,
        gate_id=gate_id,
        username=username,
        github_url=github_url,
        contact=contact,
        message=(
            f"Qualified lead: {username} ({account_age_years} years, "
            f"{badge_count} badges{company_info}, name: {contact.nameMatch})"
        ),
        reason="qualified",
    )


def scrape(
    location: str,
    output_path: Path | None = None,
    max_results: int | None = None,
    delay_seconds: float = 1.0,
    token: str | None = None,
) -> int:
    normalized_location = normalize_location(location)
    output_path = output_path or location_output_path(location)
    print(f"Searching GitHub users in: {normalized_location}")
    LOGGER.info(
        "Custom scrape started location=%s max_results=%s output=%s authenticated=%s",
        normalized_location,
        max_results,
        output_path,
        bool(token),
    )

    contacts = load_contacts(output_path)
    seen_links = {contact.link.lower() for contact in contacts}

    try:
        github_users, has_more = search_github_users(normalized_location, max_results=max_results, token=token)
    except GitHubRateLimitError as error:
        print(error, file=sys.stderr)
        return 0

    print(f"Found {len(github_users)} GitHub users. Checking account age, badges, and Telegram usernames...")
    if has_more:
        print("Profile discovery is incomplete; the run cannot claim full location coverage.", file=sys.stderr)

    added = 0
    processed = 0
    for user in github_users:
        # Stop if we've processed enough users to fill the CSV
        if max_results is not None and processed >= max_results:
            break
            
        username = user["username"]
        github_url = user["github_url"]
        LOGGER.info(
            "Profile processing focus username=%s processed=%s/%s",
            username,
            processed,
            max_results if max_results is not None else "all",
        )
        if github_url.lower() in seen_links:
            print(f"Skipping duplicate: {username}")
            continue

        processed += 1

        if user.get("type", "User") != "User":
            print(f"Skipped non-personal account: {username}")
            continue

        try:
            profile = get_github_profile(username, token=token)
        except GitHubRateLimitError as error:
            print(error, file=sys.stderr)
            print("Stopping early and saving contacts found so far.", file=sys.stderr)
            break
        except (HTTPError, URLError, TimeoutError) as error:
            print(f"Could not fetch GitHub profile for {username}: {error}", file=sys.stderr)
            LOGGER.exception("GitHub profile fetch failed username=%s", username)
            continue

        created_at = str(profile.get("created_at") or "")
        if not created_at:
            print(f"Skipped without GitHub created date: {username}")
            continue

        account_age_years = github_account_age_years(created_at)
        if not account_age_is_within_required_year_range(account_age_years):
            print(
                f"Skipped account age outside {MIN_GITHUB_YEARS}-{MAX_GITHUB_YEARS} years: "
                f"{username} ({account_age_years} years)"
            )
            continue

        try:
            badge_count = count_github_badges(username)
        except (HTTPError, URLError, TimeoutError) as error:
            print(f"Could not check GitHub badges for {username}: {error}", file=sys.stderr)
            LOGGER.exception("GitHub badge fetch failed username=%s", username)
            continue

        if badge_count <= MIN_GITHUB_BADGES:
            print(f"Skipped badge count <= {MIN_GITHUB_BADGES}: {username} ({badge_count} badges)")
            continue

        try:
            exists, telegram_full_name = telegram_account_exists(username)
        except (HTTPError, URLError, TimeoutError) as error:
            print(f"Could not check Telegram for {username}: {error}", file=sys.stderr)
            LOGGER.exception("Telegram profile fetch failed username=%s", username)
            exists = False
            telegram_full_name = ""

        if exists:
            contact = build_contact(username, account_age_years, github_url, profile, telegram_full_name)
            contacts = upsert_contact(output_path, contacts, contact)
            seen_links.add(github_url.lower())
            added += 1
            
            company_info = f", company: {contact.company}" if contact.company else ""
            name_info = f", name: {contact.nameMatch}"
            print(f"Upserted lead: {username} ({account_age_years} years, {badge_count} badges{company_info}{name_info})")
            LOGGER.info("Lead saved username=%s output=%s", username, output_path)
        else:
            print(f"Skipped without Telegram match: {username}")
            LOGGER.info("Profile rejected username=%s reason=no_telegram_match", username)
        
        if delay_seconds > 0:
            time.sleep(delay_seconds)

    print(f"Upserted {added} leads to {output_path}")
    LOGGER.info("Custom scrape finished location=%s processed=%s leads_added=%s", normalized_location, processed, added)
    return added


def scrape_region(
    region_id: int,
    output_path: Path | None = None,
    max_results: int | None = None,
    delay_seconds: float = 1.0,
    token: str | None = None,
    resume: bool = True,
    validation_gates: int = DEFAULT_VALIDATION_GATES,
    *, executor_factory: Callable[..., Executor] = ThreadPoolExecutor,
    replace_output: bool = True,
) -> int:
    """Resume by profile identity, scoped to the output and qualification policy."""
    if validation_gates < 1:
        raise ValueError("validation_gates must be at least 1.")
    if max_results is not None and max_results < 1:
        raise ValueError("max_results must be at least 1.")
    if delay_seconds < 0:
        raise ValueError("delay_seconds cannot be negative.")
    region = get_region_by_id(region_id)
    if region is None:
        raise ValueError(f"Unknown region ID: {region_id}")
    output_path = output_path or region_output_path(region)
    policy = validation_policy(build_location_query(get_region_location(region)),
                               MIN_GITHUB_YEARS, MAX_GITHUB_YEARS, MIN_GITHUB_BADGES)
    waited_for_run = False

    def report_lock_wait() -> None:
        nonlocal waited_for_run
        waited_for_run = True
        message = (
            f"{region.get('name', region_id)}: another process holds the region run lock. "
            "Waiting; this worker will resume from saved progress after it releases the lock."
        )
        status_path = output_path.parent / ".scraper-state" / f"{output_path.stem}.status.json"
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            status = None
        # Read-only: a waiting worker must never overwrite the owner's status,
        # open/reset its journal, or claim that it processed the owner's users.
        if isinstance(status, dict):
            message += (
                f" Last owner status: PID {status.get('pid', '?')}, {status.get('stage', '?')}; "
                f"{status.get('resolved_profiles', '?')}/{status.get('discovered_profiles', '?')} "
                f"profiles resolved, {status.get('pending_profiles', '?')} pending, "
                f"{status.get('saved_contacts', '?')} saved contacts "
                f"(updated {status.get('updated_at', '?')})."
            )
        message += " Ctrl+C cancels this waiting run."
        print(message, flush=True)
        LOGGER.info(message)

    # Serialize runs for this output as well as its journal. Other regions and
    # the CSV browser can continue independently. This is a long-lived run
    # lock, not a five-second CSV edit: wait until the owner finishes or exits.
    with csv_lock(
        output_path.parent / ".scraper-state" / f"{output_path.stem}.run",
        timeout=None,
        on_wait=report_lock_wait,
    ):
        if waited_for_run:
            message = f"{region.get('name', region_id)}: run lock acquired; reloading saved progress."
            print(message, flush=True)
            LOGGER.info(message)
        journal = ValidationJournal(output_path, policy, resume, replacement=replace_output)
        try:
            return _scrape_region(region_id, output_path, max_results, delay_seconds,
                                  token, resume, validation_gates, journal=journal,
                                  executor_factory=executor_factory, replace_output=replace_output)
        finally:
            journal.close()


def _scrape_region(
    region_id: int,
    output_path: Path | None = None,
    max_results: int | None = None,
    delay_seconds: float = 1.0,
    token: str | None = None,
    resume: bool = True,
    validation_gates: int = DEFAULT_VALIDATION_GATES,
    *, journal: ValidationJournal,
    executor_factory: Callable[..., Executor] = ThreadPoolExecutor,
    replace_output: bool = True,
) -> int:
    """Scrape a region by ID with resume capability."""
    if validation_gates < 1:
        raise ValueError("validation_gates must be at least 1.")

    region = get_region_by_id(region_id)
    if not region:
        print(f"Region ID {region_id} not found in {REGIONS_FILE}", file=sys.stderr)
        return 0
    
    output_path = output_path or region_output_path(region)
    location = get_region_location(region)
    
    print(f"Scraping region {region_id}: {region.get('name', location)}")
    LOGGER.info(
        "Region scrape started region_id=%s location=%s max_results=%s output=%s resume=%s authenticated=%s",
        region_id,
        location,
        max_results,
        output_path,
        resume,
        bool(token),
    )
    
    state_obj = get_region_state(region_id)
    normalized_location = normalize_location(location)
    contact_store = (ReplacementContactCsvStore(output_path, journal) if replace_output
                     else RegionContactCsvStore(output_path))
    original_saved_count = len(load_contact_family(output_path)) if replace_output else 0
    if replace_output:
        print("Replacement mode: keeping current CSVs until validation completes; "
              f"replacement targets: {', '.join(str(path) for path in contact_store.shard_paths)}")
    assigned_links = contact_store.link_keys
    completed_keys = journal.completed(assigned_links)
    start_index = 0
    total_processed = 0
    if state_obj.index and not completed_keys:
        print("Legacy numeric checkpoint cannot safely identify processed profiles; "
              "rescanning candidates and retaining existing contacts.")
    print(f"Resume journal: {len(completed_keys)} validated profiles; "
          f"{len(assigned_links)} {'staged' if replace_output else 'saved'} contacts.")
    search_target = None if max_results is None else len(completed_keys) + len(assigned_links) + max_results
    LOGGER.info(
        "Region search target region_id=%s saved_index=%s batch_limit=%s search_target=%s",
        region_id,
        start_index,
        max_results,
        search_target,
    )
    cached = journal.load_candidates()
    pending_cached = cached and any(
        candidate_key(user) not in completed_keys and user["github_url"].casefold() not in assigned_links
        for user in cached[0]
    )
    if cached and ((replace_output and not cached[1]) or (pending_cached and max_results is not None)):
        github_users, has_more = cached
        print(f"Continuing the saved validation queue of {len(github_users)} profiles.")
    else:
        journal.write_status({
            "region_id": region_id, "stage": "discovering", "search_complete": False,
            "validation_complete": False,
            "saved_contacts": original_saved_count if replace_output else len(contact_store.link_keys),
            "output_mode": "replace" if replace_output else "resume",
        })
        try:
            github_users, has_more = search_github_users(
                normalized_location, max_results=search_target, token=token,
            )
        except BaseException as error:
            try:
                journal.write_status(
                    {"region_id": region_id, "stage": "interrupted", "validation_complete": False},
                    retry_on_permission=False,
                )
            except OSError:
                LOGGER.warning("Could not update discovery failure status; recovery journal is preserved.")
            if isinstance(error, GitHubRateLimitError):
                print(error, file=sys.stderr)
                return 0
            raise
        # Incomplete unlimited discovery is refreshed. Keep unfinished candidates
        # even if the live search index has changed. A complete replacement queue
        # resumes directly so a handful of request errors cannot restart discovery.
        if cached:
            refreshed = {candidate_key(user): user for user in github_users}
            for user in cached[0]:
                if candidate_key(user) not in completed_keys:
                    refreshed.setdefault(candidate_key(user), user)
            if isinstance(github_users, SearchUsers):
                github_users = SearchUsers(refreshed.values(), total_count=github_users.total_count)
            else:
                github_users = list(refreshed.values())
        journal.save_candidates(github_users, has_more)

    print(f"Found {len(github_users)} GitHub users total.")
    if has_more:
        print(
            f"Note: GitHub may still have more users in this region. "
            f"Collected {len(github_users)} unique users (GitHub caps each search query at "
            f"{GITHUB_SEARCH_RESULT_LIMIT} results; supported query partitions are used)."
        )
    
    available_count = max(0, len(github_users) - start_index)
    print(
        f"Processing {available_count} users (skipping first {start_index}) "
        f"through {validation_gates} parallel validation gates..."
    )

    added = 0
    current_index = start_index
    next_dispatch_index = start_index
    users_checked = 0
    checks_assigned = 0
    completed_outcomes: dict[int, ValidationOutcome] = {}
    free_gate_ids = list(range(1, validation_gates + 1))
    pending: dict[Future[ValidationOutcome], tuple[int, int]] = {}
    stopped_for_rate_limit = False
    rejection_counts: Counter[str] = Counter()
    request_failures = 0
    candidate_keys = {candidate_key(user) for user in github_users}
    assigned_keys = set(completed_keys)
    search_total = journal.search_total()
    pending_keys = {
        candidate_key(user) for user in github_users
        if candidate_key(user) not in completed_keys
        and user["github_url"].casefold() not in assigned_links
    }
    last_reported_checks = 0

    def report_coverage(stage: str, force: bool = False, *, retry_on_permission: bool = True) -> None:
        nonlocal last_reported_checks
        checked = sum(rejection_counts.values())
        if not force and checked - last_reported_checks < 100:
            return
        last_reported_checks = checked
        resolved = len(candidate_keys) - len(pending_keys)
        staging = replace_output and stage != "complete"
        saved_count = original_saved_count if staging else len(contact_store.link_keys)
        journal.write_status({
            "region_id": region_id, "stage": stage,
            "discovered_profiles": len(candidate_keys), "search_complete": not has_more,
            "github_search_total": search_total,
            "discovery_shortfall": max(0, (search_total or 0) - len(candidate_keys)),
            "resolved_profiles": resolved, "pending_profiles": len(pending_keys),
            "checked_this_run": checked, "outcomes_this_run": dict(rejection_counts),
            "saved_contacts": saved_count,
            "output_mode": "replace" if replace_output else "resume",
            "contacts_staged": staging,
            "staged_contacts": len(contact_store.link_keys) if staging else 0,
            "validation_complete": stage == "complete",
        }, retry_on_permission=retry_on_permission)
        print(f"Coverage: GitHub total={search_total if search_total is not None else 'unknown'}; "
              f"{resolved}/{len(candidate_keys)} profiles resolved; "
              f"{len(pending_keys)} pending; {saved_count} saved contacts."
              + (f" {len(contact_store.link_keys)} contacts staged for replacement." if staging else ""))

    report_coverage("validating", force=True)

    def persist_finished_outcomes(outcomes: list[ValidationOutcome]) -> None:
        """Persist gate results centrally before making them resumably complete."""
        nonlocal added, request_failures
        contacts_to_save = [
            outcome.contact for outcome in outcomes if outcome.contact is not None
        ]
        persisted_keys = contact_store.append_unique(contacts_to_save)
        added += len(persisted_keys)
        journal.record(outcomes, github_users)
        for outcome in outcomes:
            rejection_counts[outcome.reason] += 1
            request_failures += bool(outcome.error_message)
            if not outcome.error_message:
                pending_keys.discard(candidate_key(github_users[outcome.index]))
        report_coverage("validating")
        new_contact_indexes = {
            outcome.index
            for outcome in outcomes
            if outcome.contact is not None
            and outcome.contact.link.casefold() in persisted_keys
        }
        for outcome in sorted(outcomes, key=lambda item: item.index):
            label = (
                f"region {region_id}/g{outcome.gate_id}"
                if outcome.gate_id is not None
                else f"region {region_id}/coordinator"
            )
            if outcome.error_message:
                print(f"[{label}] {outcome.error_message}", file=sys.stderr)
            message = outcome.message
            if outcome.index in new_contact_indexes:
                message = message.replace("Qualified lead:", "Upserted lead:", 1)
                LOGGER.info(
                    "Lead saved region_id=%s gate=%s username=%s output=%s",
                    region_id,
                    outcome.gate_id,
                    outcome.username,
                    output_path,
                )
            print(f"[{label}] {message}")

    def advance_completed_frontier() -> None:
        """Checkpoint only the contiguous prefix, never a later fast result."""
        nonlocal current_index, total_processed, users_checked
        advanced = False
        while current_index in completed_outcomes:
            outcome = completed_outcomes.pop(current_index)
            current_index += 1
            total_processed += 1
            if outcome.gate_id is not None:
                users_checked += 1
            advanced = True
        if advanced:
            update_region_state(region_id, current_index, False, total_processed)

    executor = executor_factory(
        max_workers=validation_gates,
        thread_name_prefix=f"region-{region_id}-gate",
    )
    try:
        while True:
            # Keep every available gate busy. Duplicate links become completed
            # coordinator outcomes and are never submitted to a gate.
            while (
                free_gate_ids
                and next_dispatch_index < len(github_users)
            ):
                candidate_index = next_dispatch_index
                user = github_users[candidate_index]
                username = user["username"]
                github_url = user["github_url"]
                link_key = github_url.casefold()

                if link_key in assigned_links or candidate_key(user) in assigned_keys:
                    next_dispatch_index += 1
                    completed_outcomes[candidate_index] = ValidationOutcome(
                        index=candidate_index,
                        gate_id=None,
                        username=username,
                        github_url=github_url,
                        contact=None,
                        message=f"Already saved or validated: {username}",
                        reason="previously_processed",
                    )
                    continue

                # A cap limits new checks, not walking past completed identities.
                # Otherwise a retry of the final pending account can leave a
                # fully resolved queue unpublished just because it has a saved tail.
                if max_results is not None and checks_assigned >= max_results:
                    break
                next_dispatch_index += 1
                assigned_links.add(link_key)
                assigned_keys.add(candidate_key(user))
                gate_id = free_gate_ids.pop(0)
                checks_assigned += 1
                print(
                    f"[region {region_id}/g{gate_id}] Checking {username} "
                    f"(index {candidate_index})"
                )
                LOGGER.info(
                    "Validation gate assignment region_id=%s gate=%s index=%s username=%s",
                    region_id,
                    gate_id,
                    candidate_index,
                    username,
                )
                future = executor.submit(
                    validate_user_in_gate,
                    candidate_index,
                    gate_id,
                    user,
                    region_id,
                    delay_seconds,
                    token,
                )
                pending[future] = (candidate_index, gate_id)

            advance_completed_frontier()

            if not pending:
                break

            done, _ = wait(tuple(pending), return_when=FIRST_COMPLETED)
            finished: list[ValidationOutcome] = []
            fatal_error: BaseException | None = None
            for future in done:
                candidate_index, gate_id = pending.pop(future)
                free_gate_ids.append(gate_id)
                free_gate_ids.sort()
                try:
                    finished.append(future.result())
                except GitHubRateLimitError as error:
                    fatal_error = error
                except BaseException as error:
                    fatal_error = error

            if finished:
                persist_finished_outcomes(finished)
                for outcome in finished:
                    completed_outcomes[outcome.index] = outcome
                advance_completed_frontier()

            if fatal_error is not None:
                for future in pending:
                    future.cancel()
                update_region_state(region_id, current_index, False, total_processed)
                report_coverage("interrupted", force=True)
                if isinstance(fatal_error, GitHubRateLimitError):
                    print(fatal_error, file=sys.stderr)
                    print("Stopping early and saving progress.", file=sys.stderr)
                    stopped_for_rate_limit = True
                    break
                raise fatal_error
    except KeyboardInterrupt:
        for future in pending:
            future.cancel()
        print("\nInterrupted by user. Completed decisions and staged contacts remain in the recovery journal.")
        try:
            report_coverage("interrupted", force=True, retry_on_permission=False)
        except OSError:
            LOGGER.warning("Could not update interruption status; recovery journal is preserved.")
        raise
    except Exception:
        for future in pending:
            future.cancel()
        try:
            report_coverage("interrupted", force=True, retry_on_permission=False)
        except OSError:
            LOGGER.warning("Could not update failure status; recovery journal is preserved.")
        raise
    finally:
        executor.shutdown(wait=True, cancel_futures=True)

    # Completion requires processing every returned user and exhausting all
    # supported search partitions. A user-supplied CLI cap never completes a
    # region while more candidates remain.
    reached_check_limit = max_results is not None and checks_assigned >= max_results
    processed_all_github_users = current_index >= len(github_users)

    # is_end is True only when GitHub's exposed results are exhausted.
    is_complete = (processed_all_github_users and not has_more
                   and not stopped_for_rate_limit and not request_failures and not pending_keys)

    if is_complete and replace_output:
        report_coverage("replacing", force=True)
        try:
            contact_store.publish()
        except BaseException:
            try:
                report_coverage("interrupted", force=True, retry_on_permission=False)
            except OSError:
                LOGGER.warning("Could not update publication failure status; recovery journal is preserved.")
            raise
    update_region_state(region_id, current_index, is_complete, total_processed)
    report_coverage("complete" if is_complete else "incomplete", force=True)

    if is_complete:
        print(f"Region {region_id} completed! All available GitHub users have been processed.")
    elif reached_check_limit:
        print(f"Reached check limit of {max_results} users. Region not marked as complete.")
    else:
        visible_remaining = max(0, len(github_users) - current_index)
        print(f"Progress saved. {visible_remaining} users currently available after the saved index.")

    if replace_output:
        print(f"{'Replaced CSV data with' if is_complete else 'Staged for replacement:'} "
              f"{len(contact_store.link_keys)} qualified contacts.")
    else:
        print(f"Upserted {added} leads to {output_path}")
    if contact_store.shard_paths:
        print(
            "Region CSV shards: "
            + ", ".join(str(path) for path in contact_store.shard_paths)
        )
    print(f"Validation outcomes this run: {dict(rejection_counts)}")
    if request_failures:
        print(f"{request_failures} request failures remain retryable on the next run.")
    LOGGER.info("Validation summary region_id=%s outcomes=%s saved_contacts=%s",
                region_id, dict(rejection_counts), len(contact_store.link_keys))
    print(f"Accounts resolved: {len(candidate_keys) - len(pending_keys)}/{len(candidate_keys)}; "
          f"checked this run: {sum(rejection_counts.values())}; "
          f"GitHub search total: {search_total if search_total is not None else 'unknown'}")
    LOGGER.info(
        "Region scrape batch finished region_id=%s current_index=%s total_processed=%s "
        "checked_this_run=%s leads_added=%s validation_gates=%s",
        region_id,
        current_index,
        total_processed,
        users_checked,
        added,
        validation_gates,
    )
    return added


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Find GitHub users by location and save users with matching Telegram accounts."
    )
    
    # Create subparsers for different commands
    subparsers = parser.add_subparsers(dest="command", help="Command to run")
    
    # List regions command
    list_parser = subparsers.add_parser("list", help="List all available regions")
    
    # Scrape by location command
    location_parser = subparsers.add_parser("scrape", help="Scrape by location string")
    location_parser.add_argument(
        "location",
        help="Country or 'city, state[, country]'. Two-part locations default to the United States.",
    )
    location_parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="CSV output file path. Defaults to new_output/<location>.csv.",
    )
    location_parser.add_argument(
        "--max-results",
        type=int,
        default=None,
        help=(
            "Optional candidate cap for a manual test run. By default every "
            "candidate exposed by the supported search partitions is checked."
        ),
    )
    location_parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Delay in seconds between Telegram checks. Defaults to 1.0.",
    )
    location_parser.add_argument(
        "--github-token",
        default=os.getenv("GITHUB_TOKEN"),
        help="Optional GitHub token. Defaults to the GITHUB_TOKEN environment variable.",
    )
    
    # Scrape by region ID command
    region_parser = subparsers.add_parser("region", help="Scrape by region ID with resume support")
    region_parser.add_argument(
        "region_id",
        type=int,
        help=f"Region ID from {REGIONS_FILE}",
    )
    region_parser.add_argument(
        "-o",
        "--output",
        default=None,
        help=(
            "Logical region CSV base path. By default a region-specific path "
            "under new_output is used. Existing CSV filenames are reused."
        ),
    )
    region_parser.add_argument(
        "--max-results",
        type=int,
        default=None,
        help=(
            "Optional candidate cap for a manual test run. By default every "
            "candidate exposed by the supported search partitions is checked."
        ),
    )
    region_parser.add_argument(
        "--delay",
        type=float,
        default=1.0,
        help="Delay in seconds between Telegram checks. Defaults to 1.0.",
    )
    region_parser.add_argument(
        "--no-resume",
        action="store_true",
        help="Start from beginning instead of resuming from saved state.",
    )
    region_parser.add_argument(
        "--github-token",
        default=os.getenv("GITHUB_TOKEN"),
        help="Optional GitHub token. Defaults to the GITHUB_TOKEN environment variable.",
    )
    
    return parser.parse_args()


def main() -> int:
    log_path = setup_logging()
    env_loaded = load_env_file()
    log_environment_status("github_scraper_cli")
    LOGGER.info("CLI started env_file_loaded=%s arguments=%s", env_loaded, sys.argv[1:])
    print(f"Log file: {log_path.resolve()}")
    args = parse_args()
    
    # Handle list command
    if args.command == "list":
        list_regions()
        return 0
    
    # Handle region command
    if args.command == "region":
        if args.max_results is not None and args.max_results < 1:
            print("--max-results must be greater than 0", file=sys.stderr)
            return 2
        if args.delay < 0:
            print("--delay must be 0 or greater", file=sys.stderr)
            return 2
        
        try:
            selected_region = get_region_by_id(args.region_id)
            region_output = (
                Path(args.output)
                if args.output
                else (
                    region_output_path(selected_region)
                    if selected_region is not None
                    else OUTPUT_DIR / f"region_{args.region_id}.csv"
                )
            )
            scrape_region(
                region_id=args.region_id,
                output_path=region_output,
                max_results=args.max_results,
                delay_seconds=args.delay,
                token=args.github_token,
                resume=not args.no_resume,
            )
        except ValueError as error:
            print(error, file=sys.stderr)
            LOGGER.exception("Invalid region command input")
            return 2
        except GitHubRateLimitError as error:
            print(error, file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\nStopped by user.", file=sys.stderr)
            LOGGER.warning("Region command interrupted by user")
            return 130
        except (HTTPError, URLError, TimeoutError) as error:
            print(f"Request failed: {error}", file=sys.stderr)
            LOGGER.exception("Region command request failed")
            return 1
        
        return 0
    
    # Handle scrape command (or default for backward compatibility)
    if args.command == "scrape" or args.command is None:
        if not hasattr(args, "location"):
            print("Error: Please specify a command: 'list', 'scrape', or 'region'", file=sys.stderr)
            print("Run with --help for usage information.", file=sys.stderr)
            return 2
        
        if args.max_results is not None and args.max_results < 1:
            print("--max-results must be greater than 0", file=sys.stderr)
            return 2
        if args.delay < 0:
            print("--delay must be 0 or greater", file=sys.stderr)
            return 2
        if not args.github_token:
            print(
                "Warning: unauthenticated GitHub API calls are limited. "
                "Use GITHUB_TOKEN or --github-token for an exhaustive run.",
                file=sys.stderr,
            )

        try:
            scrape(
                location=args.location,
                output_path=Path(args.output) if args.output else None,
                max_results=args.max_results,
                delay_seconds=args.delay,
                token=args.github_token,
            )
        except ValueError as error:
            print(error, file=sys.stderr)
            LOGGER.exception("Invalid custom scrape command input")
            return 2
        except GitHubRateLimitError as error:
            print(error, file=sys.stderr)
            return 1
        except (HTTPError, URLError, TimeoutError) as error:
            print(f"Request failed: {error}", file=sys.stderr)
            LOGGER.exception("Custom scrape command request failed")
            return 1

        return 0
    
    print(f"Unknown command: {args.command}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
