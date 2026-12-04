from __future__ import annotations

from pathlib import Path


SNAPSHOT_WEBHOOK = "http://feishu-data-protection:8070/api/events"


def _route_spans(lines: list[str]) -> list[tuple[int, int]]:
    starts = [index for index, line in enumerate(lines) if line.startswith("  - name:")]
    spans = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(lines)
        spans.append((start, end))
    return spans


def _is_bypass(block: str) -> bool:
    for line in block.splitlines():
        if line.strip().startswith("continue_matching:"):
            return line.split(":", 1)[1].strip().lower() == "true"
    return False


def _has_table(block: str, table_id: str) -> bool:
    return any(line.strip() == f"table_id: {table_id}" for line in block.splitlines())


def append_bypass_route(text: str, table_key: str, table_id: str, app_token: str = "") -> tuple[str, str]:
    """在最后一条旁路路由后面追加一条。返回新文本和 added / exists / missing。"""
    lines = text.splitlines(keepends=True)
    spans = _route_spans(lines)
    last_end = None
    for start, end in spans:
        block = "".join(lines[start:end])
        if _is_bypass(block) and _has_table(block, table_id):
            return text, "exists"
        if _is_bypass(block):
            last_end = end
    if last_end is None:
        return text, "missing"
    route_name = f"snapshot-{table_key}"
    body = "".join(lines)
    suffix = 2
    while f"name: {route_name}\n" in body:
        route_name = f"snapshot-{table_key}-{suffix}"
        suffix += 1
    token_line = f"    app_token: {app_token}\n" if str(app_token or "").strip() else ""
    chunk = (
        f"  - name: {route_name}\n"
        "    enabled: true\n"
        "    dispatch_enabled: true\n"
        "    continue_matching: true\n"
        "    event_type: drive.file.bitable_record_changed_v1\n"
        f"{token_line}"
        f"    table_id: {table_id}\n"
        "    actions: [record_added, record_edited, record_deleted]\n"
        f"    n8n_webhook_url: {SNAPSHOT_WEBHOOK}\n"
        "    max_attempts: 2\n"
        "    timeout_seconds: 20\n"
    )
    updated = "".join(lines[:last_end]) + chunk + "".join(lines[last_end:])
    return updated, "added"


def write_bypass_route(path: Path, table_key: str, table_id: str, app_token: str = "") -> str:
    if not path.exists():
        return "missing"
    text = path.read_text(encoding="utf-8")
    updated, status = append_bypass_route(text, table_key, table_id, app_token)
    if status == "added":
        path.write_text(updated, encoding="utf-8")
    return status
