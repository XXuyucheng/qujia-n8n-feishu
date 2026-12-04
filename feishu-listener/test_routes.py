import json
import os
import unittest
from copy import deepcopy
from pathlib import Path

from app import (
    _chat_ws_enabled,
    _value_matches,
    actions_match,
    canonical_action_name,
    find_bypass_routes,
    find_route,
    normalize_event,
    plan_dispatch,
    route_matches,
)

FIXTURE_PATH = Path(__file__).resolve().parent.parent / "files" / "quote-raw-event-test.json"

QUOTE_EDITED_RAW = {
    "schema": "2.0",
    "header": {
        "event_id": "debug-quote-generation-test-001",
        "create_time": "1779873600000",
        "event_type": "drive.file.bitable_record_changed_v1",
        "tenant_key": "debug",
        "app_id": "cli_a94bb777f63a5bce",
    },
    "event": {
        "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
        "file_type": "bitable",
        "table_id": "tbl91gZyDPCLhlva",
        "update_time": 1779873600,
        "action_list": [
            {
                "action": "record_edited",
                "record_id": "recTestQuoteRoute001",
                "after_value": [
                    {"field_id": "fldGQVeaKb", "field_value": "optDK1JeDR"},
                ],
            }
        ],
    },
}


def load_quote_edited_event():
    if FIXTURE_PATH.exists():
        with FIXTURE_PATH.open("r", encoding="utf-8") as f:
            raw = json.load(f)
    else:
        raw = QUOTE_EDITED_RAW
    return normalize_event(raw)


def make_delete_event():
    event = load_quote_edited_event()
    raw = deepcopy(event["raw"])
    raw["event"]["action_list"] = [
        {
            "action": "record_deleted",
            "record_id": "recDeleted001",
            "before_value": [
                {
                    "field_id": "fldGQVeaKb",
                    "field_value": "optDK1JeDR",
                }
            ],
        }
    ]
    return normalize_event(raw)


def make_added_event():
    event = load_quote_edited_event()
    raw = deepcopy(event["raw"])
    raw["event"]["action_list"] = [
        {
            "action": "record_added",
            "record_id": "recAdded001",
            "after_value": [
                {
                    "field_id": "fldGQVeaKb",
                    "field_value": "optDK1JeDR",
                }
            ],
        }
    ]
    return normalize_event(raw)


def base_route(**overrides):
    route = {
        "name": "test-route",
        "enabled": True,
        "dispatch_enabled": True,
        "event_type": "drive.file.bitable_record_changed_v1",
        "app_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
        "table_id": "tbl91gZyDPCLhlva",
        "n8n_webhook_url": "http://n8n:5678/webhook/test",
    }
    route.update(overrides)
    return route


class CanonicalActionNameTests(unittest.TestCase):
    def test_aliases(self):
        self.assertEqual(canonical_action_name("record_added"), "record_added")
        self.assertEqual(canonical_action_name("added"), "record_added")
        self.assertEqual(canonical_action_name("new"), "record_added")
        self.assertEqual(canonical_action_name("record_edited"), "record_edited")
        self.assertEqual(canonical_action_name("edited"), "record_edited")
        self.assertEqual(canonical_action_name("update"), "record_edited")
        self.assertEqual(canonical_action_name("record_deleted"), "record_deleted")
        self.assertEqual(canonical_action_name("deleted"), "record_deleted")
        self.assertEqual(canonical_action_name("delete"), "record_deleted")


class RouteActionsMatchTests(unittest.TestCase):
    def setUp(self):
        self.edited_event = load_quote_edited_event()
        self.added_event = make_added_event()
        self.deleted_event = make_delete_event()

    def test_backward_compatible_without_actions(self):
        route = base_route()
        self.assertTrue(route_matches(route, self.edited_event))

    def test_record_added_rejects_edited_event(self):
        route = base_route(actions="record_added")
        self.assertFalse(route_matches(route, self.edited_event))

    def test_record_edited_matches_fixture(self):
        route = base_route(actions="record_edited")
        self.assertTrue(route_matches(route, self.edited_event))

    def test_record_edited_with_field_conditions_matches_quote_rule(self):
        route = base_route(
            actions="record_edited",
            field_conditions=[
                {"field_id": "fldGQVeaKb", "equals": "optDK1JeDR"},
            ],
        )
        self.assertTrue(route_matches(route, self.edited_event))

    def test_record_added_with_field_conditions_rejects_edited_event(self):
        route = base_route(
            actions="record_added",
            field_conditions=[
                {"field_id": "fldGQVeaKb", "equals": "optDK1JeDR"},
            ],
        )
        self.assertFalse(route_matches(route, self.edited_event))

    def test_record_added_with_field_conditions_matches_added_event(self):
        route = base_route(
            actions="record_added",
            field_conditions=[
                {"field_id": "fldGQVeaKb", "equals": "optDK1JeDR"},
            ],
        )
        self.assertTrue(route_matches(route, self.added_event))

    def test_alias_actions_match(self):
        route = base_route(actions="edited")
        self.assertTrue(actions_match(route, self.edited_event))
        route = base_route(actions=["added"])
        self.assertTrue(actions_match(route, self.added_event))

    def test_record_deleted_matches_delete_event(self):
        route = base_route(actions="record_deleted")
        self.assertTrue(route_matches(route, self.deleted_event))

    def test_record_deleted_field_condition_uses_before_value(self):
        route = base_route(
            actions="record_deleted",
            field_conditions=[
                {"field_id": "fldGQVeaKb", "equals": "optDK1JeDR"},
            ],
        )
        self.assertTrue(route_matches(route, self.deleted_event))

    def test_multiple_actions_or_semantics(self):
        route = base_route(actions=["record_added", "record_edited"])
        self.assertTrue(route_matches(route, self.edited_event))
        self.assertTrue(route_matches(route, self.added_event))
        self.assertFalse(route_matches(route, self.deleted_event))


class ValueMatchesTests(unittest.TestCase):
    def test_single_string_match(self):
        self.assertTrue(_value_matches("abc", "abc"))

    def test_single_string_mismatch(self):
        self.assertFalse(_value_matches("abc", "xyz"))

    def test_list_match(self):
        self.assertTrue(_value_matches(["a", "b", "c"], "b"))

    def test_list_mismatch(self):
        self.assertFalse(_value_matches(["a", "b", "c"], "d"))

    def test_list_with_int_converts_to_str(self):
        self.assertTrue(_value_matches([1, 2, 3], "2"))

    def test_none_actual_with_string_expected(self):
        self.assertFalse(_value_matches("abc", None))

    def test_none_actual_with_list_expected(self):
        self.assertFalse(_value_matches(["abc"], None))


class MultiTableIdTests(unittest.TestCase):
    def setUp(self):
        self.edited_event = load_quote_edited_event()

    def test_single_table_id_backward_compatible(self):
        route = base_route(table_id="tbl91gZyDPCLhlva")
        self.assertTrue(route_matches(route, self.edited_event))

    def test_list_table_id_matches_when_in_list(self):
        route = base_route(table_id=["tblNd9zgN7ALihwj", "tbl91gZyDPCLhlva"])
        self.assertTrue(route_matches(route, self.edited_event))

    def test_list_table_id_mismatches_when_not_in_list(self):
        route = base_route(table_id=["tblNd9zgN7ALihwj", "tblAnotherOne"])
        self.assertFalse(route_matches(route, self.edited_event))

    def test_list_app_token_matches(self):
        route = base_route(app_token=["Y2ZgbUGWqa0MB4sLmXxc89T5n0P", "other"])
        self.assertTrue(route_matches(route, self.edited_event))

    def test_list_app_token_mismatches(self):
        route = base_route(app_token=["other1", "other2"])
        self.assertFalse(route_matches(route, self.edited_event))


class AppIdAndImNormalizeTests(unittest.TestCase):
    def test_app_id_route_match(self):
        event = load_quote_edited_event()
        route = base_route(app_id="cli_a94bb777f63a5bce")
        self.assertTrue(route_matches(route, event))
        route_bad = base_route(app_id="cli_other")
        self.assertFalse(route_matches(route_bad, event))

    def test_im_message_normalize(self):
        raw = {
            "schema": "2.0",
            "header": {
                "event_id": "im-001",
                "event_type": "im.message.receive_v1",
                "app_id": "cli_a940966ee8385bd7",
                "create_time": "1",
            },
            "event": {
                "sender": {
                    "sender_type": "user",
                    "sender_id": {"open_id": "ou_test"},
                },
                "message": {
                    "message_id": "om_test",
                    "chat_id": "oc_test",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": '{"text":"添加供应商 测试店"}',
                },
            },
        }
        normalized = normalize_event(raw)
        self.assertEqual(normalized["event_type"], "im.message.receive_v1")
        self.assertEqual(normalized["app_id"], "cli_a940966ee8385bd7")
        self.assertEqual(normalized["resource"]["open_id"], "ou_test")
        self.assertEqual(normalized["resource"]["text"], "添加供应商 测试店")
        self.assertEqual(normalized["resource"]["message_type"], "text")

    def test_post_with_embedded_image_normalize(self):
        post = {
            "title": "",
            "content": [
                [
                    {
                        "tag": "text",
                        "text": "录入二维码，结算类型改为月结",
                        "style": [],
                    }
                ],
                [
                    {
                        "tag": "img",
                        "image_key": "img_v3_0213l_testkey",
                        "width": 100,
                        "height": 100,
                    }
                ],
            ],
        }
        raw = {
            "schema": "2.0",
            "header": {
                "event_id": "im-post-001",
                "event_type": "im.message.receive_v1",
                "app_id": "cli_a940966ee8385bd7",
            },
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_x"}},
                "message": {
                    "message_id": "om_post",
                    "chat_id": "oc_x",
                    "chat_type": "p2p",
                    "message_type": "post",
                    "content": json.dumps(post, ensure_ascii=False),
                },
            },
        }
        normalized = normalize_event(raw)
        self.assertEqual(normalized["resource"]["message_type"], "post")
        self.assertIn("录入二维码", normalized["resource"]["text"])
        self.assertEqual(normalized["resource"]["image_key"], "img_v3_0213l_testkey")
        self.assertEqual(
            normalized["resource"]["image_keys"], ["img_v3_0213l_testkey"]
        )
        self.assertEqual(normalized["resource"]["file_keys"], [])

    def test_file_message_normalize(self):
        raw = {
            "schema": "2.0",
            "header": {
                "event_id": "im-file-001",
                "event_type": "im.message.receive_v1",
                "app_id": "cli_a940966ee8385bd7",
            },
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_x"}},
                "message": {
                    "message_id": "om_file",
                    "chat_id": "oc_546b26752d3d6763463f81344c7e77ef",
                    "chat_type": "group",
                    "message_type": "file",
                    "content": json.dumps(
                        {
                            "file_key": "file_v3_tax_xlsx",
                            "file_name": "税务导出.xlsx",
                        },
                        ensure_ascii=False,
                    ),
                },
            },
        }
        normalized = normalize_event(raw)
        self.assertEqual(normalized["resource"]["message_type"], "file")
        self.assertEqual(normalized["resource"]["file_key"], "file_v3_tax_xlsx")
        self.assertEqual(normalized["resource"]["file_keys"], ["file_v3_tax_xlsx"])

    def test_post_with_embedded_file_normalize(self):
        post = {
            "title": "",
            "content": [
                [{"tag": "text", "text": "发票号校验", "style": []}],
                [
                    {
                        "tag": "file",
                        "file_key": "file_v3_post_attach",
                        "file_name": "发票基础信息.xlsx",
                    }
                ],
                [
                    {
                        "tag": "media",
                        "file_key": "file_v3_media_attach",
                        "file_name": "backup.xls",
                    }
                ],
            ],
        }
        raw = {
            "schema": "2.0",
            "header": {
                "event_id": "im-post-file-001",
                "event_type": "im.message.receive_v1",
                "app_id": "cli_a940966ee8385bd7",
            },
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_x"}},
                "message": {
                    "message_id": "om_post_file",
                    "chat_id": "oc_546b26752d3d6763463f81344c7e77ef",
                    "chat_type": "group",
                    "message_type": "post",
                    "content": json.dumps(post, ensure_ascii=False),
                },
            },
        }
        normalized = normalize_event(raw)
        self.assertEqual(normalized["resource"]["text"], "发票号校验")
        self.assertEqual(
            normalized["resource"]["file_keys"],
            ["file_v3_post_attach", "file_v3_media_attach"],
        )
        self.assertEqual(normalized["resource"]["file_key"], "file_v3_post_attach")
        self.assertEqual(normalized["resource"]["image_keys"], [])

    def test_text_contains_route_match(self):
        raw = {
            "schema": "2.0",
            "header": {
                "event_id": "im-tax-001",
                "event_type": "im.message.receive_v1",
                "app_id": "cli_a94bb777f63a5bce",
            },
            "event": {
                "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_x"}},
                "message": {
                    "message_id": "om_tax",
                    "chat_id": "oc_546b26752d3d6763463f81344c7e77ef",
                    "chat_type": "group",
                    "message_type": "post",
                    "content": json.dumps(
                        {
                            "title": "",
                            "content": [
                                [{"tag": "text", "text": "请帮忙发票号校验一下"}],
                                [
                                    {
                                        "tag": "file",
                                        "file_key": "file_v3_x",
                                    }
                                ],
                            ],
                        },
                        ensure_ascii=False,
                    ),
                },
            },
        }
        event = normalize_event(raw)
        route_ok = {
            "enabled": True,
            "event_type": "im.message.receive_v1",
            "app_id": "cli_a94bb777f63a5bce",
            "chat_id": "oc_546b26752d3d6763463f81344c7e77ef",
            "text_contains": "发票号校验",
        }
        route_miss_text = {**route_ok, "text_contains": "合同生成"}
        route_miss_chat = {
            **route_ok,
            "chat_id": "oc_other",
        }
        route_miss_app = {
            **route_ok,
            "app_id": "cli_a940966ee8385bd7",
        }
        self.assertTrue(route_matches(route_ok, event))
        self.assertFalse(route_matches(route_miss_text, event))
        self.assertFalse(route_matches(route_miss_chat, event))
        self.assertFalse(route_matches(route_miss_app, event))


class ChatWsSwitchTests(unittest.TestCase):
    def test_default_enabled(self):
        from unittest.mock import patch

        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("FEISHU_CHAT_WS_ENABLED", None)
            os.environ.pop("LISTENER_DISABLE_CHAT_WS", None)
            self.assertTrue(_chat_ws_enabled())

    def test_feishu_chat_ws_enabled_false(self):
        from unittest.mock import patch

        with patch.dict("os.environ", {"FEISHU_CHAT_WS_ENABLED": "false"}, clear=False):
            self.assertFalse(_chat_ws_enabled())


def rich_text(text: str, type_first: bool = False) -> str:
    item = {"type": "text", "text": text} if type_first else {"text": text, "type": "text"}
    return json.dumps([item], ensure_ascii=False)


def make_flow_edit_event(field_id: str, before_text: str, after_text: str, type_first_after: bool = False):
    raw = {
        "schema": "2.0",
        "header": {
            "event_id": f"flow-changed-{field_id}",
            "create_time": "1793070283000",
            "event_type": "drive.file.bitable_record_changed_v1",
            "tenant_key": "debug",
            "app_id": "cli_debug",
        },
        "event": {
            "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
            "file_type": "bitable",
            "table_id": "tblqObCmK0l85u9s",
            "action_list": [
                {
                    "action": "record_edited",
                    "record_id": "reczz28SGwvcRTFw",
                    "before_value": [
                        {"field_id": field_id, "field_value": rich_text(before_text)},
                        {"field_id": "flduJjUvXB", "field_value": rich_text("微信")},
                    ],
                    "after_value": [
                        {
                            "field_id": field_id,
                            "field_value": rich_text(after_text, type_first=type_first_after),
                        },
                        {"field_id": "flduJjUvXB", "field_value": rich_text("杭州趣加旅行社服务有限公司")},
                    ],
                }
            ],
        },
    }
    return normalize_event(raw)


class FieldChangedConditionTests(unittest.TestCase):
    RECEIPT = "微信/2026-10-24 12:54:21/4000.00/扫码无账号/SK459472202082699261024535647128"

    def route_for(self, field_id: str):
        return base_route(
            table_id="tblqObCmK0l85u9s",
            actions="record_edited",
            field_conditions=[{"field_id": field_id, "changed": True}],
        )

    def test_same_text_with_reordered_json_does_not_match(self):
        event = make_flow_edit_event("fldjoj1LvB", self.RECEIPT, self.RECEIPT, type_first_after=True)
        self.assertFalse(route_matches(self.route_for("fldjoj1LvB"), event))

    def test_text_change_matches(self):
        event = make_flow_edit_event("fldjoj1LvB", self.RECEIPT, self.RECEIPT + "/extra")
        self.assertTrue(route_matches(self.route_for("fldjoj1LvB"), event))

    def test_empty_to_text_matches(self):
        event = make_flow_edit_event("fldQGhB7d7", "", "杭州趣加/2026-10-23/32500.00/李倩煜")
        self.assertTrue(route_matches(self.route_for("fldQGhB7d7"), event))

    def test_config_routes_compare_before_and_after(self):
        import yaml

        config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        routes = {route["name"]: route for route in config["routes"]}
        self.assertEqual(
            routes["flow-receipt-parse"]["field_conditions"],
            [{"field_id": "fldjoj1LvB", "changed": True}],
        )
        self.assertEqual(
            routes["flow-expense-parse"]["field_conditions"],
            [{"field_id": "fldQGhB7d7", "changed": True}],
        )
        receipt = make_flow_edit_event("fldjoj1LvB", self.RECEIPT, self.RECEIPT, type_first_after=True)
        self.assertIsNone(find_route(receipt, config["routes"]))
        changed = make_flow_edit_event("fldjoj1LvB", "", self.RECEIPT)
        matched = find_route(changed, config["routes"])
        self.assertIsNotNone(matched)
        self.assertEqual(matched.get("name"), "flow-receipt-parse")


def attachment_field_value(name: str, file_token: str, name_first: bool = True) -> str:
    item = {"name": name, "file_token": file_token} if name_first else {"file_token": file_token, "name": name}
    return json.dumps([item], ensure_ascii=False)


def make_invoice_attachment_event(before: str, after: str, action: str = "record_edited"):
    raw = {
        "schema": "2.0",
        "header": {
            "event_id": "invoice-application-attachment",
            "create_time": "1793070283000",
            "event_type": "drive.file.bitable_record_changed_v1",
            "tenant_key": "debug",
            "app_id": "cli_debug",
        },
        "event": {
            "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
            "file_type": "bitable",
            "table_id": "tbl1qdQwcE3jEjlR",
            "action_list": [
                {
                    "action": action,
                    "record_id": "recInvoiceApplication001",
                    "before_value": [
                        {"field_id": "fldleNcqtc", "field_value": before},
                    ],
                    "after_value": [
                        {"field_id": "fldleNcqtc", "field_value": after},
                        {"field_id": "fldMkYRVjk", "field_value": "opt7COH8PP"},
                    ],
                }
            ],
        },
    }
    return normalize_event(raw)


class InvoiceAttachmentChangedTests(unittest.TestCase):
    def test_same_name_and_token_with_reordered_json_does_not_match(self):
        before = attachment_field_value("a.pdf", "boxcnSame", name_first=True)
        after = attachment_field_value("a.pdf", "boxcnSame", name_first=False)
        event = make_invoice_attachment_event(before, after)
        self.assertFalse(route_matches(
            base_route(
                table_id="tbl1qdQwcE3jEjlR",
                actions=["record_added", "record_edited"],
                field_conditions=[{"field_id": "fldleNcqtc", "changed": True}],
            ),
            event,
        ))

    def test_same_name_different_file_token_matches(self):
        before = attachment_field_value("a.pdf", "boxcnOld")
        after = attachment_field_value("a.pdf", "boxcnNew")
        event = make_invoice_attachment_event(before, after)
        self.assertTrue(route_matches(
            base_route(
                table_id="tbl1qdQwcE3jEjlR",
                actions=["record_edited"],
                field_conditions=[{"field_id": "fldleNcqtc", "changed": True}],
            ),
            event,
        ))

    def test_config_route_matches_new_file_and_ignores_status_only_edit(self):
        import yaml

        config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        routes = {route["name"]: route for route in config["routes"]}
        route = routes["invoice-application-recognize"]
        self.assertEqual(route["table_id"], "tbl1qdQwcE3jEjlR")
        self.assertEqual(route["field_conditions"], [{"field_id": "fldleNcqtc", "changed": True}])
        self.assertEqual(route["n8n_webhook_url"], "http://n8n:5678/webhook/feishu/invoice-application")

        uploaded = make_invoice_attachment_event(
            attachment_field_value("a.pdf", "boxcnOld"),
            attachment_field_value("a.pdf", "boxcnNew"),
        )
        matched = find_route(uploaded, config["routes"])
        self.assertIsNotNone(matched)
        self.assertEqual(matched.get("name"), "invoice-application-recognize")

        unchanged = make_invoice_attachment_event(
            attachment_field_value("a.pdf", "boxcnSame"),
            attachment_field_value("a.pdf", "boxcnSame", name_first=False),
        )
        self.assertIsNone(find_route(unchanged, config["routes"]))

        added = make_invoice_attachment_event(
            "",
            attachment_field_value("a.pdf", "boxcnNew"),
            action="record_added",
        )
        added_match = find_route(added, config["routes"])
        self.assertIsNotNone(added_match)
        self.assertEqual(added_match.get("name"), "invoice-application-recognize")


def make_invoice_lock_event(action="record_edited", before="", after="", extra_after=None):
    after_value = []
    if after:
        after_value.append({"field_id": "fld5AcIqaR", "field_value": after})
    if extra_after:
        after_value.extend(extra_after)
    before_value = []
    if before:
        before_value.append({"field_id": "fld5AcIqaR", "field_value": before})
    raw = {
        "schema": "2.0",
        "header": {
            "event_id": "invoice-lock-protect",
            "create_time": "1793070283000",
            "event_type": "drive.file.bitable_record_changed_v1",
            "tenant_key": "debug",
            "app_id": "cli_debug",
        },
        "event": {
            "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
            "file_type": "bitable",
            "table_id": "tbl1qdQwcE3jEjlR",
            "action_list": [
                {
                    "action": action,
                    "record_id": "recInvoiceLock001",
                    "before_value": before_value,
                    "after_value": after_value,
                }
            ],
        },
    }
    return normalize_event(raw)


class InvoiceLockProtectRouteTests(unittest.TestCase):
    def test_locked_edit_beats_recognition_and_status_leave_or_delete_is_separate(self):
        import yaml

        config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        names = [route["name"] for route in config["routes"]]
        self.assertLess(names.index("invoice-lock-protect"), names.index("invoice-application-recognize"))
        self.assertLess(names.index("invoice-lock-status-changed"), names.index("invoice-application-recognize"))
        self.assertLess(names.index("invoice-lock-deleted"), names.index("record_deleted_backup"))

        locked_with_file = make_invoice_lock_event(
            before="optUxpWa8z",
            after="optF3S41zb",
            extra_after=[{"field_id": "fldleNcqtc", "field_value": attachment_field_value("a.pdf", "boxcnNew")}],
        )
        self.assertEqual(find_route(locked_with_file, config["routes"]).get("name"), "invoice-lock-protect")

        left_lock = make_invoice_lock_event(before="optF3S41zb", after="optG7ctdUj")
        self.assertEqual(find_route(left_lock, config["routes"]).get("name"), "invoice-lock-status-changed")

        deleted = make_invoice_lock_event(action="record_deleted", before="optF3S41zb")
        self.assertEqual(find_route(deleted, config["routes"]).get("name"), "invoice-lock-deleted")

        unlocked_delete = make_invoice_lock_event(action="record_deleted", before="optUxpWa8z")
        self.assertEqual(find_route(unlocked_delete, config["routes"]).get("name"), "record_deleted_backup")


def make_contract_submit_event(signing_unit=None, status="opt3Grubt2"):
    after = [{"field_id": "fldKtkrkNU", "field_value": status}]
    if signing_unit is not None:
        after.append({"field_id": "fldSaTx0aY", "field_value": signing_unit})
    raw = {
        "schema": "2.0",
        "header": {
            "event_id": "make-contract-qujia-route",
            "create_time": "1793070283000",
            "event_type": "drive.file.bitable_record_changed_v1",
            "tenant_key": "debug",
            "app_id": "cli_debug",
        },
        "event": {
            "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
            "file_type": "bitable",
            "table_id": "tbl821KbTBpjjyXI",
            "action_list": [
                {
                    "action": "record_edited",
                    "record_id": "recQujiaContract001",
                    "after_value": after,
                }
            ],
        },
    }
    return normalize_event(raw)


class MakeContractQujiaRouteTests(unittest.TestCase):
    def setUp(self):
        import yaml

        config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        self.routes = config["routes"]
        self.by_name = {route["name"]: route for route in self.routes}

    def test_qujia_route_is_ahead_of_the_old_contract_route(self):
        names = [route["name"] for route in self.routes]
        self.assertLess(names.index("extract-exec-info"), names.index("make-contract-info"))
        self.assertLess(names.index("make-contract-info"), names.index("make-contract-qujia"))
        self.assertLess(names.index("make-contract-qujia"), names.index("make-contract"))
        info = self.by_name["make-contract-info"]
        self.assertEqual(info["table_id"], "tbl821KbTBpjjyXI")
        self.assertEqual(info["actions"], "record_edited")
        self.assertEqual(info["n8n_webhook_url"], "http://n8n:5678/webhook/make-contract-info")
        self.assertEqual(
            info["field_conditions"],
            [{"field_id": "fldKtkrkNU", "equals": ["生成word", "optHUwrws1"]}],
        )
        route = self.by_name["make-contract-qujia"]
        self.assertEqual(route["table_id"], "tbl821KbTBpjjyXI")
        self.assertEqual(route["actions"], "record_edited")
        self.assertEqual(
            route["n8n_webhook_url"],
            "http://n8n:5678/webhook/make-contract-qujia",
        )
        self.assertEqual(
            route["field_conditions"],
            [
                {"field_id": "fldKtkrkNU", "equals": "opt3Grubt2"},
                {"field_id": "fldSaTx0aY", "equals": ["趣加旅社", "optwCTYuUU"]},
            ],
        )
        old = self.by_name["make-contract"]
        self.assertEqual(old["n8n_webhook_url"], "http://n8n:5678/webhook/make-contract-online")
        self.assertEqual(old["field_conditions"], [{"field_id": "fldKtkrkNU", "equals": "opt3Grubt2"}])

    def test_generate_word_uses_the_info_workflow(self):
        by_name = find_route(make_contract_submit_event("富阳途臻", status="生成word"), self.routes)
        by_option = find_route(make_contract_submit_event("趣伽团建", status="optHUwrws1"), self.routes)
        self.assertEqual(by_name.get("name"), "make-contract-info")
        self.assertEqual(by_option.get("name"), "make-contract-info")

    def test_qujia_signing_unit_matches_new_route_only(self):
        by_name = find_route(make_contract_submit_event("趣加旅社"), self.routes)
        by_option = find_route(make_contract_submit_event("optwCTYuUU"), self.routes)
        self.assertEqual(by_name.get("name"), "make-contract-qujia")
        self.assertEqual(by_option.get("name"), "make-contract-qujia")

    def test_other_signing_unit_stays_on_old_route(self):
        matched = find_route(make_contract_submit_event("趣加文化创意"), self.routes)
        self.assertEqual(matched.get("name"), "make-contract")

    def test_submit_without_signing_unit_stays_on_old_route(self):
        matched = find_route(make_contract_submit_event(), self.routes)
        self.assertEqual(matched.get("name"), "make-contract")

    def test_qujia_route_ignores_other_contract_status(self):
        matched = find_route(
            make_contract_submit_event("趣加旅社", status="optQcGcwWB"),
            self.routes,
        )
        self.assertIsNone(matched)

    def test_departure_extract_uses_its_own_route(self):
        route = self.by_name["extract-exec-info"]
        self.assertEqual(route["table_id"], "tbl821KbTBpjjyXI")
        self.assertEqual(route["actions"], "record_edited")
        self.assertEqual(route["n8n_webhook_url"], "http://n8n:5678/webhook/extract-exec-info")
        self.assertEqual(
            route["field_conditions"],
            [{"field_id": "fldBNzUzkq", "equals": ["提取执行信息", "optIZeXlrH"]}],
        )
        by_name = find_route(make_departure_extract_event("提取执行信息"), self.routes)
        by_option = find_route(make_departure_extract_event("optIZeXlrH"), self.routes)
        self.assertEqual(by_name.get("name"), "extract-exec-info")
        self.assertEqual(by_option.get("name"), "extract-exec-info")


def make_departure_extract_event(value="提取执行信息"):
    raw = {
        "schema": "2.0",
        "header": {
            "event_id": "extract-exec-info-route",
            "create_time": "1793070283000",
            "event_type": "drive.file.bitable_record_changed_v1",
            "tenant_key": "debug",
            "app_id": "cli_debug",
        },
        "event": {
            "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
            "file_type": "bitable",
            "table_id": "tbl821KbTBpjjyXI",
            "action_list": [
                {
                    "action": "record_edited",
                    "record_id": "recExtract001",
                    "after_value": [{"field_id": "fldBNzUzkq", "field_value": value}],
                }
            ],
        },
    }
    return normalize_event(raw)


def make_customer_auto_event(
    before_text,
    after_text,
    action="record_edited",
    type_first_after=False,
    extra_field=None,
):
    before = [{"field_id": "fld0NkQAqg", "field_value": rich_text(before_text)}]
    after = [{"field_id": "fld0NkQAqg", "field_value": rich_text(after_text, type_first=type_first_after)}]
    if extra_field:
        field_id, before_extra, after_extra = extra_field
        before.append({"field_id": field_id, "field_value": rich_text(before_extra)})
        after.append({"field_id": field_id, "field_value": rich_text(after_extra)})
    raw = {
        "schema": "2.0",
        "header": {
            "event_id": "customer-auto-parse",
            "create_time": "1793070283000",
            "event_type": "drive.file.bitable_record_changed_v1",
            "tenant_key": "debug",
            "app_id": "cli_debug",
        },
        "event": {
            "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
            "file_type": "bitable",
            "table_id": "tblplCg1voA7Xjgi",
            "action_list": [
                {
                    "action": action,
                    "record_id": "recCustomer001",
                    "before_value": before,
                    "after_value": after,
                }
            ],
        },
    }
    return normalize_event(raw)


class CustomerAutoParseRouteTests(unittest.TestCase):
    SAMPLE = "张三 13812345678 杭州某某科技有限公司"

    def test_config_route_only_follows_auto_field_text(self):
        import yaml

        config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        routes = {route["name"]: route for route in config["routes"]}
        route = routes["customer-auto-parse"]
        self.assertEqual(route["table_id"], "tblplCg1voA7Xjgi")
        self.assertEqual(route["actions"], ["record_added", "record_edited"])
        self.assertEqual(route["field_conditions"], [{"field_id": "fld0NkQAqg", "changed": True}])
        self.assertEqual(route["n8n_webhook_url"], "http://n8n:5678/webhook/customer-auto-parse")
        self.assertEqual(route["max_attempts"], 2)
        self.assertEqual(route["timeout_seconds"], 30)

        changed = make_customer_auto_event("", self.SAMPLE)
        matched = find_route(changed, config["routes"])
        self.assertIsNotNone(matched)
        self.assertEqual(matched.get("name"), "customer-auto-parse")

        added = make_customer_auto_event("", self.SAMPLE, action="record_added")
        added_match = find_route(added, config["routes"])
        self.assertEqual(added_match.get("name"), "customer-auto-parse")

        same = make_customer_auto_event(self.SAMPLE, self.SAMPLE, type_first_after=True)
        self.assertIsNone(find_route(same, config["routes"]))

        other_field = make_customer_auto_event(
            self.SAMPLE,
            self.SAMPLE,
            extra_field=("fld0lQryPN", "", "李四"),
        )
        self.assertIsNone(find_route(other_field, config["routes"]))

        cleared = make_customer_auto_event(self.SAMPLE, "")
        cleared_match = find_route(cleared, config["routes"])
        self.assertEqual(cleared_match.get("name"), "customer-auto-parse")

        deleted = make_customer_auto_event(self.SAMPLE, "", action="record_deleted")
        deleted_match = find_route(deleted, config["routes"])
        self.assertEqual(deleted_match.get("name"), "record_deleted_backup")


class OnlineQuoteMultiRouteTests(unittest.TestCase):
    def setUp(self):
        import yaml

        config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        self.routes = config["routes"]
        self.by_name = {route["name"]: route for route in self.routes}

    def _event(self, field_value: str):
        raw = deepcopy(QUOTE_EDITED_RAW)
        raw["event"]["action_list"][0]["after_value"] = [
            {"field_id": "fldGQVeaKb", "field_value": field_value},
        ]
        return normalize_event(raw)

    def test_route_points_at_quote_multi_webhook(self):
        names = [route["name"] for route in self.routes]
        self.assertLess(names.index("online-quote-generation"), names.index("online-quote-multi"))
        self.assertLess(names.index("online-quote-multi"), names.index("order-deal-status-date"))
        route = self.by_name["online-quote-multi"]
        self.assertEqual(route["actions"], "record_edited")
        self.assertEqual(
            route["n8n_webhook_url"],
            "http://n8n:5678/webhook/feishu/quote-multi",
        )
        self.assertEqual(
            route["field_conditions"],
            [{"field_id": "fldGQVeaKb", "equals": ["多次生成", "optBRN6r2x"]}],
        )
        self.assertEqual(
            self.by_name["online-quote-generation"]["n8n_webhook_url"],
            "http://n8n:5678/webhook/feishu/quote-test",
        )

    def test_multi_status_does_not_steal_existing_quote_route(self):
        pending = find_route(self._event("optDK1JeDR"), self.routes)
        self.assertEqual(pending.get("name"), "online-quote-generation")
        by_name = find_route(self._event("多次生成"), self.routes)
        self.assertEqual(by_name.get("name"), "online-quote-multi")
        by_id = find_route(self._event("optBRN6r2x"), self.routes)
        self.assertEqual(by_id.get("name"), "online-quote-multi")

    def test_template_status_hits_template_route_only(self):
        names = [route["name"] for route in self.routes]
        self.assertLess(names.index("online-quote-multi"), names.index("online-quote-template"))
        self.assertLess(names.index("online-quote-template"), names.index("order-deal-status-date"))
        route = self.by_name["online-quote-template"]
        self.assertEqual(route["actions"], "record_edited")
        self.assertEqual(
            route["n8n_webhook_url"],
            "http://n8n:5678/webhook/feishu/quote-template",
        )
        self.assertEqual(
            route["field_conditions"],
            [{"field_id": "fldGQVeaKb", "equals": ["模板生成", "opt5pWthuK"]}],
        )
        self.assertEqual(find_route(self._event("模板生成"), self.routes).get("name"), "online-quote-template")
        self.assertEqual(find_route(self._event("opt5pWthuK"), self.routes).get("name"), "online-quote-template")
        self.assertEqual(find_route(self._event("optDK1JeDR"), self.routes).get("name"), "online-quote-generation")
        self.assertEqual(find_route(self._event("optSrF4NkL"), self.routes).get("name"), "online-quote-generation")
        self.assertEqual(find_route(self._event("多次生成"), self.routes).get("name"), "online-quote-multi")
        self.assertEqual(find_route(self._event("optBRN6r2x"), self.routes).get("name"), "online-quote-multi")


class SnapshotBypassRouteTests(unittest.TestCase):
    def setUp(self):
        import yaml

        self.config = yaml.safe_load(Path(__file__).with_name("config.yaml").read_text(encoding="utf-8"))
        self.routes = self.config["routes"]

    def test_bypass_routes_do_not_replace_existing_webhooks(self):
        names = [route["name"] for route in self.routes]
        self.assertLess(names.index("snapshot-invoice-applications"), names.index("invoice-lock-protect"))
        self.assertLess(names.index("snapshot-flow-records"), names.index("flow-receipt-parse"))
        invoice = next(route for route in self.routes if route["name"] == "invoice-lock-protect")
        self.assertEqual(invoice["n8n_webhook_url"], "http://n8n:5678/webhook/feishu/invoice-lock-protect")
        self.assertNotIn("continue_matching", invoice)
        income = next(route for route in self.routes if route["name"] == "snapshot-income-records")
        self.assertNotIn("app_token", income)
        for name in (
            "snapshot-invoice-applications",
            "snapshot-expense-records",
            "snapshot-flow-records",
            "snapshot-income-records",
        ):
            route = next(item for item in self.routes if item["name"] == name)
            self.assertTrue(route["continue_matching"])
            self.assertEqual(route["n8n_webhook_url"], "http://feishu-data-protection:8070/api/events")

    def test_invoice_lock_still_stops_and_snapshot_is_also_dispatched(self):
        event = make_invoice_lock_event(
            before="optUxpWa8z",
            after="optF3S41zb",
        )
        planned = plan_dispatch(event, self.routes)
        self.assertEqual(planned["stopping_route"]["name"], "invoice-lock-protect")
        self.assertEqual(find_route(event, self.routes).get("name"), "invoice-lock-protect")
        bypass_names = [route["name"] for route in planned["bypass_routes"]]
        self.assertIn("snapshot-invoice-applications", bypass_names)
        dispatch_names = [route["name"] for route in planned["dispatch_routes"]]
        self.assertEqual(dispatch_names[0], "snapshot-invoice-applications")
        self.assertIn("invoice-lock-protect", dispatch_names)

    def test_income_record_only_matches_snapshot_bypass(self):
        event = normalize_event(
            {
                "header": {
                    "event_id": "income-snapshot-1",
                    "event_type": "drive.file.bitable_record_changed_v1",
                    "create_time": "1700000000000",
                },
                "event": {
                    "file_token": "some-other-base",
                    "table_id": "tblABGfJ0B1sE5tV",
                    "action_list": [
                        {
                            "action": "record_edited",
                            "record_id": "recIncome1",
                            "after_value": [{"field_id": "fldw9sa0WQ", "field_value": "optgUHwD7r"}],
                        }
                    ],
                },
            }
        )
        self.assertIsNone(find_route(event, self.routes))
        bypass = find_bypass_routes(event, self.routes)
        self.assertEqual([route["name"] for route in bypass], ["snapshot-income-records"])
        planned = plan_dispatch(event, self.routes)
        self.assertEqual(planned["primary_route"]["name"], "snapshot-income-records")
        self.assertIsNone(planned["stopping_route"])

    def test_flow_edit_keeps_receipt_route_after_snapshot(self):
        event = normalize_event(
            {
                "header": {
                    "event_id": "flow-snapshot-1",
                    "event_type": "drive.file.bitable_record_changed_v1",
                    "create_time": "1700000000000",
                },
                "event": {
                    "file_token": "Y2ZgbUGWqa0MB4sLmXxc89T5n0P",
                    "table_id": "tblqObCmK0l85u9s",
                    "action_list": [
                        {
                            "action": "record_edited",
                            "record_id": "recFlow1",
                            "before_value": [{"field_id": "fldjoj1LvB", "field_value": "old"}],
                            "after_value": [{"field_id": "fldjoj1LvB", "field_value": "new"}],
                        }
                    ],
                },
            }
        )
        planned = plan_dispatch(event, self.routes)
        self.assertEqual(planned["stopping_route"]["name"], "flow-receipt-parse")
        self.assertEqual(planned["bypass_routes"][0]["name"], "snapshot-flow-records")
        self.assertEqual(find_route(event, self.routes).get("name"), "flow-receipt-parse")


if __name__ == "__main__":
    unittest.main()
