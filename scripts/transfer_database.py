"""One-time Sir-5rM8 Neon to Turso transfer. Pause writers before the final sync.

Without flags, rehearse in memory and inspect the destination read-only.
--verify-only performs three complete independent comparisons without writing.
No credentials, row data or SQL arguments are logged.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

SCHEMA = ROOT / "turso" / "schema.sql"
# Internal SQLite and replication tables have no counterparts in the bot.
CATALOG = """
SELECT type, name, sql FROM sqlite_master
 WHERE name NOT GLOB 'sqlite_*' AND name NOT GLOB '_litestream_*'
   AND name NOT IN ('libsql_wasm_func_table', '_libsql_wasm_func_table')
 ORDER BY rowid
"""


class TransferError(RuntimeError):
    """Diagnostics that contain neither values nor connection details."""


def _target():
    from db._base import get_turso_database_url
    from db.turso_client import turso_client

    url = get_turso_database_url().rstrip("/")
    host = os.getenv("TRANSFER_TARGET_HOST", "").strip()
    if not re.fullmatch(r"sir-5rm8-[a-z0-9.-]+\.turso\.io", host) or url not in (
        f"libsql://{host}", f"https://{host}"
    ):
        raise TransferError("Unexpected destination database")
    return turso_client()


def _schema():
    # SQLite parses the DDL and supplies CREATE statements without IF NOT EXISTS.
    # Do not seed the singletons with defaults: both come from the snapshot.
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(SCHEMA.read_text(encoding="utf-8"))
        ddl = conn.execute(CATALOG).fetchall()
        tables = {
            name: {row[1]: row[2] for row in conn.execute(f'PRAGMA table_info("{name}")')}
            for kind, name, _ in ddl if kind == "table"
        }
    if len(tables) != 16:
        raise TransferError("Expected 12 active and four archival tables")
    return ddl, tables


def _normal(value):
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise TransferError("Missing timezone on source timestamp")
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
    if value is not None and type(value) not in (int, str):
        raise TransferError("Unexpected database value type")
    return value


def _rows(rows):
    # Sort independently of Postgres/Turso collation, preserving types and duplicates.
    return sorted((tuple(_normal(v) for v in row) for row in rows), key=json.dumps)


def _source(tables):
    import psycopg
    from db._base import get_database_url

    url = get_database_url()
    if not url:
        raise TransferError("Missing Postgres source")
    with psycopg.connect(url, connect_timeout=15) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL TIME ZONE 'UTC'")
        columns = {}
        for table, field, kind in conn.execute(
            """SELECT table_name, column_name, data_type FROM information_schema.columns
               WHERE table_schema='public'"""
        ):
            columns.setdefault(table, {})[field] = kind
        if columns.keys() != tables.keys():
            raise TransferError("Postgres table list differs from the migration schema")
        data = {}
        for table, fields in tables.items():
            if fields.keys() != columns[table].keys():
                raise TransferError(f"Postgres columns differ for {table}")
            projection = []
            for name, decl in fields.items():
                kind = columns[table][name]
                if kind in ("integer", "smallint", "bigint") and decl == "INTEGER":
                    projection.append(f'"{name}"')
                elif kind in ("text", "timestamp with time zone") and decl == "TEXT":
                    projection.append(f'"{name}"')
                elif kind == "jsonb" and decl == "TEXT":
                    # Preserve every decimal digit and nested Discord ID.
                    projection.append(f'"{name}"::text')
                else:
                    raise TransferError(f"Unexpected Postgres type in {table}")
            data[table] = _rows(conn.execute(f'SELECT {", ".join(projection)} FROM public."{table}"'))
        return data


def _plan(ddl, tables, data):
    plan = [(sql, []) for _, _, sql in ddl]
    for name in ("rate_state", "ark_notification_state"):
        if len(data[name]) != 1 or data[name][0][0] != 1:
            raise TransferError(f"Missing source singleton in {name}")
    for name, fields in tables.items():
        names = ", ".join(f'"{col}"' for col in fields)
        placeholders = "(" + ", ".join("?" for _ in fields) + ")"
        # Stay below SQLite's historical 999-bound-parameter limit per statement.
        for start in range(0, len(data[name]), 64):
            block = data[name][start:start + 64]
            sql = f'INSERT INTO "{name}" ({names}) VALUES ' + ", ".join([placeholders] * len(block))
            plan.append((sql, [v for row in block for v in row]))
    # Validate that all source rows, constraints and storage types survive before writing.
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        for sql, args in plan:
            conn.execute(sql, args)
        for name, rows in data.items():
            if _rows(conn.execute(f'SELECT * FROM "{name}"')) != rows:
                raise TransferError(f"SQLite rehearsal mismatch in {name}")
    return plan


def _catalog(rows):
    return sorted((kind, name, " ".join((sql or "").split())) for kind, name, sql in rows)


def _matches(client, ddl, data):
    catalog = client.execute(CATALOG).rows
    if not catalog:
        return False
    if _catalog(catalog) != _catalog(ddl):
        raise TransferError("Unexpected destination schema. Refusing to modify existing data")
    checks = [("PRAGMA integrity_check", []), ("PRAGMA foreign_key_check", [])]
    checks.extend((f'SELECT * FROM "{name}"', []) for name in data)
    integrity, foreign, *tables = client.batch(checks)
    if _rows(integrity.rows) != [("ok",)] or foreign.rows:
        raise TransferError("Destination integrity checks failed")
    for (name, expected), result in zip(data.items(), tables, strict=True):
        if _rows(result.rows) != expected:
            raise TransferError(f"Destination differs in {name}. Refusing to overwrite")
    return True


def _probe(client):
    name = "sir_transfer_" + uuid4().hex
    value = (1 << 60) + 13
    results = client.batch([
        (f"CREATE TABLE {name}(id INTEGER PRIMARY KEY, snowflake TEXT)", []),
        (f"INSERT INTO {name} VALUES (?, ?)", [value, str(value)]),
        (f"SELECT id, snowflake FROM {name}", []),
        (f"DROP TABLE {name}", []),
    ])
    if _rows(results[2].rows) != [(value, str(value))]:
        raise TransferError("Turso integer or text precision probe failed")
    if client.execute("SELECT 1 FROM sqlite_master WHERE name=?", [name]).rows:
        raise TransferError("Turso write probe was not cleaned up")


def transfer_database(apply=False, verify_only=False, *, expected_digest=None):
    """Return counts and digest only. Never replace or merge existing data."""
    if apply and verify_only:
        raise TransferError("Choose either apply or verify-only")
    if apply and any(os.environ.get(key, "").lower() not in ("", "off", "0", "false", "no")
                     for key in ("TURSO_ACTIVE", "USE_TURSO")):
        raise TransferError("Cannot import into an active database")
    phase = "schema"
    try:
        ddl, tables = _schema()
        phase = "source snapshot"
        data = _source(tables)
        digest = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        if expected_digest is not None and digest != expected_digest:
            raise TransferError("Source changed since preflight")
        phase = "SQLite rehearsal"
        plan = _plan(ddl, tables, data)
        phase = "destination inspection"
        with _target() as client:
            matched = _matches(client, ddl, data)
            if verify_only and not matched:
                raise TransferError("No matching destination to verify")
            if apply:
                phase = "write probe"
                _probe(client)
                if not matched:
                    phase = "atomic import"
                    client.batch(plan)
        rounds = 3 if apply or verify_only else 0
        for i in range(rounds):
            phase = f"verification {i + 1}"
            if _source(tables) != data:
                raise TransferError("Source changed during transfer. Do not switch")
            with _target() as fresh:
                if not _matches(fresh, ddl, data):
                    raise TransferError("Destination missing after transfer")
        return {
            "tables": len(data), "rows": sum(map(len, data.values())),
            "counts": {name: len(rows) for name, rows in data.items()},
            "sha256": digest,
            "copied": bool(apply and not matched), "already_equal": matched,
            "write_probe": bool(apply), "verified_rounds": rounds,
        }
    except TransferError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None)
        reason = code if code in {"SQLITE_ERROR", "HRANA_PROTO_ERROR", "SQLITE_AUTH", "SQLITE_READONLY",
                                  "SQLITE_BUSY", "SQLITE_CONSTRAINT", "URL_INVALID"} else type(exc).__name__
        raise TransferError(f"Database transfer stopped at {phase} ({reason})") from None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify-only", action="store_true")
    try:
        print(json.dumps(transfer_database(**vars(parser.parse_args()))))
    except TransferError as err:
        raise SystemExit(str(err)) from None
