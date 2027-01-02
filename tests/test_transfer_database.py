"""Offline regression checks for the one-time transfer. No credentials required."""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import transfer_database as tr


class SQLiteTarget:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.execute("PRAGMA foreign_keys=ON")
        self.batches = 0
        self.fail_import = False

    def execute(self, sql, args=()):
        if self.fail_import and 'INSERT INTO "server_player_samples"' in sql:
            raise RuntimeError("PRIVATE: server name")
        return SimpleNamespace(rows=self.db.execute(sql, args).fetchall())

    def batch(self, plan):
        self.batches += 1
        self.db.execute("BEGIN")
        with self.db:
            return [self.execute(sql, args) for sql, args in plan]


def fixture():
    _, tables = tr._schema()
    rows = {name: [] for name in tables}
    stamp = "2026-03-01T22:04:05.123456Z"
    discord = "1234567890123456789"
    rows["guild_ark_notifications"] = [(discord, discord, discord)]
    rows["rate_state"] = [(1, '{"xp": 1.2300000000000000002}')]
    rows["ark_notification_state"] = [(1, "Δοκιμή")]
    rows["server_watchlist"] = [("one", None, stamp, stamp)]
    rows["server_player_samples"] = tr._rows((i, "one", i % 20, 70, stamp) for i in range(1, 171))
    rows["karma_global_settings"] = [(1, 24, 10)]
    rows["karma_events"] = [(1, discord, stamp, "gave", 1, None, None, None, None)]
    rows["bot_runtime_state"] = [("killswitch", '{"user": 1234567890123456789}', stamp)]
    rows["twitch_stream_watchlist"] = [("somebody", stamp)]
    return rows


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.target = SQLiteTarget()
        self.addCleanup(self.target.db.close)
        self.rows = fixture()
        source = patch.object(tr, "_source", return_value=self.rows)
        self.source = source.start()
        self.addCleanup(source.stop)
        target = patch.object(tr, "_target", side_effect=lambda: nullcontext(self.target))
        self.remote = target.start()
        self.addCleanup(target.stop)

    def test_preflight_and_verify_only_do_not_write(self):
        info = tr.transfer_database()
        self.assertEqual(info["tables"], 16)
        self.assertEqual(info["verified_rounds"], 0)
        self.assertFalse(info["copied"])
        with self.assertRaisesRegex(tr.TransferError, "No matching destination"):
            tr.transfer_database(verify_only=True)
        self.assertFalse(self.target.execute(tr.CATALOG).rows)
        self.assertEqual(self.target.batches, 0)

    def test_atomic_copy_and_reopen_rounds(self):
        self.target.execute("CREATE TABLE _litestream_seq(id INTEGER)")
        report = tr.transfer_database(apply=True)
        self.assertEqual(report["verified_rounds"], 3)
        self.assertEqual(report["counts"]["server_player_samples"], 170)
        self.assertEqual(self.source.call_count, 4)
        self.assertEqual(self.remote.call_count, 4)
        self.assertTrue(report["copied"] and report["write_probe"])
        self.assertNotIn("1234567890123456789", json.dumps(report))
        self.assertEqual(self.target.execute("SELECT last_message_id FROM guild_ark_notifications").rows,
                         [("1234567890123456789",)])
        self.assertEqual(self.target.execute("SELECT seq FROM sqlite_sequence WHERE name='server_player_samples'").rows,
                         [(170,)])
        self.assertFalse(self.target.execute("SELECT name FROM sqlite_master WHERE name LIKE 'sir_transfer_%'").rows)
        changed = self.target.db.total_changes
        verify = tr.transfer_database(verify_only=True)
        self.assertEqual(self.target.db.total_changes, changed)
        self.assertEqual(report["sha256"], verify["sha256"])
        second = tr.transfer_database(apply=True)
        self.assertTrue(second["already_equal"])
        self.assertFalse(second["copied"])

    def test_refuse_same_counts_different_content(self):
        tr.transfer_database(apply=True)
        self.target.execute("UPDATE karma_global_settings SET history_limit=999")
        with self.assertRaisesRegex(tr.TransferError, "karma_global_settings"):
            tr.transfer_database(apply=True)
        self.assertEqual(self.target.execute("SELECT history_limit FROM karma_global_settings").rows, [(999,)])

    def test_refuse_existing_unrelated_schema(self):
        self.target.execute("CREATE TABLE anything(id INTEGER)")
        with self.assertRaisesRegex(tr.TransferError, "destination schema"):
            tr.transfer_database(apply=True)
        self.assertEqual(self.target.batches, 0)

    def test_rollback_all_ddl_and_rows_on_error_without_leaking_details(self):
        self.target.fail_import = True
        with self.assertRaisesRegex(tr.TransferError, "atomic import") as error:
            tr.transfer_database(apply=True)
        self.assertNotIn("PRIVATE", str(error.exception))
        self.assertFalse(self.target.execute(tr.CATALOG).rows)

    def test_changed_preflight_digest_blocks_writes(self):
        with self.assertRaisesRegex(tr.TransferError, "changed since preflight"):
            tr.transfer_database(apply=True, expected_digest="0" * 64)
        self.remote.assert_not_called()

    def test_active_target_blocks_import(self):
        with patch.dict("os.environ", {"TURSO_ACTIVE": "1"}):
            with self.assertRaisesRegex(tr.TransferError, "active database"):
                tr.transfer_database(apply=True)
        self.remote.assert_not_called()

    def test_changed_source_aborts(self):
        changed = deepcopy(self.rows)
        changed["twitch_stream_watchlist"] = []
        self.source.side_effect = [self.rows, self.rows, changed]
        with self.assertRaisesRegex(tr.TransferError, "Source changed"):
            tr.transfer_database(apply=True)

    def test_foreign_key_failure_before_target_action(self):
        self.rows["server_watchlist"] = []
        with self.assertRaisesRegex(tr.TransferError, "rehearsal"):
            tr.transfer_database(apply=True)
        self.remote.assert_not_called()


class SourceTests(unittest.TestCase):
    def test_snapshot_uses_read_only_transaction_json_text_and_utc(self):
        queries = []
        stamp = datetime(2026, 3, 2, 0, 4, 5, 123456, tzinfo=timezone(timedelta(hours=2)))

        def execute(sql):
            queries.append(sql)
            if "information_schema.columns" in sql:
                return [("flags", "id", "bigint"), ("flags", "data", "jsonb"),
                        ("flags", "date", "timestamp with time zone")]
            if sql.startswith("SELECT"):
                return [(2**60+13, '{"n": 1234567890123456789}', stamp)]
            return []

        conn = SimpleNamespace(execute=execute)
        modules = {"psycopg": SimpleNamespace(connect=lambda *a, **k: nullcontext(conn)),
                   "db._base": SimpleNamespace(get_database_url=lambda: "test")}
        with patch.dict(sys.modules, modules):
            result = tr._source({"flags": {"id": "INTEGER", "data": "TEXT", "date": "TEXT"}})
            with self.assertRaisesRegex(tr.TransferError, "columns differ"):
                tr._source({"flags": {"id": "INTEGER"}})
        self.assertEqual(queries[0], "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        self.assertIn('"data"::text', queries[3])
        self.assertEqual(result["flags"], [(2**60+13, '{"n": 1234567890123456789}', "2026-03-01T22:04:05.123456Z")])

    def test_expected_destination(self):
        host = "sir-5rm8-example.turso.io"
        modules = {"db.turso_client": SimpleNamespace(turso_client=lambda: "expected"),
                   "db._base": SimpleNamespace(get_turso_database_url=lambda: "libsql://" + host)}
        with patch.dict(sys.modules, modules), patch.dict("os.environ", {"TRANSFER_TARGET_HOST": host}):
            self.assertEqual(tr._target(), "expected")

    def test_wrong_destination_refused(self):
        modules = {"db.turso_client": SimpleNamespace(turso_client=lambda: None),
                   "db._base": SimpleNamespace(get_turso_database_url=lambda: "libsql://other.turso.io")}
        with patch.dict(sys.modules, modules), self.assertRaisesRegex(tr.TransferError, "Unexpected destination"):
            tr._target()


if __name__ == "__main__":
    unittest.main()
