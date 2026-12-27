# Sir-5rM8 storage

The bot runs on Railway. After activation Turso stores relational data and Cloudflare R2 holds the
sticky message ID, Twitch state and cache snapshots. This migration preserves
the four retired Karma tables without enabling any retired commands.

## Configuration

Set secrets in Railway. Keep them out of source control and logs.

* Set `TURSO_DATABASE_URL` and a database specific `TURSO_AUTH_TOKEN` with read
  and write access. Use HTTPS for the hosted database. The client also converts
  the dashboard's `libsql://` scheme to HTTPS on Turso hosts.
  For the one-time transfer set `TRANSFER_TARGET_HOST` to the
  exact host shown in the Turso dashboard, without a scheme. Leave `TURSO_ACTIVE=0` until the copy is verified.
* Set `R2_ENDPOINT`, `R2_STATE_BUCKET`, `R2_ACCESS_KEY_ID` and
  `R2_SECRET_ACCESS_KEY`. Limit access to objects in the private
  `sir-5rm8-memory` bucket. Leave `R2_ACTIVE=0` during migration.
* Keep `DATABASE_URL` for the Neon source. The bucket copier reads the original
  `STATE_BUCKET`, `STORAGE_ENDPOINT` and `STATE_*` keys. To use fresh Railway
  references for the read path set `SOURCE_ENDPOINT`, `SOURCE_ACCESS_KEY_ID`
  and `SOURCE_SECRET_ACCESS_KEY`. These variables never configure the bot.

## Standby snapshot while the bot stays online

Use a separate job with no Discord credentials, a short lived database token
and both activation flags set to `0`. Set `EXPECTED_SOURCE_COUNTS` to a JSON
object mapping every source table to its row count. For an existing private
R2 copy with single part ETags, set `R2_MANIFEST_SHA256` to the SHA-256 digest
of compact UTF-8 JSON containing sorted `[key, size, etag]` triples. Use the
full authenticated listing without quotes around the ETag value itself.

Run `python -m scripts.prepare_standby` once with restarts disabled. It compares
all Railway files to the listing three times, checks the source counts and
digest, imports only into an empty database, and compares all rows three times.
Confirm the R2 listing is unchanged afterwards. The job needs no R2 key, does
not start the bot and does not keep the copies synchronized. Recheck for
changes with the writers paused before any later switch.

## Transfer

Run from the repository root in an environment with these credentials.
The checks without flags do not write. The SQL rehearsal runs in memory.

```sh
python -m scripts.transfer_database
python -m scripts.copy_state_bucket
```

Pause all writers before the final transfer. Check that the source is the
expected Neon database and that the bucket inventory has no conflicts or extras.

```sh
python -m scripts.copy_state_bucket --apply
python -m scripts.transfer_database --apply
```

The object transfer creates only missing keys, probes read and write access
and compares every byte by SHA-256 in three rounds. The database transfer
checks precision with a temporary table. It creates the schema and inserts all
rows in a single transaction on an empty database. A populated database must
already match exactly. Conflicting data stops the transfer. Never force it.

Require three verified rounds from each command before enabling either
backend. To repeat the comparisons while the bot is paused use
`--verify-only` instead of `--apply`. Start `python main.py` with
`TURSO_ACTIVE=1` and `R2_ACTIVE=1`. Verify the R2 probe, Turso schema,
Discord connection, slash command sync and first cache refresh in Railway logs.

Keep the originals intact. Before new writes, rollback is possible by
disabling both flags and restoring the previous deployment and configuration.
After any new writes, stop the bot and reconcile changed data before switching
back. The original databases and buckets do not receive ongoing replicas.

## Railway predeployment

Run `python -m scripts.verify_storage` before launching with both backends
enabled. Set `VERIFY_ORIGINALS_ONCE=1` for the first switch only. In this
mode the predeploy job checks writes and cleanup with unique probe names,
compares all object bodies by SHA-256 and compares all rows with the original
database three times. Any failure blocks the switch before the new bot starts.
Use fresh source bucket references as above. Set `VERIFY_ORIGINALS_ONCE=0`
after success and clear the temporary source references. Later builds check
the selected backends without connecting to either original. Leave the normal
bot start command unchanged. An older copy is not a continuous backup.
