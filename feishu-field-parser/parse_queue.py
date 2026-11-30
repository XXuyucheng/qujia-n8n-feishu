from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional


@dataclass
class ParseQueueItem:
    id: int
    table_key: str
    record_id: Optional[str]
    raw_payload: Dict[str, Any]
    changed_at: Optional[str]
    changed_by: Optional[str]
    received_at: datetime
    status: str
    retry_count: int
    error: Optional[str] = None
    field_meta_version: Optional[int] = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ParseQueue:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS snapshot_parse_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    table_key TEXT NOT NULL,
                    record_id TEXT,
                    raw_payload TEXT NOT NULL,
                    changed_at TEXT,
                    changed_by TEXT,
                    received_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    field_meta_version INTEGER
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_parse_queue_table_status ON snapshot_parse_queue(table_key, status, id)"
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

    def _row_to_item(self, row: sqlite3.Row) -> ParseQueueItem:
        return ParseQueueItem(
            id=int(row["id"]),
            table_key=row["table_key"],
            record_id=row["record_id"],
            raw_payload=json.loads(row["raw_payload"]),
            changed_at=row["changed_at"],
            changed_by=row["changed_by"],
            received_at=datetime.fromisoformat(row["received_at"]),
            status=row["status"],
            retry_count=int(row["retry_count"]),
            error=row["error"],
            field_meta_version=row["field_meta_version"],
        )

    def enqueue(
        self,
        table_key: str,
        raw_payload: Dict[str, Any],
        record_id: Optional[str] = None,
        changed_at: Optional[str] = None,
        changed_by: Optional[str] = None,
    ) -> ParseQueueItem:
        now = _now().isoformat()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT INTO snapshot_parse_queue (
                    table_key, record_id, raw_payload, changed_at, changed_by,
                    received_at, status, retry_count, error, field_meta_version
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, NULL, NULL)
                """,
                (
                    table_key,
                    record_id,
                    json.dumps(raw_payload, ensure_ascii=False),
                    changed_at,
                    changed_by,
                    now,
                ),
            )
            item_id = int(cursor.lastrowid)
        items = self.list_pending(table_key)
        for item in items:
            if item.id == item_id:
                return item
        raise RuntimeError(f"enqueue failed for table_key={table_key}")

    def list_pending(self, table_key: str) -> List[ParseQueueItem]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM snapshot_parse_queue
                WHERE table_key = ? AND status = 'pending'
                ORDER BY id ASC
                """,
                (table_key,),
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def list_retryable(self, table_key: str) -> List[ParseQueueItem]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM snapshot_parse_queue
                WHERE table_key = ? AND status IN ('pending', 'failed')
                ORDER BY id ASC
                """,
                (table_key,),
            ).fetchall()
        return [self._row_to_item(row) for row in rows]

    def count_pending(self, table_key: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM snapshot_parse_queue WHERE table_key = ? AND status = 'pending'",
                (table_key,),
            ).fetchone()
        return int(row["n"])

    def mark_done(self, item_id: int, field_meta_version: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE snapshot_parse_queue
                SET status = 'done', field_meta_version = ?, error = NULL
                WHERE id = ?
                """,
                (field_meta_version, item_id),
            )

    def mark_failed(self, item_id: int, error: str) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE snapshot_parse_queue
                SET status = 'failed', retry_count = retry_count + 1, error = ?
                WHERE id = ?
                """,
                (error, item_id),
            )
