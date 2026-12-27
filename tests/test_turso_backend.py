"""Exercise the actual Turso SQL against the repository schema, without credentials."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from db import turso

SCHEMA = Path(__file__).resolve().parents[1] / "turso" / "schema.sql"
GUILD = "1234567890123456789"
CHANNEL = "1234567890123456790"
USER = "1234567890123456791"


class SQLiteClient:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, args):
        cursor = self.conn.execute(sql, args)
        return SimpleNamespace(
            columns=[c[0] for c in cursor.description or ()],
            rows=cursor.fetchall(),
            rows_affected=cursor.rowcount,
        )

    def batch(self, statements):
        with self.conn:
            return [self.execute(sql, args) for sql, args in statements]


@pytest.fixture(autouse=True)
def database(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    client = SQLiteClient(conn)
    monkeypatch.setattr(turso, "turso_client", lambda: nullcontext(client))
    try:
        yield conn
    finally:
        conn.close()


def test_rates_and_large_discord_ids(database):
    turso.check_connection()
    assert turso.get_rate_notification(GUILD) is None
    assert turso.get_previous_rate_values() is None
    turso.set_rate_notification(GUILD, CHANNEL, "old")
    turso.set_rate_notification(GUILD, CHANNEL, USER)
    assert turso.get_rate_notification(GUILD) == {"channel_id": CHANNEL, "role_id": USER}
    assert turso.get_rate_notification_channels() == [
        {"server_id": GUILD, "channel_id": CHANNEL, "role": USER}
    ]
    assert turso.clear_rate_notification(GUILD)
    assert not turso.clear_rate_notification(GUILD)
    database.execute("DELETE FROM rate_state")
    with pytest.raises(RuntimeError, match="rate_state"):
        turso.check_connection()
    turso.save_previous_rate_values({"xp": 1})
    values = {"taming": 2.5, "limited": False, "values": [None, int(USER)]}
    turso.save_previous_rate_values(values)
    assert turso.get_previous_rate_values() == values


def test_ark_keep_message_only_in_original_channel():
    assert turso.get_previous_ark_notice() is None
    turso.save_previous_ark_notice("Server’s restart at 10:00\nΔοκιμή")
    assert turso.get_previous_ark_notice() == "Server’s restart at 10:00\nΔοκιμή"
    turso.set_ark_notification(GUILD, CHANNEL)
    turso.set_ark_notice_last_message(GUILD, USER)
    turso.set_ark_notification(GUILD, CHANNEL)
    assert turso.get_ark_notification_channels() == [
        {"guild_id": GUILD, "channel_id": CHANNEL, "last_message_id": USER}
    ]
    turso.set_ark_notification(GUILD, "next")
    assert turso.get_ark_notification(GUILD) == {"channel_id": "next", "last_message_id": None}
    assert turso.clear_ark_notification(GUILD)
    assert not turso.clear_ark_notification(GUILD)
    assert turso.get_ark_notification(GUILD) is None


def test_bothunter_config_and_event_counts():
    assert turso.get_bothunter_config(GUILD) is None
    turso.set_bothunter_config({"guild_id": GUILD})
    assert turso.get_bothunter_config(GUILD)["action"] == "softban"
    assert turso.get_bothunter_channel_map() == {}
    settings = {
        "guild_id": GUILD, "channel_id": CHANNEL, "log_channel_id": None,
        "action": "ban", "warning_msg_id": USER, "experiments": ["α", "β"],
        "warning_message": "Don't post here.", "dm_message": "DM",
        "log_message": "Logged", "reinvite_code": None,
    }
    turso.set_bothunter_config(settings)
    assert turso.get_bothunter_configs() == {GUILD: settings}
    assert turso.get_bothunter_channel_map() == {CHANNEL: GUILD}
    turso.log_bothunter_event(GUILD, USER, CHANNEL)
    turso.log_bothunter_event(GUILD, USER)
    turso.log_bothunter_event("other", USER, CHANNEL)
    assert turso.get_bothunter_moderated_count(GUILD) == 2
    assert turso.get_bothunter_moderated_count(GUILD, CHANNEL) == 1
    assert turso.clear_bothunter_config(GUILD)
    assert not turso.clear_bothunter_config(GUILD)
    assert turso.get_bothunter_moderated_count(GUILD) == 2


def test_notify_preserves_first_subscription_and_scopes_clear():
    assert not turso.add_up_notify(" ", USER, CHANNEL)
    assert turso.add_up_notify(" server ", USER, CHANNEL, GUILD, "5313", "Island")
    assert not turso.add_up_notify("server", USER, CHANNEL)
    assert turso.list_up_notify_watchers("server") == [{
        "server_key": "server", "user_id": USER, "channel_id": CHANNEL,
        "guild_id": GUILD, "query": "5313", "session_name": "Island",
    }]
    assert turso.add_up_notify("server", USER, "another")
    assert turso.add_up_notify("other", USER, CHANNEL)
    assert turso.list_up_notify_keys() == ["other", "server"]
    assert turso.clear_up_notify("server", CHANNEL) == 1
    assert turso.clear_up_notify("server", CHANNEL) == 0
    assert turso.clear_up_notify("server") == 1
    assert turso.list_up_notify_watchers_all() == turso.list_up_notify_watchers("other")
    assert len(turso.list_up_notify_watchers_all()) == 1


def test_history_window_pruning_and_eviction(monkeypatch, database):
    monkeypatch.setattr(turso.config, "SERVER_WATCHLIST_MAX", 1)
    now = datetime.now(timezone(timedelta(hours=2)))
    turso.record_server_sample("a", 9, 70, sampled_at=now)
    turso.record_server_sample("a", 4, 70, sampled_at=now - timedelta(hours=2))
    turso.record_server_sample("a", 1, 70, sampled_at=now - timedelta(days=4))
    rows = turso.get_server_player_history("a", hours=3)
    assert [row["num_players"] for row in rows] == [4, 9]
    assert datetime.fromisoformat(rows[1]["sampled_at"].replace("Z", "+00:00")) == now
    assert turso.prune_server_samples(retention_days=1) == 1
    turso.watch_server("a", "Island")
    turso.watch_server("a")
    assert database.execute("SELECT session_name FROM server_watchlist").fetchone() == ("Island",)
    turso.watch_server("b")
    assert turso.list_watched_server_keys() == ["b"]
    assert not turso.get_server_player_history("a")
    assert not database.execute("PRAGMA foreign_key_check").fetchall()


def test_sample_failure_rolls_back_parent_row(database):
    database.execute("""CREATE TRIGGER reject_sample BEFORE INSERT ON server_player_samples
                        BEGIN SELECT RAISE(ABORT, 'rejected'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="rejected"):
        turso.record_server_sample("server", 1, 2)
    assert turso.list_watched_server_keys() == []


def test_twitch_case_and_deduplication():
    assert turso.add_twitch_watchlist(["One", "ONE", "two"]) == (["one", "two"], [])
    assert turso.add_twitch_watchlist(["Two", "new"]) == (["new"], ["two"])
    turso.remove_twitch_watchlist(["ONE", "unknown"])
    assert turso.get_twitch_watchlist() == ["new", "two"]
    turso.set_twitch_pinged("New", "old")
    turso.set_twitch_pinged("NEW", USER)
    assert turso.get_twitch_pinged() == {"new": USER}


def test_runtime_state_roundtrip_and_invalid_state(database):
    assert turso.get_runtime_state_sync("killswitch") == {}
    turso.set_runtime_state_sync("killswitch", {"enabled": False})
    turso.set_runtime_state_sync("killswitch", {"enabled": True})
    assert turso.get_runtime_state_sync("killswitch") == {"enabled": True}
    database.execute("UPDATE bot_runtime_state SET value = '[]'")
    with pytest.raises(ValueError):
        turso.get_runtime_state_sync("killswitch")
