from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List


class TableRegistryError(ValueError):
    pass


@dataclass
class TableRef:
    table_key: str
    name: str
    table_id: str
    app_token: str
    fields: List[Dict[str, Any]] = field(default_factory=list)


def load_table_registry(config: Dict[str, Any], default_app_token: str = "") -> Dict[str, TableRef]:
    tables = config.get("tables")
    if not isinstance(tables, dict) or not tables:
        raise TableRegistryError("Config must contain non-empty tables mapping")
    registry: Dict[str, TableRef] = {}
    missing: List[str] = []
    for key, raw in tables.items():
        if not isinstance(raw, dict):
            raise TableRegistryError(f"Table {key} must be a mapping")
        app_token = str(raw.get("app_token") or default_app_token or "").strip()
        table_id = str(raw.get("table_id") or "").strip()
        if not table_id:
            raise TableRegistryError(f"Table {key} is missing table_id")
        if not app_token:
            missing.append(str(key))
            continue
        registry[str(key)] = TableRef(
            table_key=str(key),
            name=str(raw.get("name") or key),
            table_id=table_id,
            app_token=app_token,
            fields=list(raw.get("fields") or []),
        )
    if missing:
        raise TableRegistryError(
            "These tables have no app_token in config and no default app token fallback: "
            + ", ".join(missing)
        )
    return registry


def get_table_ref(
    registry: Dict[str, TableRef],
    table_key: str = "",
    table_id: str = "",
) -> TableRef:
    key = (table_key or "").strip()
    if key:
        if key not in registry:
            raise TableRegistryError(f"Unknown table_key: {key}")
        return registry[key]
    tid = (table_id or "").strip()
    if not tid:
        raise TableRegistryError("table_key or table_id is required")
    for ref in registry.values():
        if ref.table_id == tid:
            return ref
    raise TableRegistryError(f"Unknown table_id: {tid}")
