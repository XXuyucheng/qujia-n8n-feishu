from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from auth import hash_password
from config_loader import AppConfig, TableRef
from feishu_write import FeishuWriteError
from listener_routes import write_bypass_route
from ingest import (
    EVENT_TYPES,
    changed_field_ids,
    extract_actions,
    field_name_index,
    lock_matches,
    queue_payload,
    record_status_for,
    records_for_parse,
    should_skip_snapshot,
)
from parser_client import ParserError
from people import label_people
from restore import build_write_plan, preview_restore, raw_fields_from_payload

MAX_QUEUE_RETRIES = 20


class RestoreError(RuntimeError):
    def __init__(self, message: str, preview: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.preview = preview


class MetaUpdating(RuntimeError):
    """字段元数据正在更新，调用方应把原始事件留在队列里。"""


def seed_settings(store: Any, config: AppConfig) -> None:
    for table in config.tables.values():
        enabled = table.key != "invoice_applications"
        baseline = table.baseline_lock or {}
        lock: Dict[str, Any] = {}
        if baseline.get("field_name") and baseline.get("equals_name"):
            lock = {"field_name": baseline["field_name"], "equals": baseline["equals_name"]}
        current = store.get_setting(table.key)
        if current is None:
            store.upsert_setting(table.key, lock, {"ignore_field_names": []}, [], "seed", writeback_enabled=enabled)
            continue
        if enabled and current.get("updated_by") == "seed" and not current.get("writeback_enabled"):
            store.upsert_setting(
                table.key,
                current.get("lock_condition") or {},
                current.get("update_rule") or {"ignore_field_names": []},
                list(current.get("whitelist") or []),
                "seed",
                writeback_enabled=True,
            )


def seed_protected_tables(store: Any, config: AppConfig) -> None:
    for table in config.tables.values():
        if store.get_protected_table(table.key) is not None or store.get_protected_table_by_id(table.table_id) is not None:
            continue
        store.insert_protected_table(
            {
                "table_key": table.key,
                "name": table.name,
                "table_id": table.table_id,
                "app_token": table.app_token,
                "source": "config",
                "updated_by": "seed",
            }
        )


def merge_config(base: AppConfig, rows: List[Dict[str, Any]]) -> AppConfig:
    tables = dict(base.tables)
    for row in rows:
        previous = tables.get(row["table_key"])
        tables[row["table_key"]] = TableRef(
            key=row["table_key"],
            name=str(row.get("name") or row["table_key"]),
            table_id=str(row.get("table_id") or ""),
            app_token=str(row.get("app_token") or ""),
            baseline_lock=dict(previous.baseline_lock) if previous else {},
        )
    return AppConfig(tables=tables)


TABLE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,40}$")


def add_protected_table(
    store: Any,
    name: str,
    table_key: str,
    table_id: str,
    app_token: str,
    operator: str,
    listener_path: Optional[Path] = None,
) -> Dict[str, str]:
    key = table_key.strip()
    tid = table_id.strip()
    title = name.strip() or key
    if not TABLE_KEY.match(key):
        raise RestoreError("表键只能使用小写字母、数字和下划线，并以字母开头")
    if not tid:
        raise RestoreError("缺少 table_id")
    if store.get_protected_table(key) is not None or store.get_protected_table_by_id(tid) is not None:
        raise RestoreError("这张表已经在保护列表里")
    store.insert_protected_table(
        {
            "table_key": key,
            "name": title,
            "table_id": tid,
            "app_token": app_token.strip(),
            "source": "ui",
            "updated_by": operator,
        }
    )
    if store.get_setting(key) is None:
        store.upsert_setting(key, {}, {"ignore_field_names": []}, [], operator, writeback_enabled=True)
    route = "missing"
    if listener_path is not None:
        route = write_bypass_route(listener_path, key, tid, app_token.strip())
    return {"table_key": key, "route": route}


def bootstrap_admin(store: Any, username: str, password: str) -> None:
    if store.count_users() > 0 or not username or not password:
        return
    store.create_user(username, hash_password(password), "admin")


def _ignore_names(setting: Optional[Dict[str, Any]]) -> List[str]:
    rule = (setting or {}).get("update_rule") or {}
    return [str(item) for item in (rule.get("ignore_field_names") or []) if str(item).strip()]


def _lock_condition(setting: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    value = (setting or {}).get("lock_condition") or {}
    return value if isinstance(value, dict) else {}


def _ready_fields(parser: Any, table_key: str) -> Dict[str, Any]:
    try:
        return parser.ready_meta(table_key)
    except Exception as exc:
        if isinstance(exc, ParserError):
            return {"version": None, "status": "", "source": "", "fields": []}
        raise ParserError(str(exc)) from exc


def _enqueue(store: Any, table_key: str, action: Dict[str, Any]) -> str:
    _, created = store.enqueue(
        {
            "table_key": table_key,
            "record_id": action["record_id"],
            "raw_payload": queue_payload(action),
            "changed_at": action["changed_at"],
            "changed_by": action["changed_by"],
            "source_event_id": action["source_event_id"],
            "event_type": EVENT_TYPES[action["action"]],
            "action": action["action"],
        }
    )
    return "queued" if created else "duplicate"


def _listed(setting: Optional[Dict[str, Any]], key: str) -> set[str]:
    raw = (setting or {}).get(key) or []
    if isinstance(raw, str):
        raw = [raw]
    return {str(item).strip() for item in raw if str(item).strip()}


def _whitelist(setting: Optional[Dict[str, Any]]) -> set[str]:
    return _listed(setting, "whitelist")


def _editor_allowed(store: Any, setting: Optional[Dict[str, Any]], changed_by: str, feishu: Any = None) -> bool:
    allowed = _listed(setting, "lock_editors")
    who = str(changed_by or "").strip()
    if not allowed or not who:
        return False
    if who in allowed:
        return True
    if not who.startswith("ou_"):
        return False
    labels = label_people(store, feishu, [who])
    name = str(labels.get(who) or "").strip()
    return bool(name) and name != who and name in allowed


BASIS_STATUSES = {"锁定", "管理员修改"}


def _load_basis(store: Any, previous: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not previous:
        return None
    basis_id = previous.get("restore_basis_id")
    if basis_id:
        return store.get_snapshot(int(basis_id))
    if previous.get("record_status") not in BASIS_STATUSES:
        return None
    if hasattr(store, "find_restore_basis"):
        return store.find_restore_basis(previous["table_key"], previous["record_id"])
    return None


def _remember_basis(
    store: Any,
    table_key: str,
    record_id: str,
    kind: str,
    snapshot_id: Optional[int],
    written_status: str,
) -> None:
    if kind == "revert_edit" or snapshot_id is None:
        return
    if kind in {"keep", "admin"} and written_status in BASIS_STATUSES:
        store.set_restore_basis(table_key, record_id, snapshot_id)
        return
    if kind in {"keep", "admin", "revert_delete", "admin_delete"}:
        store.set_restore_basis(table_key, record_id, None)


def _same_value(left: Any, right: Any) -> bool:
    if left == right:
        return True
    return str(left if left is not None else "") == str(right if right is not None else "")


def _changed_names(action: Dict[str, Any], fields_meta: List[Dict[str, Any]]) -> List[str]:
    names = field_name_index(fields_meta)
    return [names.get(field_id, field_id) for field_id in changed_field_ids(action.get("before") or [], action.get("after") or [])]


def _write_snapshot(
    store: Any,
    table_key: str,
    action: Dict[str, Any],
    parsed_fields: Dict[str, Any],
    field_meta_version: Optional[int],
    lock_condition: Dict[str, Any],
    source: str = "事件",
    event_type: Optional[str] = None,
    advance_latest: bool = True,
    record_status: Optional[str] = None,
) -> tuple[str, Optional[int]]:
    now = datetime.now(timezone.utc)
    snapshot_id, created = store.append_snapshot_and_latest(
        {
            "table_key": table_key,
            "record_id": action["record_id"],
            "raw_payload": action["raw_payload"],
            "fields": parsed_fields,
            "changed_at": action["changed_at"],
            "changed_by": action["changed_by"],
            "record_status": record_status or record_status_for(action["action"], parsed_fields, lock_condition),
            "event_type": event_type or EVENT_TYPES[action["action"]],
            "field_meta_version": field_meta_version,
            "source": source,
            "feishu_deleted": action["action"] == "record_deleted",
            "predecessor_record_id": action.get("predecessor_record_id"),
            "received_at": now,
            "written_at": now,
            "source_event_id": action.get("source_event_id") or None,
        },
        advance_latest=advance_latest,
    )
    if not created:
        return "duplicate", None
    return "written", int(snapshot_id)


def _remember_meta(store: Any, table_key: str, meta: Dict[str, Any], parsed_version: Any) -> Optional[int]:
    fields = meta.get("fields") or []
    version = parsed_version if isinstance(parsed_version, int) else meta.get("version")
    if not isinstance(version, int):
        if not fields:
            return None
        version = 0
    store.upsert_field_meta(
        table_key,
        int(version),
        fields,
        str(meta.get("source") or ""),
        str(meta.get("status") or "ready"),
    )
    return int(version)


def _manually_locked(previous: Optional[Dict[str, Any]]) -> bool:
    return bool(previous and previous.get("manual_locked"))


def _lock_decision(
    store: Any,
    setting: Optional[Dict[str, Any]],
    action: Dict[str, Any],
    parsed_fields: Dict[str, Any],
    fields_meta: List[Dict[str, Any]],
    previous: Optional[Dict[str, Any]],
    feishu: Any = None,
) -> Dict[str, Any]:
    manual = _manually_locked(previous)
    if not manual and (not setting or not setting.get("writeback_enabled")):
        return {"kind": "keep"}
    basis = _load_basis(store, previous)
    if basis is None or basis.get("record_status") not in BASIS_STATUSES:
        if not manual:
            return {"kind": "keep"}
        if previous and previous.get("latest_snapshot_id"):
            basis = store.get_snapshot(int(previous["latest_snapshot_id"]))
        if basis is None:
            return {"kind": "keep"}
    editor = _editor_allowed(store, setting, str(action.get("changed_by") or ""), feishu)
    if action["action"] == "record_deleted":
        if editor:
            return {"kind": "admin_delete", "basis": basis}
        return {"kind": "revert_delete", "basis": basis}
    if editor:
        return {"kind": "admin", "basis": basis}
    changed = _changed_names(action, fields_meta)
    allowed = _whitelist(setting)
    disallowed = [name for name in changed if name not in allowed]
    if not disallowed:
        return {"kind": "keep", "basis": basis}
    basis_fields = basis.get("fields") or {}
    if all(_same_value(parsed_fields.get(name), basis_fields.get(name)) for name in disallowed):
        kept = [name for name in changed if name in allowed]
        if any(not _same_value(parsed_fields.get(name), basis_fields.get(name)) for name in kept):
            return {"kind": "keep", "basis": basis}
        return {"kind": "echo", "basis": basis}
    return {"kind": "revert_edit", "basis": basis}


def _revert_to_basis(
    store: Any,
    feishu: Any,
    config: Optional[AppConfig],
    table_key: str,
    basis: Dict[str, Any],
    action: Dict[str, Any],
    create: bool,
    manual: bool = False,
) -> None:
    table = config.by_key(table_key) if config is not None else None
    meta_row = store.get_field_meta(table_key, basis.get("field_meta_version"))
    raw_fields = raw_fields_from_payload(basis.get("raw_payload") or {}, prefer_before=bool(basis.get("feishu_deleted")))
    plan = build_write_plan(basis.get("fields") or {}, list((meta_row or {}).get("fields_meta") or []), raw_fields)
    fields = plan["writable"]
    error = ""
    if table is None or not table.app_token:
        error = "这张表没有配置 app_token，不能写回飞书"
    elif not fields:
        error = "没有可以写回的字段"
    audit_id = store.insert_audit(
        {
            "table_key": table_key,
            "record_id": action["record_id"],
            "target_snapshot_id": basis["id"],
            "operator_name": "自动锁定回写",
            "operation_type": "锁定回写",
            "diff": {"fields": fields, "skipped": plan["skipped"]},
            "status": "失败" if error else "进行中",
            "unwritable_fields": plan["skipped"],
            "error": error or None,
        }
    )
    if error or feishu is None or table is None:
        if not error and feishu is None:
            store.update_audit(audit_id, status="失败", error="飞书客户端未配置")
        return
    try:
        if create:
            new_id = feishu.create_record(table.app_token, table.table_id, fields)
            _append_restored_snapshot(
                store,
                table_key,
                new_id,
                basis,
                fields,
                predecessor=action["record_id"],
                manual=manual,
            )
            store.update_audit(
                audit_id,
                status="成功",
                new_record_id=new_id,
                predecessor_record_id=action["record_id"],
            )
        else:
            feishu.update_record(table.app_token, table.table_id, action["record_id"], fields)
            _append_restored_snapshot(store, table_key, action["record_id"], basis, fields, manual=manual)
            store.update_audit(audit_id, status="成功")
    except Exception as exc:
        store.update_audit(audit_id, status="失败", error=str(exc))


def _append_restored_snapshot(
    store: Any,
    table_key: str,
    record_id: str,
    basis: Dict[str, Any],
    fields: Dict[str, Any],
    predecessor: Optional[str] = None,
    manual: bool = False,
) -> None:
    now = datetime.now(timezone.utc)
    store.append_snapshot_and_latest(
        {
            "table_key": table_key,
            "record_id": record_id,
            "raw_payload": {"restored_from": basis["id"], "written_fields": fields},
            "fields": basis.get("fields") or {},
            "changed_at": now,
            "changed_by": "自动锁定回写",
            "record_status": "锁定",
            "event_type": "恢复",
            "field_meta_version": basis.get("field_meta_version"),
            "source": "事件",
            "feishu_deleted": False,
            "predecessor_record_id": predecessor,
            "received_at": now,
            "written_at": now,
            "source_event_id": None,
        }
    )
    store.set_restore_basis(table_key, record_id, basis["id"])
    if manual:
        store.set_manual_locked(table_key, record_id, True)


def finalize_action(
    store: Any,
    parser: Any,
    table_key: str,
    action: Dict[str, Any],
    config: Optional[AppConfig] = None,
    feishu: Any = None,
) -> str:
    setting = store.get_setting(table_key)
    meta = _ready_fields(parser, table_key)
    parsed = parser.parse(table_key, records_for_parse(action))
    if parsed.get("meta_status") == "updating":
        raise MetaUpdating(table_key)
    if should_skip_snapshot(
        action["action"],
        action["before"],
        action["after"],
        _ignore_names(setting),
        meta.get("fields") or [],
    ):
        return "skipped"
    version = _remember_meta(store, table_key, meta, parsed.get("field_meta_version"))
    parsed_fields = parsed.get("object") or {}
    previous = store.get_latest(table_key, action["record_id"])
    manual = _manually_locked(previous)
    decision = _lock_decision(store, setting, action, parsed_fields, meta.get("fields") or [], previous, feishu)
    if decision["kind"] == "echo":
        return "skipped"
    lock = _lock_condition(setting)
    status_override = None
    event_override = None
    advance = True
    if decision["kind"] == "admin":
        status_override = "管理员修改"
    elif decision["kind"] == "admin_delete":
        status_override = "管理员删除"
    elif decision["kind"] == "revert_edit":
        event_override = "非法更改"
        computed = record_status_for(action["action"], parsed_fields, lock)
        status_override = "正常" if computed in BASIS_STATUSES else computed
        advance = False
    elif manual and decision["kind"] == "keep" and action["action"] != "record_deleted":
        computed = record_status_for(action["action"], parsed_fields, lock)
        if computed not in BASIS_STATUSES:
            status_override = "锁定"
    outcome, snapshot_id = _write_snapshot(
        store,
        table_key,
        action,
        parsed_fields,
        version,
        lock,
        event_type=event_override,
        advance_latest=advance,
        record_status=status_override,
    )
    if outcome != "written":
        return outcome
    written_status = status_override or record_status_for(action["action"], parsed_fields, lock)
    _remember_basis(store, table_key, action["record_id"], decision["kind"], snapshot_id, written_status)
    if decision["kind"] in {"revert_edit", "revert_delete"}:
        _revert_to_basis(
            store,
            feishu,
            config,
            table_key,
            decision["basis"],
            action,
            create=decision["kind"] == "revert_delete",
            manual=manual,
        )
        if manual and decision["kind"] == "revert_delete":
            store.set_manual_locked(table_key, action["record_id"], False)
        return "reverted"
    if manual and decision["kind"] == "admin_delete":
        store.set_manual_locked(table_key, action["record_id"], False)
    return outcome


def ingest_action(
    store: Any,
    parser: Any,
    table_key: str,
    action: Dict[str, Any],
    config: Optional[AppConfig] = None,
    feishu: Any = None,
) -> str:
    if action.get("source_event_id") and store.has_snapshot(table_key, action["source_event_id"], action["record_id"]):
        return "duplicate"
    try:
        status = parser.table_status(table_key)
    except Exception as exc:
        if not isinstance(exc, ParserError):
            exc = ParserError(str(exc))
        _enqueue(store, table_key, action)
        return "queued"
    if status == "updating":
        return _enqueue(store, table_key, action)
    try:
        return finalize_action(store, parser, table_key, action, config, feishu)
    except MetaUpdating:
        return _enqueue(store, table_key, action)
    except ParserError:
        return _enqueue(store, table_key, action)


def handle_listener_event(
    store: Any,
    parser: Any,
    config: AppConfig,
    payload: Dict[str, Any],
    feishu: Any = None,
) -> Dict[str, int]:
    summary = {"accepted": 0, "written": 0, "queued": 0, "skipped": 0, "duplicate": 0, "reverted": 0}
    for action in extract_actions(payload):
        summary["accepted"] += 1
        table = config.by_id(action["table_id"])
        if table is None:
            summary["skipped"] += 1
            continue
        outcome = ingest_action(store, parser, table.key, action, config, feishu)
        summary[outcome] += 1
    return summary


def action_from_queue(item: Dict[str, Any]) -> Dict[str, Any]:
    payload = item.get("raw_payload") or {}
    return {
        "action": payload.get("action_name") or item.get("action"),
        "record_id": item["record_id"],
        "before": payload.get("before") or [],
        "after": payload.get("after") or [],
        "source_event_id": item.get("source_event_id") or "",
        "table_id": payload.get("table_id") or "",
        "changed_at": item.get("changed_at"),
        "changed_by": item.get("changed_by") or "",
        "raw_payload": payload.get("raw_payload") or {},
    }


def drain_once(store: Any, parser: Any, config: AppConfig, feishu: Any = None) -> Dict[str, int]:
    summary = {"written": 0, "skipped": 0, "duplicate": 0, "failed": 0, "waiting": 0, "reverted": 0}
    for item in store.list_queue(["待处理", "失败"]):
        if item.get("status") == "失败" and int(item.get("retry_count") or 0) >= MAX_QUEUE_RETRIES:
            continue
        table_key = item["table_key"]
        if config.by_key(table_key) is None:
            store.mark_queue(item["id"], "失败", "配置里没有这张表", retry=True)
            summary["failed"] += 1
            continue
        try:
            status = parser.table_status(table_key)
        except Exception as exc:
            store.mark_queue(item["id"], "失败", str(exc), retry=True)
            summary["failed"] += 1
            continue
        if status == "updating":
            summary["waiting"] += 1
            continue
        try:
            outcome = finalize_action(store, parser, table_key, action_from_queue(item), config, feishu)
        except MetaUpdating:
            summary["waiting"] += 1
            continue
        except Exception as exc:
            store.mark_queue(item["id"], "失败", str(exc), retry=True)
            summary["failed"] += 1
            continue
        store.mark_queue(item["id"], "已完成", None, retry=False)
        if outcome in summary:
            summary[outcome] += 1
        else:
            summary["skipped"] += 1
    return summary


def history(store: Any, table_key: str, record_id: str) -> List[Dict[str, Any]]:
    record_ids = {record_id}
    rows: List[Dict[str, Any]] = []
    while True:
        found = store.snapshots_touching(table_key, record_ids)
        expanded = set(record_ids)
        for row in found:
            if row.get("record_id"):
                expanded.add(row["record_id"])
            if row.get("predecessor_record_id"):
                expanded.add(row["predecessor_record_id"])
        rows = found
        if expanded == record_ids:
            return rows
        record_ids = expanded


def _audit_view(preview: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "mode": preview.get("mode"),
        "changes": preview.get("changes") or [],
        "skipped": preview.get("skipped") or [],
        "warnings": preview.get("warnings") or [],
        "error": preview.get("error"),
    }


def build_restore_preview(store: Any, feishu: Any, config: AppConfig, snapshot_id: int) -> Dict[str, Any]:
    snap = store.get_snapshot(int(snapshot_id))
    if snap is None:
        raise RestoreError("快照不存在")
    table = config.by_key(snap["table_key"])
    if table is None:
        raise RestoreError("配置里没有这张表")
    meta_row = store.get_field_meta(snap["table_key"], snap.get("field_meta_version"))
    fields_meta = list((meta_row or {}).get("fields_meta") or [])
    deleted = bool(snap.get("feishu_deleted") or snap.get("record_status") == "已删除")
    raw_fields = raw_fields_from_payload(snap.get("raw_payload") or {}, prefer_before=deleted)
    plan = build_write_plan(snap.get("fields") or {}, fields_meta, raw_fields)
    current_fields = None
    error = ""
    if not table.app_token:
        error = "这张表没有配置 app_token，不能写回飞书"
    elif not deleted:
        try:
            current = feishu.get_record_fields(
                table.app_token,
                table.table_id,
                snap["record_id"],
                list(plan["writable"].keys()),
            )
        except FeishuWriteError as exc:
            error = str(exc)
            current = None
        else:
            if current is None:
                deleted = True
            else:
                current_fields = current.get("fields") or {}
    preview = preview_restore(plan, current_fields, deleted)
    if error:
        preview["error"] = error
    elif not plan["writable"]:
        preview["error"] = "没有可以写回的字段"
    preview["snapshot"] = snap
    preview["table"] = table
    return preview


def confirm_restore(store: Any, feishu: Any, config: AppConfig, snapshot_id: int, operator: str) -> Dict[str, Any]:
    preview = build_restore_preview(store, feishu, config, snapshot_id)
    snap = preview["snapshot"]
    table = preview["table"]
    audit_id = store.insert_audit(
        {
            "table_key": snap["table_key"],
            "record_id": snap["record_id"],
            "target_snapshot_id": snap["id"],
            "operator_name": operator,
            "operation_type": "一键恢复",
            "diff": _audit_view(preview),
            "status": "进行中" if not preview.get("error") else "失败",
            "unwritable_fields": preview.get("skipped") or [],
            "error": preview.get("error"),
        }
    )
    if preview.get("error"):
        raise RestoreError(str(preview["error"]), preview)
    previous = store.set_latest_status(snap["table_key"], snap["record_id"], "恢复中")
    try:
        fields = preview["writable"]
        if preview["mode"] == "create":
            new_record_id = feishu.create_record(table.app_token, table.table_id, fields)
            predecessor = snap["record_id"]
            record_id = new_record_id
        else:
            feishu.update_record(table.app_token, table.table_id, snap["record_id"], fields)
            new_record_id = None
            predecessor = None
            record_id = snap["record_id"]
        setting = store.get_setting(snap["table_key"])
        held = _manually_locked(store.get_latest(snap["table_key"], snap["record_id"]))
        status = "锁定" if held or lock_matches(snap.get("fields") or {}, _lock_condition(setting)) else "正常"
        now = datetime.now(timezone.utc)
        restored_id, _created = store.append_snapshot_and_latest(
            {
                "table_key": snap["table_key"],
                "record_id": record_id,
                "raw_payload": {"restored_from": snap["id"], "written_fields": fields},
                "fields": snap.get("fields") or {},
                "changed_at": now,
                "changed_by": operator,
                "record_status": status,
                "event_type": "恢复",
                "field_meta_version": snap.get("field_meta_version"),
                "source": "一键恢复",
                "feishu_deleted": False,
                "predecessor_record_id": predecessor,
                "received_at": now,
                "written_at": now,
                "source_event_id": None,
            }
        )
        if held:
            store.set_manual_locked(snap["table_key"], record_id, True)
            store.set_restore_basis(snap["table_key"], record_id, int(restored_id))
            if preview["mode"] == "create":
                store.set_manual_locked(snap["table_key"], snap["record_id"], False)
                store.set_restore_basis(snap["table_key"], snap["record_id"], None)
        elif status == "锁定":
            store.set_restore_basis(snap["table_key"], record_id, snap["id"])
        else:
            store.set_restore_basis(snap["table_key"], record_id, None)
        if preview["mode"] == "create" and previous is not None:
            store.set_latest_status(snap["table_key"], snap["record_id"], previous)
        store.update_audit(
            audit_id,
            status="成功",
            new_record_id=new_record_id,
            predecessor_record_id=predecessor,
        )
    except Exception as exc:
        if previous is not None:
            store.set_latest_status(snap["table_key"], snap["record_id"], previous)
        store.update_audit(audit_id, status="失败", error=str(exc))
        raise RestoreError(str(exc), preview) from exc
    preview["audit_id"] = audit_id
    preview["new_record_id"] = new_record_id
    return preview


def manual_lock(store: Any, config: AppConfig, table_key: str, record_id: str, operator: str) -> int:
    if config.by_key(table_key) is None:
        raise RestoreError("配置里没有这张表")
    record_id = record_id.strip()
    if not record_id:
        raise RestoreError("缺少记录 id")
    latest = store.get_latest(table_key, record_id)
    fields: Dict[str, Any] = {}
    raw_payload: Dict[str, Any] = {}
    version = None
    feishu_deleted = False
    predecessor = None
    if latest is not None:
        fields = latest.get("latest_fields") or {}
        feishu_deleted = bool(latest.get("feishu_deleted"))
        predecessor = latest.get("predecessor_record_id")
        current = store.get_snapshot(latest["latest_snapshot_id"])
        if current is not None:
            raw_payload = current.get("raw_payload") or {}
            version = current.get("field_meta_version")
    now = datetime.now(timezone.utc)
    snapshot_id, _created = store.append_snapshot_and_latest(
        {
            "table_key": table_key,
            "record_id": record_id,
            "raw_payload": raw_payload,
            "fields": fields,
            "changed_at": now,
            "changed_by": operator,
            "record_status": "锁定",
            "event_type": "手动锁定",
            "field_meta_version": version,
            "source": "手动锁定",
            "feishu_deleted": feishu_deleted,
            "predecessor_record_id": predecessor,
            "received_at": now,
            "written_at": now,
            "source_event_id": None,
        }
    )
    store.set_restore_basis(table_key, record_id, snapshot_id)
    store.set_manual_locked(table_key, record_id, True)
    store.insert_audit(
        {
            "table_key": table_key,
            "record_id": record_id,
            "target_snapshot_id": snapshot_id,
            "operator_name": operator,
            "operation_type": "手动锁定",
            "diff": {"locked_snapshot_id": snapshot_id},
            "status": "成功",
            "unwritable_fields": [],
        }
    )
    return snapshot_id


def manual_unlock(store: Any, config: AppConfig, table_key: str, record_id: str, operator: str) -> int:
    if config.by_key(table_key) is None:
        raise RestoreError("配置里没有这张表")
    record_id = record_id.strip()
    if not record_id:
        raise RestoreError("缺少记录 id")
    if hasattr(store, "repair_manual_locks"):
        store.repair_manual_locks()
    latest = store.get_latest(table_key, record_id)
    if not _manually_locked(latest):
        raise RestoreError("这条记录没有手动锁定")
    fields = latest.get("latest_fields") or {}
    current = store.get_snapshot(latest["latest_snapshot_id"])
    now = datetime.now(timezone.utc)
    snapshot_id, _created = store.append_snapshot_and_latest(
        {
            "table_key": table_key,
            "record_id": record_id,
            "raw_payload": (current or {}).get("raw_payload") or {},
            "fields": fields,
            "changed_at": now,
            "changed_by": operator,
            "record_status": "正常",
            "event_type": "手动解锁",
            "field_meta_version": (current or {}).get("field_meta_version"),
            "source": "手动锁定",
            "feishu_deleted": bool(latest.get("feishu_deleted")),
            "predecessor_record_id": latest.get("predecessor_record_id"),
            "received_at": now,
            "written_at": now,
            "source_event_id": None,
        }
    )
    store.set_restore_basis(table_key, record_id, None)
    store.set_manual_locked(table_key, record_id, False)
    store.insert_audit(
        {
            "table_key": table_key,
            "record_id": record_id,
            "target_snapshot_id": snapshot_id,
            "operator_name": operator,
            "operation_type": "手动解锁",
            "diff": {"unlocked_snapshot_id": snapshot_id},
            "status": "成功",
            "unwritable_fields": [],
        }
    )
    return snapshot_id
