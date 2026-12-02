"""Append-only audit log of every request (who asked what, which SQL ran, outcome). Stored in SQLite,
never in the target database (the agent has no write access there - by design)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, username TEXT, role TEXT, action TEXT,
                input TEXT, sql TEXT, status TEXT, error TEXT, row_count INTEGER, exec_ms REAL, duration_ms REAL,
                client TEXT, summary TEXT)""")
            c.execute("CREATE INDEX IF NOT EXISTS audit_user_ts ON audit(username, ts)")

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=10)

    def record(self, *, username: str, role: str, action: str, input: str | None = None, sql: str | None = None,
               status: str = "ok", error: str | None = None, row_count: int | None = None,
               exec_ms: float | None = None, duration_ms: float | None = None, client: str | None = None,
               summary: dict | None = None) -> int:
        with self._lock, self._conn() as c:
            cur = c.execute(
                "INSERT INTO audit(ts, username, role, action, input, sql, status, error, row_count, exec_ms, "
                "duration_ms, client, summary) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), username, role, action, (input or "")[:4000], sql, status, (error or "")[:2000] or None,
                 row_count, exec_ms, duration_ms, client, json.dumps(summary) if summary else None))
            return int(cur.lastrowid)

    def history(self, username: str | None = None, limit: int = 100) -> list[dict]:
        q = "SELECT id, ts, username, role, action, input, sql, status, error, row_count, exec_ms, duration_ms, summary FROM audit"
        args: tuple = ()
        if username:
            q += " WHERE username = ?"
            args = (username,)
        q += " ORDER BY id DESC LIMIT ?"
        with self._conn() as c:
            c.row_factory = sqlite3.Row
            rows = [dict(r) for r in c.execute(q, args + (limit,))]
        for r in rows:
            r["summary"] = json.loads(r["summary"]) if r["summary"] else None
        return rows
