import unittest
from datetime import datetime, timezone

from ingest import (
    changed_field_ids,
    extract_actions,
    lock_matches,
    record_status_for,
    should_skip_snapshot,
)


def listener_payload():
    return {
        "route_name": "snapshot-invoice-applications",
        "event": {
            "event_id": "evt-1",
            "event_type": "drive.file.bitable_record_changed_v1",
            "event_time": "1700000000000",
            "resource": {"table_id": "tblInvoice", "app_token": "base"},
            "raw": {
                "header": {
                    "event_id": "evt-1",
                    "event_type": "drive.file.bitable_record_changed_v1",
                    "create_time": "1700000000000",
                },
                "event": {
                    "table_id": "tblInvoice",
                    "update_time": 1700000000,
                    "operator_id": {"name": "阿铭"},
                    "action_list": [
                        {
                            "action": "record_edited",
                            "record_id": "rec1",
                            "before_value": [
                                {"field_id": "fldNote", "field_value": "旧"},
                                {"field_id": "fldStatus", "field_value": "开票中禁止更改"},
                            ],
                            "after_value": [
                                {"field_id": "fldNote", "field_value": "新"},
                                {"field_id": "fldStatus", "field_value": "开票中禁止更改"},
                            ],
                        }
                    ],
                },
            },
        },
    }


class IngestTests(unittest.TestCase):
    def test_extract_actions_uses_operator_and_after_values(self):
        actions = extract_actions(listener_payload())
        self.assertEqual(len(actions), 1)
        action = actions[0]
        self.assertEqual(action["action"], "record_edited")
        self.assertEqual(action["record_id"], "rec1")
        self.assertEqual(action["table_id"], "tblInvoice")
        self.assertEqual(action["changed_by"], "阿铭")
        self.assertEqual(action["source_event_id"], "evt-1")
        self.assertEqual(action["changed_at"], datetime.fromtimestamp(1700000000, timezone.utc))

    def test_unchanged_edit_is_skipped_and_ignored_names_skip_only_those_fields(self):
        meta = [
            {"id": "fldNote", "name": "备注"},
            {"id": "fldStatus", "name": "开票状态"},
        ]
        before = [
            {"field_id": "fldNote", "field_value": "旧"},
            {"field_id": "fldStatus", "field_value": "开票中禁止更改"},
        ]
        same = [
            {"field_id": "fldNote", "field_value": "旧"},
            {"field_id": "fldStatus", "field_value": "开票中禁止更改"},
        ]
        note_only = [
            {"field_id": "fldNote", "field_value": "新"},
            {"field_id": "fldStatus", "field_value": "开票中禁止更改"},
        ]
        self.assertEqual(changed_field_ids(before, same), [])
        self.assertTrue(should_skip_snapshot("record_edited", before, same, [], meta))
        self.assertTrue(should_skip_snapshot("record_edited", before, note_only, ["备注"], meta))
        self.assertFalse(should_skip_snapshot("record_edited", before, note_only, [], meta))
        self.assertFalse(should_skip_snapshot("record_deleted", before, [], ["备注"], meta))
        self.assertFalse(should_skip_snapshot("record_added", [], note_only, ["备注"], meta))

    def test_lock_status_uses_parsed_option_name(self):
        parsed = {"开票状态": "开票中禁止更改", "备注": "新"}
        condition = {"field_name": "开票状态", "equals": "开票中禁止更改"}
        self.assertTrue(lock_matches(parsed, condition))
        self.assertEqual(record_status_for("record_edited", parsed, condition), "锁定")
        self.assertEqual(record_status_for("record_edited", {"开票状态": "已开"}, condition), "正常")
        self.assertEqual(record_status_for("record_deleted", parsed, condition), "已删除")
        self.assertEqual(record_status_for("record_added", {}, {}), "正常")
        self.assertFalse(lock_matches({"开票状态": "开票中禁止更改"}, {}))
        both = {"开票状态": "开票中禁止更改", "备注": "锁定"}
        only_status = {"开票状态": "开票中禁止更改", "备注": "普通"}
        rules = {
            "conditions": [
                {"field_name": "开票状态", "equals": "开票中禁止更改"},
                {"field_name": "备注", "equals": "锁定"},
            ]
        }
        self.assertTrue(lock_matches(both, {**rules, "match": "all"}))
        self.assertFalse(lock_matches(only_status, {**rules, "match": "all"}))
        self.assertTrue(lock_matches(only_status, {**rules, "match": "any"}))


if __name__ == "__main__":
    unittest.main()
