import unittest

from restore import build_write_plan, preview_restore


META = [
    {"id": "fldText", "name": "备注", "type": 1},
    {"id": "fldLink", "name": "链接", "type": 15},
    {"id": "fldNum", "name": "金额", "type": 2},
    {"id": "fldStatus", "name": "开票状态", "type": 3, "property": {"options": [{"id": "optLock", "name": "开票中禁止更改"}]}},
    {"id": "fldDate", "name": "日期", "type": 5},
    {"id": "fldUser", "name": "申请人", "type": 11},
    {"id": "fldAuto", "name": "发票编号", "type": 1005},
    {"id": "fldFormula", "name": "剩余可开金额", "type": 20},
]


class RestorePlanTests(unittest.TestCase):
    def test_writable_fields_are_separated_from_system_fields(self):
        raw_fields = [
            {"field_id": "fldText", "field_value": "备注甲"},
            {"field_id": "fldNum", "field_value": "12.5"},
            {"field_id": "fldStatus", "field_value": "optLock"},
            {"field_id": "fldDate", "field_value": "1700000000000"},
            {"field_id": "fldUser", "field_value": "阿铭"},
            {"field_id": "fldAuto", "field_value": "INV-1"},
            {"field_id": "fldFormula", "field_value": "9"},
        ]
        parsed = {
            "备注": "备注甲",
            "金额": "12.5",
            "开票状态": "optLock",
            "日期": "2023/11/15",
            "申请人": "阿铭",
            "发票编号": "INV-1",
            "剩余可开金额": "9",
        }
        plan = build_write_plan(parsed, META, raw_fields)
        self.assertEqual(plan["writable"]["备注"], "备注甲")
        self.assertEqual(plan["writable"]["金额"], 12.5)
        self.assertEqual(plan["writable"]["开票状态"], "开票中禁止更改")
        self.assertEqual(plan["writable"]["日期"], 1700000000000)
        self.assertNotIn("申请人", plan["writable"])
        self.assertNotIn("发票编号", plan["writable"])
        self.assertNotIn("剩余可开金额", plan["writable"])
        reasons = {item["name"]: item["reason"] for item in plan["skipped"]}
        self.assertIn("open_id", reasons["申请人"])
        self.assertIn("自动编号", reasons["发票编号"])

    def test_user_with_open_id_is_writable(self):
        raw_fields = [
            {
                "field_id": "fldUser",
                "field_identity_value": {"users": [{"id": "ou_example", "name": "阿铭"}]},
            }
        ]
        plan = build_write_plan({"申请人": "阿铭"}, META, raw_fields)
        self.assertEqual(plan["writable"]["申请人"], [{"id": "ou_example"}])

    def test_deleted_preview_describes_create_and_warnings(self):
        plan = build_write_plan({"备注": "甲"}, META, [{"field_id": "fldText", "field_value": "甲"}])
        preview = preview_restore(plan, None, deleted=True)
        self.assertEqual(preview["mode"], "create")
        self.assertTrue(preview["changes"][0]["changed"])
        self.assertTrue(any("自动编号" in item for item in preview["warnings"]))
        self.assertTrue(any("难以完全撤销" in item for item in preview["warnings"]))

    def test_link_is_object_and_empty_text_is_omitted(self):
        plan = build_write_plan(
            {"链接": "https://example.com/a", "备注": ""},
            META,
            [{"field_id": "fldLink", "field_value": "https://example.com/a"}],
        )
        self.assertEqual(plan["writable"]["链接"], {"text": "https://example.com/a", "link": "https://example.com/a"})
        self.assertNotIn("备注", plan["writable"])


if __name__ == "__main__":
    unittest.main()
