import tempfile
import unittest
from pathlib import Path

from parse_queue import ParseQueue


class ParseQueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.queue = ParseQueue(Path(self.tmp.name) / "parser_state.sqlite")

    def tearDown(self):
        self.tmp.cleanup()

    def test_enqueue_and_list_are_per_table(self):
        first = self.queue.enqueue(
            "flow_records",
            {"records": [{"field_id": "fldA", "field_value": "1"}]},
            record_id="rec1",
        )
        self.queue.enqueue(
            "invoice_applications",
            {"records": [{"field_id": "fldB", "field_value": "2"}]},
            record_id="rec2",
        )
        self.assertEqual(first.status, "pending")
        self.assertEqual(self.queue.count_pending("flow_records"), 1)
        self.assertEqual(self.queue.count_pending("invoice_applications"), 1)
        only_flow = self.queue.list_pending("flow_records")
        self.assertEqual([item.record_id for item in only_flow], ["rec1"])

    def test_mark_done_sets_version_and_leaves_failed_items(self):
        item = self.queue.enqueue("flow_records", {"records": []}, record_id="rec1")
        self.queue.mark_done(item.id, field_meta_version=4)
        self.assertEqual(self.queue.count_pending("flow_records"), 0)
        failed = self.queue.enqueue("flow_records", {"records": []}, record_id="rec2")
        self.queue.mark_failed(failed.id, "parse exploded")
        retryable = self.queue.list_retryable("flow_records")
        self.assertEqual(len(retryable), 1)
        self.assertEqual(retryable[0].record_id, "rec2")
        self.assertEqual(retryable[0].status, "failed")
        self.assertEqual(retryable[0].retry_count, 1)
        self.assertEqual(retryable[0].error, "parse exploded")

    def test_mark_failed_does_not_delete_and_can_retry_again(self):
        item = self.queue.enqueue("quote_records", {"records": [{"field_id": "fldX"}]})
        self.queue.mark_failed(item.id, "first")
        self.queue.mark_failed(item.id, "second")
        retryable = self.queue.list_retryable("quote_records")
        self.assertEqual(len(retryable), 1)
        self.assertEqual(retryable[0].retry_count, 2)
        self.assertEqual(retryable[0].error, "second")
        self.queue.mark_done(item.id, field_meta_version=1)
        self.assertEqual(self.queue.list_retryable("quote_records"), [])

    def test_persists_across_new_instance(self):
        path = Path(self.tmp.name) / "parser_state.sqlite"
        self.queue.enqueue("flow_records", {"records": [1]}, record_id="rec9")
        reopened = ParseQueue(path)
        pending = reopened.list_pending("flow_records")
        self.assertEqual(pending[0].record_id, "rec9")
        self.assertEqual(pending[0].raw_payload, {"records": [1]})


if __name__ == "__main__":
    unittest.main()
