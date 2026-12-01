import tempfile
import unittest
from pathlib import Path

from tracked_store import TrackedTableError, TrackedTableStore


YAML_TABLES = {
    "income_records": {
        "name": "业务收入记录",
        "table_id": "tblIncome",
        "fields": [{"id": "fldA", "name": "类型"}],
    },
    "invoice_applications": {
        "name": "发票申请表",
        "table_id": "tblInvoice",
        "app_token": "basCustomInvoice",
    },
}


class TrackedTableStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = TrackedTableStore(Path(self.tmp.name) / "parser_state.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_yaml_import_once_and_skips_removed_table(self):
        first = self.store.import_missing(YAML_TABLES, default_app_token="basFromEnv")
        second = self.store.import_missing(YAML_TABLES, default_app_token="basFromEnv")
        self.assertEqual(sorted(first), ["income_records", "invoice_applications"])
        self.assertEqual(second, [])
        income = self.store.get("income_records")
        invoice = self.store.get("invoice_applications")
        self.assertEqual(income.token_source, "default")
        self.assertEqual(income.app_token, "")
        self.assertEqual(invoice.token_source, "custom")
        self.assertNotIn("app_token", income.to_public())
        self.store.remove("income_records")
        self.assertIsNone(self.store.get("income_records"))
        again = self.store.import_missing(YAML_TABLES, default_app_token="basFromEnv")
        self.assertEqual(again, [])
        self.assertIsNone(self.store.get("income_records"))

    def test_add_disable_and_readd_after_remove(self):
        created = self.store.add("quote_records", "订单记录", "tblQuote")
        self.assertTrue(created.enabled)
        self.assertEqual(created.to_public()["token_source"], "default")
        paused = self.store.set_enabled("quote_records", False)
        self.assertFalse(paused.enabled)
        self.assertEqual([row.table_key for row in self.store.list_enabled()], [])
        self.store.remove("quote_records")
        revived = self.store.add("quote_records", "订单记录", "tblQuote", app_token="basOther")
        self.assertTrue(revived.enabled)
        self.assertEqual(revived.token_source, "custom")
        with self.assertRaises(TrackedTableError):
            self.store.add("quote_copy", "订单记录", "tblQuote")

    def test_public_view_hides_token(self):
        row = self.store.add("flow_records", "流水表", "tblFlow", app_token="basHidden")
        dumped = str(row.to_public())
        self.assertNotIn("basHidden", dumped)
        self.assertEqual(row.to_public()["token_source"], "custom")


if __name__ == "__main__":
    unittest.main()
