"""3.35.0: the knowledge DSN is never derived from the archive DSN."""
import pytest

from claude_session_db.reconcile import KmcpDsnMissing, resolve_kmcp_dsn

ARCHIVE = "postgresql://csd:pw@192.168.1.80:5432/claude_sessions"


def test_explicit_wins(monkeypatch):
    monkeypatch.setenv("KMCP_DATABASE_URL", "postgresql://env/knowledge")
    assert resolve_kmcp_dsn(ARCHIVE, "postgresql://x/knowledge") == "postgresql://x/knowledge"


def test_env(monkeypatch):
    monkeypatch.setenv("KMCP_DATABASE_URL", "postgresql://studio/knowledge")
    assert resolve_kmcp_dsn(ARCHIVE) == "postgresql://studio/knowledge"


def test_missing_fails_clearly(monkeypatch):
    monkeypatch.delenv("KMCP_DATABASE_URL", raising=False)
    with pytest.raises(KmcpDsnMissing, match="KMCP_DATABASE_URL is not set"):
        resolve_kmcp_dsn(ARCHIVE)
