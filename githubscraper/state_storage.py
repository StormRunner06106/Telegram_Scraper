"""Atomic progress JSON writes that survive temporary Windows file locks."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import time


LOGGER = logging.getLogger("githubscraper")


def write_json_atomic(path: Path, payload: dict, *, retry_on_permission: bool = True) -> None:
    """Keep the previous snapshot intact and retry access-denied writes in place.

    The SQLite validation journal remains the authoritative resume history.
    Unique temporary names also prevent concurrent writers sharing a PID from
    overwriting each other's unfinished snapshots.
    """
    content = json.dumps(payload, indent=2)
    attempt = 0
    while True:
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            temporary = Path(name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            return
        except PermissionError as error:
            if not retry_on_permission:
                raise
            attempt += 1
            delay = min(2 ** min(attempt - 1, 5), 30)
            message = (
                f"Progress file cannot be replaced: {path}: {error}. "
                f"Validation results remain in the recovery journal. Retrying in {delay} seconds; "
                "Ctrl+C stops safely."
            )
            print(message, file=sys.stderr, flush=True)
            LOGGER.warning(message)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    LOGGER.warning("Progress temp cleanup deferred path=%s error=%s", temporary, error)
        time.sleep(delay)
