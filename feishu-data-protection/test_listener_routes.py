import tempfile
import unittest
from pathlib import Path

from listener_routes import append_bypass_route, write_bypass_route


SAMPLE = """routes:
  - name: snapshot-invoice-applications
    enabled: true
    dispatch_enabled: true
    continue_matching: true
    event_type: drive.file.bitable_record_changed_v1
    app_token: basInvoice
    table_id: tblInvoice
    actions: [record_added, record_edited, record_deleted]
    n8n_webhook_url: http://feishu-data-protection:8070/api/events
    max_attempts: 2
    timeout_seconds: 20
  - name: invoice-lock-protect
    enabled: true
    dispatch_enabled: true
    event_type: drive.file.bitable_record_changed_v1
    table_id: tblInvoice
    n8n_webhook_url: http://n8n:5678/webhook/feishu/invoice-lock-protect
    max_attempts: 2
    timeout_seconds: 25
"""


class ListenerRouteTests(unittest.TestCase):
    def test_new_table_is_inserted_after_bypass_without_dropping_the_old_route(self):
        updated, status = append_bypass_route(SAMPLE, "flow_records", "tblFlow", "basFlow")
        self.assertEqual(status, "added")
        self.assertLess(updated.index("snapshot-flow_records"), updated.index("invoice-lock-protect"))
        self.assertIn("table_id: tblFlow", updated)
        self.assertIn("http://n8n:5678/webhook/feishu/invoice-lock-protect", updated)
        again, again_status = append_bypass_route(updated, "flow_records", "tblFlow", "basFlow")
        self.assertEqual(again_status, "exists")
        self.assertEqual(again, updated)

    def test_missing_file_does_not_raise(self):
        missing = Path(tempfile.gettempdir()) / "does-not-exist-listener.yaml"
        self.assertEqual(write_bypass_route(missing, "flow_records", "tblFlow", ""), "missing")


if __name__ == "__main__":
    unittest.main()
