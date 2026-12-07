from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


EVENT_TYPES = {
    "record_added": "新增",
    "record_edited": "更新",
    "record_deleted": "删除",
}

ACTION_ALIASES = {
    "record_added": "record_added",
    "record_add": "record_added",
    "added": "record_added",
    "record_edited": "record_edited",
    "record_edit": "record_edited",
    "edited": "record_edited",
    "record_deleted": "record_deleted",
    "record_delete": "record_deleted",
    "deleted": "record_deleted",
}


def canonical_action(name: str) -> str:
    key = str(name or "").strip().casefold()
    if key in ACTION_ALIASES:
        return ACTION_ALIASES[key]
    if "delete" in key and "record" in key:
        return "record_deleted"
    if "add" in key and "record" in key:
        return "record_added"
    if "edit" in key and "record" in key:
        return "record_edited"
    return key


def coerce_time(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip()
        if not text:
            return None
        if text.isdigit():
            number = float(text)
        else:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=timezone.utc)
            return parsed
    if number > 10_000_000_000:
        number = number / 1000.0
    return datetime.fromtimestamp(number, timezone.utc)


def parse_changed_at(event: Dict[str, Any], raw_event: Dict[str, Any]) -> datetime:
    for candidate in (raw_event.get("update_time"), event.get("event_time")):
        parsed = coerce_time(candidate)
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc)


def changed_by_from(raw: Dict[str, Any]) -> str:
    event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    operator = event.get("operator_id") or event.get("operator") or {}
    if isinstance(operator, dict):
        user_id = operator.get("user_id")
        if isinstance(user_id, dict):
            user_id = user_id.get("user_id") or user_id.get("open_id") or ""
        for key in ("name", "en_name", "open_id", "union_id"):
            if operator.get(key):
                return str(operator[key])
        if user_id:
            return str(user_id)
        return ""
    return str(operator or "")


def extract_actions(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    raw = event.get("raw") if isinstance(event.get("raw"), dict) else event
    raw_event = raw.get("event") if isinstance(raw.get("event"), dict) else {}
    header = raw.get("header") if isinstance(raw.get("header"), dict) else {}
    event_id = str(event.get("event_id") or header.get("event_id") or "")
    resource = event.get("resource") if isinstance(event.get("resource"), dict) else {}
    table_id = str(raw_event.get("table_id") or resource.get("table_id") or "")
    changed_at = parse_changed_at(event, raw_event)
    changed_by = changed_by_from(raw)
    actions = raw_event.get("action_list") or []
    extracted: List[Dict[str, Any]] = []
    if not isinstance(actions, list):
        return extracted
    for action in actions:
        if not isinstance(action, dict):
            continue
        action_name = canonical_action(str(action.get("action") or action.get("type") or ""))
        if action_name not in EVENT_TYPES:
            continue
        record_id = str(action.get("record_id") or "")
        if not record_id:
            continue
        before = action.get("before_value") if isinstance(action.get("before_value"), list) else []
        after = action.get("after_value") if isinstance(action.get("after_value"), list) else []
        extracted.append(
            {
                "action": action_name,
                "record_id": record_id,
                "before": before,
                "after": after,
                "source_event_id": event_id,
                "table_id": table_id,
                "changed_at": changed_at,
                "changed_by": changed_by,
                "raw_payload": {
                    "event_id": event_id,
                    "table_id": table_id,
                    "update_time": raw_event.get("update_time"),
                    "operator_id": raw_event.get("operator_id"),
                    "action": action,
                },
            }
        )
    return extracted


def records_for_parse(action: Dict[str, Any]) -> List[Dict[str, Any]]:
    side = action["before"] if action["action"] == "record_deleted" else action["after"]
    return [item for item in side if isinstance(item, dict) and item.get("field_id")]


def _value_key(field: Dict[str, Any]) -> str:
    return json.dumps(field.get("field_value"), ensure_ascii=False, sort_keys=True, default=str)


def changed_field_ids(before: List[Any], after: List[Any]) -> List[str]:
    def index(items: List[Any]) -> Dict[str, str]:
        found: Dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict) or not item.get("field_id"):
                continue
            found[str(item["field_id"])] = _value_key(item)
        return found

    before_map = index(before)
    after_map = index(after)
    changed = []
    for field_id in sorted(set(before_map) | set(after_map)):
        if before_map.get(field_id) != after_map.get(field_id):
            changed.append(field_id)
    return changed


def field_name_index(fields_meta: List[Dict[str, Any]]) -> Dict[str, str]:
    index: Dict[str, str] = {}
    for field in fields_meta or []:
        if not isinstance(field, dict):
            continue
        field_id = str(field.get("id") or field.get("field_id") or "")
        name = str(field.get("name") or field.get("field_name") or "")
        if field_id and name:
            index[field_id] = name
    return index


def should_skip_snapshot(
    action_name: str,
    before: List[Any],
    after: List[Any],
    ignore_field_names: List[str],
    fields_meta: List[Dict[str, Any]],
) -> bool:
    if action_name != "record_edited":
        return False
    changed = changed_field_ids(before, after)
    if not changed:
        return True
    names = field_name_index(fields_meta)
    ignore = {item for item in ignore_field_names if item}
    if not ignore:
        return False
    return all(names.get(field_id, field_id) in ignore for field_id in changed)


def values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(actual, list):
        return any(values_equal(item, expected) for item in actual)
    return str(actual or "") == str(expected or "")


def lock_rule(lock_condition: Optional[Dict[str, Any]]) -> Tuple[str, List[Dict[str, str]]]:
    """把单条旧格式和多条新格式都收成 match 与条件列表。没有有效条件时列表为空。"""
    condition = lock_condition or {}
    raw = condition.get("conditions")
    items: List[Dict[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("field_name") or "").strip()
            equals = item.get("equals")
            if not name or equals in (None, ""):
                continue
            items.append({"field_name": name, "equals": str(equals)})
    else:
        name = str(condition.get("field_name") or "").strip()
        equals = condition.get("equals")
        if name and equals not in (None, ""):
            items.append({"field_name": name, "equals": str(equals)})
    match = str(condition.get("match") or "all").strip().lower()
    if match not in {"all", "any"}:
        match = "all"
    return match, items


def lock_matches(parsed_fields: Dict[str, Any], lock_condition: Optional[Dict[str, Any]]) -> bool:
    match, items = lock_rule(lock_condition)
    if not items:
        return False
    checks = [
        values_equal((parsed_fields or {}).get(item["field_name"]), item["equals"])
        for item in items
    ]
    if match == "any":
        return any(checks)
    return all(checks)


def record_status_for(
    action_name: str,
    parsed_fields: Dict[str, Any],
    lock_condition: Optional[Dict[str, Any]],
) -> str:
    if action_name == "record_deleted":
        return "已删除"
    if lock_matches(parsed_fields, lock_condition):
        return "锁定"
    return "正常"


def queue_payload(action: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "action_name": action["action"],
        "before": action["before"],
        "after": action["after"],
        "raw_payload": action["raw_payload"],
        "table_id": action["table_id"],
    }
