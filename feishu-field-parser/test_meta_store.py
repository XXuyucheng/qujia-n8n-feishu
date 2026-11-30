import tempfile
import unittest
from pathlib import Path

from meta_store import FieldMetaStore


class FieldMetaStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = FieldMetaStore(Path(self.tmp.name) / "parser_state.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_bootstrap_creates_ready_version_one(self):
        fields = [{"id": "fldA", "type": 1, "name": "名称"}]
        version = self.store.import_bootstrap("invoice_applications", fields)
        self.assertEqual(version.version, 1)
        self.assertEqual(version.source, "yaml")
        self.assertEqual(version.status, "ready")
        self.assertIsNotNone(version.ready_at)
        ready = self.store.get_ready("invoice_applications")
        self.assertEqual(ready.fields_meta[0]["name"], "名称")

    def test_bootstrap_is_idempotent_when_ready_exists(self):
        fields = [{"id": "fldA", "type": 1, "name": "名称"}]
        first = self.store.import_bootstrap("invoice_applications", fields)
        second = self.store.import_bootstrap(
            "invoice_applications",
            [{"id": "fldA", "type": 1, "name": "不应覆盖"}],
        )
        self.assertEqual(first.version, second.version)
        self.assertEqual(self.store.get_ready("invoice_applications").fields_meta[0]["name"], "名称")

    def test_begin_update_increments_version_and_hides_draft_from_get_ready(self):
        self.store.import_bootstrap(
            "flow_records",
            [{"id": "fldA", "type": 1, "name": "旧"}],
        )
        draft = self.store.begin_update("flow_records", "scheduled_pull")
        self.assertEqual(draft.version, 2)
        self.assertEqual(draft.status, "updating")
        self.assertEqual(self.store.get_status("flow_records"), "updating")
        ready = self.store.get_ready("flow_records")
        self.assertEqual(ready.version, 1)
        self.assertEqual(ready.fields_meta[0]["name"], "旧")

    def test_complete_update_publishes_new_ready_version(self):
        self.store.import_bootstrap("flow_records", [{"id": "fldA", "type": 1, "name": "旧"}])
        draft = self.store.begin_update("flow_records", "event")
        done = self.store.complete_update(
            "flow_records",
            draft.version,
            [{"id": "fldA", "type": 1, "name": "新"}],
            "event",
        )
        self.assertEqual(done.status, "ready")
        ready = self.store.get_ready("flow_records")
        self.assertEqual(ready.version, 2)
        self.assertEqual(ready.source, "event")
        self.assertEqual(ready.fields_meta[0]["name"], "新")

    def test_fail_update_keeps_previous_ready_and_records_error(self):
        self.store.import_bootstrap("flow_records", [{"id": "fldA", "type": 1, "name": "旧"}])
        draft = self.store.begin_update("flow_records", "scheduled_pull")
        failed = self.store.fail_update("flow_records", draft.version, "list fields timeout")
        self.assertEqual(failed.status, "failed")
        self.assertIn("timeout", failed.error)
        self.assertEqual(self.store.get_ready("flow_records").version, 1)
        self.assertEqual(self.store.get_status("flow_records"), "failed")
        self.assertEqual(self.store.get_latest("flow_records").status, "failed")

    def test_begin_update_while_updating_returns_same_draft(self):
        self.store.import_bootstrap("quote_records", [{"id": "fldA", "type": 1, "name": "A"}])
        first = self.store.begin_update("quote_records", "event")
        second = self.store.begin_update("quote_records", "scheduled_pull")
        self.assertEqual(first.version, second.version)
        self.assertEqual(second.status, "updating")

    def test_tables_are_isolated(self):
        self.store.import_bootstrap("flow_records", [{"id": "fldA", "type": 1, "name": "流水"}])
        self.store.begin_update("flow_records", "event")
        self.store.import_bootstrap("invoice_applications", [{"id": "fldB", "type": 1, "name": "发票"}])
        self.assertEqual(self.store.get_status("invoice_applications"), "ready")
        self.assertEqual(self.store.get_status("flow_records"), "updating")


if __name__ == "__main__":
    unittest.main()
