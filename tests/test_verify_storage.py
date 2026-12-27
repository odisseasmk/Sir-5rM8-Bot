"""Guards around predeployment run only with a simulated backend."""
from unittest.mock import patch, MagicMock

import pytest
from scripts import verify_storage as check


def test_regular_deployment_never_needs_original_backends(monkeypatch):
    monkeypatch.delenv("VERIFY_ORIGINALS_ONCE", raising=False)
    with patch.object(check, "check_runtime") as runtime, patch.object(check, "database") as db, \
            patch.object(check, "files") as files:
        check.verify()
        runtime.assert_called_once()
        assert not db.mock_calls and not files.mock_calls


@pytest.mark.parametrize("rounds", [0, 2, 3])
def test_one_time_gate_requires_both_comparisons(monkeypatch, rounds):
    monkeypatch.setenv("VERIFY_ORIGINALS_ONCE", "1")
    with patch.object(check, "check_runtime"), patch.object(check.database, "_target"), \
            patch.object(check.database, "_probe") as sql_probe, \
            patch.object(check.files, "_buckets", return_value=(None, MagicMock())) as buckets, \
            patch.object(check.files, "copy_state_bucket", return_value={"verified_rounds": rounds}) as files, \
            patch.object(check.database, "transfer_database", return_value={"verified_rounds": 3}) as db:
        if rounds != 3:
            with pytest.raises(SystemExit, match="Incomplete"):
                check.verify()
        else:
            check.verify()
        sql_probe.assert_called_once()
        buckets.return_value[1].probe.assert_called_once()
        files.assert_called_once_with(verify_only=True)
        db.assert_called_once_with(verify_only=True)


def test_wrong_backend_stops_before_writing(monkeypatch):
    monkeypatch.setenv("VERIFY_ORIGINALS_ONCE", "1")
    with patch.object(check.db, "turso_active", return_value=False), \
            patch.object(check.database, "_target") as connect:
        with pytest.raises(SystemExit, match="Both new backends"):
            check.verify()
        connect.assert_not_called()
