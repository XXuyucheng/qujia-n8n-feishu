from __future__ import annotations

import json
from typing import Any, Dict, List, Optional


class FeishuMetaError(RuntimeError):
    pass


def _to_dict(item: Any) -> Dict[str, Any]:
    if isinstance(item, dict):
        return item
    try:
        import lark_oapi as lark

        return json.loads(lark.JSON.marshal(item))
    except Exception:
        result: Dict[str, Any] = {}
        for key in (
            "field_id",
            "field_name",
            "id",
            "name",
            "type",
            "property",
            "ui_type",
            "is_primary",
            "table_id",
        ):
            if hasattr(item, key):
                value = getattr(item, key)
                if value is None:
                    continue
                if key == "property" and not isinstance(value, (dict, list, str, int, float, bool)):
                    nested = _to_dict(value)
                    if nested:
                        result[key] = nested
                    continue
                if isinstance(value, (str, int, float, bool, list, dict)):
                    result[key] = value
        return result


class FeishuMetaClient:
    def __init__(
        self,
        app_id: str,
        app_secret: str,
        sdk_client: Optional[Any] = None,
    ) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._sdk_client = sdk_client

    def _client(self) -> Any:
        if self._sdk_client is not None:
            return self._sdk_client
        import lark_oapi as lark

        self._sdk_client = (
            lark.Client.builder()
            .app_id(self._app_id)
            .app_secret(self._app_secret)
            .build()
        )
        return self._sdk_client

    def _build_list_request(self, app_token: str, table_id: str, page_token: Optional[str]) -> Any:
        from lark_oapi.api.bitable.v1 import ListAppTableFieldRequest

        builder = (
            ListAppTableFieldRequest.builder()
            .app_token(app_token)
            .table_id(table_id)
            .page_size(100)
        )
        if page_token:
            builder = builder.page_token(page_token)
        return builder.build()

    def list_fields(self, app_token: str, table_id: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        page_token = None
        while True:
            request = self._build_list_request(app_token, table_id, page_token)
            response = self._client().bitable.v1.app_table_field.list(request)
            if not response.success():
                raise FeishuMetaError(
                    f"list fields failed code={response.code} msg={response.msg}"
                )
            data = response.data
            for item in data.items or []:
                items.append(_to_dict(item))
            if not getattr(data, "has_more", False):
                break
            page_token = getattr(data, "page_token", None)
            if not page_token:
                break
        return items

    def _build_list_tables_request(self, app_token: str, page_token: Optional[str]) -> Any:
        from lark_oapi.api.bitable.v1 import ListAppTableRequest

        builder = ListAppTableRequest.builder().app_token(app_token).page_size(100)
        if page_token:
            builder = builder.page_token(page_token)
        return builder.build()

    def list_tables(self, app_token: str) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        page_token = None
        while True:
            request = self._build_list_tables_request(app_token, page_token)
            response = self._client().bitable.v1.app_table.list(request)
            if not response.success():
                raise FeishuMetaError(
                    f"list tables failed code={response.code} msg={response.msg}"
                )
            data = response.data
            for item in data.items or []:
                raw = _to_dict(item)
                table_id = str(raw.get("table_id") or "").strip()
                if not table_id:
                    continue
                items.append({"table_id": table_id, "name": str(raw.get("name") or table_id)})
            if not getattr(data, "has_more", False):
                break
            page_token = getattr(data, "page_token", None)
            if not page_token:
                break
        return items

    def _build_subscribe_request(self, file_token: str) -> Any:
        from lark_oapi.api.drive.v1 import SubscribeFileRequest

        return (
            SubscribeFileRequest.builder()
            .file_token(file_token)
            .file_type("bitable")
            .build()
        )

    def subscribe_bitable(self, file_token: str) -> None:
        request = self._build_subscribe_request(file_token)
        response = self._client().drive.v1.file.subscribe(request)
        if not response.success():
            raise FeishuMetaError(
                f"subscribe bitable failed code={response.code} msg={response.msg}"
            )
