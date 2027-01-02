"""Synchronous Turso backend. Keep the public contract of db.postgres."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import config
from db.turso_client import turso_client


def _execute(sql: str, *args: Any) -> Any:
    with turso_client() as client:
        return client.execute(sql, list(args))


def _rows(sql: str, *args: Any) -> list[dict]:
    result = _execute(sql, *args)
    return [dict(zip(result.columns, row, strict=True)) for row in result.rows]


def _one(sql: str, *args: Any) -> dict | None:
    rows = _rows(sql, *args)
    return rows[0] if rows else None


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _id(value: str | int | None) -> str | None:
    return None if value is None else str(value)


def _utc(value: datetime | None = None) -> str:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def check_connection() -> None:
    if not _execute("SELECT 1 FROM rate_state WHERE id = 1").rows:
        raise RuntimeError("Missing Turso rate_state singleton")


def get_runtime_state_sync(key: str) -> dict[str, Any]:
    row = _one("SELECT value FROM bot_runtime_state WHERE key = ?", key)
    if row is None:
        return {}
    value = json.loads(row["value"])
    if not isinstance(value, dict):
        # A corrupt kill switch must never silently turn into an empty state.
        raise ValueError("Invalid Turso runtime state")
    return value


def set_runtime_state_sync(key: str, value: dict[str, Any]) -> None:
    _execute(
        """INSERT INTO bot_runtime_state (key, value, updated_at) VALUES (?, ?, ?)
           ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at""",
        key, _json(value), _utc(),
    )


def set_rate_notification(guild_id: str, channel_id: str, role_id: str) -> None:
    _execute(
        """INSERT INTO guild_rate_notifications (guild_id, channel_id, role_id)
           VALUES (?, ?, ?) ON CONFLICT (guild_id) DO UPDATE SET
           channel_id = excluded.channel_id, role_id = excluded.role_id""",
        str(guild_id), str(channel_id), str(role_id),
    )


def get_rate_notification(guild_id: str) -> dict | None:
    return _one(
        "SELECT channel_id, role_id FROM guild_rate_notifications WHERE guild_id = ?",
        str(guild_id),
    )


def clear_rate_notification(guild_id: str) -> bool:
    return _execute(
        "DELETE FROM guild_rate_notifications WHERE guild_id = ?", str(guild_id)
    ).rows_affected > 0


def get_rate_notification_channels() -> list[dict]:
    return _rows(
        "SELECT guild_id AS server_id, channel_id, role_id AS role FROM guild_rate_notifications"
    )


def get_previous_rate_values() -> dict | None:
    row = _one("SELECT previous_rates FROM rate_state WHERE id = 1")
    if row is None or row["previous_rates"] is None:
        return None
    return json.loads(row["previous_rates"])


def save_previous_rate_values(values: dict) -> None:
    _execute(
        """INSERT INTO rate_state (id, previous_rates) VALUES (1, ?)
           ON CONFLICT (id) DO UPDATE SET previous_rates = excluded.previous_rates""",
        _json(values),
    )


def set_ark_notification(guild_id: str, channel_id: str) -> None:
    _execute(
        """INSERT INTO guild_ark_notifications (guild_id, channel_id) VALUES (?, ?)
           ON CONFLICT (guild_id) DO UPDATE SET
             channel_id = excluded.channel_id,
             last_message_id = CASE WHEN guild_ark_notifications.channel_id = excluded.channel_id
                                    THEN guild_ark_notifications.last_message_id ELSE NULL END""",
        str(guild_id), str(channel_id),
    )


def set_ark_notice_last_message(guild_id: str, message_id: str | None) -> None:
    _execute(
        "UPDATE guild_ark_notifications SET last_message_id = ? WHERE guild_id = ?",
        _id(message_id), str(guild_id),
    )


def get_ark_notification(guild_id: str) -> dict | None:
    return _one(
        "SELECT channel_id, last_message_id FROM guild_ark_notifications WHERE guild_id = ?",
        str(guild_id),
    )


def clear_ark_notification(guild_id: str) -> bool:
    return _execute(
        "DELETE FROM guild_ark_notifications WHERE guild_id = ?", str(guild_id)
    ).rows_affected > 0


def get_ark_notification_channels() -> list[dict]:
    return _rows("SELECT guild_id, channel_id, last_message_id FROM guild_ark_notifications")


def get_previous_ark_notice() -> str | None:
    row = _one("SELECT previous_text FROM ark_notification_state WHERE id = 1")
    return row["previous_text"] if row else None


def save_previous_ark_notice(text: str) -> None:
    _execute(
        """INSERT INTO ark_notification_state (id, previous_text) VALUES (1, ?)
           ON CONFLICT (id) DO UPDATE SET previous_text = excluded.previous_text""",
        text,
    )


_BOTHUNTER_FIELDS = """guild_id, channel_id, log_channel_id, action, warning_msg_id,
                       experiments, warning_message, dm_message, log_message, reinvite_code"""


def _bothunter_config(row: dict) -> dict:
    row["experiments"] = json.loads(row["experiments"])
    return row


def get_bothunter_config(guild_id: str) -> dict | None:
    row = _one(f"SELECT {_BOTHUNTER_FIELDS} FROM bothunter_config WHERE guild_id = ?", str(guild_id))
    return _bothunter_config(row) if row else None


def get_bothunter_configs() -> dict[str, dict]:
    rows = _rows(f"SELECT {_BOTHUNTER_FIELDS} FROM bothunter_config")
    return {row["guild_id"]: _bothunter_config(row) for row in rows}


def set_bothunter_config(config: dict) -> None:
    _execute(
        f"""INSERT INTO bothunter_config ({_BOTHUNTER_FIELDS})
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (guild_id) DO UPDATE SET
              channel_id = excluded.channel_id, log_channel_id = excluded.log_channel_id,
              action = excluded.action, warning_msg_id = excluded.warning_msg_id,
              experiments = excluded.experiments, warning_message = excluded.warning_message,
              dm_message = excluded.dm_message, log_message = excluded.log_message,
              reinvite_code = excluded.reinvite_code""",
        str(config["guild_id"]), _id(config.get("channel_id")), _id(config.get("log_channel_id")),
        config.get("action") or "softban", _id(config.get("warning_msg_id")),
        _json(list(config.get("experiments") or [])), config.get("warning_message"),
        config.get("dm_message"), config.get("log_message"), config.get("reinvite_code"),
    )


def clear_bothunter_config(guild_id: str) -> bool:
    return _execute(
        "DELETE FROM bothunter_config WHERE guild_id = ?", str(guild_id)
    ).rows_affected > 0


def log_bothunter_event(guild_id: str, user_id: str, channel_id: str | None = None) -> None:
    _execute(
        "INSERT INTO bothunter_events (guild_id, user_id, channel_id) VALUES (?, ?, ?)",
        str(guild_id), str(user_id), _id(channel_id),
    )


def get_bothunter_moderated_count(guild_id: str, channel_id: str | None = None) -> int:
    sql = "SELECT COUNT(*) FROM bothunter_events WHERE guild_id = ?"
    if channel_id:
        return int(_execute(sql + " AND channel_id = ?", str(guild_id), str(channel_id)).rows[0][0])
    return int(_execute(sql, str(guild_id)).rows[0][0])


def get_bothunter_channel_map() -> dict[str, str]:
    return dict(_execute(
        "SELECT channel_id, guild_id FROM bothunter_config WHERE channel_id IS NOT NULL"
    ).rows)


def watch_server(server_key: str, session_name: str | None = None) -> None:
    key = str(server_key).strip()
    if not key:
        return
    with turso_client() as client:
        client.batch([
            ("""INSERT INTO server_watchlist (server_key, session_name, last_queried)
                VALUES (?, ?, ?) ON CONFLICT (server_key) DO UPDATE SET
                session_name = COALESCE(excluded.session_name, server_watchlist.session_name),
                last_queried = excluded.last_queried""", [key, session_name, _utc()]),
            # Some libSQL transports create a new stream per batch. Evict child
            # rows explicitly so pruning also works if foreign keys are off.
            ("""DELETE FROM server_player_samples WHERE server_key IN (
                  SELECT server_key FROM server_watchlist
                  ORDER BY julianday(last_queried) DESC, last_queried DESC, rowid DESC
                  LIMIT -1 OFFSET ?
                )""", [config.SERVER_WATCHLIST_MAX]),
            ("""DELETE FROM server_watchlist WHERE server_key IN (
                  SELECT server_key FROM server_watchlist
                  ORDER BY julianday(last_queried) DESC, last_queried DESC, rowid DESC
                  LIMIT -1 OFFSET ?
                )""", [config.SERVER_WATCHLIST_MAX]),
        ])


def record_server_sample(
    server_key: str,
    num_players: int,
    max_players: int,
    *,
    sampled_at: datetime | None = None,
) -> None:
    key = str(server_key).strip()
    if not key:
        return
    ts = _utc(sampled_at)
    with turso_client() as client:
        client.batch([
            ("""INSERT INTO server_watchlist (server_key, last_queried) VALUES (?, ?)
                ON CONFLICT (server_key) DO NOTHING""", [key, ts]),
            ("""INSERT INTO server_player_samples (server_key, num_players, max_players, sampled_at)
                VALUES (?, ?, ?, ?)""", [key, int(num_players), int(max_players), ts]),
        ])


def get_server_player_history(server_key: str, *, hours: int | None = None) -> list[dict]:
    key = str(server_key).strip()
    if not key:
        return []
    window = config.SERVER_HISTORY_HOURS if hours is None else hours
    return _rows(
        """SELECT num_players, max_players, sampled_at FROM server_player_samples
           WHERE server_key = ? AND julianday(sampled_at) >= julianday('now') - ? / 24.0
           ORDER BY julianday(sampled_at), sampled_at, id""", key, int(window),
    )


def list_watched_server_keys() -> list[str]:
    return [row[0] for row in _execute(
        """SELECT server_key FROM server_watchlist
           ORDER BY julianday(last_queried) DESC, last_queried DESC, rowid DESC"""
    ).rows]


def prune_server_samples(*, retention_days: int | None = None) -> int:
    days = config.SERVER_SAMPLE_RETENTION_DAYS if retention_days is None else retention_days
    return _execute(
        "DELETE FROM server_player_samples WHERE julianday(sampled_at) < julianday('now') - ?",
        int(days),
    ).rows_affected


def add_up_notify(
    server_key: str,
    user_id: str,
    channel_id: str,
    guild_id: str | None = None,
    query: str | None = None,
    session_name: str | None = None,
) -> bool:
    key, uid, cid = (str(value).strip() for value in (server_key, user_id, channel_id))
    if not key or not uid or not cid:
        return False
    return _execute(
        """INSERT INTO server_up_notify (server_key, user_id, channel_id, guild_id, query, session_name)
           VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (server_key, user_id, channel_id) DO NOTHING""",
        key, uid, cid, _id(guild_id), query, session_name,
    ).rows_affected > 0


def list_up_notify_keys() -> list[str]:
    return [row[0] for row in _execute(
        "SELECT DISTINCT server_key FROM server_up_notify ORDER BY server_key"
    ).rows]


_WATCHERS = "SELECT server_key, user_id, channel_id, guild_id, query, session_name FROM server_up_notify"


def list_up_notify_watchers(server_key: str) -> list[dict]:
    return _rows(_WATCHERS + " WHERE server_key = ?", str(server_key).strip())


def list_up_notify_watchers_all() -> list[dict]:
    return _rows(_WATCHERS + " ORDER BY server_key, channel_id, user_id")


def clear_up_notify(server_key: str, channel_id: str | None = None) -> int:
    key = str(server_key).strip()
    if not key:
        return 0
    sql = "DELETE FROM server_up_notify WHERE server_key = ?"
    if channel_id:
        return _execute(sql + " AND channel_id = ?", key, str(channel_id)).rows_affected
    return _execute(sql, key).rows_affected


def get_twitch_pinged() -> dict:
    rows = _execute("SELECT twitch_login, stream_id FROM twitch_stream_pinged").rows
    return {login.lower(): stream_id for login, stream_id in rows if login and stream_id}


def set_twitch_pinged(login: str, stream_id: str) -> None:
    key = str(login).strip().lower()
    sid = str(stream_id).strip()
    if key and sid:
        _execute(
            """INSERT INTO twitch_stream_pinged (twitch_login, stream_id) VALUES (?, ?)
               ON CONFLICT (twitch_login) DO UPDATE SET stream_id = excluded.stream_id""",
            key, sid,
        )


def get_twitch_watchlist() -> list[str]:
    return [row[0].lower() for row in _execute(
        "SELECT twitch_login FROM twitch_stream_watchlist ORDER BY twitch_login"
    ).rows if row[0]]


def add_twitch_watchlist(logins: list[str]) -> tuple[list[str], list[str]]:
    keys = list(dict.fromkeys(login.lower() for login in logins if login))
    if not keys:
        return [], []
    sql = """INSERT INTO twitch_stream_watchlist (twitch_login) VALUES (?)
             ON CONFLICT (twitch_login) DO NOTHING"""
    with turso_client() as client:
        results = client.batch([(sql, [key]) for key in keys])
    added, existing = [], []
    for key, result in zip(keys, results, strict=True):
        (added if result.rows_affected else existing).append(key)
    return added, existing


def remove_twitch_watchlist(logins: list[str]) -> None:
    sql = "DELETE FROM twitch_stream_watchlist WHERE twitch_login = ?"
    if logins:
        with turso_client() as client:
            client.batch([(sql, [str(login).lower()]) for login in logins])
