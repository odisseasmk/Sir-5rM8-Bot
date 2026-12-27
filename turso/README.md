# Sir-5rM8 storage

The bot runs on Railway. Turso stores relational data. Cloudflare R2 holds the
sticky message ID, Twitch state and cache snapshots. This migration preserves
the four retired Karma tables without enabling any retired commands.

## Configuration

Set secrets in Railway. Keep them out of source control and logs.

* Set `TURSO_DATABASE_URL` and a database specific `TURSO_AUTH_TOKEN` with read
  and write access. For the one-time transfer set `TRANSFER_TARGET_HOST` to the
  exact host shown in the Turso dashboard, without a scheme. Leave `TURSO_ACTIVE=0` until the copy is verified.
* Set `R2_ENDPOINT`, `R2_STATE_BUCKET`, `R2_ACCESS_KEY_ID` and
  `R2_SECRET_ACCESS_KEY`. Limit access to objects in the private
  `sir-5rm8-memory` bucket. Leave `R2_ACTIVE=0` during migration.
* Keep `DATABASE_URL` for the Neon source. The bucket copier reads the original
  `STATE_BUCKET`, `STORAGE_ENDPOINT` and `STATE_*` keys. To use fresh Railway
  references for the read path set `SOURCE_ENDPOINT`, `SOURCE_ACCESS_KEY_ID`
  and `SOURCE_SECRET_ACCESS_KEY`. These variables never configure the bot.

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
