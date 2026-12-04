from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

import yaml


@dataclass
class TableRef:
    key: str
    name: str
    table_id: str
    app_token: str = ""
    baseline_lock: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AppConfig:
    tables: Dict[str, TableRef]

    def by_key(self, table_key: str) -> Optional[TableRef]:
        return self.tables.get(table_key)

    def by_id(self, table_id: str) -> Optional[TableRef]:
        wanted = str(table_id or "")
        for table in self.tables.values():
            if table.table_id == wanted:
                return table
        return None


def default_config_path() -> Path:
    env = os.environ.get("DATA_PROTECTION_CONFIG_PATH", "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parent / "config.yaml"


def load_config(path: Optional[Path] = None) -> AppConfig:
    config_path = path or default_config_path()
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    raw_tables = data.get("tables") or {}
    if not isinstance(raw_tables, dict) or not raw_tables:
        raise ValueError(f"Config {config_path} must contain tables")
    tables: Dict[str, TableRef] = {}
    for key, raw in raw_tables.items():
        if not isinstance(raw, dict):
            raise ValueError(f"Table {key} must be a mapping")
        token = str(raw.get("app_token") or "").strip()
        token_env = str(raw.get("app_token_env") or "").strip()
        if not token and token_env:
            token = os.environ.get(token_env, "").strip()
        baseline = raw.get("baseline_lock") or {}
        if not isinstance(baseline, dict):
            baseline = {}
        tables[str(key)] = TableRef(
            key=str(key),
            name=str(raw.get("name") or key),
            table_id=str(raw.get("table_id") or "").strip(),
            app_token=token,
            baseline_lock=dict(baseline),
        )
    return AppConfig(tables=tables)
