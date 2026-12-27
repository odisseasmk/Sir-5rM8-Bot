"""One-off standby snapshot. No Discord client, production updates or bucket writes."""
import json
import os

from scripts import copy_state_bucket as files, transfer_database as database


def prepare():
    if any(os.getenv(key) for key in ("TOKEN", "DISCORD_TOKEN")) or any(
        os.getenv(key, "0") != "0" for key in ("R2_ACTIVE", "TURSO_ACTIVE", "USE_TURSO")
    ):
        raise SystemExit("Run in a separate job without bot credentials and with both backends inactive")
    try:
        report = files.verify_r2_manifest(os.environ.get("R2_MANIFEST_SHA256", ""))
        print("Storage checks", json.dumps(report), flush=True)
        preview = database.transfer_database()
        expected = json.loads(os.environ["EXPECTED_SOURCE_COUNTS"])
        if preview["counts"] != expected:
            raise SystemExit("Unexpected source counts. Recheck the live snapshot before copying")
        print("Source checked", preview["tables"], preview["rows"], preview["sha256"], flush=True)
        result = database.transfer_database(apply=True, expected_digest=preview["sha256"])
        print("Database checks", json.dumps(result), flush=True)
    except (files.TransferError, database.TransferError) as err:
        raise SystemExit(str(err)) from None


if __name__ == "__main__":
    prepare()
