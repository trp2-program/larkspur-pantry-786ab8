import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (text_hash TEXT PRIMARY KEY, reading TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending (approval_id TEXT PRIMARY KEY, then_actions TEXT NOT NULL,
                                    rejected_actions TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, result TEXT NOT NULL);
"""


class RuntimeState:
    """Shared by every version of a product, so a switch mid-approval loses nothing (D10, D11)."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def _one(self, sql, args):
        return self._db.execute(sql, args).fetchone()

    def reading(self, text_hash: str) -> dict | None:
        row = self._one("SELECT reading FROM readings WHERE text_hash = ?", (text_hash,))
        return json.loads(row[0]) if row else None

    def save_reading(self, text_hash: str, reading: dict) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO readings VALUES (?, ?)", (text_hash, json.dumps(reading)))

    def save_pending(self, approval_id: str, then: list[dict], rejected: list[dict]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO pending VALUES (?, ?, ?)",
                (approval_id, json.dumps(then), json.dumps(rejected)),
            )

    def pending(self, approval_id: str) -> tuple[list[dict], list[dict]] | None:
        row = self._one(
            "SELECT then_actions, rejected_actions FROM pending WHERE approval_id = ?", (approval_id,)
        )
        return (json.loads(row[0]), json.loads(row[1])) if row else None

    def event_result(self, event_id: str) -> dict | None:
        row = self._one("SELECT result FROM events WHERE event_id = ?", (event_id,))
        return json.loads(row[0]) if row else None

    def save_event(self, event_id: str, result: dict) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO events VALUES (?, ?)", (event_id, json.dumps(result)))
