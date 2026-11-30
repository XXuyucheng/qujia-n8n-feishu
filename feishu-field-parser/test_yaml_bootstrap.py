import os
import tempfile
import unittest
from pathlib import Path

from meta_store import FieldMetaStore
from table_registry import load_table_registry


class YamlBootstrapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["FIELD_PARSER_DATA_DIR"] = self.tmp.name
        os.environ["FIELD_PARSER_SYNC_ENABLED"] = "false"
        os.environ["FEISHU_BASE_ID"] = "basTestDefault"
        import importlib
        import app as app_module

        importlib.reload(app_module)
        self.app_module = app_module

    def tearDown(self):
        self.tmp.cleanup()

    def test_bootstrap_imports_yaml_fields_once(self):
        store = FieldMetaStore(Path(self.tmp.name) / "parser_state.sqlite")
        config = self.app_module.load_config()
        registry = load_table_registry(config, default_app_token="basTestDefault")
        self.app_module.bootstrap_from_yaml(store, registry)
        ready = store.get_ready("invoice_applications")
        self.assertEqual(ready.version, 1)
        self.assertEqual(ready.source, "yaml")
        names = {field["name"] for field in ready.fields_meta}
        self.assertIn("开票状态", names)
        self.app_module.bootstrap_from_yaml(store, registry)
        self.assertEqual(store.get_ready("invoice_applications").version, 1)

    def test_parse_records_uses_ready_meta_and_reports_version(self):
        store = FieldMetaStore(Path(self.tmp.name) / "parser_state.sqlite")
        store.import_bootstrap(
            "quote_records",
            [{"id": "fldPlanner", "type": 11, "name": "策划师"}],
        )
        self.app_module.set_runtime(store=store)
        result = self.app_module.parse_records(
            "quote_records",
            [{"field_id": "fldPlanner", "field_value": '{"users":[{"name":"阿铭"}]}'}],
        )
        self.assertEqual(result["object"]["策划师"], "阿铭")
        self.assertEqual(result["field_meta_version"], 1)
        self.assertEqual(result["meta_status"], "ready")

    def test_yaml_fallback_when_store_empty(self):
        result = self.app_module.parse_records(
            "income_records",
            self.app_module.SAMPLE_INPUT,
        )
        self.assertEqual(result["object"]["类型"], "业务收入-定金")
        self.assertIsNone(result["field_meta_version"])
        self.assertEqual(result["meta_status"], "yaml_fallback")


if __name__ == "__main__":
    unittest.main()
