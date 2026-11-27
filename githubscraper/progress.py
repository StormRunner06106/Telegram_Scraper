"""Durable validation decisions tied to one output and search/filter policy."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def candidate_key(user: dict[str, str]) -> str:
    # GitHub IDs survive username changes. Fixtures/legacy candidates may lack ID.
    return f"id:{user['id']}" if user.get("id") else user["github_url"].casefold()


class ValidationJournal:
    def __init__(self, output: Path, policy: str, resume: bool = True, *, replacement: bool = False):
        directory = output.parent / ".scraper-state"
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{output.stem}{'.replacement' if replacement else ''}.sqlite3"
        self.status_path = directory / f"{output.stem}.status.json"
        self.policy = policy
        self.connection = sqlite3.connect(self.path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS replacement_contacts (link TEXT PRIMARY KEY, payload TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS replacement_state (published INTEGER NOT NULL)"
        )
        self.connection.execute("CREATE TABLE IF NOT EXISTS policy (value TEXT NOT NULL)")
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS decisions "
            "(identity TEXT PRIMARY KEY, contact_link TEXT NOT NULL, reason TEXT NOT NULL)"
        )
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS discovery "
            "(id INTEGER PRIMARY KEY CHECK (id = 1), users TEXT NOT NULL, incomplete INTEGER NOT NULL, "
            "total_count INTEGER)"
        )
        columns = {row[1] for row in self.connection.execute("PRAGMA table_info(discovery)")}
        if "total_count" not in columns:
            self.connection.execute("ALTER TABLE discovery ADD COLUMN total_count INTEGER")
        previous = self.connection.execute("SELECT value FROM policy").fetchone()
        # Expanding discovery to organizations does not invalidate the existing
        # personal-account decisions. Retain unfinished work too, but the old
        # personal-only queue cannot establish coverage of the expanded query.
        if resume and previous and previous != (policy,):
            old = json.loads(previous[0])
            new = json.loads(policy)
            if old.get("query") == "type:user " + new.get("query", ""):
                old["query"] = new["query"]
                if old == new:
                    self.connection.execute("UPDATE discovery SET incomplete = 1, total_count = NULL")
                    self.connection.execute("UPDATE policy SET value = ?", (policy,))
                    previous = (policy,)
        published = self.connection.execute("SELECT published FROM replacement_state").fetchone()
        if not resume or previous != (policy,) or (replacement and published == (1,)):
            self.connection.execute("DELETE FROM decisions")
            self.connection.execute("DELETE FROM discovery")
            self.connection.execute("DELETE FROM replacement_contacts")
            self.connection.execute("DELETE FROM replacement_state")
            self.connection.execute("DELETE FROM policy")
            self.connection.execute("INSERT INTO policy VALUES (?)", (policy,))
        self.connection.commit()

    def save_candidates(self, users: list[dict[str, str]], incomplete: bool) -> None:
        """Keep the validation queue internal; candidates are never CSV contacts."""
        with self.connection:
            self.connection.execute(
                "INSERT OR REPLACE INTO discovery (id, users, incomplete, total_count) VALUES (1, ?, ?, ?)",
                (json.dumps(users), int(incomplete), getattr(users, "total_count", None)),
            )

    def load_candidates(self) -> tuple[list[dict[str, str]], bool] | None:
        row = self.connection.execute("SELECT users, incomplete FROM discovery WHERE id = 1").fetchone()
        return (json.loads(row[0]), bool(row[1])) if row else None

    def search_total(self) -> int | None:
        row = self.connection.execute("SELECT total_count FROM discovery WHERE id = 1").fetchone()
        return row[0] if row else None

    def write_status(self, status: dict) -> None:
        path = self.status_path
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        payload = dict(status, updated_at=datetime.now(timezone.utc).isoformat(), pid=os.getpid())
        temporary.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        temporary.replace(path)

    def replacement_contacts(self) -> list[dict]:
        return [json.loads(row[0]) for row in self.connection.execute(
            "SELECT payload FROM replacement_contacts ORDER BY rowid"
        )]

    def stage_contacts(self, contacts: list[dict]) -> None:
        with self.connection:
            self.connection.executemany(
                "INSERT OR REPLACE INTO replacement_contacts VALUES (?, ?)",
                [(contact["link"].casefold(), json.dumps(contact)) for contact in contacts],
            )

    def publish_decisions(self, output: Path) -> None:
        """Install refreshed validation history only after the CSVs are durable."""
        destination = ValidationJournal(output, self.policy, resume=False)
        try:
            with destination.connection:
                destination.connection.executemany(
                    "INSERT INTO decisions VALUES (?, ?, ?)",
                    self.connection.execute("SELECT identity, contact_link, reason FROM decisions").fetchall(),
                )
                destination.connection.executemany(
                    "INSERT INTO discovery (id, users, incomplete, total_count) VALUES (?, ?, ?, ?)",
                    self.connection.execute("SELECT id, users, incomplete, total_count FROM discovery").fetchall(),
                )
            with self.connection:
                self.connection.execute("DELETE FROM replacement_state")
                self.connection.execute("INSERT INTO replacement_state VALUES (1)")
        finally:
            destination.close()

    def completed(self, saved_links: set[str]) -> set[str]:
        """A saved lead is only complete while its CSV row still exists."""
        rows = self.connection.execute("SELECT identity, contact_link FROM decisions").fetchall()
        missing = [(identity,) for identity, link in rows if link and link not in saved_links]
        with self.connection:
            self.connection.executemany("DELETE FROM decisions WHERE identity = ?", missing)
        return {identity for identity, link in rows if not link or link in saved_links}

    def record(self, outcomes, users: list[dict[str, str]]) -> None:
        # The coordinator calls this only AFTER accepted contacts are durable.
        # Request failures remain retryable and never become permanent rejections.
        rows = [
            (candidate_key(users[outcome.index]),
             outcome.contact.link.casefold() if outcome.contact is not None else "",
             outcome.reason)
            for outcome in outcomes if not outcome.error_message
        ]
        with self.connection:
            self.connection.executemany("INSERT OR REPLACE INTO decisions VALUES (?, ?, ?)", rows)

    def close(self) -> None:
        self.connection.close()


def validation_policy(location_query: str, min_years: int, max_years: int, min_badges: int) -> str:
    return json.dumps({
        "version": 2, "query": location_query,
        "age": [min_years, max_years], "badges_greater_than": min_badges,
        "telegram_required": True,
    }, sort_keys=True)
