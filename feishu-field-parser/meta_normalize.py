from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

KEEP_PROPERTY_KEYS = {
    "options",
    "dateFormat",
    "displayTimeZone",
    "autoFill",
    "dataType",
    "formatter",
    "refTableId",
    "refFieldId",
    "tableId",
    "multiple",
    "backFieldId",
    "onlyMobile",
}

PROPERTY_KEY_MAP = {
    "options": "options",
    "formatter": "formatter",
    "multiple": "multiple",
    "date_formatter": "dateFormat",
    "dateFormat": "dateFormat",
    "display_time_zone": "displayTimeZone",
    "displayTimeZone": "displayTimeZone",
    "auto_fill": "autoFill",
    "autoFill": "autoFill",
    "ref_table_id": "refTableId",
    "refTableId": "refTableId",
    "ref_field_id": "refFieldId",
    "refFieldId": "refFieldId",
    "table_id": "tableId",
    "tableId": "tableId",
    "back_field_id": "backFieldId",
    "backFieldId": "backFieldId",
    "only_mobile": "onlyMobile",
    "onlyMobile": "onlyMobile",
    "data_type": "dataType",
    "dataType": "dataType",
}


def _as_dict(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if hasattr(value, "__dict__"):
        dumped = {
            key: getattr(value, key)
            for key in dir(value)
            if not key.startswith("_") and not callable(getattr(value, key, None))
        }
        return {key: item for key, item in dumped.items() if item is not None}
    return None


def _map_property_dict(prop: Dict[str, Any]) -> Dict[str, Any]:
    mapped: Dict[str, Any] = {}

    official_type = prop.get("type")
    existing_data_type = prop.get("dataType") or prop.get("data_type")
    if isinstance(official_type, dict) and "data_type" in official_type:
        ui_property = official_type.get("ui_property") or official_type.get("property") or {}
        nested_prop = _map_property_dict(ui_property) if isinstance(ui_property, dict) else {}
        data_type_obj: Dict[str, Any] = {"type": official_type.get("data_type")}
        if nested_prop:
            data_type_obj["property"] = nested_prop
        if official_type.get("ui_type") or official_type.get("UIType"):
            data_type_obj["UIType"] = official_type.get("ui_type") or official_type.get("UIType")
        mapped["dataType"] = data_type_obj
    elif isinstance(existing_data_type, dict):
        nested = dict(existing_data_type)
        if "type" not in nested and "data_type" in nested:
            nested["type"] = nested.pop("data_type")
        if isinstance(nested.get("property"), dict):
            nested["property"] = _map_property_dict(nested["property"])
        mapped["dataType"] = nested

    for key, value in prop.items():
        if key in {"type", "data_type", "dataType"}:
            continue
        mapped_key = PROPERTY_KEY_MAP.get(key)
        if not mapped_key or mapped_key not in KEEP_PROPERTY_KEYS:
            continue
        if mapped_key == "dataType":
            continue
        mapped[mapped_key] = value
    return mapped


def normalize_field_meta(raw: Dict[str, Any]) -> Dict[str, Any]:
    data = _as_dict(raw) or {}
    field_id = data.get("id") or data.get("field_id")
    name = data.get("name") or data.get("field_name")
    item: Dict[str, Any] = {
        "id": str(field_id) if field_id is not None else "",
        "type": data.get("type"),
        "name": name,
    }
    prop = _as_dict(data.get("property"))
    if prop:
        cleaned = _map_property_dict(prop)
        if cleaned:
            item["property"] = cleaned
    return item


def normalize_fields_list(raw_fields: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    for raw in raw_fields:
        if not isinstance(raw, dict) and _as_dict(raw) is None:
            continue
        item = normalize_field_meta(raw if isinstance(raw, dict) else _as_dict(raw) or {})
        if item.get("id"):
            result.append(item)
    return result


def canonical_fields_signature(fields: List[Dict[str, Any]]) -> str:
    normalized = normalize_fields_list(fields)
    ordered = sorted(normalized, key=lambda item: str(item.get("id") or ""))
    return json.dumps(ordered, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
