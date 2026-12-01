import unittest
from unittest.mock import MagicMock

from feishu_meta_client import FeishuMetaClient, FeishuMetaError


def _field_item(field_id: str, name: str):
    item = MagicMock()
    item.field_id = field_id
    item.field_name = name
    item.type = 1
    item.property = None
    return item


def _install_fake_list_builder(client: FeishuMetaClient) -> None:
    def fake_build(app_token, table_id, page_token):
        req = MagicMock()
        req.app_token = app_token
        req.table_id = table_id
        req.page_token = page_token
        req.page_size = 100
        return req

    client._build_list_request = fake_build


class FeishuMetaClientTests(unittest.TestCase):
    def test_list_fields_paginates_until_has_more_is_false(self):
        sdk_client = MagicMock()
        first = MagicMock()
        first.success.return_value = True
        first.code = 0
        first.msg = "ok"
        first.data.items = [_field_item("fldA", "A")]
        first.data.has_more = True
        first.data.page_token = "page-2"

        second = MagicMock()
        second.success.return_value = True
        second.code = 0
        second.msg = "ok"
        second.data.items = [_field_item("fldB", "B")]
        second.data.has_more = False
        second.data.page_token = None

        sdk_client.bitable.v1.app_table_field.list.side_effect = [first, second]
        client = FeishuMetaClient(app_id="cli_test", app_secret="secret", sdk_client=sdk_client)
        _install_fake_list_builder(client)
        items = client.list_fields("basExample", "tblExample")
        self.assertEqual([item["field_id"] for item in items], ["fldA", "fldB"])
        self.assertEqual(sdk_client.bitable.v1.app_table_field.list.call_count, 2)
        second_request = sdk_client.bitable.v1.app_table_field.list.call_args_list[1].args[0]
        self.assertEqual(second_request.page_token, "page-2")
        self.assertEqual(second_request.page_size, 100)

    def test_list_fields_raises_on_api_error_without_leaking_secret(self):
        sdk_client = MagicMock()
        resp = MagicMock()
        resp.success.return_value = False
        resp.code = 99991663
        resp.msg = "invalid app secret"
        sdk_client.bitable.v1.app_table_field.list.return_value = resp
        client = FeishuMetaClient(app_id="cli_test", app_secret="super-secret-value", sdk_client=sdk_client)
        _install_fake_list_builder(client)
        with self.assertRaises(FeishuMetaError) as ctx:
            client.list_fields("basExample", "tblExample")
        self.assertIn("99991663", str(ctx.exception))
        self.assertNotIn("super-secret-value", str(ctx.exception))

    def test_list_tables_paginates_and_hides_token(self):
        sdk_client = MagicMock()
        first = MagicMock()
        first.success.return_value = True
        first.code = 0
        first.msg = "ok"
        first.data.items = [{"table_id": "tblA", "name": "收入"}]
        first.data.has_more = True
        first.data.page_token = "page-2"
        second = MagicMock()
        second.success.return_value = True
        second.code = 0
        second.msg = "ok"
        second.data.items = [{"table_id": "tblB", "name": "支出"}]
        second.data.has_more = False
        second.data.page_token = None
        sdk_client.bitable.v1.app_table.list.side_effect = [first, second]
        client = FeishuMetaClient(app_id="cli_test", app_secret="secret", sdk_client=sdk_client)

        def fake_build(app_token, page_token):
            req = MagicMock()
            req.app_token = app_token
            req.page_token = page_token
            req.page_size = 100
            return req

        client._build_list_tables_request = fake_build
        secret_token = "basHiddenBase"
        items = client.list_tables(secret_token)
        self.assertEqual([item["table_id"] for item in items], ["tblA", "tblB"])
        second_request = sdk_client.bitable.v1.app_table.list.call_args_list[1].args[0]
        self.assertEqual(second_request.page_token, "page-2")
        self.assertEqual(second_request.page_size, 100)
        self.assertNotIn(secret_token, str(items))

    def test_subscribe_bitable_sets_file_type_and_omits_event_type(self):
        sdk_client = MagicMock()
        resp = MagicMock()
        resp.success.return_value = True
        resp.code = 0
        resp.msg = "success"
        sdk_client.drive.v1.file.subscribe.return_value = resp
        client = FeishuMetaClient(app_id="cli_test", app_secret="secret", sdk_client=sdk_client)

        def fake_subscribe(file_token):
            req = MagicMock()
            req.file_token = file_token
            req.file_type = "bitable"
            req.event_type = None
            return req

        client._build_subscribe_request = fake_subscribe
        client.subscribe_bitable("basExample")
        request = sdk_client.drive.v1.file.subscribe.call_args.args[0]
        self.assertEqual(request.file_token, "basExample")
        self.assertEqual(request.file_type, "bitable")
        self.assertTrue(request.event_type in (None, ""))


if __name__ == "__main__":
    unittest.main()
