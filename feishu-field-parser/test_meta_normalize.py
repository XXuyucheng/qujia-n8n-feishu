import unittest

from meta_normalize import (
    canonical_fields_signature,
    normalize_field_meta,
    normalize_fields_list,
)


class NormalizeFieldMetaTests(unittest.TestCase):
    def test_list_api_item_uses_field_id_and_date_formatter(self):
        raw = {
            "field_id": "fldDate1",
            "field_name": "收款日期",
            "type": 5,
            "property": {
                "date_formatter": "yyyy/MM/dd",
                "auto_fill": False,
            },
        }
        got = normalize_field_meta(raw)
        self.assertEqual(got["id"], "fldDate1")
        self.assertEqual(got["name"], "收款日期")
        self.assertEqual(got["type"], 5)
        self.assertEqual(got["property"]["dateFormat"], "yyyy/MM/dd")
        self.assertEqual(got["property"]["autoFill"], False)
        self.assertNotIn("date_formatter", got["property"])

    def test_event_value_uses_id_name_and_is_normalized(self):
        raw = {
            "id": "fldUser1",
            "name": "策划师",
            "type": 11,
            "property": {"multiple": False},
        }
        got = normalize_field_meta(raw)
        self.assertEqual(got["id"], "fldUser1")
        self.assertEqual(got["name"], "策划师")
        self.assertEqual(got["property"]["multiple"], False)

    def test_formula_official_type_object_becomes_dataType(self):
        raw = {
            "field_id": "fldFormula1",
            "field_name": "归帐日期",
            "type": 20,
            "property": {
                "type": {
                    "data_type": 5,
                    "ui_property": {"date_formatter": "yyyy/MM/dd"},
                }
            },
        }
        got = normalize_field_meta(raw)
        self.assertEqual(got["property"]["dataType"]["type"], 5)
        self.assertEqual(
            got["property"]["dataType"]["property"]["dateFormat"],
            "yyyy/MM/dd",
        )

    def test_existing_yaml_shape_is_stable(self):
        raw = {
            "id": "fldYaml1",
            "name": "类型",
            "type": 3,
            "property": {
                "options": [{"id": "opt1", "name": "业务收入-定金"}],
            },
        }
        got = normalize_field_meta(raw)
        self.assertEqual(got["id"], "fldYaml1")
        self.assertEqual(got["property"]["options"][0]["name"], "业务收入-定金")

    def test_lookup_and_duplex_keys_are_camel_cased(self):
        lookup = normalize_field_meta(
            {
                "field_id": "fldLook1",
                "field_name": "流水金额",
                "type": 19,
                "property": {"ref_table_id": "tblRef", "ref_field_id": "fldRef"},
            }
        )
        self.assertEqual(lookup["property"]["refTableId"], "tblRef")
        self.assertEqual(lookup["property"]["refFieldId"], "fldRef")

        duplex = normalize_field_meta(
            {
                "field_id": "fldDuplex1",
                "field_name": "关联订单",
                "type": 21,
                "property": {
                    "table_id": "tblOther",
                    "multiple": True,
                    "back_field_id": "fldBack",
                },
            }
        )
        self.assertEqual(duplex["property"]["tableId"], "tblOther")
        self.assertEqual(duplex["property"]["backFieldId"], "fldBack")
        self.assertTrue(duplex["property"]["multiple"])

    def test_keeps_only_parser_relevant_property_keys(self):
        got = normalize_field_meta(
            {
                "field_id": "fldNum1",
                "field_name": "金额",
                "type": 2,
                "property": {
                    "formatter": "0.00",
                    "formula_expression": "1+1",
                    "description_irrelevant": "x",
                },
            }
        )
        self.assertEqual(got["property"]["formatter"], "0.00")
        self.assertNotIn("formula_expression", got["property"])
        self.assertNotIn("description_irrelevant", got["property"])

    def test_signature_ignores_field_order_but_sees_option_changes(self):
        a = normalize_fields_list(
            [
                {"field_id": "fldB", "field_name": "B", "type": 1},
                {
                    "field_id": "fldA",
                    "field_name": "A",
                    "type": 3,
                    "property": {"options": [{"id": "opt1", "name": "甲"}]},
                },
            ]
        )
        b = normalize_fields_list(
            [
                {
                    "id": "fldA",
                    "name": "A",
                    "type": 3,
                    "property": {"options": [{"id": "opt1", "name": "甲"}]},
                },
                {"id": "fldB", "name": "B", "type": 1},
            ]
        )
        self.assertEqual(canonical_fields_signature(a), canonical_fields_signature(b))

        c = normalize_fields_list(
            [
                {
                    "id": "fldA",
                    "name": "A",
                    "type": 3,
                    "property": {"options": [{"id": "opt1", "name": "乙"}]},
                },
                {"id": "fldB", "name": "B", "type": 1},
            ]
        )
        self.assertNotEqual(canonical_fields_signature(a), canonical_fields_signature(c))

    def test_missing_id_is_dropped_from_list(self):
        fields = normalize_fields_list(
            [
                {"field_name": "无ID", "type": 1},
                {"field_id": "fldOk", "field_name": "有ID", "type": 1},
            ]
        )
        self.assertEqual([item["id"] for item in fields], ["fldOk"])


if __name__ == "__main__":
    unittest.main()
