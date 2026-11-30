from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from meta_normalize import canonical_fields_signature, normalize_fields_list
from meta_store import FieldMetaStore, FieldMetaVersion
from parse_queue import ParseQueue, ParseQueueItem
from table_registry import TableRef, get_table_ref

logger = logging.getLogger("feishu-field-parser")

ParseFunc = Callable[[str, List[Dict[str, Any]]], Dict[str, Any]]


class LoggingParsedSink:
    def write_parsed(self, item: ParseQueueItem, parsed: Dict[str, Any], field_meta_version: int) -> None:
        logger.info(
            "parsed queue item id=%s table_key=%s record_id=%s field_meta_version=%s warnings=%s",
            item.id,
            item.table_key,
            item.record_id,
            field_meta_version,
            len((parsed or {}).get("warnings") or []),
        )


class SyncService:
    def __init__(
        self,
        store: FieldMetaStore,
        queue: ParseQueue,
        client: Any,
        registry: Dict[str, TableRef],
        parse_func: Optional[ParseFunc] = None,
        parsed_sink: Optional[Any] = None,
    ) -> None:
        self.store = store
        self.queue = queue
        self.client = client
        self.registry = registry
        self.parse_func = parse_func
        self.parsed_sink = parsed_sink or LoggingParsedSink()

    def sync_table(self, table_key: str, source: str) -> Dict[str, Any]:
        ref = self.registry[table_key]
        try:
            raw_items = self.client.list_fields(ref.app_token, ref.table_id)
            new_fields = normalize_fields_list(raw_items)
        except Exception as exc:
            draft = self.store.get_latest(table_key)
            if draft is None or draft.status != "updating":
                draft = self.store.begin_update(table_key, source)
            failed = self.store.fail_update(table_key, draft.version, str(exc))
            logger.exception("field meta sync failed table_key=%s version=%s", table_key, failed.version)
            return {
                "table_key": table_key,
                "changed": False,
                "failed": True,
                "status": "failed",
                "version": failed.version,
                "error": str(exc),
            }

        ready = self.store.get_ready(table_key)
        if ready is not None and canonical_fields_signature(ready.fields_meta) == canonical_fields_signature(new_fields):
            return {
                "table_key": table_key,
                "changed": False,
                "failed": False,
                "status": "ready",
                "version": ready.version,
            }

        draft = self.store.begin_update(table_key, source)
        published = self.store.complete_update(table_key, draft.version, new_fields, source)
        drained = self.drain_table(table_key)
        return {
            "table_key": table_key,
            "changed": True,
            "failed": False,
            "status": "ready",
            "version": published.version,
            "field_count": len(new_fields),
            "drained": drained,
        }

    def sync_all(self, source: str = "scheduled_pull") -> List[Dict[str, Any]]:
        return [self.sync_table(table_key, source) for table_key in self.registry]

    def handle_field_changed_event(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
        table_id = str((event or {}).get("table_id") or "").strip()
        try:
            ref = get_table_ref(self.registry, table_id=table_id)
        except Exception:
            return {"ignored": True, "reason": "unknown_table"}
        result = self.sync_table(ref.table_key, source="event")
        result["ignored"] = False
        header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
        result["event_id"] = header.get("event_id")
        actions = event.get("action_list") or []
        result["actions"] = [item.get("action") for item in actions if isinstance(item, dict)]
        return result

    def enqueue_if_updating(
        self,
        table_key: str,
        raw_payload: Dict[str, Any],
        record_id: Optional[str] = None,
        changed_at: Optional[str] = None,
        changed_by: Optional[str] = None,
    ) -> Optional[ParseQueueItem]:
        if self.store.get_status(table_key) != "updating":
            return None
        return self.queue.enqueue(
            table_key,
            raw_payload,
            record_id=record_id,
            changed_at=changed_at,
            changed_by=changed_by,
        )

    def drain_table(self, table_key: str) -> Dict[str, Any]:
        ready = self.store.get_ready(table_key)
        if ready is None or self.parse_func is None:
            return {"done": 0, "failed": 0, "skipped": True}
        done = 0
        failed = 0
        for item in self.queue.list_retryable(table_key):
            try:
                records = item.raw_payload.get("records")
                if records is None:
                    records = item.raw_payload
                parsed = self.parse_func(table_key, records if isinstance(records, list) else [])
                self.parsed_sink.write_parsed(item, parsed, ready.version)
                self.queue.mark_done(item.id, ready.version)
                done += 1
            except Exception as exc:
                self.queue.mark_failed(item.id, str(exc))
                logger.exception(
                    "parse queue item failed id=%s table_key=%s", item.id, table_key
                )
                failed += 1
        return {"done": done, "failed": failed, "skipped": False}
