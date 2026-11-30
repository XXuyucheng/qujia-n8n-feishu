import os
import unittest
from unittest.mock import patch

from table_registry import TableRegistryError, get_table_ref, load_table_registry


class TableRegistryTests(unittest.TestCase):
    def test_reads_per_table_app_token_and_yaml_fields(self):
        config = {
            "tables": {
                "invoice_applications": {
                    "name": "发票申请表",
                    "table_id": "tblInvoiceExample",
                    "app_token": "basExampleInvoice",
                    "fields": [{"id": "fldA", "type": 1, "name": "开票内容"}],
                }
            }
        }
        registry = load_table_registry(config, default_app_token="")
        ref = registry["invoice_applications"]
        self.assertEqual(ref.name, "发票申请表")
        self.assertEqual(ref.table_id, "tblInvoiceExample")
        self.assertEqual(ref.app_token, "basExampleInvoice")
        self.assertEqual(ref.fields[0]["name"], "开票内容")

    def test_falls_back_to_default_app_token(self):
        config = {
            "tables": {
                "income_records": {
                    "name": "业务收入记录",
                    "table_id": "tblIncomeExample",
                    "fields": [],
                }
            }
        }
        registry = load_table_registry(config, default_app_token="basFromEnv")
        self.assertEqual(registry["income_records"].app_token, "basFromEnv")

    def test_resolve_prefers_table_key(self):
        config = {
            "tables": {
                "income_records": {
                    "name": "业务收入记录",
                    "table_id": "tblIncomeExample",
                    "app_token": "bas1",
                    "fields": [],
                },
                "quote_records": {
                    "name": "订单记录",
                    "table_id": "tblQuoteExample",
                    "app_token": "bas1",
                    "fields": [],
                },
            }
        }
        registry = load_table_registry(config)
        ref = get_table_ref(
            registry,
            table_key="income_records",
            table_id="tblQuoteExample",
        )
        self.assertEqual(ref.table_key, "income_records")

    def test_missing_app_token_raises_clear_error(self):
        config = {
            "tables": {
                "income_records": {
                    "name": "业务收入记录",
                    "table_id": "tblIncomeExample",
                    "fields": [],
                }
            }
        }
        with self.assertRaises(TableRegistryError) as ctx:
            load_table_registry(config, default_app_token="")
        self.assertIn("income_records", str(ctx.exception))
        self.assertNotIn("bas", str(ctx.exception).lower())


if __name__ == "__main__":
    unittest.main()
