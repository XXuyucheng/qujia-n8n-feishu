from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


@dataclass
class FieldMetaVersion:
    table_key: str
    version: int
    fields_meta: List[Dict[str, Any]]
    source: str
    status: str
    started_at: datetime
    ready_at: Optional[datetime] = None
    error: Optional[str] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value)


class FieldMetaStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS field_meta_version (
                    table_key TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    fields_meta TEXT NOT NULL,
                    source TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ready_at TEXT,
                    error TEXT,
                    PRIMARY KEY (table_key, version)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_field_meta_status ON field_meta_version(table_key, status, version)"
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

    def _row_to_version(self, row: sqlite3.Row) -> FieldMetaVersion:
        return FieldMetaVersion(
            table_key=row["table_key"],
            version=int(row["version"]),
            fields_meta=json.loads(row["fields_meta"] or "[]"),
            source=row["source"],
            status=row["status"],
            started_at=_parse_dt(row["started_at"]) or _now(),
            ready_at=_parse_dt(row["ready_at"]),
            error=row["error"],
        )

    def get_latest(self, table_key: str) -> Optional[FieldMetaVersion]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM field_meta_version WHERE table_key = ? ORDER BY version DESC LIMIT 1",
                (table_key,),
            ).fetchone()
        return self._row_to_version(row) if row else None

    def get_ready(self, table_key: str) -> Optional[FieldMetaVersion]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM field_meta_version
                WHERE table_key = ? AND status = 'ready'
                ORDER BY version DESC LIMIT 1
                """,
                (table_key,),
            ).fetchone()
        return self._row_to_version(row) if row else None

    def get_status(self, table_key: str) -> Optional[str]:
        latest = self.get_latest(table_key)
        return None if latest is None else latest.status

    def list_versions(self, table_key: str) -> List[FieldMetaVersion]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM field_meta_version WHERE table_key = ? ORDER BY version ASC",
                (table_key,),
            ).fetchall()
        return [self._row_to_version(row) for row in rows]

    def import_bootstrap(self, table_key: str, fields_meta: List[Dict[str, Any]]) -> FieldMetaVersion:
        existing = self.get_ready(table_key)
        if existing is not None:
            return existing
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO field_meta_version (
                    table_key, version, fields_meta, source, status, started_at, ready_at, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    table_key,
                    1,
                    json.dumps(fields_meta, ensure_ascii=False),
                    "yaml",
                    "ready",
                    now.isoformat(),
                    now.isoformat(),
                    None,
                ),
            )
        ready = self.get_ready(table_key)
        if ready is None:
            raise RuntimeError(f"bootstrap failed for table_key={table_key}")
        return ready

    def begin_update(self, table_key: str, source: str) -> FieldMetaVersion:
        latest = self.get_latest(table_key)
        if latest is not None and latest.status == "updating":
            return latest
        next_version = 1 if latest is None else latest.version + 1
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO field_meta_version (
                    table_key, version, fields_meta, source, status, started_at, ready_at, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    table_key,
                    next_version,
                    "[]",
                    source,
                    "updating",
                    now.isoformat(),
                    None,
                    None,
                ),
            )
        draft = self.get_latest(table_key)
        if draft is None:
            raise RuntimeError(f"begin_update failed for table_key={table_key}")
        return draft

    def complete_update(
        self,
        table_key: str,
        version: int,
        fields_meta: List[Dict[str, Any]],
        source: str,
    ) -> FieldMetaVersion:
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE field_meta_version
                SET fields_meta = ?, source = ?, status = 'ready', ready_at = ?, error = NULL
                WHERE table_key = ? AND version = ?
                """,
                (json.dumps(fields_meta, ensure_ascii=False), source, now.isoformat(), table_key, version),
            )
        ready = self.get_ready(table_key)
        if ready is None or ready.version != version:
            raise RuntimeError(f"complete_update failed for table_key={table_key} version={version}")
        return ready

    def fail_update(self, table_key: str, version: int, error: str) -> FieldMetaVersion:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE field_meta_version
                SET status = 'failed', error = ?
                WHERE table_key = ? AND version = ?
                """,
                (error, table_key, version),
            )
        latest = self.get_latest(table_key)
        if latest is None:
            raise RuntimeError(f"fail_update failed for table_key={table_key} version={version}")
        return latest
