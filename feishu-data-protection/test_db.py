import os
import unittest

from db import PostgresStore, split_sql


class SqlSplitTests(unittest.TestCase):
    def test_schema_statements_keep_checks(self):
        from pathlib import Path

        script = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        statements = split_sql(script)
        joined = "\n".join(statements)
        self.assertIn("CREATE TABLE IF NOT EXISTS snapshot_event", joined)
        self.assertIn("record_latest", joined)
        self.assertNotIn("--", joined)


@unittest.skipUnless(os.environ.get("SNAPSHOT_TEST_DATABASE_URL"), "SNAPSHOT_TEST_DATABASE_URL is not set")
class PostgresMigrationTests(unittest.TestCase):
    def test_migrate_is_repeatable(self):
        store = PostgresStore(os.environ["SNAPSHOT_TEST_DATABASE_URL"])
        store.migrate()
        store.migrate()
        with store._connect() as conn:
            row = conn.execute(
                "SELECT to_regclass('public.snapshot_event') AS name"
            ).fetchone()
        self.assertEqual(row["name"], "snapshot_event")


if __name__ == "__main__":
    unittest.main()
