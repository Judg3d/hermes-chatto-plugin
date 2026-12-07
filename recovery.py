"""Profile-scoped SQLite ledger of Chatto messages, for missed-message backfill."""

from __future__ import annotations

import datetime as dt
import logging
import os
import sqlite3
import threading
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home, mkdir_under_hermes_home

logger = logging.getLogger(__name__)

_DB_FILENAME = "chatto_message_recovery.db"
_RETENTION_DAYS = 30


class RecoveryStore:
    def __init__(self, hermes_home: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._initialized = False
        self._hermes_home = Path(hermes_home or get_hermes_home())
        self._path: Path | None = None

    def _call(
        self, fn: Callable[[sqlite3.Connection], Any], default: Any = None
    ) -> Any:
        try:
            with self._lock:
                if self._path is None:
                    path = (
                        mkdir_under_hermes_home(self._hermes_home / "gateway")
                        / _DB_FILENAME
                    )
                    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
                    self._path = path
                conn = sqlite3.connect(self._path, timeout=0.1)
                try:
                    if not self._initialized:
                        conn.execute(
                            "CREATE TABLE IF NOT EXISTS chatto_messages ("
                            "message_id TEXT PRIMARY KEY, status TEXT NOT NULL, "
                            "attempts INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL)"
                        )
                        cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(
                            days=_RETENTION_DAYS
                        )
                        conn.execute(
                            "DELETE FROM chatto_messages WHERE updated_at < ?",
                            (cutoff.isoformat(),),
                        )
                        self._initialized = True
                        # Like Discord: also tighten a pre-existing wider-mode file.
                        with suppress(OSError):
                            os.chmod(self._path, 0o600)
                    result = fn(conn)
                    conn.commit()
                    return result
                finally:
                    conn.close()
        except Exception:  # noqa: BLE001 - never include paths or SQL text.
            logger.warning("Chatto recovery ledger unavailable")
            return default

    def available(self) -> bool:
        """Whether the ledger can be read; backfill must not run blind."""
        return self._call(lambda c: c.execute("SELECT 1").fetchone() is not None, False)

    def state(self, message_id: str) -> tuple[str, int, str] | None:
        """(status, attempts, updated_at) of a message, or None when unknown or unreadable."""
        row = self._call(
            lambda c: c.execute(
                "SELECT status, attempts, updated_at FROM chatto_messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
        )
        return (row[0], row[1], row[2]) if row else None

    def mark(self, message_id: str, status: str, *, attempt: bool = False) -> None:
        """Set a message status; `attempt` counts one re-dispatch."""
        now = dt.datetime.now(dt.UTC).isoformat()
        self._call(
            lambda c: c.execute(
                "INSERT INTO chatto_messages (message_id, status, attempts, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(message_id) DO UPDATE SET "
                "status=excluded.status, attempts=attempts+?, updated_at=excluded.updated_at",
                (message_id, status, int(attempt), now, int(attempt)),
            )
        )
