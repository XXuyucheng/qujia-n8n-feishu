import unittest

import httpx

from parser_client import ParserClient, ParserError


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/meta":
        return httpx.Response(
            200,
            json={"tables": [{"key": "flow_records", "meta_status": "updating", "field_meta_version": 4}]},
        )
    if request.url.path == "/api/parse":
        return httpx.Response(
            200,
            json={"table_key": "flow_records", "object": {"金额": 1}, "field_meta_version": 4, "meta_status": "ready"},
        )
    if request.url.path == "/api/meta/ready":
        return httpx.Response(
            200,
            json={"table_key": "flow_records", "version": 4, "status": "ready", "source": "event", "fields": [{"id": "fld", "name": "金额", "type": 2}]},
        )
    return httpx.Response(404, json={"detail": "missing"})


class ParserClientTests(unittest.TestCase):
    def setUp(self):
        transport = httpx.MockTransport(handler)
        self.client = ParserClient("http://parser", http=httpx.Client(transport=transport))

    def test_status_parse_and_ready_meta(self):
        self.assertEqual(self.client.table_status("flow_records"), "updating")
        parsed = self.client.parse("flow_records", [{"field_id": "fld", "field_value": 1}])
        self.assertEqual(parsed["object"]["金额"], 1)
        meta = self.client.ready_meta("flow_records")
        self.assertEqual(meta["version"], 4)
        self.assertEqual(meta["fields"][0]["name"], "金额")

    def test_unknown_table_is_an_error(self):
        with self.assertRaises(ParserError):
            self.client.table_status("missing")


if __name__ == "__main__":
    unittest.main()
