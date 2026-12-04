import ast
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse


CONFIG_PATH = Path(os.getenv("FIELD_PARSER_CONFIG_PATH", "/app/config.yaml"))
HOST = os.getenv("FIELD_PARSER_HOST", "0.0.0.0")
PORT = int(os.getenv("FIELD_PARSER_PORT", "8020"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
LOCAL_TZ = ZoneInfo(os.getenv("TZ", "Asia/Shanghai"))
DATA_DIR = Path(os.getenv("FIELD_PARSER_DATA_DIR", "/app/data"))
DB_PATH = Path(os.getenv("FIELD_PARSER_DB_PATH", str(DATA_DIR / "parser_state.sqlite")))
SYNC_ENABLED = os.getenv("FIELD_PARSER_SYNC_ENABLED", "true").lower() not in {"0", "false", "no"}
SYNC_INTERVAL_SECONDS = int(os.getenv("FIELD_PARSER_SYNC_INTERVAL_SECONDS", "600"))

_runtime: Dict[str, Any] = {
    "store": None,
    "queue": None,
    "registry": None,
    "tracked": None,
    "sync_service": None,
}


def set_runtime(**kwargs: Any) -> None:
    _runtime.update(kwargs)


def get_store() -> Any:
    return _runtime.get("store")


def get_tracked() -> Any:
    return _runtime.get("tracked")


def _default_app_token() -> str:
    return os.getenv("FEISHU_BASE_ID", "").strip()


def _yaml_table(table_key: str) -> Dict[str, Any]:
    raw = (load_config().get("tables") or {}).get(table_key)
    return raw if isinstance(raw, dict) else {}


def rebuild_enabled_registry() -> None:
    from table_registry import TableRef

    tracked = get_tracked()
    if tracked is None:
        return
    registry = _runtime.get("registry")
    if registry is None:
        registry = {}
        _runtime["registry"] = registry
    registry.clear()
    default_token = _default_app_token()
    missing: List[str] = []
    for row in tracked.list_enabled():
        token = (row.app_token or default_token).strip()
        if not token:
            missing.append(row.table_key)
        raw = _yaml_table(row.table_key)
        registry[row.table_key] = TableRef(
            table_key=row.table_key,
            name=row.name,
            table_id=row.table_id,
            app_token=token,
            fields=list(raw.get("fields") or []),
        )
    if missing:
        logger.error(
            "tables have no app_token and no default app token fallback: %s",
            ", ".join(missing),
        )


def bootstrap_from_yaml(store: Any, registry: Dict[str, Any]) -> None:
    from meta_normalize import normalize_fields_list

    for table_key, ref in registry.items():
        if store.get_ready(table_key) is None:
            store.import_bootstrap(table_key, normalize_fields_list(ref.fields))

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("feishu-field-parser")


def init_runtime() -> None:
    from feishu_meta_client import FeishuMetaClient
    from meta_normalize import normalize_fields_list
    from meta_store import FieldMetaStore
    from parse_queue import ParseQueue
    from sync_service import SyncService
    from tracked_store import TrackedTableStore

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    store = FieldMetaStore(DB_PATH)
    queue = ParseQueue(DB_PATH)
    tracked = TrackedTableStore(DB_PATH)
    config = load_config()
    tracked.import_missing(config.get("tables") or {}, _default_app_token())
    registry: Dict[str, Any] = {}
    set_runtime(store=store, queue=queue, registry=registry, tracked=tracked, sync_service=None)
    rebuild_enabled_registry()
    for table_key in list(registry):
        raw = _yaml_table(table_key)
        if table_key in (config.get("tables") or {}) and store.get_ready(table_key) is None:
            store.import_bootstrap(table_key, normalize_fields_list(list(raw.get("fields") or [])))

    app_id = os.getenv("FEISHU_APP_ID", "").strip()
    app_secret = os.getenv("FEISHU_APP_SECRET", "").strip()
    sync_service = None
    if app_id and app_secret and registry:
        sync_service = SyncService(
            store=store,
            queue=queue,
            client=FeishuMetaClient(app_id, app_secret),
            registry=registry,
            parse_func=parse_records,
        )
    set_runtime(sync_service=sync_service)


async def _sync_loop() -> None:
    import asyncio

    service = _runtime.get("sync_service")
    if service is None:
        return
    while True:
        try:
            service.sync_all("scheduled_pull")
            for table_key in (_runtime.get("registry") or {}):
                if service.store.get_status(table_key) == "failed":
                    service.sync_table(table_key, "scheduled_pull")
        except Exception:
            logger.exception("scheduled field meta sync failed")
        await asyncio.sleep(SYNC_INTERVAL_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio

    init_runtime()
    task = None
    if SYNC_ENABLED and _runtime.get("sync_service") is not None:
        task = asyncio.create_task(_sync_loop())
    try:
        yield
    finally:
        if task is not None:
            task.cancel()


app = FastAPI(title="Feishu Field Parser", lifespan=lifespan)


def _require_sync_service():
    service = _runtime.get("sync_service")
    if service is None:
        raise HTTPException(
            status_code=503,
            detail="Field meta sync is unavailable (missing runtime or credentials)",
        )
    return service


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise HTTPException(status_code=500, detail=f"Config not found: {CONFIG_PATH}")

    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    tables = data.get("tables")
    if not isinstance(tables, dict) or not tables:
        raise HTTPException(status_code=500, detail="Config must contain non-empty tables mapping")

    return data


def _apply_ready_meta(table_key: str, result: Dict[str, Any]) -> Dict[str, Any]:
    store = get_store()
    if store is not None:
        ready = store.get_ready(table_key)
        if ready is not None:
            result["fields"] = ready.fields_meta
            result["_field_meta_version"] = ready.version
            result["_meta_status"] = "ready"
            return result
        status = store.get_status(table_key)
        if status:
            result["_meta_status"] = status
            return result
    result["_field_meta_version"] = None
    result["_meta_status"] = "yaml_fallback"
    return result


def get_table_config(table_key: str) -> Dict[str, Any]:
    tracked = get_tracked()
    if tracked is not None:
        row = tracked.get(table_key)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Unknown table_key: {table_key}")
        raw = _yaml_table(table_key)
        return _apply_ready_meta(
            table_key,
            {
                "name": row.name,
                "table_id": row.table_id,
                "fields": list(raw.get("fields") or []),
            },
        )

    config = load_config()
    table = (config.get("tables") or {}).get(table_key)
    if not isinstance(table, dict):
        raise HTTPException(status_code=404, detail=f"Unknown table_key: {table_key}")
    fields = table.get("fields")
    if not isinstance(fields, list):
        raise HTTPException(status_code=500, detail=f"Table {table_key} must contain fields list")
    return _apply_ready_meta(table_key, dict(table))


def resolve_table_key(table_key: str = "", table_id: str = "") -> str:
    key = str(table_key or "").strip()
    tracked = get_tracked()
    if tracked is not None:
        if key:
            if tracked.get(key) is None:
                raise HTTPException(status_code=404, detail=f"Unknown table_key: {key}")
            return key
        tid = str(table_id or "").strip()
        if not tid:
            raise HTTPException(status_code=400, detail="table_key or table_id is required")
        row = tracked.get_by_table_id(tid)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Unknown table_id: {tid}")
        return row.table_key

    if key:
        return key

    tid = str(table_id or "").strip()
    if not tid:
        raise HTTPException(status_code=400, detail="table_key or table_id is required")

    config = load_config()
    for candidate_key, table in (config.get("tables") or {}).items():
        if isinstance(table, dict) and str(table.get("table_id") or "") == tid:
            return str(candidate_key)

    raise HTTPException(status_code=404, detail=f"Unknown table_id: {tid}")


def table_index(table: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {
        str(field.get("id")): field
        for field in table.get("fields", [])
        if isinstance(field, dict) and field.get("id")
    }


def parse_input_records(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, list):
        records = value
    elif isinstance(value, str):
        records = parse_js_like_value(value)
    else:
        raise HTTPException(status_code=400, detail="records must be an array or JSON/JS string")

    if not isinstance(records, list):
        raise HTTPException(status_code=400, detail="records must parse to an array")

    normalized = []
    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise HTTPException(status_code=400, detail=f"records[{index}] is not an object")
        normalized.append(record)
    return normalized


def parse_js_like_value(value: str) -> Any:
    text = value.strip()
    if not text:
        return []

    assignment = re.match(r"^(?:const|let|var)?\s*[\w$]+\s*=\s*(.*?);?\s*$", text, re.S)
    if assignment:
        text = assignment.group(1).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError) as exc:
        raise HTTPException(status_code=400, detail=f"Input is not valid JSON/JS data: {exc}") from exc


def parse_field_value(record: Dict[str, Any], meta: Dict[str, Any], warnings: List[str]) -> Any:
    raw = record.get("field_value")
    parsed = parse_raw_value(raw, warnings)

    identity_users = ((record.get("field_identity_value") or {}).get("users") or [])
    if identity_users and is_user_field(meta):
        return normalize_users(identity_users)

    field_type = int_or_none(meta.get("type"))
    bus_type, data_values = extract_bus_data(parsed)
    value = collapse_values(data_values) if data_values is not None else parsed

    if field_type in {3, 4} or bus_type == 3 or formula_data_type(meta) == 3:
        return map_option_value(value, meta)

    if is_user_field(meta) or bus_type == 11:
        return normalize_users(value)

    if is_date_field(meta) or bus_type == 5:
        return normalize_date_value(value, meta)

    if field_type == 1005:
        return normalize_auto_number(value)

    if is_text_field(meta, bus_type):
        text = extract_text_segments(value)
        if text is not None:
            return text

    if field_type in {2, 19, 20} or bus_type == 202:
        return normalize_number_like(value, meta, bus_type)

    result = normalize_generic_value(value, meta)
    return coerce_readable_value(result)


def parse_raw_value(raw: Any, warnings: List[str]) -> Any:
    if raw is None:
        return None
    if not isinstance(raw, str):
        return raw

    text = raw.strip()
    if text == "":
        return None

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return raw
    except Exception as exc:
        warnings.append(f"Failed to parse field_value as JSON: {exc}")
        return raw


def extract_bus_data(value: Any) -> Tuple[Optional[int], Optional[List[Any]]]:
    if not isinstance(value, dict):
        return None, None

    bus_types = value.get("bus_type")
    data = value.get("data")
    if not isinstance(data, list):
        return None, None

    bus_type = None
    if isinstance(bus_types, list) and bus_types:
        bus_type = int_or_none(bus_types[0])
    elif bus_types is not None:
        bus_type = int_or_none(bus_types)

    return bus_type, data


def collapse_values(values: Any) -> Any:
    if not isinstance(values, list):
        return values

    cleaned = [normalize_nested_value(item) for item in values]
    if len(cleaned) == 0:
        return None
    if len(cleaned) == 1:
        return cleaned[0]
    return cleaned


def normalize_nested_value(value: Any) -> Any:
    if isinstance(value, dict) and set(value.keys()) == {"value"}:
        return value.get("value")
    text = extract_text_segments(value)
    if text is not None:
        return text
    return value


def extract_text_segments(value: Any) -> Optional[str]:
    if value is None:
        return None

    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text[0] in "[{":
            parsed = parse_raw_value(text, [])
            if parsed is not value:
                nested = extract_text_segments(parsed)
                if nested is not None:
                    return nested
        return text

    if isinstance(value, (int, float, bool)):
        return str(value)

    if isinstance(value, list):
        parts: List[str] = []
        for item in value:
            part = extract_text_segments(item)
            if part:
                parts.append(part)
        return "".join(parts) if parts else None

    if isinstance(value, dict):
        if "users" in value:
            return None

        bus_type, data_values = extract_bus_data(value)
        if data_values is not None:
            return extract_text_segments(data_values)

        if value.get("type") == "text" and "text" in value:
            text = str(value.get("text") or "").strip()
            return text or None

        if set(value.keys()) == {"value"}:
            return extract_text_segments(value.get("value"))

    return None


def coerce_readable_value(value: Any) -> Any:
    if isinstance(value, list):
        converted = [coerce_readable_value(item) for item in value]
        return converted[0] if len(converted) == 1 else converted

    text = extract_text_segments(value)
    if text is not None:
        return text
    return value


def field_options(meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    prop = meta.get("property") or {}
    options = prop.get("options")
    if isinstance(options, list) and options:
        return [option for option in options if isinstance(option, dict)]
    nested = ((prop.get("dataType") or {}).get("property") or {}).get("options")
    if isinstance(nested, list):
        return [option for option in nested if isinstance(option, dict)]
    return []


def map_option_value(value: Any, meta: Dict[str, Any]) -> Any:
    option_map = {
        str(option.get("id")): option.get("name")
        for option in field_options(meta)
        if option.get("id")
    }

    def convert(one: Any) -> Any:
        if one is None:
            return None
        if isinstance(one, dict):
            option_id = one.get("id") or one.get("option_id") or one.get("value")
            if option_id is not None and str(option_id) in option_map:
                return option_map[str(option_id)]
            return normalize_generic_value(one, meta)
        return option_map.get(str(one), one)

    if isinstance(value, list):
        mapped = [convert(item) for item in value]
        return mapped[0] if len(mapped) == 1 else mapped
    return convert(value)


def format_user_names(value: Any) -> Optional[str]:
    if value is None:
        return None

    users = value
    if isinstance(value, dict):
        users = value.get("users") or value.get("data")
        if users is None and ("name" in value or "enName" in value or "en_name" in value):
            users = [value]
    if users is None:
        return None
    if not isinstance(users, list):
        users = [users]

    names: List[str] = []
    for user in users:
        if not isinstance(user, dict):
            if user is not None and str(user).strip():
                names.append(str(user).strip())
            continue
        name = user.get("name") or user.get("enName") or user.get("en_name")
        if name and str(name).strip():
            names.append(str(name).strip())

    if not names:
        return None
    return ", ".join(names)


def normalize_users(value: Any) -> Any:
    return format_user_names(value)


def feishu_date_format_to_strftime(fmt: str) -> str:
    replacements = [
        ("yyyy", "%Y"),
        ("MM", "%m"),
        ("dd", "%d"),
        ("HH", "%H"),
        ("mm", "%M"),
        ("ss", "%S"),
    ]
    result = fmt
    for source, target in replacements:
        result = result.replace(source, target)
    return result


def default_date_format(meta: Dict[str, Any]) -> str:
    field_type = int_or_none(meta.get("type"))
    if field_type == 5:
        return "yyyy/MM/dd"
    return "yyyy-MM-dd HH:mm:ss"


def resolve_date_format(meta: Dict[str, Any]) -> str:
    prop = meta.get("property") or {}
    fmt = str(prop.get("dateFormat") or "").strip()
    if not fmt:
        nested = (prop.get("dataType") or {}).get("property") or {}
        if isinstance(nested, dict):
            fmt = str(nested.get("dateFormat") or "").strip()
    return fmt or default_date_format(meta)


def parse_date_string(value: str) -> Optional[datetime]:
    text = value.strip()
    if not text:
        return None

    patterns = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d",
    ]
    for pattern in patterns:
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=LOCAL_TZ)
        except ValueError:
            continue
    return None


def normalize_date_value(value: Any, meta: Optional[Dict[str, Any]] = None) -> Any:
    meta = meta or {}
    if value is None:
        return None
    if isinstance(value, list):
        converted = [normalize_date_value(item, meta) for item in value]
        return converted[0] if len(converted) == 1 else converted
    if isinstance(value, dict):
        if "value" in value:
            return normalize_date_value(value.get("value"), meta)
        text = extract_text_segments(value)
        if text is not None:
            return normalize_date_value(text, meta)
        return value

    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if re.fullmatch(r"\d{10,13}", stripped):
            timestamp = float(stripped)
        else:
            parsed = parse_date_string(stripped)
            if parsed is not None:
                return parsed.strftime(feishu_date_format_to_strftime(resolve_date_format(meta)))
            return value
    elif isinstance(value, (int, float)):
        timestamp = float(value)
    else:
        return value

    if timestamp > 10_000_000_000:
        timestamp = timestamp / 1000

    dt = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone(LOCAL_TZ)
    return dt.strftime(feishu_date_format_to_strftime(resolve_date_format(meta)))


def normalize_auto_number(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        converted = [normalize_auto_number(item) for item in value]
        return converted[0] if len(converted) == 1 else converted
    if isinstance(value, dict):
        return value.get("number") or value.get("sequence") or normalize_generic_value(value, {})
    return value


def normalize_number_like(value: Any, meta: Dict[str, Any], bus_type: Optional[int]) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        converted = [normalize_number_like(item, meta, bus_type) for item in value]
        return converted[0] if len(converted) == 1 else converted

    data_type = (((meta.get("property") or {}).get("dataType") or {}).get("type"))
    if int_or_none(data_type) == 201 or bus_type == 201:
        text = extract_text_segments(value)
        if text is not None:
            return text
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str) and re.fullmatch(r"-?\d+(?:\.\d+)?", value.strip()):
        number = float(value)
        return int(number) if number.is_integer() else number
    return normalize_generic_value(value, meta)


def normalize_generic_value(value: Any, meta: Dict[str, Any]) -> Any:
    if isinstance(value, list):
        converted = [normalize_generic_value(item, meta) for item in value]
        return converted[0] if len(converted) == 1 else converted
    if isinstance(value, dict):
        if set(value.keys()) == {"value"}:
            return normalize_generic_value(value.get("value"), meta)
        text = extract_text_segments(value)
        if text is not None:
            return text
        return value
    return value


def is_text_field(meta: Dict[str, Any], bus_type: Optional[int]) -> bool:
    if int_or_none(meta.get("type")) == 1:
        return True
    if bus_type == 1:
        return True
    if int_or_none(meta.get("type")) == 19 and formula_data_type(meta) == 201:
        return True
    return False


def is_date_field(meta: Dict[str, Any]) -> bool:
    if int_or_none(meta.get("type")) in {5, 1001, 1002}:
        return True
    return formula_data_type(meta) == 5


def is_user_field(meta: Dict[str, Any]) -> bool:
    return int_or_none(meta.get("type")) in {11, 1003}


def formula_data_type(meta: Dict[str, Any]) -> Optional[int]:
    data_type = (((meta.get("property") or {}).get("dataType") or {}).get("type"))
    return int_or_none(data_type)


def int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_records(table_key: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
    table = get_table_config(table_key)
    fields_by_id = table_index(table)
    output: Dict[str, Any] = {}
    unknown_fields: List[Dict[str, Any]] = []
    warnings: List[str] = []

    for record in records:
        field_id = record.get("field_id")
        if not field_id:
            warnings.append("Skipped record without field_id")
            continue

        meta = fields_by_id.get(str(field_id))
        if not meta:
            unknown_fields.append(record)
            continue

        name = str(meta.get("name") or field_id)
        if name in output:
            warnings.append(f"Duplicate field name {name}; later value overwrote earlier value")
        output[name] = parse_field_value(record, meta, warnings)

    result: Dict[str, Any] = {
        "table_key": table_key,
        "table_name": table.get("name") or table_key,
        "object": output,
        "warnings": warnings,
        "field_meta_version": table.get("_field_meta_version"),
        "meta_status": table.get("_meta_status") or "yaml_fallback",
        "queued": False,
    }
    if unknown_fields:
        result["_unknown_fields"] = unknown_fields
    return result


def format_value_for_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(format_value_for_text(item) for item in value if item is not None)
    return str(value)


def format_object_as_text(result: Dict[str, Any]) -> str:
    lines: List[str] = []

    for name, value in (result.get("object") or {}).items():
        text = format_value_for_text(value).strip()
        if not text:
            continue
        lines.append(f"{name}: {text}")

    for record in result.get("_unknown_fields") or []:
        field_id = str(record.get("field_id") or "")
        raw_value = record.get("field_value")
        lines.append(f"[未配置字段] {field_id}: {raw_value}")

    return "\n".join(lines)


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


def _table_summary(key: str, name: str, table_id: str, yaml_fields: List[Any]) -> Dict[str, Any]:
    store = get_store()
    ready = store.get_ready(key) if store is not None else None
    status = store.get_status(key) if store is not None else None
    return {
        "key": key,
        "name": name or key,
        "table_id": table_id,
        "field_count": len(ready.fields_meta) if ready is not None else len(yaml_fields),
        "field_meta_version": None if ready is None else ready.version,
        "meta_status": status or "yaml_fallback",
        "source": None if ready is None else ready.source,
    }


@app.get("/api/tables")
def api_tables() -> Dict[str, Any]:
    tracked = get_tracked()
    if tracked is not None:
        tables = []
        for row in tracked.list_enabled():
            raw = _yaml_table(row.table_key)
            tables.append(
                _table_summary(row.table_key, row.name, row.table_id, list(raw.get("fields") or []))
            )
        return {"tables": tables}

    config = load_config()
    store = get_store()
    tables = []
    for key, table in (config.get("tables") or {}).items():
        if not isinstance(table, dict):
            continue
        fields = table.get("fields") or []
        ready = store.get_ready(key) if store is not None else None
        status = store.get_status(key) if store is not None else None
        tables.append(
            {
                "key": key,
                "name": table.get("name") or key,
                "table_id": table.get("table_id"),
                "field_count": len(ready.fields_meta) if ready is not None else len(fields),
                "field_meta_version": None if ready is None else ready.version,
                "meta_status": status or "yaml_fallback",
            }
        )
    return {"tables": tables}


@app.post("/api/parse")
def api_parse(payload: Dict[str, Any]) -> Any:
    table_key = resolve_table_key(
        table_key=str(payload.get("table_key") or "").strip(),
        table_id=str(payload.get("table_id") or "").strip(),
    )
    records = parse_input_records(payload.get("records"))
    enqueue_if_updating = bool(payload.get("enqueue_if_updating"))
    store = get_store()
    if enqueue_if_updating and store is not None and store.get_status(table_key) == "updating":
        queue = _runtime.get("queue")
        if queue is None:
            raise HTTPException(status_code=503, detail="Parse queue is unavailable")
        item = queue.enqueue(
            table_key,
            {
                "records": records,
                "format": payload.get("format") or "object",
                "record_id": payload.get("record_id"),
            },
            record_id=str(payload.get("record_id") or "") or None,
            changed_at=payload.get("changed_at"),
            changed_by=payload.get("changed_by"),
        )
        table = get_table_config(table_key)
        return JSONResponse(
            status_code=202,
            content={
                "table_key": table_key,
                "table_name": table.get("name") or table_key,
                "queued": True,
                "queue_item_id": item.id,
                "field_meta_version": table.get("_field_meta_version"),
                "meta_status": "updating",
                "warnings": [],
            },
        )
    result = parse_records(table_key, records)

    output_format = str(payload.get("format") or "object").strip().lower()
    if output_format == "text":
        result["text"] = format_object_as_text(result)
    elif output_format not in {"object", ""}:
        raise HTTPException(status_code=400, detail="format must be object or text")

    return result


def _require_enabled_for_sync(table_key: str) -> None:
    tracked = get_tracked()
    if tracked is None:
        return
    row = tracked.get(table_key)
    if row is None:
        raise HTTPException(status_code=404, detail=f"Unknown table_key: {table_key}")
    if not row.enabled:
        raise HTTPException(status_code=409, detail="Table is paused")


@app.post("/api/meta/sync")
def api_meta_sync(payload: Dict[str, Any] | None = None) -> Dict[str, Any]:
    from table_registry import TableRegistryError, get_table_ref

    service = _require_sync_service()
    payload = payload or {}
    table_key = str(payload.get("table_key") or "").strip()
    table_id = str(payload.get("table_id") or "").strip()
    if not table_key and not table_id:
        return {"results": service.sync_all("scheduled_pull")}
    if not table_key:
        try:
            table_key = get_table_ref(_runtime["registry"], table_id=table_id).table_key
        except TableRegistryError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    _require_enabled_for_sync(table_key)
    return service.sync_table(table_key, "scheduled_pull")


def _tracked_view(row: Any) -> Dict[str, Any]:
    raw = _yaml_table(row.table_key)
    view = row.to_public()
    view.update(_table_summary(row.table_key, row.name, row.table_id, list(raw.get("fields") or [])))
    view["enabled"] = row.enabled
    view["token_source"] = row.token_source
    return view


def _raise_tracked(exc: Exception) -> None:
    from tracked_store import TrackedTableError

    if not isinstance(exc, TrackedTableError):
        raise exc
    message = str(exc)
    if message.startswith("Unknown"):
        raise HTTPException(status_code=404, detail=message) from exc
    if "already tracked" in message:
        raise HTTPException(status_code=409, detail=message) from exc
    raise HTTPException(status_code=400, detail=message) from exc


@app.get("/api/tracked-tables")
def api_tracked_tables() -> Dict[str, Any]:
    tracked = get_tracked()
    if tracked is None:
        raise HTTPException(status_code=503, detail="Tracked table store is unavailable")
    return {"tables": [_tracked_view(row) for row in tracked.list_tables()]}


@app.post("/api/tracked-tables")
def api_tracked_add(payload: Dict[str, Any]) -> Dict[str, Any]:
    from tracked_store import TrackedTableError

    service = _require_sync_service()
    tracked = get_tracked()
    if tracked is None:
        raise HTTPException(status_code=503, detail="Tracked table store is unavailable")
    try:
        row = tracked.add(
            str(payload.get("table_key") or ""),
            str(payload.get("name") or ""),
            str(payload.get("table_id") or ""),
            str(payload.get("app_token") or ""),
        )
    except TrackedTableError as exc:
        _raise_tracked(exc)
        raise
    rebuild_enabled_registry()
    sync_result = service.sync_table(row.table_key, "scheduled_pull")
    secret = str(payload.get("app_token") or "").strip()
    error = str(sync_result.get("error") or "")
    if secret and secret in error:
        sync_result = dict(sync_result)
        sync_result["error"] = error.replace(secret, "***")
    current = tracked.get(row.table_key)
    return {"table": _tracked_view(current), "sync": sync_result}


@app.patch("/api/tracked-tables/{table_key}")
def api_tracked_update(table_key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    from tracked_store import TrackedTableError

    tracked = get_tracked()
    if tracked is None:
        raise HTTPException(status_code=503, detail="Tracked table store is unavailable")
    try:
        if "name" in payload:
            tracked.set_name(table_key, str(payload.get("name") or ""))
        if "enabled" in payload:
            tracked.set_enabled(table_key, bool(payload.get("enabled")))
    except TrackedTableError as exc:
        _raise_tracked(exc)
        raise
    rebuild_enabled_registry()
    current = tracked.get(table_key)
    if current is None:
        raise HTTPException(status_code=404, detail=f"Unknown table_key: {table_key}")
    return {"table": _tracked_view(current)}


@app.delete("/api/tracked-tables/{table_key}")
def api_tracked_remove(table_key: str) -> Dict[str, Any]:
    from tracked_store import TrackedTableError

    tracked = get_tracked()
    if tracked is None:
        raise HTTPException(status_code=503, detail="Tracked table store is unavailable")
    try:
        tracked.remove(table_key)
    except TrackedTableError as exc:
        _raise_tracked(exc)
        raise
    rebuild_enabled_registry()
    return {"removed": True, "table_key": table_key}


@app.get("/api/feishu-tables")
def api_feishu_tables() -> Dict[str, Any]:
    from feishu_meta_client import FeishuMetaError

    service = _require_sync_service()
    app_token = _default_app_token()
    if not app_token:
        raise HTTPException(status_code=400, detail="No default app token is configured")
    try:
        listed = service.client.list_tables(app_token)
    except FeishuMetaError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    tracked = get_tracked()
    known = {}
    if tracked is not None:
        known = {row.table_id: row.table_key for row in tracked.list_tables()}
    tables = []
    for item in listed:
        table_id = item["table_id"]
        tables.append(
            {
                "name": item["name"],
                "table_id": table_id,
                "tracked": table_id in known,
                "table_key": known.get(table_id),
            }
        )
    return {"tables": tables}


@app.get("/api/meta")
def api_meta() -> Dict[str, Any]:
    store = get_store()
    registry = _runtime.get("registry") or {}
    tables = []
    for key, ref in registry.items():
        ready = store.get_ready(key) if store is not None else None
        tables.append(
            {
                "key": key,
                "name": ref.name,
                "field_count": len(ready.fields_meta) if ready else len(ref.fields),
                "field_meta_version": None if ready is None else ready.version,
                "meta_status": (store.get_status(key) if store is not None else "yaml_fallback") or "yaml_fallback",
                "source": None if ready is None else ready.source,
            }
        )
    return {"tables": tables}


@app.get("/api/meta/versions")
def api_meta_versions(table_key: str) -> Dict[str, Any]:
    store = get_store()
    if store is None:
        raise HTTPException(status_code=503, detail="Field meta store is unavailable")
    versions = []
    for item in store.list_versions(table_key):
        versions.append(
            {
                "version": item.version,
                "source": item.source,
                "status": item.status,
                "field_count": len(item.fields_meta),
                "started_at": item.started_at.isoformat(),
                "ready_at": None if item.ready_at is None else item.ready_at.isoformat(),
                "error": item.error,
            }
        )
    return {"table_key": table_key, "versions": versions}


@app.get("/api/meta/ready")
def api_meta_ready(table_key: str) -> Dict[str, Any]:
    """返回当前解析所用的字段名单。status 用最新版本的状态，字段来自最近一份 ready。"""
    get_table_config(table_key)
    store = get_store()
    ready = store.get_ready(table_key) if store is not None else None
    status = store.get_status(table_key) if store is not None else None
    if ready is not None:
        return {
            "table_key": table_key,
            "version": ready.version,
            "status": status or "ready",
            "source": ready.source,
            "fields": ready.fields_meta,
        }
    table = get_table_config(table_key)
    return {
        "table_key": table_key,
        "version": table.get("_field_meta_version"),
        "status": status or table.get("_meta_status") or "yaml_fallback",
        "source": "",
        "fields": table.get("fields") or [],
    }


def unwrap_field_event(payload: Dict[str, Any]) -> Dict[str, Any]:
    if "schema" not in payload and "event" not in payload and isinstance(payload.get("body"), dict):
        payload = payload["body"]
    event = payload.get("event")
    if isinstance(event, dict):
        raw = event.get("raw")
        if isinstance(raw, dict) and (
            isinstance(raw.get("event"), dict) or isinstance(raw.get("header"), dict)
        ):
            return raw
    return payload


@app.post("/api/field-events")
def api_field_events(payload: Dict[str, Any]) -> Dict[str, Any]:
    service = _require_sync_service()
    return service.handle_field_changed_event(unwrap_field_event(payload))


@app.post("/api/parse-queue")
def api_parse_queue_enqueue(payload: Dict[str, Any]) -> Dict[str, Any]:
    queue = _runtime.get("queue")
    if queue is None:
        raise HTTPException(status_code=503, detail="Parse queue is unavailable")
    table_key = resolve_table_key(
        table_key=str(payload.get("table_key") or "").strip(),
        table_id=str(payload.get("table_id") or "").strip(),
    )
    item = queue.enqueue(
        table_key,
        {
            "records": payload.get("records"),
            "format": payload.get("format") or "object",
            "record_id": payload.get("record_id"),
        },
        record_id=str(payload.get("record_id") or "") or None,
        changed_at=payload.get("changed_at"),
        changed_by=payload.get("changed_by"),
    )
    return {"queued": True, "queue_item_id": item.id, "table_key": table_key, "status": item.status}


@app.get("/api/parse-queue")
def api_parse_queue_list(table_key: str) -> Dict[str, Any]:
    queue = _runtime.get("queue")
    if queue is None:
        raise HTTPException(status_code=503, detail="Parse queue is unavailable")
    retryable = queue.list_retryable(table_key)
    return {
        "table_key": table_key,
        "pending": queue.count_pending(table_key),
        "retryable": len(retryable),
        "items": [
            {
                "id": item.id,
                "record_id": item.record_id,
                "status": item.status,
                "retry_count": item.retry_count,
                "error": item.error,
                "received_at": item.received_at.isoformat(),
            }
            for item in retryable
        ],
    }


@app.get("/ui", response_class=HTMLResponse)
def ui() -> str:
    sample = json.dumps(SAMPLE_INPUT, ensure_ascii=False, indent=2)
    return HTMLResponse(
        f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Feishu Field Parser</title>
  <style>
    body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #f6f7f9; color: #1f2328; }}
    header {{ padding: 20px 28px; background: #111827; color: white; }}
    main {{ padding: 24px 28px; max-width: 1280px; margin: 0 auto; }}
    .bar {{ display: flex; gap: 12px; align-items: center; margin-bottom: 16px; flex-wrap: wrap; }}
    select, button, input {{ font: inherit; padding: 8px 10px; border-radius: 8px; border: 1px solid #d0d7de; }}
    button {{ border: 0; background: #2563eb; color: white; cursor: pointer; }}
    button.secondary {{ background: #4b5563; }}
    button.danger {{ background: #b42318; }}
    button:disabled {{ opacity: 0.5; cursor: default; }}
    .panel {{ background: white; border: 1px solid #d0d7de; border-radius: 12px; padding: 16px 18px; margin-bottom: 22px; }}
    .panel h2 {{ margin: 0 0 8px; font-size: 18px; }}
    table.tracked {{ width: 100%; border-collapse: collapse; }}
    table.tracked th, table.tracked td {{ text-align: left; padding: 8px 6px; border-bottom: 1px solid #e5e7eb; font-size: 14px; vertical-align: middle; }}
    .picker {{ display: grid; gap: 8px; margin: 8px 0 16px; }}
    .picker label {{ display: flex; gap: 8px; align-items: center; }}
    .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
    textarea, pre {{ width: 100%; min-height: 360px; box-sizing: border-box; border: 1px solid #d0d7de; border-radius: 10px; background: white; padding: 14px; font: 13px/1.5 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }}
    textarea {{ resize: vertical; }}
    pre {{ overflow: auto; white-space: pre-wrap; }}
    .hint {{ color: #6b7280; margin: 8px 0 18px; }}
    .error {{ color: #b42318; }}
    @media (max-width: 900px) {{ .grid {{ grid-template-columns: 1fr; }} }}
  </style>
</head>
<body>
  <header>
    <h1>Feishu Field Parser</h1>
    <div>把飞书 field_id/field_value 数组解析为字段名对象</div>
  </header>
  <main>
    <section class="panel">
      <h2>跟踪的表</h2>
      <p class="hint">停用后不再拉名单，字段变更也会忽略，已经就绪的名单仍可解析。移除后，解析和事件都不再认识这张表。</p>
      <div class="bar">
        <button type="button" onclick="loadFeishuTables()">读取 Base 里的数据表</button>
        <span id="trackStatus" class="hint"></span>
      </div>
      <div id="feishuPicker" class="picker"></div>
      <form id="manualAdd" class="bar" onsubmit="addManual(event)">
        <input id="addKey" placeholder="table_key" autocomplete="off" />
        <input id="addName" placeholder="名称" autocomplete="off" />
        <input id="addTableId" placeholder="table_id" autocomplete="off" />
        <input id="addToken" placeholder="另一个 Base 的 token，可空" type="password" autocomplete="off" />
        <button type="submit">手工加入</button>
      </form>
      <table class="tracked">
        <thead>
          <tr>
            <th>名称</th>
            <th>table_key</th>
            <th>table_id</th>
            <th>字段数</th>
            <th>版本</th>
            <th>状态</th>
            <th>Base</th>
            <th></th>
          </tr>
        </thead>
        <tbody id="trackedBody"></tbody>
      </table>
    </section>
    <div class="bar">
      <label>表格 <select id="table" onchange="showMeta()"></select></label>
      <span id="metaStatus" class="hint"></span>
      <button onclick="parseNow()">解析</button>
      <button class="secondary" onclick="loadSample()">载入示例</button>
      <span id="status" class="hint"></span>
    </div>
    <p class="hint">左侧粘贴飞书给出的 JS/JSON 数组，右侧会输出可直接复制到 n8n Code 节点使用的对象。</p>
    <div class="grid">
      <textarea id="input" spellcheck="false"></textarea>
      <pre id="output">等待解析...</pre>
    </div>
  </main>
  <script>
    const sampleInput = {json.dumps(sample, ensure_ascii=False)};

    let tableMeta = [];
    let trackedRows = [];

    function trackMessage(text, isError) {{
      const label = document.getElementById('trackStatus');
      label.textContent = text || '';
      label.className = isError ? 'error' : 'hint';
    }}

    async function readJson(res) {{
      const data = await res.json().catch(() => ({{}}));
      if (!res.ok) throw new Error(data.detail || res.statusText);
      return data;
    }}

    function showMeta() {{
      const key = document.getElementById('table').value;
      const table = tableMeta.find((item) => item.key === key);
      const label = document.getElementById('metaStatus');
      if (!table) {{
        label.textContent = '';
        return;
      }}
      const version = table.field_meta_version == null ? 'yaml' : table.field_meta_version;
      label.textContent = `version ${{version}} · ${{table.meta_status || 'yaml_fallback'}}`;
    }}

    async function loadTables() {{
      const res = await fetch('/api/tables');
      const data = await res.json();
      tableMeta = data.tables || [];
      const select = document.getElementById('table');
      select.innerHTML = '';
      for (const table of tableMeta) {{
        const opt = document.createElement('option');
        opt.value = table.key;
        opt.textContent = `${{table.name}} (${{table.field_count}} fields)`;
        select.appendChild(opt);
      }}
      showMeta();
    }}

    function renderTracked() {{
      const body = document.getElementById('trackedBody');
      body.innerHTML = '';
      for (const row of trackedRows) {{
        const tr = document.createElement('tr');
        const version = row.field_meta_version == null ? '—' : row.field_meta_version;
        const base = row.token_source === 'custom' ? '单独 Base' : '默认 Base';
        tr.innerHTML = `
          <td>${{row.name}}</td>
          <td>${{row.table_key}}</td>
          <td>${{row.table_id}}</td>
          <td>${{row.field_count}}</td>
          <td>${{version}}</td>
          <td>${{row.enabled ? (row.meta_status || '') : '已停用'}}</td>
          <td>${{base}}</td>
          <td></td>`;
        const actions = tr.lastElementChild;
        const sync = document.createElement('button');
        sync.type = 'button';
        sync.textContent = '立即同步';
        sync.disabled = !row.enabled;
        sync.onclick = () => syncTracked(row.table_key);
        const toggle = document.createElement('button');
        toggle.type = 'button';
        toggle.className = 'secondary';
        toggle.textContent = row.enabled ? '停用' : '启用';
        toggle.onclick = () => setTrackedEnabled(row.table_key, !row.enabled);
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'danger';
        remove.textContent = '移除';
        remove.onclick = () => removeTracked(row.table_key, row.name);
        actions.append(sync, document.createTextNode(' '), toggle, document.createTextNode(' '), remove);
        body.appendChild(tr);
      }}
    }}

    async function loadTracked() {{
      const res = await fetch('/api/tracked-tables');
      const data = await readJson(res);
      trackedRows = data.tables || [];
      renderTracked();
    }}

    async function refreshManage() {{
      await Promise.all([loadTracked(), loadTables()]);
    }}

    async function loadFeishuTables() {{
      trackMessage('正在读取...');
      try {{
        const res = await fetch('/api/feishu-tables');
        const data = await readJson(res);
        const picker = document.getElementById('feishuPicker');
        picker.innerHTML = '';
        const tables = data.tables || [];
        if (!tables.length) {{
          trackMessage('这个 Base 里没有数据表');
          return;
        }}
        for (const table of tables) {{
          const label = document.createElement('label');
          const box = document.createElement('input');
          box.type = 'checkbox';
          box.disabled = !!table.tracked;
          box.dataset.tableId = table.table_id;
          box.dataset.name = table.name;
          const key = document.createElement('input');
          key.placeholder = 'table_key';
          key.value = table.table_key || '';
          key.disabled = !!table.tracked;
          key.dataset.role = 'key';
          label.append(box, document.createTextNode(`${{table.name}} (${{table.table_id}})`), key);
          picker.appendChild(label);
        }}
        const join = document.createElement('button');
        join.type = 'button';
        join.textContent = '加入选中';
        join.onclick = addSelected;
        picker.appendChild(join);
        trackMessage(`读到 ${{tables.length}} 张表`);
      }} catch (err) {{
        trackMessage(String(err), true);
      }}
    }}

    async function addTracked(body) {{
      const res = await fetch('/api/tracked-tables', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(body),
      }});
      const data = await readJson(res);
      if (data.sync && data.sync.failed) {{
        throw new Error(data.sync.error || '同步失败');
      }}
      return data;
    }}

    async function addSelected() {{
      const picker = document.getElementById('feishuPicker');
      const chosen = [...picker.querySelectorAll('input[type="checkbox"]:checked')];
      if (!chosen.length) {{
        trackMessage('先勾选要跟踪的表', true);
        return;
      }}
      trackMessage('正在加入...');
      try {{
        for (const box of chosen) {{
          const keyInput = box.parentElement.querySelector('input[data-role="key"]');
          await addTracked({{
            table_key: keyInput.value.trim(),
            name: box.dataset.name,
            table_id: box.dataset.tableId,
          }});
        }}
        picker.innerHTML = '';
        await refreshManage();
        trackMessage('已加入');
      }} catch (err) {{
        await refreshManage();
        trackMessage(String(err), true);
      }}
    }}

    async function addManual(event) {{
      event.preventDefault();
      trackMessage('正在加入...');
      const token = document.getElementById('addToken').value.trim();
      try {{
        await addTracked({{
          table_key: document.getElementById('addKey').value.trim(),
          name: document.getElementById('addName').value.trim(),
          table_id: document.getElementById('addTableId').value.trim(),
          app_token: token,
        }});
        document.getElementById('manualAdd').reset();
        await refreshManage();
        trackMessage('已加入');
      }} catch (err) {{
        await refreshManage().catch(() => {{}});
        trackMessage(String(err), true);
      }}
    }}

    async function setTrackedEnabled(tableKey, enabled) {{
      trackMessage(enabled ? '正在启用...' : '正在停用...');
      try {{
        const res = await fetch('/api/tracked-tables/' + encodeURIComponent(tableKey), {{
          method: 'PATCH',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ enabled }}),
        }});
        await readJson(res);
        await refreshManage();
        trackMessage(enabled ? '已启用' : '已停用');
      }} catch (err) {{
        trackMessage(String(err), true);
      }}
    }}

    async function syncTracked(tableKey) {{
      trackMessage('正在同步...');
      try {{
        const res = await fetch('/api/meta/sync', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ table_key: tableKey }}),
        }});
        const data = await readJson(res);
        await refreshManage();
        trackMessage(data.changed ? '名单已更新' : '名单没有变化');
      }} catch (err) {{
        trackMessage(String(err), true);
      }}
    }}

    async function removeTracked(tableKey, name) {{
      if (!confirm(`移除「${{name}}」？已保存的字段版本会留着，但这张表不再参与解析。`)) return;
      trackMessage('正在移除...');
      try {{
        const res = await fetch('/api/tracked-tables/' + encodeURIComponent(tableKey), {{ method: 'DELETE' }});
        await readJson(res);
        await refreshManage();
        trackMessage('已移除');
      }} catch (err) {{
        trackMessage(String(err), true);
      }}
    }}

    function loadSample() {{
      document.getElementById('input').value = sampleInput;
    }}

    async function parseNow() {{
      const status = document.getElementById('status');
      const output = document.getElementById('output');
      status.textContent = '解析中...';
      output.className = '';
      try {{
        const res = await fetch('/api/parse', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{
            table_key: document.getElementById('table').value,
            records: document.getElementById('input').value,
          }}),
        }});
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || res.statusText);
        output.textContent = JSON.stringify(data.object, null, 2);
        status.textContent = data.warnings?.length ? `完成，${{data.warnings.length}} 条提示` : '完成';
      }} catch (err) {{
        output.textContent = String(err);
        output.className = 'error';
        status.textContent = '失败';
      }}
    }}

    refreshManage().then(loadSample).catch((err) => trackMessage(String(err), true));
  </script>
</body>
</html>"""
    )


SAMPLE_INPUT = [
    {"field_id": "fldw9sa0WQ", "field_value": "optgUHwD7r"},
    {"field_id": "fldAbJyX5V", "field_value": '{"bus_type":[202],"data":[0.0]}'},
    {
        "field_id": "fldSl0FQg7",
        "field_identity_value": {
            "users": [
                {
                    "avatar_url": "https://example.com/avatar.jpg",
                    "en_name": "魏航杰",
                    "name": "魏航杰",
                    "user_id": {
                        "open_id": "ou_f6e6ae41f917b4e282ef4951cfe2cf6f",
                        "union_id": "on_2d7e2db5752950a26bdeb8ae600729ae",
                        "user_id": "a6fcb8bb",
                    },
                }
            ]
        },
        "field_value": '{"users":[{"userId":"7524554713046745089","name":"魏航杰","enName":"魏航杰"}]}',
    },
    {"field_id": "fldpeuv5SE", "field_value": "1782268447000"},
    {"field_id": "fldF1byWPT", "field_value": '[{"sequence":"1538","number":"SR26061538"}]'},
]


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=HOST, port=PORT)
