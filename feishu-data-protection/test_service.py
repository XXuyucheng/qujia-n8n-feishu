import os
import unittest
from datetime import datetime, timedelta, timezone

from config_loader import AppConfig, TableRef
from db import MemoryStore, PostgresStore
from service import (
    RestoreError,
    confirm_restore,
    drain_once,
    handle_listener_event,
    history,
    manual_lock,
    manual_unlock,
    seed_settings,
)


def sample_config() -> AppConfig:
    return AppConfig(
        tables={
            "invoice_applications": TableRef(
                key="invoice_applications",
                name="发票申请",
                table_id="tblInvoice",
                app_token="basInvoice",
                baseline_lock={"field_name": "开票状态", "equals_name": "开票中禁止更改", "equals": "optLock"},
            ),
            "income_records": TableRef(
                key="income_records",
                name="业务收入记录",
                table_id="tblIncome",
                app_token="",
            ),
        }
    )


class FakeParser:
    def __init__(self) -> None:
        self.status = "ready"
        self.fail = False

    def table_status(self, table_key: str) -> str:
        if self.fail:
            raise RuntimeError("parser down")
        return self.status

    def parse(self, table_key: str, records):
        if self.status == "updating":
            return {"meta_status": "updating", "object": {}, "field_meta_version": 2}
        parsed = {}
        for record in records:
            if record.get("field_id") == "fldStatus":
                parsed["开票状态"] = "开票中禁止更改" if record.get("field_value") == "optLock" else record.get("field_value")
            if record.get("field_id") == "fldNote":
                parsed["备注"] = record.get("field_value")
        return {"meta_status": "ready", "object": parsed, "field_meta_version": 2, "queued": False}

    def ready_meta(self, table_key: str):
        return {
            "version": 2,
            "status": "ready",
            "source": "event",
            "fields": [
                {"id": "fldStatus", "name": "开票状态", "type": 3},
                {"id": "fldNote", "name": "备注", "type": 1},
                {"id": "fldAuto", "name": "发票编号", "type": 1005},
            ],
        }


class FakeFeishu:
    def __init__(self) -> None:
        self.records = {}
        self.updated = []
        self.created = []
        self.full_reads = []
        self.field_reads = []
        self.user_names = {}
        self.user_batches = []

    def get_record(self, app_token, table_id, record_id):
        self.full_reads.append(record_id)
        return self.records.get((table_id, record_id))

    def get_record_fields(self, app_token, table_id, record_id, field_names):
        self.field_reads.append(list(field_names))
        row = self.records.get((table_id, record_id))
        if row is None:
            return None
        fields = row.get("fields") or {}
        if field_names:
            fields = {name: fields[name] for name in field_names if name in fields}
        return {"record_id": record_id, "fields": fields}

    def batch_user_names(self, open_ids):
        self.user_batches.append(list(open_ids))
        found = {open_id: self.user_names[open_id] for open_id in open_ids if open_id in self.user_names}
        missing = [open_id for open_id in open_ids if open_id not in self.user_names]
        return found, missing

    def update_record(self, app_token, table_id, record_id, fields):
        self.updated.append({"record_id": record_id, "fields": fields})

    def create_record(self, app_token, table_id, fields):
        self.created.append(fields)
        self.records[(table_id, "recNew")] = {"record_id": "recNew", "fields": fields}
        return "recNew"


def event_payload(
    event_id="evt-1",
    table_id="tblInvoice",
    action="record_edited",
    record_id="rec1",
    after=None,
    before=None,
    operator=None,
):
    return {
        "route_name": "snapshot",
        "event": {
            "event_id": event_id,
            "event_time": "1700000000000",
            "raw": {
                "header": {"event_id": event_id, "create_time": "1700000000000"},
                "event": {
                    "table_id": table_id,
                    "update_time": 1700000000,
                    "operator_id": operator or {"name": "阿铭"},
                    "action_list": [
                        {
                            "action": action,
                            "record_id": record_id,
                            "before_value": before or [],
                            "after_value": after
                            or [
                                {"field_id": "fldStatus", "field_value": "optLock"},
                                {"field_id": "fldNote", "field_value": "新备注"},
                            ],
                        }
                    ],
                },
            },
        },
    }


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.config = sample_config()
        seed_settings(self.store, self.config)
        self.parser = FakeParser()
        self.feishu = FakeFeishu()

    def test_seed_invoice_baseline_and_empty_income_rule(self):
        invoice = self.store.get_setting("invoice_applications")
        self.assertEqual(invoice["lock_condition"]["equals"], "开票中禁止更改")
        income = self.store.get_setting("income_records")
        self.assertEqual(income["lock_condition"], {})
        self.assertFalse(invoice["writeback_enabled"])
        self.assertTrue(income["writeback_enabled"])
        seed_settings(self.store, self.config)
        self.assertEqual(self.store.get_setting("invoice_applications")["lock_condition"]["equals"], "开票中禁止更改")

    def test_event_writes_snapshot_and_latest_together_and_is_idempotent(self):
        summary = handle_listener_event(self.store, self.parser, self.config, event_payload())
        self.assertEqual(summary["written"], 1)
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "锁定")
        self.assertEqual(latest["latest_fields"]["备注"], "新备注")
        again = handle_listener_event(self.store, self.parser, self.config, event_payload())
        self.assertEqual(again["duplicate"], 1)
        self.assertEqual(len(self.store.snapshots), 1)

    def test_ignored_field_does_not_append_snapshot(self):
        self.store.upsert_setting(
            "invoice_applications",
            {"field_name": "开票状态", "equals": "开票中禁止更改"},
            {"ignore_field_names": ["备注"]},
            [],
            "tester",
        )
        payload = event_payload(
            before=[{"field_id": "fldNote", "field_value": "旧"}],
            after=[{"field_id": "fldNote", "field_value": "新"}],
        )
        summary = handle_listener_event(self.store, self.parser, self.config, payload)
        self.assertEqual(summary["skipped"], 1)
        self.assertEqual(self.store.snapshots, [])

    def test_updating_parser_queues_then_drain_writes(self):
        self.parser.status = "updating"
        summary = handle_listener_event(self.store, self.parser, self.config, event_payload())
        self.assertEqual(summary["queued"], 1)
        self.assertEqual(self.store.snapshots, [])
        waiting = drain_once(self.store, self.parser, self.config)
        self.assertEqual(waiting["waiting"], 1)
        self.assertEqual(self.store.list_queue(["待处理"])[0]["status"], "待处理")
        self.parser.status = "ready"
        done = drain_once(self.store, self.parser, self.config)
        self.assertEqual(done["written"], 1)
        self.assertEqual(self.store.list_queue(["待处理", "失败"]), [])
        self.assertEqual(len(self.store.snapshots), 1)

    def test_parser_outage_keeps_the_event_in_the_queue(self):
        self.parser.fail = True
        summary = handle_listener_event(self.store, self.parser, self.config, event_payload(event_id="evt-down"))
        self.assertEqual(summary["queued"], 1)
        failed = drain_once(self.store, self.parser, self.config)
        self.assertEqual(failed["failed"], 1)
        row = self.store.list_queue(["失败"])[0]
        self.assertIn("parser down", row["error"])
        self.assertEqual(row["retry_count"], 1)

    def test_manual_lock_appends_snapshot_without_calling_feishu(self):
        handle_listener_event(self.store, self.parser, self.config, event_payload())
        snapshot_id = manual_lock(self.store, self.config, "invoice_applications", "rec1", "ada")
        snap = self.store.get_snapshot(snapshot_id)
        self.assertEqual(snap["record_status"], "锁定")
        self.assertEqual(snap["source"], "手动锁定")
        self.assertEqual(self.feishu.updated, [])
        self.assertEqual(self.feishu.created, [])
        self.assertEqual(self.store.list_audits()[0]["operation_type"], "手动锁定")
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["restore_basis_id"], snapshot_id)
        self.assertTrue(latest["manual_locked"])

    def test_manual_lock_is_an_admin_lock_until_ui_unlock(self):
        self.store.upsert_setting(
            "invoice_applications",
            {"field_name": "开票状态", "equals": "开票中禁止更改"},
            {"ignore_field_names": []},
            ["备注"],
            "tester",
            writeback_enabled=True,
            lock_editors=["阿铭"],
        )
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        manual_lock(self.store, self.config, "invoice_applications", "rec1", "ada")
        edited = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-admin-edit",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "管理员改过"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(edited["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "管理员修改")
        self.assertTrue(latest["manual_locked"])
        self.assertEqual(latest["latest_fields"]["开票状态"], "已开")
        kept = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-note",
                operator={"name": "路人"},
                before=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "管理员改过"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "只改备注"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(kept["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "锁定")
        self.assertTrue(latest["manual_locked"])
        self.assertEqual(latest["latest_fields"]["备注"], "只改备注")
        bounced = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-bounce",
                operator={"name": "路人"},
                before=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "只改备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "别人改状态"},
                    {"field_id": "fldNote", "field_value": "只改备注"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(bounced["reverted"], 1)
        self.assertEqual(len(self.feishu.updated), 1)
        self.assertTrue(self.store.get_latest("invoice_applications", "rec1")["manual_locked"])
        unlocked = manual_unlock(self.store, self.config, "invoice_applications", "rec1", "ada")
        released = self.store.get_snapshot(unlocked)
        self.assertEqual(released["event_type"], "手动解锁")
        self.assertEqual(released["record_status"], "正常")
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertFalse(latest["manual_locked"])
        self.assertIsNone(latest["restore_basis_id"])
        self.assertEqual(latest["record_status"], "正常")
        self.assertTrue(any(row["operation_type"] == "手动解锁" for row in self.store.list_audits()))
        after = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-after",
                operator={"name": "路人"},
                before=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "只改备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "再改一次"},
                    {"field_id": "fldNote", "field_value": "只改备注"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(after["written"], 1)
        self.assertEqual(len(self.feishu.updated), 1)
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertFalse(latest["manual_locked"])
        self.assertEqual(latest["record_status"], "正常")

    def test_manual_lock_editor_delete_is_not_recreated(self):
        self.store.upsert_setting(
            "invoice_applications",
            {"field_name": "开票状态", "equals": "开票中禁止更改"},
            {"ignore_field_names": []},
            [],
            "tester",
            writeback_enabled=False,
            lock_editors=["阿铭"],
        )
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        manual_lock(self.store, self.config, "invoice_applications", "rec1", "ada")
        deleted = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-admin-del",
                action="record_deleted",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[],
            ),
            self.feishu,
        )
        self.assertEqual(deleted["written"], 1)
        self.assertEqual(self.feishu.created, [])
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "管理员删除")
        self.assertFalse(latest["manual_locked"])
        self.assertIsNone(latest["restore_basis_id"])

    def test_manual_lock_other_delete_recreates_and_stays_manual(self):
        self.store.upsert_setting(
            "invoice_applications",
            {"field_name": "开票状态", "equals": "开票中禁止更改"},
            {"ignore_field_names": []},
            [],
            "tester",
            writeback_enabled=False,
            lock_editors=["阿铭"],
        )
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        manual_lock(self.store, self.config, "invoice_applications", "rec1", "ada")
        deleted = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-other-del",
                action="record_deleted",
                operator={"name": "路人"},
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[],
            ),
            self.feishu,
        )
        self.assertEqual(deleted["reverted"], 1)
        self.assertEqual(self.feishu.created[0]["备注"], "新备注")
        self.assertFalse(self.store.get_latest("invoice_applications", "rec1")["manual_locked"])
        created = self.store.get_latest("invoice_applications", "recNew")
        self.assertTrue(created["manual_locked"])
        self.assertEqual(created["record_status"], "锁定")

    def _append_lock_snapshot(self, **overrides):
        now = overrides.pop("changed_at", datetime.now(timezone.utc))
        advance = overrides.pop("advance_latest", True)
        row = {
            "table_key": "invoice_applications",
            "record_id": "rec1",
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
        row.update(overrides)
        return self.store.append_snapshot_and_latest(row, advance_latest=advance)

    def test_old_manual_lock_without_flag_can_be_unlocked(self):
        started = datetime.now(timezone.utc)
        self._append_lock_snapshot(changed_at=started)
        self._append_lock_snapshot(
            changed_at=started + timedelta(seconds=1),
            event_type="非法更改",
            record_status="正常",
            source="事件",
            advance_latest=False,
        )
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "锁定")
        self.assertFalse(latest["manual_locked"])
        self.assertEqual(self.store.repair_manual_locks(), 1)
        self.assertTrue(self.store.get_latest("invoice_applications", "rec1")["manual_locked"])
        unlocked = manual_unlock(self.store, self.config, "invoice_applications", "rec1", "ada")
        released = self.store.get_snapshot(unlocked)
        self.assertEqual(released["event_type"], "手动解锁")
        self.assertFalse(self.store.get_latest("invoice_applications", "rec1")["manual_locked"])

    def test_released_manual_lock_is_not_repaired(self):
        started = datetime.now(timezone.utc)
        self._append_lock_snapshot(changed_at=started)
        self._append_lock_snapshot(
            changed_at=started + timedelta(seconds=1),
            event_type="更新",
            record_status="正常",
            source="事件",
        )
        self._append_lock_snapshot(
            changed_at=started + timedelta(seconds=2),
            event_type="更新",
            record_status="锁定",
            source="事件",
        )
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "锁定")
        self.assertFalse(latest["manual_locked"])
        self.assertEqual(self.store.repair_manual_locks(), 0)
        self.assertFalse(self.store.get_latest("invoice_applications", "rec1")["manual_locked"])
        with self.assertRaises(RestoreError) as caught:
            manual_unlock(self.store, self.config, "invoice_applications", "rec1", "ada")
        self.assertIn("没有手动锁定", str(caught.exception))

    def test_restore_existing_record_updates_feishu(self):
        handle_listener_event(self.store, self.parser, self.config, event_payload())
        original = self.store.snapshots[0]
        self.feishu.records[("tblInvoice", "rec1")] = {
            "record_id": "rec1",
            "fields": {"备注": "别人改过", "开票状态": "已开"},
        }
        preview = confirm_restore(self.store, self.feishu, self.config, original["id"], "ada")
        self.assertIsNone(preview["new_record_id"])
        self.assertEqual(self.feishu.updated[0]["record_id"], "rec1")
        self.assertEqual(self.feishu.updated[0]["fields"]["备注"], "新备注")
        self.assertEqual(self.feishu.full_reads, [])
        self.assertIn("备注", self.feishu.field_reads[0])
        self.assertNotIn("发票编号", self.feishu.field_reads[0])
        self.assertEqual(self.feishu.created, [])
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["record_status"], "锁定")

    def test_restore_deleted_record_creates_new_id_and_keeps_history(self):
        handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(event_id="evt-del", action="record_deleted", before=[
                {"field_id": "fldNote", "field_value": "要恢复"},
                {"field_id": "fldAuto", "field_value": "INV-9"},
            ], after=[]),
        )
        original = self.store.snapshots[0]
        self.assertEqual(original["record_status"], "已删除")
        preview = confirm_restore(self.store, self.feishu, self.config, original["id"], "ada")
        self.assertEqual(preview["new_record_id"], "recNew")
        self.assertEqual(self.feishu.created[0]["备注"], "要恢复")
        self.assertNotIn("发票编号", self.feishu.created[0])
        chain = history(self.store, "invoice_applications", "rec1")
        record_ids = {row["record_id"] for row in chain}
        self.assertEqual(record_ids, {"rec1", "recNew"})
        restored = [row for row in chain if row["record_id"] == "recNew"][0]
        self.assertEqual(restored["predecessor_record_id"], "rec1")
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["record_status"], "已删除")
        self.assertEqual(self.store.get_latest("invoice_applications", "recNew")["record_status"], "正常")
        self.assertEqual(self.store.list_audits()[0]["status"], "成功")

    def test_income_restore_fails_without_app_token(self):
        now = datetime.now(timezone.utc)
        snapshot_id, _created = self.store.append_snapshot_and_latest(
            {
                "table_key": "income_records",
                "record_id": "recIncome",
                "raw_payload": {},
                "fields": {"金额": 1},
                "changed_at": now,
                "changed_by": "阿铭",
                "record_status": "正常",
                "event_type": "更新",
                "field_meta_version": None,
                "source": "事件",
                "feishu_deleted": False,
                "predecessor_record_id": None,
                "received_at": now,
                "written_at": now,
                "source_event_id": "evt-income",
            }
        )
        with self.assertRaises(RestoreError) as caught:
            confirm_restore(self.store, self.feishu, self.config, snapshot_id, "ada")
        self.assertIn("app_token", str(caught.exception))
        self.assertEqual(self.feishu.updated, [])
        self.assertEqual(self.store.list_audits()[0]["status"], "失败")

    def _enable_invoice_writeback(self, whitelist=None, editors=None):
        self.store.upsert_setting(
            "invoice_applications",
            {"field_name": "开票状态", "equals": "开票中禁止更改"},
            {"ignore_field_names": []},
            list(whitelist or []),
            "tester",
            writeback_enabled=True,
            lock_editors=list(editors or []),
        )

    def test_disallowed_edit_reverts_and_echo_does_not_write_again(self):
        self._enable_invoice_writeback()
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        self.assertEqual(self.feishu.updated, [])
        summary = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-bad",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "被人改了"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(summary["reverted"], 1)
        self.assertEqual(self.feishu.updated[0]["fields"]["备注"], "新备注")
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["latest_fields"]["备注"], "新备注")
        self.assertEqual(self.store.list_audits()[0]["operation_type"], "锁定回写")
        self.assertEqual(self.store.list_audits()[0]["status"], "成功")
        locked = self.store.snapshots[0]
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["restore_basis_id"], locked["id"])
        self.assertEqual(
            [row["event_type"] for row in self.store.snapshots],
            ["更新", "非法更改", "恢复"],
        )
        self.assertNotEqual(self.store.snapshots[1]["record_status"], "锁定")
        self.assertEqual(self.store.snapshots[2]["fields"]["备注"], "新备注")
        echo = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-echo",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "被人改了"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(echo["skipped"], 1)
        self.assertEqual(len(self.feishu.updated), 1)
        self.assertEqual(
            [row["event_type"] for row in self.store.snapshots],
            ["更新", "非法更改", "恢复"],
        )

    def test_whitelist_edit_is_kept_and_status_change_can_end_lock(self):
        self._enable_invoice_writeback(["备注", "开票状态"])
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        kept = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-note",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "允许改"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(kept["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["latest_fields"]["备注"], "允许改")
        basis_id = self.store.get_latest("invoice_applications", "rec1")["restore_basis_id"]
        self.assertEqual(self.store.get_snapshot(basis_id)["fields"]["备注"], "允许改")
        self.assertEqual(self.store.get_snapshot(basis_id)["record_status"], "锁定")
        unlocked = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-unlock",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "允许改"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "允许改"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(unlocked["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["record_status"], "正常")
        self.assertIsNone(self.store.get_latest("invoice_applications", "rec1")["restore_basis_id"])
        later = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-after-unlock",
                before=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "允许改"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "已开"},
                    {"field_id": "fldNote", "field_value": "解锁后可改"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(later["written"], 1)
        self.assertEqual(self.feishu.updated, [])

    def test_locked_delete_creates_a_new_record(self):
        self._enable_invoice_writeback()
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        summary = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-del",
                action="record_deleted",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[],
            ),
            self.feishu,
        )
        self.assertEqual(summary["reverted"], 1)
        self.assertEqual(self.feishu.created[0]["备注"], "新备注")
        self.assertEqual(self.store.get_latest("invoice_applications", "recNew")["predecessor_record_id"], "rec1")
        restored = [row for row in self.store.snapshots if row["record_id"] == "recNew"][0]
        self.assertEqual(restored["event_type"], "恢复")
        self.assertEqual(restored["record_status"], "锁定")
        self.assertEqual(self.store.get_latest("invoice_applications", "recNew")["restore_basis_id"], self.store.snapshots[0]["id"])

    def test_allowed_editor_becomes_the_restore_basis(self):
        self._enable_invoice_writeback(editors=["ou_admin"])
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        edited = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-admin",
                operator={"open_id": "ou_admin"},
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "管理员备注"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(edited["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "管理员修改")
        basis = self.store.get_snapshot(latest["restore_basis_id"])
        self.assertEqual(basis["record_status"], "管理员修改")
        self.assertEqual(basis["fields"]["备注"], "管理员备注")
        summary = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-bad",
                operator={"open_id": "ou_other"},
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "管理员备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "被人改了"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(summary["reverted"], 1)
        self.assertEqual(self.feishu.updated[0]["fields"]["备注"], "管理员备注")
        latest_after = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest_after["restore_basis_id"], basis["id"])
        self.assertEqual(latest_after["record_status"], "锁定")
        restored = self.store.snapshots[-1]
        self.assertEqual(restored["event_type"], "恢复")
        self.assertEqual(restored["record_status"], "锁定")
        self.assertEqual(
            [row["event_type"] for row in self.store.snapshots],
            ["更新", "更新", "非法更改", "恢复"],
        )

    def test_cached_name_matches_an_allowed_editor(self):
        self.store.save_user_names({"ou_editor": "张三"}, [])
        self._enable_invoice_writeback(editors=["张三"])
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        edited = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-named",
                operator={"open_id": "ou_editor"},
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "张三改的"},
                ],
            ),
            self.feishu,
        )
        self.assertEqual(edited["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["record_status"], "管理员修改")
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["latest_fields"]["备注"], "张三改的")

    def test_allowed_editor_delete_is_kept_and_not_recreated(self):
        self._enable_invoice_writeback(editors=["阿铭"])
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        summary = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-del",
                action="record_deleted",
                before=[
                    {"field_id": "fldStatus", "field_value": "optLock"},
                    {"field_id": "fldNote", "field_value": "新备注"},
                ],
                after=[],
            ),
            self.feishu,
        )
        self.assertEqual(summary["written"], 1)
        self.assertEqual(self.feishu.created, [])
        deleted = self.store.snapshots[-1]
        self.assertEqual(deleted["event_type"], "删除")
        self.assertEqual(deleted["record_status"], "管理员删除")
        latest = self.store.get_latest("invoice_applications", "rec1")
        self.assertEqual(latest["record_status"], "管理员删除")
        self.assertIsNone(latest["restore_basis_id"])

    def test_writeback_stays_off_for_invoice_until_enabled(self):
        handle_listener_event(self.store, self.parser, self.config, event_payload(), self.feishu)
        summary = handle_listener_event(
            self.store,
            self.parser,
            self.config,
            event_payload(
                event_id="evt-bad",
                before=[{"field_id": "fldNote", "field_value": "新备注"}],
                after=[{"field_id": "fldNote", "field_value": "被人改了"}],
            ),
            self.feishu,
        )
        self.assertEqual(summary["written"], 1)
        self.assertEqual(self.feishu.updated, [])
        self.assertEqual(self.store.get_latest("invoice_applications", "rec1")["latest_fields"]["备注"], "被人改了")

    def test_search_filters_by_person_and_time(self):
        handle_listener_event(self.store, self.parser, self.config, event_payload())
        start = datetime.fromtimestamp(1700000000, timezone.utc) - timedelta(minutes=1)
        found = self.store.search_snapshots(changed_by="阿铭", changed_from=start)
        self.assertEqual(len(found), 1)
        self.assertEqual(self.store.search_snapshots(changed_by="别人"), [])


@unittest.skipUnless(os.environ.get("SNAPSHOT_TEST_DATABASE_URL"), "SNAPSHOT_TEST_DATABASE_URL is not set")
class PostgresStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresStore(os.environ["SNAPSHOT_TEST_DATABASE_URL"])
        self.store.migrate()
        with self.store._connect() as conn:
            conn.execute("TRUNCATE rollback_audit, snapshot_parse_queue, record_latest, snapshot_event, field_meta_version, protection_setting, app_user RESTART IDENTITY CASCADE")
            conn.commit()

    def test_append_is_transactional_and_idempotent(self):
        now = datetime.now(timezone.utc)
        row = {
            "table_key": "invoice_applications",
            "record_id": "recPg",
            "raw_payload": {"event_id": "evt-pg"},
            "fields": {"备注": "甲"},
            "changed_at": now,
            "changed_by": "阿铭",
            "record_status": "正常",
            "event_type": "更新",
            "field_meta_version": 2,
            "source": "事件",
            "feishu_deleted": False,
            "predecessor_record_id": None,
            "received_at": now,
            "written_at": now,
            "source_event_id": "evt-pg",
        }
        snapshot_id, created = self.store.append_snapshot_and_latest(row)
        self.assertTrue(created)
        latest = self.store.get_latest("invoice_applications", "recPg")
        self.assertEqual(latest["latest_snapshot_id"], snapshot_id)
        again_id, again_created = self.store.append_snapshot_and_latest(row)
        self.assertFalse(again_created)
        self.assertEqual(again_id, snapshot_id)
        self.assertEqual(self.store.get_latest("invoice_applications", "recPg")["latest_snapshot_id"], snapshot_id)


if __name__ == "__main__":
    unittest.main()
