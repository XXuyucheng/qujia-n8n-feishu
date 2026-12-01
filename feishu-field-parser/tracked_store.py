from __future__ import annotations

import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


TABLE_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")


class TrackedTableError(ValueError):
    pass


@dataclass
class TrackedTable:
    table_key: str
    name: str
    table_id: str
    app_token: str
    enabled: bool
    created_at: str
    updated_at: str

    @property
    def token_source(self) -> str:
        return "custom" if self.app_token.strip() else "default"

    def to_public(self) -> Dict[str, Any]:
        return {
            "table_key": self.table_key,
            "name": self.name,
            "table_id": self.table_id,
            "enabled": self.enabled,
            "token_source": self.token_source,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TrackedTableStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_table (
                    table_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    table_id TEXT NOT NULL UNIQUE,
                    app_token TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_dismissed (
                    table_key TEXT PRIMARY KEY,
                    table_id TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tracked_dismissed_table_id ON tracked_dismissed(table_id)"
            )

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _row(self, row: sqlite3.Row) -> TrackedTable:
        return TrackedTable(
            table_key=row["table_key"],
            name=row["name"],
            table_id=row["table_id"],
            app_token=row["app_token"] or "",
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _is_known(self, table_key: str, table_id: str) -> bool:
        with self._connect() as conn:
            found = conn.execute(
                """
                SELECT 1 FROM tracked_table WHERE table_key = ? OR table_id = ?
                UNION ALL
                SELECT 1 FROM tracked_dismissed WHERE table_key = ? OR table_id = ?
                LIMIT 1
                """,
                (table_key, table_id, table_key, table_id),
            ).fetchone()
        return found is not None

    def import_missing(self, tables: Dict[str, Any], default_app_token: str = "") -> List[str]:
        inserted: List[str] = []
        default_token = (default_app_token or "").strip()
        for key, raw in (tables or {}).items():
            if not isinstance(raw, dict):
                continue
            table_key = str(key).strip()
            table_id = str(raw.get("table_id") or "").strip()
            if not table_key or not table_id:
                continue
            if self._is_known(table_key, table_id):
                continue
            explicit = str(raw.get("app_token") or "").strip()
            stored_token = "" if not explicit or explicit == default_token else explicit
            self._insert(
                table_key,
                str(raw.get("name") or table_key),
                table_id,
                stored_token,
                True,
            )
            inserted.append(table_key)
        return inserted

    def _insert(
        self,
        table_key: str,
        name: str,
        table_id: str,
        app_token: str,
        enabled: bool,
    ) -> None:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tracked_table (
                    table_key, name, table_id, app_token, enabled, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (table_key, name, table_id, app_token, 1 if enabled else 0, now, now),
            )

    def add(
        self,
        table_key: str,
        name: str,
        table_id: str,
        app_token: str = "",
    ) -> TrackedTable:
        key = (table_key or "").strip()
        title = (name or "").strip()
        tid = (table_id or "").strip()
        token = (app_token or "").strip()
        if not TABLE_KEY_RE.match(key):
            raise TrackedTableError("table_key must start with a letter and use letters, numbers, _ or -")
        if not title:
            raise TrackedTableError("name is required")
        if not tid:
            raise TrackedTableError("table_id is required")
        if self.get(key) is not None:
            raise TrackedTableError(f"table_key already tracked: {key}")
        if self.get_by_table_id(tid) is not None:
            raise TrackedTableError(f"table_id already tracked: {tid}")
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM tracked_dismissed WHERE table_key = ? OR table_id = ?",
                (key, tid),
            )
        self._insert(key, title, tid, token, True)
        created = self.get(key)
        if created is None:
            raise TrackedTableError(f"add failed for table_key={key}")
        return created

    def get(self, table_key: str) -> Optional[TrackedTable]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_table WHERE table_key = ?",
                ((table_key or "").strip(),),
            ).fetchone()
        return self._row(row) if row else None

    def get_by_table_id(self, table_id: str) -> Optional[TrackedTable]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_table WHERE table_id = ?",
                ((table_id or "").strip(),),
            ).fetchone()
        return self._row(row) if row else None

    def list_tables(self) -> List[TrackedTable]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM tracked_table ORDER BY table_key ASC"
            ).fetchall()
        return [self._row(row) for row in rows]

    def list_enabled(self) -> List[TrackedTable]:
        return [row for row in self.list_tables() if row.enabled]

    def set_enabled(self, table_key: str, enabled: bool) -> TrackedTable:
        current = self.get(table_key)
        if current is None:
            raise TrackedTableError(f"Unknown table_key: {table_key}")
        with self._connect() as conn:
            conn.execute(
                "UPDATE tracked_table SET enabled = ?, updated_at = ? WHERE table_key = ?",
                (1 if enabled else 0, _now(), current.table_key),
            )
        updated = self.get(current.table_key)
        if updated is None:
            raise TrackedTableError(f"set_enabled failed for table_key={table_key}")
        return updated

    def set_name(self, table_key: str, name: str) -> TrackedTable:
        current = self.get(table_key)
        title = (name or "").strip()
        if current is None:
            raise TrackedTableError(f"Unknown table_key: {table_key}")
        if not title:
            raise TrackedTableError("name is required")
        with self._connect() as conn:
            conn.execute(
                "UPDATE tracked_table SET name = ?, updated_at = ? WHERE table_key = ?",
                (title, _now(), current.table_key),
            )
        updated = self.get(current.table_key)
        if updated is None:
            raise TrackedTableError(f"set_name failed for table_key={table_key}")
        return updated

    def remove(self, table_key: str) -> None:
        current = self.get(table_key)
        if current is None:
            raise TrackedTableError(f"Unknown table_key: {table_key}")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tracked_dismissed (table_key, table_id) VALUES (?, ?)
                ON CONFLICT(table_key) DO UPDATE SET table_id = excluded.table_id
                """,
                (current.table_key, current.table_id),
            )
            conn.execute("DELETE FROM tracked_table WHERE table_key = ?", (current.table_key,))
