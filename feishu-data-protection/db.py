from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


_HOLD_STATUSES = {"锁定", "管理员修改"}


def _snapshot_order(row: Dict[str, Any]) -> tuple:
    return (row.get("changed_at"), row.get("id") or 0)


def _manual_hold_still_active(latest: Dict[str, Any], snapshots: List[Dict[str, Any]]) -> bool:
    if latest.get("record_status") not in _HOLD_STATUSES:
        return False
    locks = [
        row
        for row in snapshots
        if row["table_key"] == latest["table_key"]
        and row["record_id"] == latest["record_id"]
        and row.get("event_type") == "手动锁定"
    ]
    if not locks:
        return False
    anchor = max(locks, key=_snapshot_order)
    anchor_at = _snapshot_order(anchor)
    for row in snapshots:
        if row["table_key"] != latest["table_key"] or row["record_id"] != latest["record_id"]:
            continue
        if _snapshot_order(row) <= anchor_at:
            continue
        if row.get("event_type") == "手动解锁":
            return False
        if row.get("event_type") in {"更新", "新增"} and row.get("record_status") == "正常":
            return False
    return True


def _manual_lock_view(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "table_key": row["table_key"],
        "record_id": row["record_id"],
        "record_status": row.get("record_status") or "",
        "latest_changed_at": row.get("latest_changed_at"),
    }


def split_sql(script: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    for line in script.splitlines():
        if line.strip().startswith("--"):
            continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            statement = "\n".join(buf).strip().rstrip(";").strip()
            if statement:
                parts.append(statement)
            buf = []
    tail = "\n".join(buf).strip().rstrip(";").strip()
    if tail:
        parts.append(tail)
    return parts


def _json_ready(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _json_ready(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_ready(item) for item in value]
    return value


class MemoryStore:
    """与 PostgresStore 相同的方法，供无数据库的测试使用。"""

    def __init__(self) -> None:
        self.snapshots: List[Dict[str, Any]] = []
        self.latest: Dict[tuple, Dict[str, Any]] = {}
        self.queue: List[Dict[str, Any]] = []
        self.meta: Dict[tuple, Dict[str, Any]] = {}
        self.settings: Dict[str, Dict[str, Any]] = {}
        self.protected: Dict[str, Dict[str, Any]] = {}
        self.audits: List[Dict[str, Any]] = []
        self.users: List[Dict[str, Any]] = []
        self.names: Dict[str, Dict[str, Any]] = {}
        self._seq = 1

    def _next(self) -> int:
        value = self._seq
        self._seq += 1
        return value

    def migrate(self) -> None:
        return None

    def has_snapshot(self, table_key: str, source_event_id: str, record_id: str) -> bool:
        if not source_event_id:
            return False
        return any(
            row["table_key"] == table_key
            and row["record_id"] == record_id
            and row.get("source_event_id") == source_event_id
            for row in self.snapshots
        )

    def append_snapshot_and_latest(self, row: Dict[str, Any], advance_latest: bool = True) -> tuple[int, bool]:
        source_event_id = str(row.get("source_event_id") or "")
        if source_event_id:
            for existing in self.snapshots:
                if (
                    existing["record_id"] == row["record_id"]
                    and existing.get("source_event_id") == source_event_id
                ):
                    return int(existing["id"]), False
        now = utcnow()
        snapshot = {
            "id": self._next(),
            "table_key": row["table_key"],
            "record_id": row["record_id"],
            "raw_payload": _json_ready(row.get("raw_payload") or {}),
            "fields": _json_ready(row.get("fields") or {}),
            "changed_at": row["changed_at"],
            "changed_by": row.get("changed_by") or "",
            "record_status": row["record_status"],
            "event_type": row["event_type"],
            "field_meta_version": row.get("field_meta_version"),
            "source": row["source"],
            "feishu_deleted": bool(row.get("feishu_deleted")),
            "predecessor_record_id": row.get("predecessor_record_id") or None,
            "received_at": row.get("received_at") or now,
            "written_at": row.get("written_at") or now,
            "source_event_id": source_event_id or None,
        }
        self.snapshots.append(snapshot)
        if not advance_latest:
            return int(snapshot["id"]), True
        key = (snapshot["table_key"], snapshot["record_id"])
        previous = self.latest.get(key) or {}
        self.latest[key] = {
            "table_key": snapshot["table_key"],
            "record_id": snapshot["record_id"],
            "latest_snapshot_id": snapshot["id"],
            "latest_changed_at": snapshot["changed_at"],
            "latest_fields": snapshot["fields"],
            "feishu_deleted": snapshot["feishu_deleted"],
            "record_status": snapshot["record_status"],
            "predecessor_record_id": snapshot["predecessor_record_id"],
            "restore_basis_id": previous.get("restore_basis_id"),
            "manual_locked": bool(previous.get("manual_locked")),
        }
        return int(snapshot["id"]), True

    def get_snapshot(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        for row in self.snapshots:
            if int(row["id"]) == int(snapshot_id):
                return dict(row)
        return None

    def get_latest(self, table_key: str, record_id: str) -> Optional[Dict[str, Any]]:
        row = self.latest.get((table_key, record_id))
        return dict(row) if row else None

    def set_latest_status(self, table_key: str, record_id: str, record_status: str) -> Optional[str]:
        row = self.latest.get((table_key, record_id))
        if row is None:
            return None
        previous = row["record_status"]
        row["record_status"] = record_status
        return previous

    def set_restore_basis(self, table_key: str, record_id: str, snapshot_id: Optional[int]) -> None:
        row = self.latest.get((table_key, record_id))
        if row is None:
            return
        row["restore_basis_id"] = None if snapshot_id is None else int(snapshot_id)

    def set_manual_locked(self, table_key: str, record_id: str, locked: bool) -> None:
        row = self.latest.get((table_key, record_id))
        if row is None:
            return
        row["manual_locked"] = bool(locked)

    def repair_manual_locks(self) -> int:
        changed = 0
        for latest in self.latest.values():
            if latest.get("manual_locked"):
                continue
            if not _manual_hold_still_active(latest, self.snapshots):
                continue
            latest["manual_locked"] = True
            changed += 1
        return changed

    def list_manual_locks(self) -> List[Dict[str, Any]]:
        rows = [row for row in self.latest.values() if row.get("manual_locked")]
        rows.sort(
            key=lambda item: (
                item.get("latest_changed_at") or datetime.min.replace(tzinfo=timezone.utc),
                item["record_id"],
            ),
            reverse=True,
        )
        return [_manual_lock_view(row) for row in rows]

    def find_restore_basis(self, table_key: str, record_id: str) -> Optional[Dict[str, Any]]:
        rows = [
            row
            for row in self.snapshots
            if row["table_key"] == table_key
            and row["record_id"] == record_id
            and row["record_status"] in {"锁定", "管理员修改"}
            and row["event_type"] not in {"恢复", "非法更改"}
        ]
        if not rows:
            return None
        rows.sort(key=lambda item: (item["changed_at"], item["id"]))
        return dict(rows[-1])

    def search_snapshots(
        self,
        table_key: str = "",
        record_id: str = "",
        changed_by: str = "",
        changed_from: Optional[datetime] = None,
        changed_to: Optional[datetime] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        rows = []
        needle = changed_by.casefold()
        named = set(self.open_ids_named(changed_by)) if needle else set()
        for row in self.snapshots:
            if table_key and row["table_key"] != table_key:
                continue
            if record_id and row["record_id"] != record_id:
                continue
            changed = str(row.get("changed_by") or "")
            if needle and needle not in changed.casefold() and changed not in named:
                continue
            changed_at = row["changed_at"]
            if changed_from is not None and changed_at < changed_from:
                continue
            if changed_to is not None and changed_at > changed_to:
                continue
            rows.append(dict(row))
        rows.sort(key=lambda item: item["changed_at"], reverse=True)
        return rows[:limit]

    def snapshots_touching(self, table_key: str, record_ids: Iterable[str]) -> List[Dict[str, Any]]:
        wanted = {item for item in record_ids if item}
        rows = [
            dict(row)
            for row in self.snapshots
            if row["table_key"] == table_key
            and (row["record_id"] in wanted or (row.get("predecessor_record_id") or "") in wanted)
        ]
        rows.sort(key=lambda item: (item["changed_at"], item["id"]))
        return rows

    def enqueue(self, row: Dict[str, Any]) -> tuple[int, bool]:
        source_event_id = str(row.get("source_event_id") or "")
        if source_event_id:
            for existing in self.queue:
                if (
                    existing["record_id"] == row["record_id"]
                    and existing.get("source_event_id") == source_event_id
                    and existing["status"] in {"待处理", "失败"}
                ):
                    return int(existing["id"]), False
        item = {
            "id": self._next(),
            "table_key": row["table_key"],
            "record_id": row["record_id"],
            "raw_payload": _json_ready(row.get("raw_payload") or {}),
            "changed_at": row.get("changed_at"),
            "changed_by": row.get("changed_by") or "",
            "received_at": row.get("received_at") or utcnow(),
            "status": "待处理",
            "retry_count": 0,
            "error": None,
            "source_event_id": source_event_id or None,
            "event_type": row["event_type"],
            "action": row["action"],
        }
        self.queue.append(item)
        return int(item["id"]), True

    def list_queue(self, statuses: Sequence[str]) -> List[Dict[str, Any]]:
        wanted = set(statuses)
        return [dict(row) for row in self.queue if row["status"] in wanted]

    def mark_queue(self, queue_id: int, status: str, error: Optional[str] = None, retry: bool = False) -> None:
        for row in self.queue:
            if int(row["id"]) == int(queue_id):
                row["status"] = status
                row["error"] = error
                if retry:
                    row["retry_count"] = int(row.get("retry_count") or 0) + 1
                return

    def upsert_field_meta(
        self,
        table_key: str,
        version: int,
        fields_meta: List[Dict[str, Any]],
        source: str,
        status: str,
    ) -> None:
        now = utcnow()
        self.meta[(table_key, int(version))] = {
            "table_key": table_key,
            "version": int(version),
            "fields_meta": _json_ready(fields_meta),
            "source": source,
            "status": status,
            "started_at": now,
            "ready_at": now if status in {"ready", "已就绪", "yaml_fallback"} else None,
        }

    def get_field_meta(self, table_key: str, version: Optional[int]) -> Optional[Dict[str, Any]]:
        if version is None:
            return None
        row = self.meta.get((table_key, int(version)))
        return dict(row) if row else None

    def get_setting(self, table_key: str) -> Optional[Dict[str, Any]]:
        row = self.settings.get(table_key)
        return dict(row) if row else None

    def list_settings(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.settings.values()]

    def upsert_setting(
        self,
        table_key: str,
        lock_condition: Dict[str, Any],
        update_rule: Dict[str, Any],
        whitelist: List[Any],
        updated_by: str,
        writeback_enabled: Optional[bool] = None,
        lock_editors: Optional[List[Any]] = None,
    ) -> None:
        current = self.settings.get(table_key) or {}
        if writeback_enabled is None:
            writeback_enabled = bool(current.get("writeback_enabled"))
        if lock_editors is None:
            lock_editors = list(current.get("lock_editors") or [])
        self.settings[table_key] = {
            "table_key": table_key,
            "lock_condition": _json_ready(lock_condition),
            "update_rule": _json_ready(update_rule),
            "whitelist": _json_ready(whitelist),
            "lock_editors": _json_ready(lock_editors),
            "writeback_enabled": bool(writeback_enabled),
            "updated_at": utcnow(),
            "updated_by": updated_by,
        }

    def get_protected_table(self, table_key: str) -> Optional[Dict[str, Any]]:
        row = self.protected.get(table_key)
        return dict(row) if row else None

    def get_protected_table_by_id(self, table_id: str) -> Optional[Dict[str, Any]]:
        for row in self.protected.values():
            if row["table_id"] == table_id:
                return dict(row)
        return None

    def list_protected_tables(self) -> List[Dict[str, Any]]:
        return [dict(row) for row in self.protected.values()]

    def insert_protected_table(self, row: Dict[str, Any]) -> None:
        if self.get_protected_table(row["table_key"]) is not None or self.get_protected_table_by_id(row["table_id"]) is not None:
            raise ValueError("表已存在")
        self.protected[row["table_key"]] = {
            "table_key": row["table_key"],
            "name": row["name"],
            "table_id": row["table_id"],
            "app_token": row.get("app_token") or "",
            "source": row.get("source") or "ui",
            "updated_at": utcnow(),
            "updated_by": row.get("updated_by") or "",
        }

    def insert_audit(self, row: Dict[str, Any]) -> int:
        item = {
            "id": self._next(),
            "table_key": row["table_key"],
            "record_id": row["record_id"],
            "new_record_id": row.get("new_record_id"),
            "predecessor_record_id": row.get("predecessor_record_id"),
            "target_snapshot_id": row.get("target_snapshot_id"),
            "operator_name": row.get("operator_name") or "",
            "operated_at": row.get("operated_at") or utcnow(),
            "operation_type": row["operation_type"],
            "diff": _json_ready(row.get("diff") or {}),
            "status": row["status"],
            "unwritable_fields": _json_ready(row.get("unwritable_fields") or []),
            "error": row.get("error"),
        }
        self.audits.append(item)
        return int(item["id"])

    def update_audit(self, audit_id: int, **changes: Any) -> None:
        for row in self.audits:
            if int(row["id"]) == int(audit_id):
                for key, value in changes.items():
                    row[key] = _json_ready(value) if isinstance(value, (dict, list)) else value
                return

    def list_audits(self, limit: int = 200) -> List[Dict[str, Any]]:
        rows = [dict(row) for row in self.audits]
        rows.sort(key=lambda item: item["operated_at"], reverse=True)
        return rows[:limit]

    def get_user_name_cache(self, open_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        return {open_id: dict(self.names[open_id]) for open_id in open_ids if open_id in self.names}

    def save_user_names(self, found: Dict[str, str], missing: Sequence[str]) -> None:
        now = utcnow()
        for open_id, name in found.items():
            self.names[open_id] = {"open_id": open_id, "name": name, "updated_at": now}
        for open_id in missing:
            self.names[open_id] = {"open_id": open_id, "name": "", "updated_at": now}

    def open_ids_named(self, needle: str) -> List[str]:
        text = needle.casefold()
        if not text:
            return []
        return [
            open_id
            for open_id, row in self.names.items()
            if text in str(row.get("name") or "").casefold()
        ]

    def distinct_open_ids(
        self,
        table_key: str = "",
        record_id: str = "",
        changed_from: Optional[datetime] = None,
        changed_to: Optional[datetime] = None,
        limit: int = 200,
    ) -> List[str]:
        found: List[str] = []
        seen = set()
        for row in self.snapshots:
            if table_key and row["table_key"] != table_key:
                continue
            if record_id and row["record_id"] != record_id:
                continue
            changed_at = row["changed_at"]
            if changed_from is not None and changed_at < changed_from:
                continue
            if changed_to is not None and changed_at > changed_to:
                continue
            value = str(row.get("changed_by") or "")
            if not value.startswith("ou_") or value in seen:
                continue
            seen.add(value)
            found.append(value)
            if len(found) >= limit:
                break
        return found

    def count_users(self) -> int:
        return len(self.users)

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        for row in self.users:
            if row["username"] == username:
                return dict(row)
        return None

    def create_user(self, username: str, password_hash: str, role: str) -> int:
        if self.get_user(username) is not None:
            raise ValueError(f"User already exists: {username}")
        item = {
            "id": self._next(),
            "username": username,
            "password_hash": password_hash,
            "role": role,
            "created_at": utcnow(),
        }
        self.users.append(item)
        return int(item["id"])


class PostgresStore:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _connect(self):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(self.dsn, row_factory=dict_row)

    def migrate(self) -> None:
        script = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self._connect() as conn:
            for statement in split_sql(script):
                conn.execute(statement)
            conn.commit()

    def has_snapshot(self, table_key: str, source_event_id: str, record_id: str) -> bool:
        if not source_event_id:
            return False
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT id FROM snapshot_event
                WHERE table_key = %s AND record_id = %s AND source_event_id = %s
                LIMIT 1
                """,
                (table_key, record_id, source_event_id),
            ).fetchone()
        return row is not None

    def append_snapshot_and_latest(self, row: Dict[str, Any], advance_latest: bool = True) -> tuple[int, bool]:
        from psycopg.types.json import Json

        source_event_id = str(row.get("source_event_id") or "") or None
        now = utcnow()
        with self._connect() as conn:
            if source_event_id:
                existing = conn.execute(
                    """
                    SELECT id FROM snapshot_event
                    WHERE source_event_id = %s AND record_id = %s
                    LIMIT 1
                    """,
                    (source_event_id, row["record_id"]),
                ).fetchone()
                if existing:
                    conn.rollback()
                    return int(existing["id"]), False
            inserted = conn.execute(
                """
                INSERT INTO snapshot_event (
                    table_key, record_id, raw_payload, fields, changed_at, changed_by,
                    record_status, event_type, field_meta_version, source, feishu_deleted,
                    predecessor_record_id, received_at, written_at, source_event_id
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s
                )
                RETURNING id
                """,
                (
                    row["table_key"],
                    row["record_id"],
                    Json(_json_ready(row.get("raw_payload") or {})),
                    Json(_json_ready(row.get("fields") or {})),
                    row["changed_at"],
                    row.get("changed_by") or "",
                    row["record_status"],
                    row["event_type"],
                    row.get("field_meta_version"),
                    row["source"],
                    bool(row.get("feishu_deleted")),
                    row.get("predecessor_record_id") or None,
                    row.get("received_at") or now,
                    row.get("written_at") or now,
                    source_event_id,
                ),
            ).fetchone()
            snapshot_id = int(inserted["id"])
            if advance_latest:
                conn.execute(
                """
                INSERT INTO record_latest (
                    table_key, record_id, latest_snapshot_id, latest_changed_at, latest_fields,
                    feishu_deleted, record_status, predecessor_record_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (table_key, record_id) DO UPDATE SET
                    latest_snapshot_id = EXCLUDED.latest_snapshot_id,
                    latest_changed_at = EXCLUDED.latest_changed_at,
                    latest_fields = EXCLUDED.latest_fields,
                    feishu_deleted = EXCLUDED.feishu_deleted,
                    record_status = EXCLUDED.record_status,
                    predecessor_record_id = EXCLUDED.predecessor_record_id
                """,
                (
                    row["table_key"],
                    row["record_id"],
                    snapshot_id,
                    row["changed_at"],
                    Json(_json_ready(row.get("fields") or {})),
                    bool(row.get("feishu_deleted")),
                    row["record_status"],
                    row.get("predecessor_record_id") or None,
                ),
                )
            conn.commit()
        return snapshot_id, True

    def get_snapshot(self, snapshot_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM snapshot_event WHERE id = %s",
                (int(snapshot_id),),
            ).fetchone()
        return dict(row) if row else None

    def get_latest(self, table_key: str, record_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM record_latest
                WHERE table_key = %s AND record_id = %s
                """,
                (table_key, record_id),
            ).fetchone()
        return dict(row) if row else None

    def set_latest_status(self, table_key: str, record_id: str, record_status: str) -> Optional[str]:
        with self._connect() as conn:
            current = conn.execute(
                """
                SELECT record_status FROM record_latest
                WHERE table_key = %s AND record_id = %s
                """,
                (table_key, record_id),
            ).fetchone()
            if current is None:
                conn.rollback()
                return None
            previous = current["record_status"]
            conn.execute(
                """
                UPDATE record_latest SET record_status = %s
                WHERE table_key = %s AND record_id = %s
                """,
                (record_status, table_key, record_id),
            )
            conn.commit()
        return previous

    def set_restore_basis(self, table_key: str, record_id: str, snapshot_id: Optional[int]) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE record_latest
                SET restore_basis_id = %s
                WHERE table_key = %s AND record_id = %s
                """,
                (None if snapshot_id is None else int(snapshot_id), table_key, record_id),
            )
            conn.commit()

    def set_manual_locked(self, table_key: str, record_id: str, locked: bool) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE record_latest
                SET manual_locked = %s
                WHERE table_key = %s AND record_id = %s
                """,
                (bool(locked), table_key, record_id),
            )
            conn.commit()

    def repair_manual_locks(self) -> int:
        with self._connect() as conn:
            updated = conn.execute(
                """
                UPDATE record_latest AS rl
                SET manual_locked = true
                WHERE rl.manual_locked = false
                  AND rl.record_status IN ('锁定', '管理员修改')
                  AND EXISTS (
                    SELECT 1
                    FROM snapshot_event AS lock_row
                    WHERE lock_row.table_key = rl.table_key
                      AND lock_row.record_id = rl.record_id
                      AND lock_row.event_type = '手动锁定'
                      AND NOT EXISTS (
                        SELECT 1
                        FROM snapshot_event AS newer_lock
                        WHERE newer_lock.table_key = lock_row.table_key
                          AND newer_lock.record_id = lock_row.record_id
                          AND newer_lock.event_type = '手动锁定'
                          AND (newer_lock.changed_at, newer_lock.id) > (lock_row.changed_at, lock_row.id)
                      )
                      AND NOT EXISTS (
                        SELECT 1
                        FROM snapshot_event AS later
                        WHERE later.table_key = lock_row.table_key
                          AND later.record_id = lock_row.record_id
                          AND (later.changed_at, later.id) > (lock_row.changed_at, lock_row.id)
                          AND (
                            later.event_type = '手动解锁'
                            OR (
                              later.event_type IN ('更新', '新增')
                              AND later.record_status = '正常'
                            )
                          )
                      )
                  )
                """
            )
            conn.commit()
        return int(updated.rowcount or 0)

    def list_manual_locks(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT table_key, record_id, record_status, latest_changed_at
                FROM record_latest
                WHERE manual_locked = true
                ORDER BY latest_changed_at DESC, record_id DESC
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def find_restore_basis(self, table_key: str, record_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM snapshot_event
                WHERE table_key = %s AND record_id = %s
                  AND record_status IN ('锁定', '管理员修改')
                  AND event_type NOT IN ('恢复', '非法更改')
                ORDER BY changed_at DESC, id DESC
                LIMIT 1
                """,
                (table_key, record_id),
            ).fetchone()
        return dict(row) if row else None

    def search_snapshots(
        self,
        table_key: str = "",
        record_id: str = "",
        changed_by: str = "",
        changed_from: Optional[datetime] = None,
        changed_to: Optional[datetime] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        clauses = ["TRUE"]
        params: List[Any] = []
        if table_key:
            clauses.append("table_key = %s")
            params.append(table_key)
        if record_id:
            clauses.append("record_id = %s")
            params.append(record_id)
        if changed_by:
            clauses.append(
                "(changed_by ILIKE %s OR changed_by IN (SELECT open_id FROM user_name_cache WHERE name ILIKE %s))"
            )
            params.extend([f"%{changed_by}%", f"%{changed_by}%"])
        if changed_from is not None:
            clauses.append("changed_at >= %s")
            params.append(changed_from)
        if changed_to is not None:
            clauses.append("changed_at <= %s")
            params.append(changed_to)
        params.append(int(limit))
        sql = f"""
            SELECT * FROM snapshot_event
            WHERE {' AND '.join(clauses)}
            ORDER BY changed_at DESC
            LIMIT %s
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def snapshots_touching(self, table_key: str, record_ids: Iterable[str]) -> List[Dict[str, Any]]:
        wanted = [item for item in record_ids if item]
        if not wanted:
            return []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM snapshot_event
                WHERE table_key = %s
                  AND (record_id = ANY(%s) OR predecessor_record_id = ANY(%s))
                ORDER BY changed_at ASC, id ASC
                """,
                (table_key, wanted, wanted),
            ).fetchall()
        return [dict(row) for row in rows]

    def enqueue(self, row: Dict[str, Any]) -> tuple[int, bool]:
        from psycopg.types.json import Json

        source_event_id = str(row.get("source_event_id") or "") or None
        with self._connect() as conn:
            if source_event_id:
                existing = conn.execute(
                    """
                    SELECT id FROM snapshot_parse_queue
                    WHERE source_event_id = %s AND record_id = %s AND status IN ('待处理', '失败')
                    LIMIT 1
                    """,
                    (source_event_id, row["record_id"]),
                ).fetchone()
                if existing:
                    conn.rollback()
                    return int(existing["id"]), False
            inserted = conn.execute(
                """
                INSERT INTO snapshot_parse_queue (
                    table_key, record_id, raw_payload, changed_at, changed_by, received_at,
                    status, retry_count, error, source_event_id, event_type, action
                ) VALUES (%s, %s, %s, %s, %s, %s, '待处理', 0, NULL, %s, %s, %s)
                RETURNING id
                """,
                (
                    row["table_key"],
                    row["record_id"],
                    Json(_json_ready(row.get("raw_payload") or {})),
                    row.get("changed_at"),
                    row.get("changed_by") or "",
                    row.get("received_at") or utcnow(),
                    source_event_id,
                    row["event_type"],
                    row["action"],
                ),
            ).fetchone()
            conn.commit()
        return int(inserted["id"]), True

    def list_queue(self, statuses: Sequence[str]) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM snapshot_parse_queue
                WHERE status = ANY(%s)
                ORDER BY id ASC
                """,
                (list(statuses),),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_queue(self, queue_id: int, status: str, error: Optional[str] = None, retry: bool = False) -> None:
        with self._connect() as conn:
            if retry:
                conn.execute(
                    """
                    UPDATE snapshot_parse_queue
                    SET status = %s, error = %s, retry_count = retry_count + 1
                    WHERE id = %s
                    """,
                    (status, error, int(queue_id)),
                )
            else:
                conn.execute(
                    """
                    UPDATE snapshot_parse_queue
                    SET status = %s, error = %s
                    WHERE id = %s
                    """,
                    (status, error, int(queue_id)),
                )
            conn.commit()

    def upsert_field_meta(
        self,
        table_key: str,
        version: int,
        fields_meta: List[Dict[str, Any]],
        source: str,
        status: str,
    ) -> None:
        from psycopg.types.json import Json

        now = utcnow()
        ready_at = now if status in {"ready", "已就绪", "yaml_fallback"} else None
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO field_meta_version (
                    table_key, version, fields_meta, source, status, started_at, ready_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (table_key, version) DO UPDATE SET
                    fields_meta = EXCLUDED.fields_meta,
                    source = EXCLUDED.source,
                    status = EXCLUDED.status,
                    ready_at = EXCLUDED.ready_at
                """,
                (table_key, int(version), Json(_json_ready(fields_meta)), source, status, now, ready_at),
            )
            conn.commit()

    def get_field_meta(self, table_key: str, version: Optional[int]) -> Optional[Dict[str, Any]]:
        if version is None:
            return None
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM field_meta_version
                WHERE table_key = %s AND version = %s
                """,
                (table_key, int(version)),
            ).fetchone()
        return dict(row) if row else None

    def get_setting(self, table_key: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM protection_setting WHERE table_key = %s",
                (table_key,),
            ).fetchone()
        return dict(row) if row else None

    def list_settings(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM protection_setting ORDER BY table_key"
            ).fetchall()
        return [dict(row) for row in rows]

    def upsert_setting(
        self,
        table_key: str,
        lock_condition: Dict[str, Any],
        update_rule: Dict[str, Any],
        whitelist: List[Any],
        updated_by: str,
        writeback_enabled: Optional[bool] = None,
        lock_editors: Optional[List[Any]] = None,
    ) -> None:
        from psycopg.types.json import Json

        if writeback_enabled is None or lock_editors is None:
            current = self.get_setting(table_key) or {}
            if writeback_enabled is None:
                writeback_enabled = bool(current.get("writeback_enabled"))
            if lock_editors is None:
                lock_editors = list(current.get("lock_editors") or [])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO protection_setting (
                    table_key, lock_condition, update_rule, whitelist, lock_editors, writeback_enabled, updated_at, updated_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (table_key) DO UPDATE SET
                    lock_condition = EXCLUDED.lock_condition,
                    update_rule = EXCLUDED.update_rule,
                    whitelist = EXCLUDED.whitelist,
                    lock_editors = EXCLUDED.lock_editors,
                    writeback_enabled = EXCLUDED.writeback_enabled,
                    updated_at = EXCLUDED.updated_at,
                    updated_by = EXCLUDED.updated_by
                """,
                (
                    table_key,
                    Json(_json_ready(lock_condition)),
                    Json(_json_ready(update_rule)),
                    Json(_json_ready(whitelist)),
                    Json(_json_ready(lock_editors)),
                    bool(writeback_enabled),
                    utcnow(),
                    updated_by,
                ),
            )
            conn.commit()

    def get_protected_table(self, table_key: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM protected_table WHERE table_key = %s",
                (table_key,),
            ).fetchone()
        return dict(row) if row else None

    def get_protected_table_by_id(self, table_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM protected_table WHERE table_id = %s",
                (table_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_protected_tables(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM protected_table ORDER BY table_key").fetchall()
        return [dict(row) for row in rows]

    def insert_protected_table(self, row: Dict[str, Any]) -> None:
        if self.get_protected_table(row["table_key"]) is not None or self.get_protected_table_by_id(row["table_id"]) is not None:
            raise ValueError("表已存在")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO protected_table (
                    table_key, name, table_id, app_token, source, updated_at, updated_by
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    row["table_key"],
                    row["name"],
                    row["table_id"],
                    row.get("app_token") or "",
                    row.get("source") or "ui",
                    utcnow(),
                    row.get("updated_by") or "",
                ),
            )
            conn.commit()

    def insert_audit(self, row: Dict[str, Any]) -> int:
        from psycopg.types.json import Json

        with self._connect() as conn:
            inserted = conn.execute(
                """
                INSERT INTO rollback_audit (
                    table_key, record_id, new_record_id, predecessor_record_id, target_snapshot_id,
                    operator_name, operated_at, operation_type, diff, status, unwritable_fields, error
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    row["table_key"],
                    row["record_id"],
                    row.get("new_record_id"),
                    row.get("predecessor_record_id"),
                    row.get("target_snapshot_id"),
                    row.get("operator_name") or "",
                    row.get("operated_at") or utcnow(),
                    row["operation_type"],
                    Json(_json_ready(row.get("diff") or {})),
                    row["status"],
                    Json(_json_ready(row.get("unwritable_fields") or [])),
                    row.get("error"),
                ),
            ).fetchone()
            conn.commit()
        return int(inserted["id"])

    def update_audit(self, audit_id: int, **changes: Any) -> None:
        from psycopg.types.json import Json

        allowed = {
            "new_record_id",
            "predecessor_record_id",
            "status",
            "diff",
            "unwritable_fields",
            "error",
            "target_snapshot_id",
        }
        sets = []
        params: List[Any] = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            sets.append(f"{key} = %s")
            if key in {"diff", "unwritable_fields"}:
                params.append(Json(_json_ready(value)))
            else:
                params.append(value)
        if not sets:
            return
        params.append(int(audit_id))
        with self._connect() as conn:
            conn.execute(
                f"UPDATE rollback_audit SET {', '.join(sets)} WHERE id = %s",
                params,
            )
            conn.commit()

    def list_audits(self, limit: int = 200) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rollback_audit
                ORDER BY operated_at DESC
                LIMIT %s
                """,
                (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_user_name_cache(self, open_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        wanted = [open_id for open_id in open_ids if open_id]
        if not wanted:
            return {}
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT open_id, name, updated_at FROM user_name_cache WHERE open_id = ANY(%s)",
                (wanted,),
            ).fetchall()
        return {row["open_id"]: dict(row) for row in rows}

    def save_user_names(self, found: Dict[str, str], missing: Sequence[str]) -> None:
        now = utcnow()
        rows = [(open_id, name, now) for open_id, name in found.items()]
        rows.extend((open_id, "", now) for open_id in missing)
        if not rows:
            return
        with self._connect() as conn:
            for open_id, name, updated_at in rows:
                conn.execute(
                    """
                    INSERT INTO user_name_cache (open_id, name, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (open_id) DO UPDATE SET name = EXCLUDED.name, updated_at = EXCLUDED.updated_at
                    """,
                    (open_id, name, updated_at),
                )
            conn.commit()

    def distinct_open_ids(
        self,
        table_key: str = "",
        record_id: str = "",
        changed_from: Optional[datetime] = None,
        changed_to: Optional[datetime] = None,
        limit: int = 200,
    ) -> List[str]:
        clauses = ["changed_by LIKE 'ou_%'"]
        params: List[Any] = []
        if table_key:
            clauses.append("table_key = %s")
            params.append(table_key)
        if record_id:
            clauses.append("record_id = %s")
            params.append(record_id)
        if changed_from is not None:
            clauses.append("changed_at >= %s")
            params.append(changed_from)
        if changed_to is not None:
            clauses.append("changed_at <= %s")
            params.append(changed_to)
        params.append(int(limit))
        sql = f"""
            SELECT DISTINCT changed_by FROM snapshot_event
            WHERE {' AND '.join(clauses)}
            LIMIT %s
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [row["changed_by"] for row in rows]

    def count_users(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT count(*) AS count FROM app_user").fetchone()
        return int(row["count"])

    def get_user(self, username: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM app_user WHERE username = %s",
                (username,),
            ).fetchone()
        return dict(row) if row else None

    def create_user(self, username: str, password_hash: str, role: str) -> int:
        with self._connect() as conn:
            inserted = conn.execute(
                """
                INSERT INTO app_user (username, password_hash, role, created_at)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (username, password_hash, role, utcnow()),
            ).fetchone()
            conn.commit()
        return int(inserted["id"])
