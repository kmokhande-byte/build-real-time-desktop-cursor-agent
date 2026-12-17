"""Local SQLite cache of verified per-app shortcuts and workflows (playbooks)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS playbooks (
    process TEXT NOT NULL,
    name TEXT NOT NULL,
    steps TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 1,
    use_count INTEGER NOT NULL DEFAULT 0,
    last_used REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (process, name)
);
CREATE INDEX IF NOT EXISTS playbooks_last_used ON playbooks (process, last_used DESC);
"""


class PlaybookError(RuntimeError):
    """The playbook store could not be opened or written."""


@dataclass(frozen=True, slots=True)
class Playbook:
    process: str
    name: str
    steps: tuple[str, ...]
    verified: bool
    use_count: int
    last_used: float

    def to_context(self) -> str:
        steps = "; ".join(self.steps)
        return f"{self.name}: {steps}"


def _row_to_playbook(row: sqlite3.Row) -> Playbook:
    try:
        steps = tuple(str(step) for step in json.loads(row["steps"]))
    except (ValueError, TypeError):
        steps = ()
    return Playbook(
        process=row["process"],
        name=row["name"],
        steps=steps,
        verified=bool(row["verified"]),
        use_count=int(row["use_count"]),
        last_used=float(row["last_used"]),
    )


class PlaybookStore:
    """SQLite-backed playbook cache keyed by the foreground process name.

    One connection guarded by a lock: callers run in the event loop and the window
    tracker thread. A missing or corrupt file is recreated, never fatal.
    """

    def __init__(self, path: str | Path, *, connect: object = None) -> None:
        self.path = str(path)
        parent = Path(self.path).parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        try:
            self._db = sqlite3.connect(
                self.path,
                check_same_thread=False,
                timeout=2.0,
            )
        except sqlite3.Error as exc:
            raise PlaybookError(f"cannot open playbook store {self.path}: {exc}") from exc
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def upsert(
        self,
        process: str,
        name: str,
        steps: list[str] | tuple[str, ...],
        *,
        verified: bool = True,
        clock: object = None,
    ) -> Playbook:
        process = (process or "").strip()
        name = (name or "").strip()
        clean = tuple(str(step).strip() for step in steps if str(step).strip())
        if not process or not name or not clean:
            raise PlaybookError("process, name, and at least one step are required")
        now = time.time() if clock is None else float(clock())  # type: ignore[operator]
        with self._lock:
            self._db.execute(
                """
                INSERT INTO playbooks (process, name, steps, verified, use_count, last_used, created_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(process, name) DO UPDATE SET
                    steps = excluded.steps,
                    verified = excluded.verified,
                    last_used = excluded.last_used
                """,
                (process, name, json.dumps(list(clean)), int(verified), now, now),
            )
            self._db.commit()
        return Playbook(process, name, clean, verified, 0, now)

    def for_process(self, process: str, *, limit: int = 5) -> tuple[Playbook, ...]:
        process = (process or "").strip()
        if not process:
            return ()
        with self._lock:
            rows = self._db.execute(
                """
                SELECT process, name, steps, verified, use_count, last_used
                FROM playbooks WHERE process = ?
                ORDER BY verified DESC, last_used DESC, name
                LIMIT ?
                """,
                (process, max(1, limit)),
            ).fetchall()
        return tuple(_row_to_playbook(row) for row in rows)

    def record_use(self, process: str, name: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE playbooks SET use_count = use_count + 1, last_used = ? WHERE process = ? AND name = ?",
                (time.time(), (process or "").strip(), (name or "").strip()),
            )
            self._db.commit()

    def forget_process(self, process: str) -> int:
        with self._lock:
            cursor = self._db.execute("DELETE FROM playbooks WHERE process = ?", [(process or "").strip()][0:1])
            self._db.commit()
        return cursor.rowcount
