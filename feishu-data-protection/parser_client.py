from __future__ import annotations

from typing import Any, Dict, List


class ParserError(RuntimeError):
    pass


class ParserClient:
    def __init__(self, base_url: str, http: Any = None) -> None:
        self.base_url = base_url.rstrip("/")
        self._http = http

    def _client(self) -> Any:
        if self._http is not None:
            return self._http
        import httpx

        self._http = httpx.Client(timeout=20)
        return self._http

    def table_status(self, table_key: str) -> str:
        try:
            response = self._client().get(f"{self.base_url}/api/meta")
            response.raise_for_status()
        except ParserError:
            raise
        except Exception as exc:
            raise ParserError(str(exc)) from exc
        for table in response.json().get("tables") or []:
            if table.get("key") == table_key:
                return str(table.get("meta_status") or "yaml_fallback")
        raise ParserError(f"Unknown table_key: {table_key}")

    def parse(self, table_key: str, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        try:
            response = self._client().post(
                f"{self.base_url}/api/parse",
                json={"table_key": table_key, "records": records, "format": "object"},
            )
        except Exception as exc:
            raise ParserError(str(exc)) from exc
        if response.status_code >= 400:
            raise ParserError(response.text[:500])
        body = response.json()
        if not isinstance(body, dict):
            raise ParserError("字段解析服务返回了无法识别的内容")
        return body

    def ready_meta(self, table_key: str) -> Dict[str, Any]:
        try:
            response = self._client().get(
                f"{self.base_url}/api/meta/ready",
                params={"table_key": table_key},
            )
        except Exception as exc:
            raise ParserError(str(exc)) from exc
        if response.status_code >= 400:
            raise ParserError(response.text[:500])
        body = response.json()
        return {
            "version": body.get("version"),
            "status": body.get("status") or "",
            "source": body.get("source") or "",
            "fields": body.get("fields") or [],
        }
