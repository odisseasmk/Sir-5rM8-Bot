"""Railway predeploy check. No Discord login and no writes to the original stores."""
from __future__ import annotations

import json
import os

import config
import db
from db import storage
from scripts import copy_state_bucket as files, transfer_database as database


def check_runtime():
    """Exercise the same backend selection and query paths as the bot."""
    if not (db.turso_active() and config.R2_ACTIVE) or db.use_postgres() or db.use_postgrest():
        raise SystemExit("Both new backends must be selected without a legacy fallback")
    if config.STATE_BUCKET != "sir-5rm8-memory" or not storage.use_s3_storage():
        raise SystemExit("Expected the dedicated R2 bucket")
    db.check_connection()
    schema = db.check_schema()
    if not schema or not all(ok for _, ok, _ in schema):
        raise SystemExit("Turso runtime schema validation failed")
    db.get_previous_rate_values()
    db.get_previous_ark_notice()
    db.get_bothunter_configs()
    db.get_rate_notification_channels()
    db.get_ark_notification_channels()
    db.list_watched_server_keys()
    db.list_up_notify_watchers_all()
    db.get_twitch_watchlist()
    db.get_twitch_pinged()
    from db.state import get_state_sync
    get_state_sync(db.killswitch_key())
    print(f"Runtime queries OK on Turso ({len(schema)} active tables)", flush=True)


def verify():
    phase = "runtime validation"
    try:
        check_runtime()
        if os.getenv("VERIFY_ORIGINALS_ONCE", "0") == "1":
            phase = "Turso access test"
            with database._target() as target:
                database._probe(target)
            phase = "R2 access test"
            _, bucket = files._buckets()
            bucket.probe()
            print("Turso and R2 probes verified writes, reads and cleanup", flush=True)
            phase = "object comparison"
            objects = files.copy_state_bucket(verify_only=True)
            print("Verified R2", json.dumps(objects), flush=True)
            phase = "database comparison"
            tables = database.transfer_database(verify_only=True)
            print("Verified Turso", json.dumps(tables), flush=True)
            if objects["verified_rounds"] != 3 or tables["verified_rounds"] != 3:
                raise SystemExit("Incomplete storage comparison")
        print("Storage predeploy OK", flush=True)
    except (files.TransferError, database.TransferError) as err:
        raise SystemExit(f"{phase}: {err}") from None
    except Exception as exc:
        raise SystemExit(f"Storage predeploy stopped at {phase} ({type(exc).__name__})") from None


if __name__ == "__main__":
    verify()
