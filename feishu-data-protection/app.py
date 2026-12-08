from __future__ import annotations

import logging
import os
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from auth import read_session, role_allows, sign_session, verify_password
from config_loader import AppConfig, load_config
from db import PostgresStore
from feishu_write import FeishuRecordClient
from ingest import coerce_time
from parser_client import ParserClient
from people import apply_person_labels, label_people
from service import (
    RestoreError,
    add_protected_table,
    bootstrap_admin,
    build_restore_preview,
    confirm_restore,
    drain_once,
    handle_listener_event,
    history,
    manual_lock,
    manual_unlock,
    merge_config,
    seed_protected_tables,
    seed_settings,
)
from ui import (
    audits_page,
    history_page,
    lock_page,
    login_page,
    message_page,
    restore_page,
    settings_page,
    snapshot_detail_page,
    snapshot_list_page,
    tables_page,
)

logger = logging.getLogger("feishu-data-protection")
COOKIE = "snapshot_session"
_runtime: Dict[str, Any] = {
    "store": None,
    "parser": None,
    "feishu": None,
    "config": None,
    "session_secret": "",
    "stop": None,
}


def set_runtime(**kwargs: Any) -> None:
    _runtime.update(kwargs)


def get_store() -> Any:
    store = _runtime.get("store")
    if store is None:
        raise HTTPException(status_code=503, detail="Snapshot store is unavailable")
    return store


def get_config() -> AppConfig:
    config = _runtime.get("config")
    if config is None:
        raise HTTPException(status_code=503, detail="Config is unavailable")
    store = _runtime.get("store")
    if store is None:
        return config
    return merge_config(config, store.list_protected_tables())


def init_from_env() -> None:
    secret = os.environ.get("SNAPSHOT_SESSION_SECRET", "").strip()
    if not secret:
        raise RuntimeError("SNAPSHOT_SESSION_SECRET is required")
    dsn = os.environ.get("SNAPSHOT_DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("SNAPSHOT_DATABASE_URL is required")
    store = PostgresStore(dsn)
    store.migrate()
    store.repair_manual_locks()
    config = load_config()
    seed_settings(store, config)
    seed_protected_tables(store, config)
    bootstrap_admin(
        store,
        os.environ.get("SNAPSHOT_ADMIN_USER", "admin").strip(),
        os.environ.get("SNAPSHOT_ADMIN_PASSWORD", ""),
    )
    parser = ParserClient(os.environ.get("FIELD_PARSER_BASE_URL", "http://feishu-field-parser:8020"))
    feishu = FeishuRecordClient(
        os.environ.get("FEISHU_APP_ID", ""),
        os.environ.get("FEISHU_APP_SECRET", ""),
    )
    set_runtime(
        store=store,
        parser=parser,
        feishu=feishu,
        config=config,
        session_secret=secret,
    )


def start_worker() -> None:
    stop = threading.Event()

    def loop() -> None:
        interval = float(os.environ.get("SNAPSHOT_QUEUE_POLL_SECONDS", "15"))
        while not stop.wait(interval):
            try:
                drain_once(get_store(), _runtime["parser"], get_config(), _runtime.get("feishu"))
            except Exception:
                logger.exception("snapshot queue drain failed")

    thread = threading.Thread(target=loop, name="snapshot-queue", daemon=True)
    thread.start()
    _runtime["stop"] = stop
    _runtime["worker"] = thread


def stop_worker() -> None:
    stop = _runtime.get("stop")
    if stop is not None:
        stop.set()


@asynccontextmanager
async def lifespan(app: FastAPI):
    owned = False
    if _runtime.get("store") is None:
        init_from_env()
        owned = True
        start_worker()
    yield
    if owned:
        stop_worker()


app = FastAPI(title="飞书多维表格数据保护", lifespan=lifespan)


def current_user(request: Request) -> Optional[Dict[str, Any]]:
    token = request.cookies.get(COOKIE, "")
    payload = read_session(token, str(_runtime.get("session_secret") or ""))
    if payload is None:
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and datetime.now(timezone.utc).timestamp() > float(exp):
        return None
    return payload


def redirect_login() -> RedirectResponse:
    return RedirectResponse("/login", status_code=303)


def table_choices() -> list:
    config = get_config()
    return [{"key": table.key, "name": table.name} for table in config.tables.values()]


def parse_filter_time(value: str) -> Optional[datetime]:
    text = (value or "").strip()
    if not text:
        return None
    parsed = coerce_time(text)
    if parsed is not None and "T" in text and "+" not in text and not text.endswith("Z"):
        from zoneinfo import ZoneInfo

        local = datetime.fromisoformat(text)
        if local.tzinfo is None:
            local = local.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        return local.astimezone(timezone.utc)
    return parsed


@app.get("/health")
def health() -> Dict[str, str]:
    return {"status": "ok"}


@app.post("/api/events")
def api_events(payload: Dict[str, Any]) -> Dict[str, int]:
    return handle_listener_event(get_store(), _runtime["parser"], get_config(), payload, _runtime.get("feishu"))


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    if current_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    return HTMLResponse(login_page())


@app.post("/login")
def login_submit(username: str = Form(""), password: str = Form("")) -> HTMLResponse:
    name = username.strip()
    user = get_store().get_user(name) if name else None
    if user is None or not verify_password(password, user["password_hash"]):
        return HTMLResponse(login_page("账号或口令不对"), status_code=401)
    exp = (datetime.now(timezone.utc) + timedelta(hours=12)).timestamp()
    token = sign_session(
        {"username": user["username"], "role": user["role"], "exp": exp},
        str(_runtime.get("session_secret") or ""),
    )
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax", path="/")
    return response


@app.post("/logout")
def logout() -> RedirectResponse:
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response


@app.get("/", response_class=HTMLResponse)
def snapshot_index(
    request: Request,
    table_key: str = "",
    record_id: str = "",
    changed_by: str = "",
    changed_from: str = "",
    changed_to: str = "",
) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    store = get_store()
    changed_from_at = parse_filter_time(changed_from)
    changed_to_at = parse_filter_time(changed_to)
    needle = changed_by.strip()
    if needle and not needle.startswith("ou_"):
        label_people(
            store,
            _runtime.get("feishu"),
            store.distinct_open_ids(
                table_key=table_key.strip(),
                record_id=record_id.strip(),
                changed_from=changed_from_at,
                changed_to=changed_to_at,
            ),
        )
    rows = store.search_snapshots(
        table_key=table_key.strip(),
        record_id=record_id.strip(),
        changed_by=needle,
        changed_from=changed_from_at,
        changed_to=changed_to_at,
    )
    _label_rows(rows)
    filters = {
        "table_key": table_key,
        "record_id": record_id,
        "changed_by": changed_by,
        "changed_from": changed_from,
        "changed_to": changed_to,
    }
    return HTMLResponse(snapshot_list_page(user, rows, table_choices(), filters))


@app.get("/snapshots/{snapshot_id}", response_class=HTMLResponse)
def snapshot_detail(snapshot_id: int, request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    row = get_store().get_snapshot(snapshot_id)
    if row is None:
        return HTMLResponse(message_page(user, "没有这张快照", "快照不存在"), status_code=404)
    _label_rows([row])
    return HTMLResponse(snapshot_detail_page(user, row, role_allows(user["role"], "operator")))


@app.get("/records/{table_key}/{record_id}", response_class=HTMLResponse)
def record_history(table_key: str, record_id: str, request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    rows = history(get_store(), table_key, record_id)
    _label_rows(rows)
    return HTMLResponse(history_page(user, table_key, record_id, rows))


@app.get("/restore/{snapshot_id}", response_class=HTMLResponse)
def restore_preview(snapshot_id: int, request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    if not role_allows(user["role"], "operator"):
        return HTMLResponse(message_page(user, "没有权限", "查询账号不能恢复记录"), status_code=403)
    try:
        preview = build_restore_preview(get_store(), _runtime["feishu"], get_config(), snapshot_id)
    except RestoreError as exc:
        return HTMLResponse(message_page(user, "无法预览", str(exc)), status_code=404)
    return HTMLResponse(restore_page(user, preview, snapshot_id))


@app.post("/restore/{snapshot_id}", response_class=HTMLResponse)
def restore_confirm(snapshot_id: int, request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    if not role_allows(user["role"], "operator"):
        return HTMLResponse(message_page(user, "没有权限", "查询账号不能恢复记录"), status_code=403)
    try:
        preview = confirm_restore(
            get_store(),
            _runtime["feishu"],
            get_config(),
            snapshot_id,
            str(user["username"]),
        )
    except RestoreError as exc:
        preview = exc.preview or {"warnings": [], "changes": [], "skipped": [], "error": str(exc)}
        return HTMLResponse(restore_page(user, preview, snapshot_id), status_code=400)
    target = preview.get("new_record_id") or preview["snapshot"]["record_id"]
    table_key = preview["snapshot"]["table_key"]
    return RedirectResponse(f"/records/{table_key}/{target}", status_code=303)


def _require_lock_admin(request: Request) -> Optional[HTMLResponse]:
    user = current_user(request)
    if user is None:
        return redirect_login()
    if not role_allows(user["role"], "admin"):
        return HTMLResponse(message_page(user, "没有权限", "只有管理员可以手动锁定或解锁"), status_code=403)
    return None


def _render_lock_page(user: Dict[str, Any], error: str = "") -> str:
    store = get_store()
    store.repair_manual_locks()
    return lock_page(user, table_choices(), error, store.list_manual_locks())


@app.get("/lock", response_class=HTMLResponse)
def lock_form(request: Request) -> HTMLResponse:
    denied = _require_lock_admin(request)
    if denied is not None:
        return denied
    return HTMLResponse(_render_lock_page(current_user(request)))


@app.post("/lock", response_class=HTMLResponse)
def lock_submit(
    request: Request,
    table_key: str = Form(""),
    record_id: str = Form(""),
) -> HTMLResponse:
    denied = _require_lock_admin(request)
    if denied is not None:
        return denied
    user = current_user(request)
    try:
        snapshot_id = manual_lock(
            get_store(),
            get_config(),
            table_key.strip(),
            record_id.strip(),
            str(user["username"]),
        )
    except RestoreError as exc:
        return HTMLResponse(_render_lock_page(user, str(exc)), status_code=400)
    return RedirectResponse(f"/snapshots/{snapshot_id}", status_code=303)


@app.post("/lock/unlock", response_class=HTMLResponse)
def lock_unlock(
    request: Request,
    table_key: str = Form(""),
    record_id: str = Form(""),
) -> HTMLResponse:
    denied = _require_lock_admin(request)
    if denied is not None:
        return denied
    user = current_user(request)
    try:
        snapshot_id = manual_unlock(
            get_store(),
            get_config(),
            table_key.strip(),
            record_id.strip(),
            str(user["username"]),
        )
    except RestoreError as exc:
        return HTMLResponse(_render_lock_page(user, str(exc)), status_code=400)
    return RedirectResponse(f"/snapshots/{snapshot_id}", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
def settings_form(request: Request, table_key: str = "") -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    choices = table_choices()
    selected = table_key.strip() or (choices[0]["key"] if choices else "")
    setting = get_store().get_setting(selected) if selected else None
    queue_rows = get_store().list_queue(["待处理", "失败"])
    return HTMLResponse(
        settings_page(
            user,
            choices,
            setting,
            selected,
            queue_rows,
            role_allows(user["role"], "admin"),
        )
    )


@app.post("/settings", response_class=HTMLResponse)
def settings_save(
    request: Request,
    table_key: str = Form(""),
    lock_match: str = Form("all"),
    lock_conditions: str = Form(""),
    ignore_field_names: str = Form(""),
    whitelist: str = Form(""),
    lock_editors: str = Form(""),
    writeback_enabled: str = Form(""),
) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    if not role_allows(user["role"], "admin"):
        return HTMLResponse(message_page(user, "没有权限", "只有管理员能修改规则"), status_code=403)
    key = table_key.strip()
    if get_config().by_key(key) is None:
        return HTMLResponse(message_page(user, "未知的表", "配置里没有这张表"), status_code=400)
    match = lock_match.strip().lower()
    if match not in {"all", "any"}:
        match = "all"
    lock = {"match": match, "conditions": _parse_lock_conditions(lock_conditions)}
    ignore = _split_list(ignore_field_names)
    names = _split_list(whitelist)
    editors = _split_list(lock_editors)
    get_store().upsert_setting(
        key,
        lock,
        {"ignore_field_names": ignore},
        names,
        str(user["username"]),
        writeback_enabled=writeback_enabled.strip() in {"1", "true", "on", "yes"},
        lock_editors=editors,
    )
    return RedirectResponse(f"/settings?table_key={key}", status_code=303)


@app.get("/tables", response_class=HTMLResponse)
def tables_form(request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    return HTMLResponse(tables_page(user, get_store().list_protected_tables(), role_allows(user["role"], "admin")))


@app.post("/tables", response_class=HTMLResponse)
def tables_save(
    request: Request,
    name: str = Form(""),
    table_key: str = Form(""),
    table_id: str = Form(""),
    app_token: str = Form(""),
) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    if not role_allows(user["role"], "admin"):
        return HTMLResponse(message_page(user, "没有权限", "只有管理员能新增保护的表"), status_code=403)
    listener = os.environ.get("LISTENER_CONFIG_PATH", "").strip()
    try:
        result = add_protected_table(
            get_store(),
            name,
            table_key,
            table_id,
            app_token,
            str(user["username"]),
            Path(listener) if listener else None,
        )
    except RestoreError as exc:
        page = tables_page(
            user,
            get_store().list_protected_tables(),
            True,
            str(exc),
        )
        return HTMLResponse(page, status_code=400)
    notice = "已加入保护列表。"
    if result["route"] == "added":
        notice += "监听旁路已写入，下一条事件会转发过来。"
    elif result["route"] == "exists":
        notice += "监听里已经有这张表的旁路。"
    else:
        notice += "没有写到监听配置，事件还不会进来。请设置 LISTENER_CONFIG_PATH。"
    return HTMLResponse(tables_page(user, get_store().list_protected_tables(), True, notice))


@app.get("/audits", response_class=HTMLResponse)
def audit_index(request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    return HTMLResponse(audits_page(user, get_store().list_audits()))


@app.post("/queue/drain")
def queue_drain(request: Request) -> HTMLResponse:
    user = current_user(request)
    if user is None:
        return redirect_login()
    if not role_allows(user["role"], "admin"):
        return HTMLResponse(message_page(user, "没有权限", "只有管理员能重放队列"), status_code=403)
    drain_once(get_store(), _runtime["parser"], get_config(), _runtime.get("feishu"))
    return RedirectResponse("/settings", status_code=303)


def _parse_lock_conditions(value: str) -> list:
    conditions = []
    for line in (value or "").splitlines():
        text = line.strip()
        if "=" not in text:
            continue
        name, equals = text.split("=", 1)
        name = name.strip()
        equals = equals.strip()
        if name and equals:
            conditions.append({"field_name": name, "equals": equals})
    return conditions


def _split_list(value: str) -> list:
    import re

    return [part.strip() for part in re.split(r"[,，\n]", value or "") if part.strip()]


def _label_rows(rows) -> None:
    labels = label_people(get_store(), _runtime.get("feishu"), [row.get("changed_by") or "" for row in rows])
    apply_person_labels(rows, labels)


def main() -> None:
    import uvicorn

    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    port = int(os.environ.get("DATA_PROTECTION_PORT", "8070"))
    uvicorn.run(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
