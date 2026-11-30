import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from meta_store import FieldMetaStore
from parse_queue import ParseQueue
from sync_service import SyncService
from table_registry import TableRef


def _ref(key="flow_records", fields=None):
    return TableRef(
        table_key=key,
        name="流水表",
        table_id="tblFlowExample",
        app_token="basExample",
        fields=fields or [{"id": "fldA", "type": 1, "name": "网银收支备注"}],
    )


class SyncServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db = Path(self.tmp.name) / "parser_state.sqlite"
        self.store = FieldMetaStore(db)
        self.queue = ParseQueue(db)
        self.client = MagicMock()
        self.parse_func = MagicMock(return_value={"object": {"网银收支备注": "测试"}, "warnings": []})
        self.sink = MagicMock()
        self.service = SyncService(
            store=self.store,
            queue=self.queue,
            client=self.client,
            registry={"flow_records": _ref(), "invoice_applications": _ref("invoice_applications")},
            parse_func=self.parse_func,
            parsed_sink=self.sink,
        )
        self.store.import_bootstrap("flow_records", [{"id": "fldA", "type": 1, "name": "网银收支备注"}])

    def tearDown(self):
        self.tmp.cleanup()

    def test_unchanged_pull_does_not_enter_updating(self):
        self.client.list_fields.return_value = [
            {"field_id": "fldA", "field_name": "网银收支备注", "type": 1}
        ]
        result = self.service.sync_table("flow_records", source="scheduled_pull")
        self.assertFalse(result["changed"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["version"], 1)
        self.assertEqual(self.store.get_status("flow_records"), "ready")
        self.client.list_fields.assert_called_once_with("basExample", "tblFlowExample")

    def test_changed_pull_publishes_new_version_and_drains_queue(self):
        self.queue.enqueue(
            "flow_records",
            {"records": [{"field_id": "fldA", "field_value": "测试备注"}]},
            record_id="rec1",
        )
        self.client.list_fields.return_value = [
            {"field_id": "fldA", "field_name": "网银收支备注", "type": 1},
            {"field_id": "fldB", "field_name": "记账日期", "type": 5, "property": {"date_formatter": "yyyy/MM/dd"}},
        ]
        result = self.service.sync_table("flow_records", source="scheduled_pull")
        self.assertTrue(result["changed"])
        self.assertEqual(result["version"], 2)
        self.assertEqual(self.store.get_ready("flow_records").fields_meta[1]["name"], "记账日期")
        self.assertEqual(self.queue.list_retryable("flow_records"), [])
        self.parse_func.assert_called_once()
        self.sink.write_parsed.assert_called_once()
        args, _kwargs = self.sink.write_parsed.call_args
        self.assertEqual(args[2], 2)

    def test_failed_pull_holds_queue_and_keeps_previous_ready(self):
        self.queue.enqueue("flow_records", {"records": []}, record_id="rec1")
        self.client.list_fields.side_effect = RuntimeError("network down")
        result = self.service.sync_table("flow_records", source="scheduled_pull")
        self.assertTrue(result["failed"])
        self.assertEqual(self.store.get_ready("flow_records").version, 1)
        self.assertEqual(self.store.get_status("flow_records"), "failed")
        pending = self.queue.list_retryable("flow_records")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].record_id, "rec1")

    def test_event_handler_resolves_table_and_syncs(self):
        self.client.list_fields.return_value = [
            {"field_id": "fldA", "field_name": "网银收支备注（改名）", "type": 1}
        ]
        payload = {
            "header": {
                "event_id": "evt_test_1",
                "event_type": "drive.file.bitable_field_changed_v1",
            },
            "event": {
                "table_id": "tblFlowExample",
                "action_list": [{"action": "field_edited", "field_id": "fldA"}],
            },
        }
        result = self.service.handle_field_changed_event(payload)
        self.assertTrue(result["changed"])
        self.assertEqual(result["table_key"], "flow_records")
        self.assertEqual(self.store.get_ready("flow_records").source, "event")

    def test_unknown_table_event_is_ignored(self):
        result = self.service.handle_field_changed_event(
            {"event": {"table_id": "tblNotConfigured"}}
        )
        self.assertTrue(result["ignored"])
        self.client.list_fields.assert_not_called()

    def test_enqueue_if_updating_only_for_that_table(self):
        self.store.begin_update("flow_records", "event")
        item = self.service.enqueue_if_updating(
            "flow_records",
            {"records": [{"field_id": "fldA", "field_value": "x"}]},
            record_id="rec9",
        )
        self.assertIsNotNone(item)
        self.assertIsNone(
            self.service.enqueue_if_updating(
                "invoice_applications",
                {"records": []},
                record_id="recOther",
            )
        )
        self.assertEqual(self.queue.count_pending("invoice_applications"), 0)

    def test_drain_marks_failed_item_but_keeps_it(self):
        self.queue.enqueue("flow_records", {"records": [{"field_id": "fldA"}]}, record_id="recBad")
        self.parse_func.side_effect = RuntimeError("boom")
        drained = self.service.drain_table("flow_records")
        self.assertEqual(drained["failed"], 1)
        retryable = self.queue.list_retryable("flow_records")
        self.assertEqual(len(retryable), 1)
        self.assertEqual(retryable[0].status, "failed")
        self.assertEqual(retryable[0].retry_count, 1)


if __name__ == "__main__":
    unittest.main()
