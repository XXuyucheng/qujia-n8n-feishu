from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Sequence

MISS_TTL = timedelta(minutes=10)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def label_people(store: Any, feishu: Any, values: Iterable[str]) -> Dict[str, str]:
    """把当前页里的 ou_ 换成缓存或通讯录里的姓名。查不到时仍用原来的 id。"""
    unique: List[str] = []
    seen = set()
    for value in values:
        text = str(value or "")
        if text.startswith("ou_") and text not in seen:
            seen.add(text)
            unique.append(text)
    names = {text: text for text in unique}
    if not unique:
        return names
    now = datetime.now(timezone.utc)
    cached = store.get_user_name_cache(unique)
    pending: List[str] = []
    for open_id in unique:
        row = cached.get(open_id)
        if row is None:
            pending.append(open_id)
            continue
        stored = str(row.get("name") or "")
        updated = row.get("updated_at")
        if stored:
            names[open_id] = stored
            continue
        if isinstance(updated, datetime) and now - _aware(updated) < MISS_TTL:
            continue
        pending.append(open_id)
    if pending and feishu is not None and hasattr(feishu, "batch_user_names"):
        found, missing = feishu.batch_user_names(pending)
        store.save_user_names(found, missing)
        names.update(found)
    return names


def apply_person_labels(rows: Sequence[Dict[str, Any]], labels: Dict[str, str]) -> None:
    for row in rows:
        raw = str(row.get("changed_by") or "")
        row["changed_by_label"] = labels.get(raw, raw)
