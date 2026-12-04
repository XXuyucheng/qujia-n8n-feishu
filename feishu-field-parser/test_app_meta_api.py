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
from tracked_store import TrackedTableStore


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
        app_module.set_runtime(
            store=None,
            queue=None,
            registry=None,
            sync_service=None,
            tracked=None,
        )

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

    def test_ready_meta_reports_updating_and_previous_fields(self):
        self.store.begin_update("income_records", "event")
        updating = self.http.get("/api/meta/ready", params={"table_key": "income_records"})
        self.assertEqual(updating.status_code, 200)
        body = updating.json()
        self.assertEqual(body["status"], "updating")
        self.assertIsInstance(body["version"], int)
        self.assertTrue(any(field["name"] == "类型" for field in body["fields"]))


class TrackedTableApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db = Path(self.tmp.name) / "parser_state.sqlite"
        store = FieldMetaStore(db)
        queue = ParseQueue(db)
        self.tracked = TrackedTableStore(db)
        self.tracked.add("income_records", "业务收入记录", "tblIncome")
        self.tracked.add("quote_records", "订单记录", "tblQuote")
        store.import_bootstrap(
            "income_records",
            [
                {
                    "id": "fldw9sa0WQ",
                    "type": 3,
                    "name": "类型",
                    "property": {"options": [{"id": "optgUHwD7r", "name": "业务收入-定金"}]},
                }
            ],
        )
        registry: dict = {}
        app_module.set_runtime(
            store=store,
            queue=queue,
            registry=registry,
            tracked=self.tracked,
            sync_service=None,
        )
        app_module.rebuild_enabled_registry()
        self.client_api = MagicMock()
        service = SyncService(
            store=store,
            queue=queue,
            client=self.client_api,
            registry=registry,
            parse_func=app_module.parse_records,
        )
        app_module.set_runtime(sync_service=service)
        self.http = TestClient(app_module.app)

    def tearDown(self):
        app_module.set_runtime(
            store=None,
            queue=None,
            registry=None,
            sync_service=None,
            tracked=None,
        )
        self.tmp.cleanup()

    def test_pause_skips_sync_but_parse_still_works(self):
        paused = self.http.patch("/api/tracked-tables/quote_records", json={"enabled": False})
        self.assertEqual(paused.status_code, 200)
        self.assertFalse(paused.json()["table"]["enabled"])
        self.assertNotIn("app_token", paused.json()["table"])

        self.client_api.list_fields.return_value = [{"field_id": "fldA", "field_name": "A", "type": 1}]
        synced = self.http.post("/api/meta/sync", json={})
        self.assertEqual(synced.status_code, 200)
        called_ids = [call.args[1] for call in self.client_api.list_fields.call_args_list]
        self.assertIn("tblIncome", called_ids)
        self.assertNotIn("tblQuote", called_ids)

        parsed = self.http.post(
            "/api/parse",
            json={
                "table_key": "quote_records",
                "records": [{"field_id": "fldMissing", "field_value": "x"}],
            },
        )
        self.assertEqual(parsed.status_code, 200)
        dropdown = {item["key"] for item in self.http.get("/api/tables").json()["tables"]}
        self.assertNotIn("quote_records", dropdown)
        self.assertIn("income_records", dropdown)

        ignored = self.http.post(
            "/api/field-events",
            json={"event": {"table_id": "tblQuote", "action_list": [{"action": "field_deleted"}]}},
        )
        self.assertEqual(ignored.status_code, 200)
        self.assertTrue(ignored.json()["ignored"])
        self.assertEqual(ignored.json()["reason"], "unknown_table")

    def test_remove_hides_table_from_parse_and_yaml_does_not_restore_it(self):
        removed = self.http.delete("/api/tracked-tables/quote_records")
        self.assertEqual(removed.status_code, 200)
        missing = self.http.post(
            "/api/parse",
            json={"table_key": "quote_records", "records": []},
        )
        self.assertEqual(missing.status_code, 404)
        again = self.tracked.import_missing(
            {"quote_records": {"name": "订单记录", "table_id": "tblQuote"}},
            default_app_token="basTestDefault",
        )
        self.assertEqual(again, [])

    def test_add_syncs_and_response_hides_token(self):
        self.client_api.list_fields.return_value = [
            {"field_id": "fldNew", "field_name": "新列", "type": 1}
        ]
        created = self.http.post(
            "/api/tracked-tables",
            json={
                "table_key": "expense_records",
                "name": "业务支出表",
                "table_id": "tblExpense",
                "app_token": "basShouldStayHidden",
            },
        )
        self.assertEqual(created.status_code, 200)
        body = created.json()
        self.assertEqual(body["table"]["token_source"], "custom")
        self.assertEqual(body["table"]["field_meta_version"], 1)
        self.assertNotIn("basShouldStayHidden", str(body))
        self.assertNotIn("app_token", body["table"])

    def test_add_without_sync_service_does_not_write_row(self):
        app_module.set_runtime(sync_service=None)
        response = self.http.post(
            "/api/tracked-tables",
            json={"table_key": "flow_records", "name": "流水表", "table_id": "tblFlow"},
        )
        self.assertEqual(response.status_code, 503)
        self.assertIsNone(self.tracked.get("flow_records"))

    def test_feishu_table_list_marks_tracked_rows(self):
        self.client_api.list_tables.return_value = [
            {"table_id": "tblIncome", "name": "业务收入记录"},
            {"table_id": "tblOther", "name": "其他"},
        ]
        response = self.http.get("/api/feishu-tables")
        self.assertEqual(response.status_code, 200)
        rows = {item["table_id"]: item for item in response.json()["tables"]}
        self.assertTrue(rows["tblIncome"]["tracked"])
        self.assertFalse(rows["tblOther"]["tracked"])
        self.assertNotIn("basTestDefault", response.text)


if __name__ == "__main__":
    unittest.main()
