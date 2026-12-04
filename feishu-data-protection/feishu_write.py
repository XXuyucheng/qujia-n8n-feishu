from __future__ import annotations

import time
from typing import Any, Callable, Dict, List, Optional


class FeishuWriteError(RuntimeError):
    pass


NOT_READY = "1254607"
RETRY_DELAYS = (1, 2, 4)


def compact_fields(fields: Dict[str, Any]) -> Dict[str, Any]:
    cleaned: Dict[str, Any] = {}
    for key, value in (fields or {}).items():
        if value is None or value == "" or value == []:
            continue
        cleaned[str(key)] = value
    return cleaned


def format_feishu_error(response: Any, fallback: str) -> str:
    code = str(getattr(response, "code", "") or "").strip()
    message = str(getattr(response, "msg", "") or "").strip() or fallback
    if code and not message.startswith(code):
        return f"{code} {message}"
    return message


def call_with_retry(operation: Callable[[], Any], sleep: Callable[[float], None] = time.sleep) -> Any:
    response = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        response = operation()
        if getattr(response, "success", lambda: False)():
            return response
        code = str(getattr(response, "code", "") or "")
        if code != NOT_READY or attempt == len(RETRY_DELAYS):
            break
        sleep(RETRY_DELAYS[attempt])
    raise FeishuWriteError(format_feishu_error(response, "飞书请求失败"))


def _missing(response: Any) -> bool:
    code = str(getattr(response, "code", "") or "")
    message = str(getattr(response, "msg", "") or "").lower()
    if code in {"1254043", "1254018"}:
        return True
    return "not found" in message or "not exist" in message or "不存在" in message


def _as_dict(value: Any) -> Dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value is None:
        return {}
    try:
        import json

        import lark_oapi as lark

        parsed = json.loads(lark.JSON.marshal(value))
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    if hasattr(value, "items"):
        try:
            return dict(value)
        except Exception:
            return {}
    return {}


class FeishuRecordClient:
    def __init__(self, app_id: str, app_secret: str, sdk_client: Any = None, sleep: Callable[[float], None] = time.sleep) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._sdk = sdk_client
        self._sleep = sleep

    def _client(self) -> Any:
        if self._sdk is not None:
            return self._sdk
        if not self._app_id or not self._app_secret:
            raise FeishuWriteError("飞书应用凭据未配置")
        import lark_oapi as lark

        self._sdk = lark.Client.builder().app_id(self._app_id).app_secret(self._app_secret).build()
        return self._sdk

    def _run(self, operation: Callable[[], Any]) -> Any:
        return call_with_retry(operation, self._sleep)

    def get_record(self, app_token: str, table_id: str, record_id: str) -> Optional[Dict[str, Any]]:
        from lark_oapi.api.bitable.v1 import GetAppTableRecordRequest

        request = (
            GetAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .record_id(record_id)
            .build()
        )

        def operation() -> Any:
            return self._client().bitable.v1.app_table_record.get(request)

        try:
            response = self._run(operation)
        except FeishuWriteError as exc:
            if _missing_message(str(exc)):
                return None
            raise
        record = getattr(response.data, "record", None)
        if record is None:
            return None
        return {
            "record_id": getattr(record, "record_id", None) or record_id,
            "fields": _as_dict(getattr(record, "fields", None)),
        }

    def get_record_fields(
        self,
        app_token: str,
        table_id: str,
        record_id: str,
        field_names: List[str],
    ) -> Optional[Dict[str, Any]]:
        from lark_oapi.api.bitable.v1 import (
            BatchGetAppTableRecordRequest,
            BatchGetAppTableRecordRequestBody,
        )

        body = (
            BatchGetAppTableRecordRequestBody.builder()
            .record_ids([record_id])
            .automatic_fields(False)
            .with_shared_url(False)
            .build()
        )
        if field_names:
            body.field_names = list(field_names)
        request = (
            BatchGetAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(body)
            .build()
        )

        def operation() -> Any:
            return self._client().bitable.v1.app_table_record.batch_get(request)

        try:
            response = self._run(operation)
        except FeishuWriteError as exc:
            if _missing_message(str(exc)):
                return None
            raise
        records = getattr(response.data, "records", None) or []
        absent = set(getattr(response.data, "absent_record_ids", None) or [])
        if record_id in absent or not records:
            return None
        for record in records:
            found_id = getattr(record, "record_id", None) or record_id
            if str(found_id) != record_id:
                continue
            return {"record_id": str(found_id), "fields": _as_dict(getattr(record, "fields", None))}
        return None

    def batch_user_names(self, open_ids: List[str]) -> tuple[Dict[str, str], List[str]]:
        from lark_oapi.api.contact.v3 import BatchUserRequest

        found: Dict[str, str] = {}
        missing: List[str] = []
        for start in range(0, len(open_ids), 50):
            chunk = open_ids[start : start + 50]
            request = (
                BatchUserRequest.builder()
                .user_ids(chunk)
                .user_id_type("open_id")
                .build()
            )

            def operation(current=request) -> Any:
                return self._client().contact.v3.user.batch(current)

            try:
                response = self._run(operation)
            except FeishuWriteError:
                missing.extend(chunk)
                continue
            items = getattr(getattr(response, "data", None), "items", None) or []
            seen = set()
            for item in items:
                open_id = str(getattr(item, "open_id", "") or "")
                name = str(getattr(item, "name", "") or "").strip()
                if open_id and name:
                    found[open_id] = name
                    seen.add(open_id)
            missing.extend(open_id for open_id in chunk if open_id not in seen)
        return found, missing

    def update_record(self, app_token: str, table_id: str, record_id: str, fields: Dict[str, Any]) -> None:
        from lark_oapi.api.bitable.v1 import AppTableRecord, UpdateAppTableRecordRequest

        body = AppTableRecord.builder().fields(compact_fields(fields)).build()
        request = (
            UpdateAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .record_id(record_id)
            .request_body(body)
            .build()
        )
        self._run(lambda: self._client().bitable.v1.app_table_record.update(request))

    def create_record(self, app_token: str, table_id: str, fields: Dict[str, Any]) -> str:
        from lark_oapi.api.bitable.v1 import AppTableRecord, CreateAppTableRecordRequest

        body = AppTableRecord.builder().fields(compact_fields(fields)).build()
        request = (
            CreateAppTableRecordRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .request_body(body)
            .build()
        )
        response = self._run(lambda: self._client().bitable.v1.app_table_record.create(request))
        record = getattr(response.data, "record", None)
        new_id = getattr(record, "record_id", None) if record is not None else None
        if not new_id:
            raise FeishuWriteError("飞书没有返回新记录 id")
        return str(new_id)


def _missing_message(message: str) -> bool:
    text = message.lower()
    return "1254043" in text or "1254018" in text or "not found" in text or "不存在" in text
