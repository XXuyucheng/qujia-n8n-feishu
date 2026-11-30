import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

os.environ["FIELD_PARSER_SYNC_ENABLED"] = "false"
os.environ["FEISHU_BASE_ID"] = "basTestDefault"
_TMP = tempfile.TemporaryDirectory()
os.environ["FIELD_PARSER_DATA_DIR"] = _TMP.name
os.environ.setdefault(
    "FIELD_PARSER_CONFIG_PATH",
    str(Path(__file__).resolve().parent / "config.yaml"),
)

from fastapi.testclient import TestClient

import app as app_module
from meta_store import FieldMetaStore
from parse_queue import ParseQueue
from sync_service import SyncService
from table_registry import load_table_registry


class AppMetaApiTests(unittest.TestCase):
    def setUp(self):
        store = FieldMetaStore(Path(_TMP.name) / "parser_state.sqlite")
        queue = ParseQueue(Path(_TMP.name) / "parser_state.sqlite")
        registry = load_table_registry(app_module.load_config(), default_app_token="basTestDefault")
        app_module.bootstrap_from_yaml(store, registry)
        self.client_api = MagicMock()
        service = SyncService(
            store=store,
            queue=queue,
            client=self.client_api,
            registry=registry,
            parse_func=app_module.parse_records,
        )
        app_module.set_runtime(store=store, queue=queue, registry=registry, sync_service=service)
        self.http = TestClient(app_module.app)
        self.store = store
        self.queue = queue

    def tearDown(self):
        app_module.set_runtime(store=None, queue=None, registry=None, sync_service=None)

    def test_parse_remains_compatible_and_includes_version(self):
        response = self.http.post(
            "/api/parse",
            json={
                "table_key": "income_records",
                "records": app_module.SAMPLE_INPUT,
                "format": "object",
            },
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["object"]["类型"], "业务收入-定金")
        self.assertEqual(body["field_meta_version"], 1)
        self.assertEqual(body["meta_status"], "ready")
        self.assertIn("table_name", body)

    def test_enqueue_if_updating_returns_202(self):
        self.store.begin_update("flow_records", "event")
        response = self.http.post(
            "/api/parse",
            json={
                "table_key": "flow_records",
                "records": [{"field_id": "fldA", "field_value": "x"}],
                "enqueue_if_updating": True,
            },
        )
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertTrue(body["queued"])
        self.assertEqual(body["meta_status"], "updating")
        self.assertIsNotNone(body["queue_item_id"])
        self.assertEqual(self.queue.count_pending("flow_records"), 1)

    def test_parse_without_flag_uses_previous_ready_during_update(self):
        self.store.begin_update("income_records", "event")
        response = self.http.post(
            "/api/parse",
            json={"table_key": "income_records", "records": app_module.SAMPLE_INPUT},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["queued"])
        self.assertEqual(response.json()["object"]["类型"], "业务收入-定金")

    def test_meta_sync_one_table_and_field_event(self):
        self.client_api.list_fields.return_value = [
            {"field_id": "fldNew", "field_name": "新字段", "type": 1}
        ]
        sync_resp = self.http.post("/api/meta/sync", json={"table_key": "flow_records"})
        self.assertEqual(sync_resp.status_code, 200)
        self.assertTrue(sync_resp.json()["changed"])
        event_resp = self.http.post(
            "/api/field-events",
            json={
                "header": {
                    "event_id": "evt_test_2",
                    "event_type": "drive.file.bitable_field_changed_v1",
                },
                "event": {
                    "table_id": self.store.get_ready("flow_records") and
                    app_module.get_table_config("flow_records")["table_id"],
                    "action_list": [{"action": "field_added", "field_id": "fldNew"}],
                },
            },
        )
        self.assertEqual(event_resp.status_code, 200)
        self.assertIn(event_resp.json()["table_key"], {"flow_records"})

    def test_field_event_accepts_listener_envelope(self):
        table_id = app_module.get_table_config("invoice_applications")["table_id"]
        self.client_api.list_fields.return_value = [
            {"field_id": "fldProbe", "field_name": "探测", "type": 1}
        ]
        response = self.http.post(
            "/api/field-events",
            json={
                "route_name": "bitable-field-changed-to-parser",
                "event": {
                    "event_type": "drive.file.bitable_field_changed_v1",
                    "resource": {"table_id": table_id},
                    "raw": {
                        "header": {
                            "event_id": "evt_listener_1",
                            "event_type": "drive.file.bitable_field_changed_v1",
                        },
                        "event": {
                            "table_id": table_id,
                            "action_list": [{"action": "field_added"}],
                        },
                    },
                },
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["table_key"], "invoice_applications")
        self.assertFalse(response.json().get("ignored"))

    def test_parse_queue_endpoints(self):
        enqueued = self.http.post(
            "/api/parse-queue",
            json={
                "table_key": "invoice_applications",
                "record_id": "recDemo",
                "records": [{"field_id": "fldA", "field_value": "1"}],
            },
        )
        self.assertEqual(enqueued.status_code, 200)
        listed = self.http.get("/api/parse-queue", params={"table_key": "invoice_applications"})
        self.assertEqual(listed.status_code, 200)
        self.assertGreaterEqual(listed.json()["pending"], 1)


if __name__ == "__main__":
    unittest.main()
