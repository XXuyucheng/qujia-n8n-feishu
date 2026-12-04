from __future__ import annotations

import json
from typing import Any, Dict, List, Optional


WRITABLE_TYPES = {1, 2, 3, 4, 5, 7, 13, 15}
USER_TYPE = 11

SKIP_REASONS = {
    11: "人员字段缺少 open_id，不能写回",
    17: "附件不能按快照原样写回",
    18: "关联字段不能按快照原样写回",
    19: "查找引用不能写回",
    20: "公式字段不能写回",
    21: "关联字段不能按快照原样写回",
    22: "地理位置不能按快照原样写回",
    1001: "创建时间不能写回",
    1002: "修改时间不能写回",
    1003: "创建人不能写回",
    1004: "修改人不能写回",
    1005: "自动编号不能按快照覆盖，新建时由飞书分配新号",
}

RESTORE_WARNINGS = [
    "只写回可写字段。附件、关联、查找、公式、自动编号、创建/修改时间和创建人/修改人不会原样覆盖。",
    "自动编号在新建记录时使用新号，不会沿用快照里的旧号。",
    "这一版快照只包含事件里出现的字段。写回时不会改动快照里没有的字段。",
    "写回会覆盖这段时间里别人对同一条记录的修改，而且成功之后难以完全撤销。",
    "请先核对下面的差异，再确认写回。",
]


def field_type(meta: Dict[str, Any]) -> Optional[int]:
    raw = meta.get("type")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def index_meta(fields_meta: List[Dict[str, Any]]) -> tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    by_name: Dict[str, Dict[str, Any]] = {}
    by_id: Dict[str, Dict[str, Any]] = {}
    for field in fields_meta or []:
        if not isinstance(field, dict):
            continue
        name = str(field.get("name") or field.get("field_name") or "")
        field_id = str(field.get("id") or field.get("field_id") or "")
        if name:
            by_name[name] = field
        if field_id:
            by_id[field_id] = field
    return by_name, by_id


def parse_jsonish(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return value
    return value


def extract_timestamp(value: Any) -> Optional[int]:
    parsed = parse_jsonish(value)
    if isinstance(parsed, bool) or parsed is None:
        return None
    if isinstance(parsed, (int, float)):
        number = int(parsed)
        if number > 10_000_000_000:
            return number
        if number > 1_000_000_000:
            return number * 1000
        return None
    if isinstance(parsed, str) and parsed.isdigit():
        return extract_timestamp(int(parsed))
    if isinstance(parsed, dict):
        for key in ("value", "data", "timestamp"):
            if key in parsed:
                found = extract_timestamp(parsed[key])
                if found is not None:
                    return found
        return None
    if isinstance(parsed, list):
        for item in parsed:
            found = extract_timestamp(item)
            if found is not None:
                return found
    return None


def extract_user_ids(raw_field: Dict[str, Any]) -> List[Dict[str, str]]:
    blobs = [
        raw_field.get("field_identity_value"),
        raw_field.get("identity_value"),
        raw_field.get("field_value"),
    ]
    users: List[Any] = []
    for blob in blobs:
        parsed = parse_jsonish(blob)
        if isinstance(parsed, dict) and isinstance(parsed.get("users"), list):
            users = parsed["users"]
            break
    ids: List[Dict[str, str]] = []
    for user in users:
        if not isinstance(user, dict):
            continue
        user_id = user.get("id") or user.get("open_id")
        if user_id:
            ids.append({"id": str(user_id)})
    return ids


def option_name(meta: Dict[str, Any], value: Any) -> Any:
    text = str(value or "")
    if not text.startswith("opt"):
        return value
    options = ((meta.get("property") or {}).get("options") or []) if isinstance(meta.get("property"), dict) else []
    for option in options:
        if isinstance(option, dict) and str(option.get("id") or "") == text:
            return option.get("name") or value
    return value


def as_number(value: Any) -> Optional[float | int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        if "." in text:
            return float(text)
        return int(text)
    except ValueError:
        return None


def raw_fields_from_payload(raw_payload: Dict[str, Any], prefer_before: bool) -> List[Dict[str, Any]]:
    action = raw_payload.get("action") if isinstance(raw_payload.get("action"), dict) else {}
    key = "before_value" if prefer_before else "after_value"
    values = action.get(key)
    if not isinstance(values, list):
        return []
    return [item for item in values if isinstance(item, dict)]


def build_write_plan(
    parsed_fields: Dict[str, Any],
    fields_meta: List[Dict[str, Any]],
    raw_fields: List[Dict[str, Any]],
) -> Dict[str, Any]:
    by_name, by_id = index_meta(fields_meta)
    raw_by_id = {
        str(item.get("field_id")): item
        for item in raw_fields
        if item.get("field_id")
    }
    writable: Dict[str, Any] = {}
    skipped: List[Dict[str, str]] = []
    for name, parsed in (parsed_fields or {}).items():
        meta = by_name.get(str(name))
        if meta is None:
            skipped.append({"name": str(name), "reason": "这一版字段元数据里没有该字段"})
            continue
        kind = field_type(meta)
        field_id = str(meta.get("id") or meta.get("field_id") or "")
        raw_field = raw_by_id.get(field_id, {})
        if kind == USER_TYPE:
            users = extract_user_ids(raw_field)
            if not users:
                skipped.append({"name": str(name), "reason": SKIP_REASONS[USER_TYPE]})
                continue
            writable[str(name)] = users
            continue
        if kind not in WRITABLE_TYPES:
            reason = SKIP_REASONS.get(kind or -1, "该字段类型不能写回")
            skipped.append({"name": str(name), "reason": reason})
            continue
        converted = convert_writable(kind, parsed, meta, raw_field)
        if converted is None or converted == "" or converted == []:
            if parsed not in (None, "", []):
                skipped.append({"name": str(name), "reason": "快照里的值无法转换成飞书可写格式"})
            continue
        writable[str(name)] = converted
    return {"writable": writable, "skipped": skipped}


def as_link(value: Any) -> Optional[Dict[str, str]]:
    parsed = parse_jsonish(value)
    if isinstance(parsed, dict):
        link = str(parsed.get("link") or parsed.get("url") or "").strip()
        if not link:
            return None
        text = str(parsed.get("text") or link).strip() or link
        return {"text": text, "link": link}
    text = str(parsed or "").strip()
    if not text:
        return None
    return {"text": text, "link": text}


def convert_writable(kind: int, parsed: Any, meta: Dict[str, Any], raw_field: Dict[str, Any]) -> Any:
    if kind == 15:
        return as_link(parsed)
    if kind == 1 or kind == 13:
        if parsed is None:
            return None
        text = str(parsed).strip()
        return text or None
    if kind == 2:
        return as_number(parsed)
    if kind == 3:
        if parsed is None or parsed == "":
            return None
        return option_name(meta, parsed)
    if kind == 4:
        if parsed is None or parsed == "":
            return []
        values = parsed if isinstance(parsed, list) else [parsed]
        return [option_name(meta, item) for item in values]
    if kind == 5:
        stamp = extract_timestamp(raw_field.get("field_value"))
        if stamp is None:
            stamp = extract_timestamp(parsed)
        return stamp
    if kind == 7:
        if isinstance(parsed, bool):
            return parsed
        return str(parsed).strip().lower() in {"1", "true", "yes", "是"}
    return None


def preview_restore(
    write_plan: Dict[str, Any],
    current_fields: Optional[Dict[str, Any]],
    deleted: bool,
) -> Dict[str, Any]:
    changes = []
    current = current_fields or {}
    for name, value in write_plan["writable"].items():
        current_value = None if deleted else current.get(name)
        changes.append(
            {
                "name": name,
                "snapshot": value,
                "current": current_value,
                "changed": deleted or current_value != value,
            }
        )
    return {
        "mode": "create" if deleted else "update",
        "changes": changes,
        "skipped": write_plan["skipped"],
        "warnings": list(RESTORE_WARNINGS),
        "writable": write_plan["writable"],
    }
