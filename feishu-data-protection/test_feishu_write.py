import unittest

from feishu_write import FeishuWriteError, call_with_retry, compact_fields


class Response:
    def __init__(self, ok: bool, code: str = "", msg: str = "") -> None:
        self._ok = ok
        self.code = code
        self.msg = msg

    def success(self) -> bool:
        return self._ok


class RetryTests(unittest.TestCase):
    def test_not_ready_retries_then_succeeds(self):
        calls = []
        sleeps = []

        def operation() -> Response:
            calls.append(1)
            if len(calls) < 3:
                return Response(False, "1254607", "Data not ready, please try again later")
            return Response(True)

        response = call_with_retry(operation, sleep=sleeps.append)
        self.assertTrue(response.success())
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [1, 2])

    def test_not_ready_gives_up_with_code(self):
        def operation() -> Response:
            return Response(False, "1254607", "Data not ready, please try again later")

        with self.assertRaises(FeishuWriteError) as caught:
            call_with_retry(operation, sleep=lambda _delay: None)
        self.assertIn("1254607", str(caught.exception))
        self.assertIn("Data not ready", str(caught.exception))

    def test_compact_fields_drops_empty_values(self):
        self.assertEqual(compact_fields({"备注": "甲", "链接": "", "标签": [], "空": None}), {"备注": "甲"})


if __name__ == "__main__":
    unittest.main()
