"""Regression for the sixth SQL parameter of connection_templates INSERT."""
import sqlite3
import unittest

from stores import conn_templates as ct


class TemplateDB:
    """Run the store's actual parameterized queries without a server or credentials."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE connection_templates (
            id INTEGER PRIMARY KEY, name TEXT, enabled BOOLEAN, inbound_json TEXT,
            fp_rules_json TEXT, sort_order INTEGER, client_stream_json TEXT,
            is_fallback BOOLEAN DEFAULT FALSE, updated_at TIMESTAMP
        )""")

    def _query(self, sql, args):
        # SQLite uses ?1, ?2, ... for PostgreSQL's positional $1, $2, ...
        return self.db.execute(sql.replace("$", "?"), args)

    async def fetchval(self, sql, *args):
        return self._query(sql, args).fetchone()[0]

    async def execute(self, sql, *args):
        self._query(sql, args)

    async def fetchrow(self, sql, *args):
        return self._query(sql, args).fetchone()


class TemplateSaveTest(unittest.IsolatedAsyncioTestCase):
    async def test_create_and_edit_client_stream(self):
        conn = TemplateDB()
        self.addCleanup(conn.db.close)
        override = '{"network":"ws","security":"tls"}'
        for initial, edited in (("", override), (override, "")):
            with self.subTest(initial=initial):
                data = {"name": "Test", "inbound_json": '{"protocol":"vless","port":443}',
                        "sort_order": 17, "client_stream_json": initial}
                tid = await ct.save_template(conn, data)
                row = await ct.get_template(conn, tid)
                self.assertEqual(row["client_stream_json"], initial)
                self.assertEqual(row["sort_order"], 17)

                data.update(id=tid, client_stream_json=edited, sort_order=23)
                self.assertEqual(await ct.save_template(conn, data), tid)
                row = await ct.get_template(conn, tid)
                self.assertEqual(row["client_stream_json"], edited)
                self.assertEqual(row["sort_order"], 23)
