"""Turso (libSQL) connection helpers."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import urlsplit

from db._base import get_turso_auth_token, get_turso_database_url

try:
    import libsql_client
except ImportError as exc:  # pragma: no cover
    libsql_client = None  # type: ignore[assignment]
    _IMPORT_ERROR: Exception | None = exc
else:
    _IMPORT_ERROR = None


def _require_libsql() -> Any:
    if libsql_client is None:
        raise RuntimeError(
            "libsql-client is required for Turso. pip install libsql-client"
        ) from _IMPORT_ERROR
    return libsql_client


@contextmanager
def turso_client() -> Iterator[Any]:
    """Open a synchronous libSQL client (caller must not use when Turso is unset)."""
    url = get_turso_database_url()
    token = get_turso_auth_token()
    if not url or not token:
        raise RuntimeError("TURSO_DATABASE_URL and TURSO_AUTH_TOKEN must be set")
    # The hosted database accepts HTTPS batches but rejects the legacy
    # WebSocket handshake implied by the dashboard's libsql:// scheme.
    parsed = urlsplit(url)
    if parsed.scheme == "libsql" and (parsed.hostname or "").endswith(".turso.io"):
        url = parsed._replace(scheme="https").geturl()
    mod = _require_libsql()
    client = mod.create_client_sync(url=url, auth_token=token)
    try:
        yield client
    finally:
        client.close()


def check_connection() -> None:
    """Lightweight ping for the optional standby connection."""
    with turso_client() as client:
        client.execute("SELECT 1 FROM rate_state WHERE id = 1 LIMIT 1")
