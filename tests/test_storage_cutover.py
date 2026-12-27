"""Offline regression tests for provider selection and cold startup."""
import os
import subprocess
import sys
from unittest.mock import patch

import pytest

import config
from db import storage
from db import _base
from functions import json_db_cache as cache


def test_turso_is_exclusive_with_postgres_still_configured():
    env = {
        "TURSO_ACTIVE": "1",
        "TURSO_DATABASE_URL": "libsql://offline.invalid",
        "TURSO_AUTH_TOKEN": "fixture",
        "DATABASE_URL": "postgres://offline.invalid/postgres",
        "POSTGREST_URL": "https://offline.invalid",
        "POSTGREST_KEY": "fixture",
        "PATH": os.environ.get("PATH", ""),
    }
    subprocess.run([sys.executable, "-c", """
from unittest.mock import patch
import db
from db import state, turso
assert db.use_remote_db() and not db.use_postgres() and not db.use_postgrest()
assert db.storage_backend_name() == "turso"
assert db.get_ark_notification is turso.get_ark_notification
with patch.object(turso, "get_runtime_state_sync", return_value={"enabled": True}):
    assert state.get_state_sync("killswitch")["enabled"]
with patch.object(turso, "set_runtime_state_sync") as setter:
    state.set_state_sync("killswitch", {"enabled": False})
    setter.assert_called_once_with("killswitch", {"enabled": False})
"""], env=env, check=True)


def test_turso_missing_auth_never_falls_back(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://offline.invalid/postgres")
    monkeypatch.setenv("TURSO_ACTIVE", "1")
    monkeypatch.delenv("TURSO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("LIBSQL_AUTH_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="TURSO_AUTH_TOKEN"):
        _base.storage_backend_name()


def test_old_bucket_cache_cannot_override_turso(monkeypatch):
    cache.reset()
    try:
        cache.put("rate_notifications", ["old"])
        cache.reset()
        monkeypatch.setattr(cache, "turso_active", lambda: True)
        with patch.object(cache, "_load_bucket", side_effect=AssertionError):
            assert cache.get("rate_notifications", lambda: ["current"]) == ["current"]
            assert cache.get("rate_notifications", lambda: pytest.fail("unexpected read")) == ["current"]
    finally:
        cache.reset()


def test_r2_never_uses_railway_credentials(monkeypatch):
    monkeypatch.setattr(config, "R2_ACTIVE", True)
    monkeypatch.setattr(config, "STATE_BUCKET", "example")
    monkeypatch.setenv("R2_ENDPOINT", "https://" + "a" * 32 + ".r2.cloudflarestorage.com")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "r2-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "r2-secret")
    monkeypatch.setenv("STATE_SECRET_ACCESS_KEY", "railway-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "old")
    assert storage._credentials_for_bucket("example") == ("r2-key", "r2-secret")
    assert storage._credentials_for_bucket("other") is None
    assert storage._force_path_style() and storage.storage_region() == "auto"
    monkeypatch.delenv("R2_SECRET_ACCESS_KEY")
    assert storage._credentials_for_bucket("example") is None
    monkeypatch.setenv("R2_ENDPOINT", "https://example.invalid")
    with pytest.raises(RuntimeError, match="R2 endpoint"):
        storage.storage_endpoint()


@pytest.mark.parametrize("configured,expected", [
    ("libsql://example.eu.turso.io", "https://example.eu.turso.io"),
    ("https://example.eu.turso.io", "https://example.eu.turso.io"),
    ("libsql://other.invalid", "libsql://other.invalid"),
])
def test_hosted_turso_uses_https(configured, expected, monkeypatch):
    from db import turso_client as connector

    monkeypatch.setenv("TURSO_DATABASE_URL", configured)
    monkeypatch.setenv("TURSO_AUTH_TOKEN", "fixture")
    with patch.object(connector, "_require_libsql") as module:
        with connector.turso_client():
            pass
        module.return_value.create_client_sync.assert_called_once_with(url=expected, auth_token="fixture")
        module.return_value.create_client_sync.return_value.close.assert_called_once()


@pytest.mark.parametrize("variable", ["TOKEN", "DISCORD_TOKEN", "TURSO_ACTIVE", "R2_ACTIVE", "USE_TURSO"])
def test_standby_refuses_live_configuration(variable):
    from scripts import prepare_standby

    with patch.dict(os.environ, {variable: "1"}, clear=True):
        with patch.object(prepare_standby.files, "verify_r2_manifest") as inventory:
            with pytest.raises(SystemExit, match="separate job"):
                prepare_standby.prepare()
            inventory.assert_not_called()
