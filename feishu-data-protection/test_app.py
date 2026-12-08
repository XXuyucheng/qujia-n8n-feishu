import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app import app, set_runtime
from auth import hash_password
from config_loader import AppConfig, TableRef
from db import MemoryStore
from service import seed_settings
from test_service import FakeFeishu, FakeParser, event_payload


def config() -> AppConfig:
    return AppConfig(
        tables={
            "invoice_applications": TableRef(
                "invoice_applications",
                "发票申请",
                "tblInvoice",
                "basInvoice",
                {"field_name": "开票状态", "equals_name": "开票中禁止更改"},
            )
        }
    )


class AppTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.config = config()
        seed_settings(self.store, self.config)
        self.store.create_user("viewer", hash_password("viewer-pass"), "viewer")
        self.store.create_user("op", hash_password("op-pass"), "operator")
        self.store.create_user("admin", hash_password("admin-pass"), "admin")
        self.parser = FakeParser()
        self.feishu = FakeFeishu()
        set_runtime(
            store=self.store,
            parser=self.parser,
            feishu=self.feishu,
            config=self.config,
            session_secret="test-secret",
        )
        self.client = TestClient(app)

    def tearDown(self):
        set_runtime(store=None, parser=None, feishu=None, config=None, session_secret="")

    def login(self, username, password):
        response = self.client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        return response

    def test_events_are_open_and_pages_require_login(self):
        health = self.client.get("/health")
        self.assertEqual(health.status_code, 200)
        anonymous = self.client.get("/", follow_redirects=False)
        self.assertEqual(anonymous.status_code, 303)
        accepted = self.client.post("/api/events", json=event_payload())
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()["written"], 1)

    def test_viewer_can_query_but_cannot_change_rules_or_restore(self):
        self.client.post("/api/events", json=event_payload())
        self.login("viewer", "viewer-pass")
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("rec1", page.text)
        snapshot_id = self.store.snapshots[0]["id"]
        denied = self.client.post(f"/restore/{snapshot_id}", follow_redirects=False)
        self.assertEqual(denied.status_code, 403)
        settings = self.client.post(
            "/settings",
            data={"table_key": "invoice_applications", "field_name": "备注", "equals": "锁"},
            follow_redirects=False,
        )
        self.assertEqual(settings.status_code, 403)
        self.assertEqual(self.store.get_setting("invoice_applications")["lock_condition"]["field_name"], "开票状态")
        rules = self.client.get("/settings")
        self.assertEqual(rules.status_code, 200)
        self.assertIn("更新规则", rules.text)
        self.assertIn("字段白名单", rules.text)
        self.assertIn("可修改锁定记录的人员", rules.text)
        self.assertIn("未设置", rules.text)
        self.assertNotIn("<textarea", rules.text)

    def test_admin_updates_rules_and_only_admin_can_lock(self):
        self.login("admin", "admin-pass")
        saved = self.client.post(
            "/settings",
            data={
                "table_key": "invoice_applications",
                "lock_match": "all",
                "lock_conditions": "开票状态=已开",
                "ignore_field_names": "备注，附件",
                "whitelist": "状态",
                "lock_editors": "ou_admin\n张三",
            },
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 303)
        setting = self.store.get_setting("invoice_applications")
        self.assertEqual(setting["lock_condition"]["match"], "all")
        self.assertEqual(
            setting["lock_condition"]["conditions"],
            [{"field_name": "开票状态", "equals": "已开"}],
        )
        self.assertEqual(setting["update_rule"]["ignore_field_names"], ["备注", "附件"])
        self.assertEqual(setting["whitelist"], ["状态"])
        self.assertEqual(setting["lock_editors"], ["ou_admin", "张三"])
        self.client.post("/logout", follow_redirects=False)
        self.login("op", "op-pass")
        denied = self.client.post(
            "/lock",
            data={"table_key": "invoice_applications", "record_id": "recLock"},
            follow_redirects=False,
        )
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn("href='/lock'", self.client.get("/").text)
        self.client.post("/logout", follow_redirects=False)
        self.login("admin", "admin-pass")
        self.assertIn("手动解锁", self.client.get("/lock").text)
        locked = self.client.post(
            "/lock",
            data={"table_key": "invoice_applications", "record_id": "recLock"},
            follow_redirects=False,
        )
        self.assertEqual(locked.status_code, 303)
        self.assertEqual(self.feishu.updated, [])
        self.assertTrue(self.store.get_latest("invoice_applications", "recLock")["manual_locked"])
        listed = self.client.get("/lock")
        self.assertIn("已手动锁定", listed.text)
        self.assertIn("recLock", listed.text)
        self.assertIn("action='/lock/unlock'", listed.text)
        self.assertNotIn("没有手动锁定的记录", listed.text)
        released = self.client.post(
            "/lock/unlock",
            data={"table_key": "invoice_applications", "record_id": "recLock"},
            follow_redirects=False,
        )
        self.assertEqual(released.status_code, 303)
        latest = self.store.get_latest("invoice_applications", "recLock")
        self.assertFalse(latest["manual_locked"])
        self.assertEqual(latest["record_status"], "正常")
        self.assertIn("没有手动锁定的记录", self.client.get("/lock").text)

    def test_lock_page_lists_an_old_manual_lock_and_can_unlock_it(self):
        now = datetime.now(timezone.utc)
        self.store.append_snapshot_and_latest(
            {
                "table_key": "invoice_applications",
                "record_id": "recOld",
                "raw_payload": {},
                "fields": {"开票状态": "开票中禁止更改"},
                "changed_at": now,
                "changed_by": "ada",
                "record_status": "锁定",
                "event_type": "手动锁定",
                "field_meta_version": None,
                "source": "手动锁定",
                "feishu_deleted": False,
                "predecessor_record_id": None,
                "received_at": now,
                "written_at": now,
                "source_event_id": None,
            }
        )
        self.assertFalse(self.store.get_latest("invoice_applications", "recOld")["manual_locked"])
        self.login("admin", "admin-pass")
        page = self.client.get("/lock")
        self.assertIn("发票申请", page.text)
        self.assertIn("recOld", page.text)
        self.assertIn("value='recOld'", page.text)
        self.assertTrue(self.store.get_latest("invoice_applications", "recOld")["manual_locked"])
        released = self.client.post(
            "/lock/unlock",
            data={"table_key": "invoice_applications", "record_id": "recOld"},
            follow_redirects=False,
        )
        self.assertEqual(released.status_code, 303)
        self.assertFalse(self.store.get_latest("invoice_applications", "recOld")["manual_locked"])

    def test_viewer_sees_any_match_lock_conditions(self):
        self.login("admin", "admin-pass")
        saved = self.client.post(
            "/settings",
            data={
                "table_key": "invoice_applications",
                "lock_match": "any",
                "lock_conditions": "开票状态=开票中禁止更改\n备注=锁定\n拆不开\n",
            },
            follow_redirects=False,
        )
        self.assertEqual(saved.status_code, 303)
        setting = self.store.get_setting("invoice_applications")
        self.assertEqual(setting["lock_condition"]["match"], "any")
        self.assertEqual(
            setting["lock_condition"]["conditions"],
            [
                {"field_name": "开票状态", "equals": "开票中禁止更改"},
                {"field_name": "备注", "equals": "锁定"},
            ],
        )
        self.client.post("/logout", follow_redirects=False)
        self.login("viewer", "viewer-pass")
        rules = self.client.get("/settings")
        self.assertIn("满足任一", rules.text)
        self.assertIn("开票状态 等于 开票中禁止更改", rules.text)
        self.assertIn("备注 等于 锁定", rules.text)
        self.assertNotIn("<textarea", rules.text)

    def test_rules_page_has_whitelist_and_admin_can_add_a_table(self):
        self.login("admin", "admin-pass")
        rules = self.client.get("/settings")
        self.assertIn("字段白名单", rules.text)
        self.assertIn("可修改锁定记录的人员", rules.text)
        self.assertIn("自动锁定回写", rules.text)
        self.assertIn("Data not ready", rules.text)
        listener = Path(tempfile.mkdtemp()) / "config.yaml"
        listener.write_text(
            "routes:\n"
            "  - name: snapshot-invoice-applications\n"
            "    continue_matching: true\n"
            "    table_id: tblInvoice\n"
            "    n8n_webhook_url: http://feishu-data-protection:8070/api/events\n"
            "    timeout_seconds: 20\n"
            "  - name: keep-me\n"
            "    table_id: tblOther\n",
            encoding="utf-8",
        )
        previous = os.environ.get("LISTENER_CONFIG_PATH")
        os.environ["LISTENER_CONFIG_PATH"] = str(listener)
        try:
            added = self.client.post(
                "/tables",
                data={"name": "流水表", "table_key": "flow_records", "table_id": "tblFlow", "app_token": "basFlow"},
            )
        finally:
            if previous is None:
                os.environ.pop("LISTENER_CONFIG_PATH", None)
            else:
                os.environ["LISTENER_CONFIG_PATH"] = previous
        self.assertEqual(added.status_code, 200)
        self.assertIn("tblFlow", added.text)
        text = listener.read_text(encoding="utf-8")
        self.assertLess(text.index("snapshot-flow_records"), text.index("keep-me"))
        self.assertEqual(self.store.get_setting("flow_records")["writeback_enabled"], True)

    def test_open_id_is_shown_as_a_name_and_a_miss_is_not_requested_again(self):
        now = datetime.now(timezone.utc)
        self.feishu.user_names["ou_known"] = "张三"
        self.store.append_snapshot_and_latest(
            {
                "table_key": "invoice_applications",
                "record_id": "recNamed",
                "raw_payload": {},
                "fields": {},
                "changed_at": now,
                "changed_by": "ou_known",
                "record_status": "正常",
                "event_type": "更新",
                "source": "事件",
                "received_at": now,
                "written_at": now,
            }
        )
        self.store.append_snapshot_and_latest(
            {
                "table_key": "invoice_applications",
                "record_id": "recMissing",
                "raw_payload": {},
                "fields": {},
                "changed_at": now,
                "changed_by": "ou_missing",
                "record_status": "正常",
                "event_type": "更新",
                "source": "事件",
                "received_at": now,
                "written_at": now,
            }
        )
        self.login("viewer", "viewer-pass")
        page = self.client.get("/")
        self.assertIn("张三", page.text)
        self.assertIn("ou_missing", page.text)
        self.assertNotIn("ou_known", page.text)
        filtered = self.client.get("/", params={"changed_by": "张三"})
        self.assertIn("recNamed", filtered.text)
        self.assertNotIn("recMissing", filtered.text)
        self.client.get("/")
        self.assertEqual(len(self.feishu.user_batches), 1)


if __name__ == "__main__":
    unittest.main()
