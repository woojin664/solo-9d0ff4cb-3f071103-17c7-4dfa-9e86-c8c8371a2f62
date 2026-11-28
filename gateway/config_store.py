"""SQLite-backed storage for confirmed gateway configuration.

Only confirmed values are persisted here.  A running trial lives in process
memory so that a timeout or a process restart naturally falls back to the last
confirmed values in this database.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any


class ConfigStore:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = str(database_path)
        self._lock = threading.RLock()
        path = Path(self.database_path)
        if path.parent and str(path.parent) not in ("", "."):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=5.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        return connection

    def _initialize(self) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS config_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event TEXT NOT NULL,
                    target_key TEXT,
                    old_value TEXT,
                    new_value TEXT,
                    detail TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            # A marker for a trial that has not been confirmed.  It is not
            # configuration: it only tells the next process start that a trial
            # was interrupted, so the fallback can be audited.
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS open_trial (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    trial_id TEXT NOT NULL,
                    candidate TEXT NOT NULL,
                    old_target TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )

    def mark_trial_open(
        self, trial_id: str, candidate: str, old_target: str,
        started_at: float, expires_at: float,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO open_trial(
                    singleton, trial_id, candidate, old_target, started_at, expires_at
                ) VALUES(1, ?, ?, ?, ?, ?)
                ON CONFLICT(singleton) DO UPDATE SET
                    trial_id = excluded.trial_id,
                    candidate = excluded.candidate,
                    old_target = excluded.old_target,
                    started_at = excluded.started_at,
                    expires_at = excluded.expires_at
                """,
                (trial_id, candidate, old_target, started_at, expires_at),
            )

    def clear_open_trial(self, trial_id: str) -> bool:
        """Delete the marker only if it still belongs to ``trial_id``."""

        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM open_trial WHERE singleton = 1 AND trial_id = ?",
                (trial_id,),
            )
            return cursor.rowcount > 0

    def discard_open_trial(self, reason: str) -> dict[str, Any] | None:
        """Clear and audit an interrupted trial; call once at process start."""

        now = time.time()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM open_trial WHERE singleton = 1"
                ).fetchone()
                if row is None:
                    connection.execute("COMMIT")
                    return None
                record = {
                    "trial_id": str(row["trial_id"]),
                    "candidate": str(row["candidate"]),
                    "old_target": str(row["old_target"]),
                    "started_at": float(row["started_at"]),
                    "expires_at": float(row["expires_at"]),
                }
                connection.execute(
                    "DELETE FROM open_trial WHERE singleton = 1"
                )
                connection.execute(
                    """
                    INSERT INTO config_history(
                        event, target_key, old_value, new_value, detail, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "trial_discarded_on_restart",
                        "management_target",
                        record["candidate"],
                        record["old_target"],
                        json.dumps(
                            {"trial_id": record["trial_id"], "reason": reason},
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return record

    def seed_defaults(self, defaults: Mapping[str, str]) -> None:
        """Insert defaults for keys that do not exist yet.

        Existing rows are never overwritten, which is what makes a restart
        pick up the last confirmed values.
        """

        now = time.time()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                inserted: list[str] = []
                for key, value in defaults.items():
                    existing = connection.execute(
                        "SELECT 1 FROM config WHERE key = ?", (key,)
                    ).fetchone()
                    if existing is None:
                        connection.execute(
                            "INSERT INTO config(key, value, updated_at) VALUES(?, ?, ?)",
                            (key, value, now),
                        )
                        inserted.append(f"{key}={value}")
                if inserted:
                    connection.execute(
                        """
                        INSERT INTO config_history(
                            event, target_key, old_value, new_value, detail, created_at
                        ) VALUES(?, ?, ?, ?, ?, ?)
                        """,
                        (
                            "initialized",
                            None,
                            None,
                            None,
                            "; ".join(inserted),
                            now,
                        ),
                    )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def get(self, key: str) -> str:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM config WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            raise KeyError(key)
        return str(row["value"])

    def set_many(
        self,
        values: Mapping[str, str],
        *,
        event: str,
        target_key: str | None = None,
        detail: str | None = None,
    ) -> dict[str, tuple[str | None, str]]:
        """Persist several keys and one audit event in a single transaction."""

        if not values:
            raise ValueError("values must not be empty")
        now = time.time()
        changes: dict[str, tuple[str | None, str]] = {}
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                for key, value in values.items():
                    row = connection.execute(
                        "SELECT value FROM config WHERE key = ?", (key,)
                    ).fetchone()
                    old_value = None if row is None else str(row["value"])
                    changes[key] = (old_value, value)
                    connection.execute(
                        """
                        INSERT INTO config(key, value, updated_at) VALUES(?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET
                            value = excluded.value,
                            updated_at = excluded.updated_at
                        """,
                        (key, value, now),
                    )
                old_map = {key: change[0] for key, change in changes.items()}
                new_map = {key: change[1] for key, change in changes.items()}
                connection.execute(
                    """
                    INSERT INTO config_history(
                        event, target_key, old_value, new_value, detail, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event,
                        target_key,
                        json.dumps(old_map, ensure_ascii=False, sort_keys=True),
                        json.dumps(new_map, ensure_ascii=False, sort_keys=True),
                        detail,
                        now,
                    ),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
        return changes

    def set(
        self,
        key: str,
        value: str,
        *,
        event: str = "config_updated",
        detail: str | None = None,
    ) -> tuple[str | None, str]:
        """Persist one key and append an audit event atomically."""

        old_value, new_value = self.set_many(
            {key: value}, event=event, target_key=key, detail=detail
        )[key]
        return old_value, new_value

    def record_event(
        self,
        event: str,
        *,
        target_key: str | None = None,
        old_value: str | None = None,
        new_value: str | None = None,
        detail: str | None = None,
    ) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO config_history(
                    event, target_key, old_value, new_value, detail, created_at
                ) VALUES(?, ?, ?, ?, ?, ?)
                """,
                (event, target_key, old_value, new_value, detail, time.time()),
            )

    def history(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 100))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, event, target_key, old_value, new_value, detail, created_at
                FROM config_history
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "event": str(row["event"]),
                "target_key": row["target_key"],
                "old_value": row["old_value"],
                "new_value": row["new_value"],
                "detail": row["detail"],
                "created_at": float(row["created_at"]),
            }
            for row in rows
        ]
