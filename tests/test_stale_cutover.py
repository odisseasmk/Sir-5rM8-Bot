"""Protect bot startup against stale bucket snapshots after a storage switch."""
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

import config
from commands.integrations import twitch_stream as twitch
from functions import ark_notices, asa_cache, blob_state
from functions.asa_models import AsaAnnouncement, AsaSnapshot, NetworkStatus


@pytest.fixture
def watchlist(monkeypatch):
    monkeypatch.setenv("EXTENSION_VERIFY", "1")
    monkeypatch.setattr(twitch, "TWITCH_CHANNELS", [])
    monkeypatch.setattr(twitch.db, "turso_active", lambda: True)
    cached = {"logins": ["removed"], "ping_role_id": 123, "discord_channel_id": 456}
    monkeypatch.setattr(blob_state, "cache_get", lambda key: cached)
    monkeypatch.setattr(blob_state, "cache_replace", MagicMock())
    return twitch.TwitchStream(MagicMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("logins", [[], ["new"]])
async def test_turso_watchlist_supersedes_stale_logins_and_preserves_routing(watchlist, monkeypatch, logins):
    read = MagicMock(return_value=logins)
    monkeypatch.setattr(twitch.db, "get_twitch_watchlist", read)
    assert await watchlist._streamer_logins() == logins
    assert await watchlist._streamer_logins() == logins
    read.assert_called_once_with()
    assert (watchlist.ping_role_id, watchlist.discord_channel_id) == (123, 456)
    blob_state.cache_replace.assert_not_called()


@pytest.mark.asyncio
async def test_failed_sql_read_skips_alerts_blocks_edits_and_retries(watchlist, monkeypatch):
    monkeypatch.setattr(twitch, "TWITCH_CHANNELS", ["default"])
    monkeypatch.setattr(twitch, "_can_manage_streamers", lambda _: True)
    read = MagicMock(side_effect=[RuntimeError(), RuntimeError(), ["current"]])
    add = MagicMock()
    monkeypatch.setattr(twitch.db, "get_twitch_watchlist", read)
    monkeypatch.setattr(twitch.db, "add_twitch_watchlist", add)
    watchlist.bot.wait_until_ready = AsyncMock()
    await watchlist.check_stream_task()
    watchlist.bot.get_channel.assert_not_called()
    interaction = MagicMock()
    interaction.response.send_message = AsyncMock()
    await twitch.TwitchStream.streamers_add.callback(watchlist, interaction, "new")
    interaction.response.send_message.assert_awaited_once()
    add.assert_not_called()
    blob_state.cache_replace.assert_not_called()
    assert not watchlist._streamers_ready
    assert await watchlist._streamer_logins() == ["default", "current"]


@pytest.mark.asyncio
async def test_missing_routing_is_not_overwritten_on_startup(watchlist, monkeypatch):
    monkeypatch.setattr(blob_state, "cache_get", lambda key: {})
    monkeypatch.setattr(twitch.db, "get_twitch_watchlist", lambda: ["current"])
    assert await watchlist._streamer_logins() == ["current"]
    blob_state.cache_replace.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_watchlist_keeps_existing_cache_policy(watchlist, monkeypatch):
    monkeypatch.setattr(twitch.db, "turso_active", lambda: False)
    monkeypatch.setattr(twitch.db, "get_twitch_watchlist", lambda: pytest.fail("unexpected read"))
    assert await watchlist._streamer_logins() == ["removed"]
    blob_state.cache_replace.assert_not_called()


@pytest.mark.parametrize("age", [None, "invalid", "2026-01-01T00:00:00", -600, 3600, 15])
def test_r2_only_restores_recent_servers_and_never_replays_announcements(monkeypatch, age):
    now = datetime.now(timezone.utc)
    fetched = (now - timedelta(seconds=age)).isoformat() if isinstance(age, int) else age
    saved = {
        "fetched_at": fetched,
        "servers": [{"SessionName": "EU-PVE-Island", "Name": "Island", "SessionID": "abc"}],
        "announcement": {"fetch_ok": True, "text": "Old restart notice"},
    }
    monkeypatch.setattr(config, "R2_ACTIVE", True)
    monkeypatch.setattr(config, "ASA_STALE_SECONDS", 300)
    monkeypatch.setattr(blob_state, "state_bucket_configured", lambda: True)
    monkeypatch.setattr(blob_state, "load_json", lambda key: saved)
    monkeypatch.setattr(asa_cache, "fetch_official_snapshot", lambda: AsaSnapshot(False, now))
    monkeypatch.setattr(asa_cache, "fetch_network_status", lambda: NetworkStatus(False, None, None))
    monkeypatch.setattr(asa_cache, "fetch_announcement", lambda: AsaAnnouncement(False, None))
    asa_cache.reset_asa_cache()
    try:
        asa_cache.refresh_asa_cache(force=True)
        assert (asa_cache.last_good_snapshot() is not None) == (age == 15)
        assert asa_cache.current_announcement() is None
        assert ark_notices.consume_ark_notice_update() == (None, [])
        live = AsaAnnouncement(True, "Current notice")
        monkeypatch.setattr(asa_cache, "fetch_announcement", lambda: live)
        asa_cache.refresh_asa_cache(force=True)
        assert asa_cache.current_announcement() == live
    finally:
        asa_cache.reset_asa_cache()
