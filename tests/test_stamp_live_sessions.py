"""Stamping a summary for a LIVE session (3.36.9).

The gap: `/session-summary` run inside a live session writes its kmcp entry,
then `csd mark-summarized <own id>` fails "not found in archive — ingest first",
because the sweep's cold gate never ingests a live transcript. summary_state
and summary_passes never hear of the summary, reconcile only classifies
archived sessions, and `csd summary-scope` keeps offering pass 1.

Fixed on both ends:
  - mark-summarized ingests the one session past the gate on a miss, then stamps;
  - reconcile-summaries first ingests every session a kmcp entry claims that
    the archive lacks, so the ledger match stamps it in the same run.
All DB-free.
"""
from __future__ import annotations

import json
import os

import pytest
from click.testing import CliRunner

from claude_session_db import cli, reconcile
from tests.test_cold_archive import NOW, _FakeArchive, _sync, _write, claude_dir  # noqa: F401

DSN = ["--dsn", "postgresql://u@h/claude_sessions"]
SID = "0f4e2a10-1111-4222-8333-944455556666"
SID2 = "1a2b3c4d-aaaa-4bbb-8ccc-dddddddddddd"


# --- SessionSync.sync_sessions ----------------------------------------------

def test_sync_sessions_takes_every_wanted_live_session_and_nothing_else(claude_dir):
    proj = claude_dir / "projects" / "-tmp-x"
    a = _write(proj / f"{SID}.jsonl", SID, 60, NOW)                       # live, warm
    a_sub = _write(proj / SID / "subagents" / "agent-q.jsonl", SID, 30, NOW)
    b = _write(proj / f"{SID2}.jsonl", SID2, 30 * 3600, NOW)
    other = _write(proj / "other.jsonl", "other", 30 * 3600, NOW)
    (claude_dir / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": SID}))
    arch = _FakeArchive()
    stats = _sync(claude_dir, arch).sync_sessions({SID, SID2, "no-such-id"})
    assert sorted(arch.cleared) == sorted(map(str, (a, a_sub, b)))
    assert str(other) not in arch.cleared
    assert stats.files_found == 3 and stats.files_synced == 3
    assert arch.recompute_calls == [{SID, SID2}]
    assert arch.init_kwargs.get("force_ddl") is False


def test_sync_sessions_empty_set_never_opens_the_archive(claude_dir):
    arch = _FakeArchive()
    stats = _sync(claude_dir, arch).sync_sessions(set())
    assert stats.files_found == 0 and arch.init_kwargs is None


# --- reconcile.claimed_but_unarchived ----------------------------------------

class _Cur:
    def __init__(self, rows):
        self.rows, self.params = rows, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.params = params

    def fetchall(self):
        wanted = set(self.params[0])
        return [(r,) for r in self.rows if r in wanted]


class _Conn:
    def __init__(self, rows):
        self.cur, self.commits = _Cur(rows), 0

    def cursor(self, row_factory=None):
        return self.cur

    def commit(self):
        self.commits += 1


def test_claimed_but_unarchived_returns_only_the_missing_uuid_claims(monkeypatch):
    monkeypatch.setattr(reconcile, "fetch_kmcp_claims", lambda dsn: {
        SID: {("claudecode", "session/a")},
        SID2: {("claudecode", "session/b")},
        "not-a-uuid": {("claudecode", "session/c")},
    })
    conn = _Conn(rows=[SID2])                       # SID2 is archived
    assert reconcile.claimed_but_unarchived(conn, "kmcp") == {SID}
    assert conn.commits == 1                        # read txn closed before a sync


def test_claimed_but_unarchived_no_claims_skips_the_archive(monkeypatch):
    monkeypatch.setattr(reconcile, "fetch_kmcp_claims", lambda dsn: {})
    conn = _Conn(rows=[])
    assert reconcile.claimed_but_unarchived(conn, "kmcp") == set()
    assert conn.cur.params is None


# --- reconcile picks an ingested session up ------------------------------------

class _ReconcileCur:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        pass

    def fetchall(self):
        return self.conn.rows

    def executemany(self, sql, seq):
        self.conn.upserts = list(seq)
        self.rowcount = len(self.conn.upserts)


class _ReconcileConn:
    def __init__(self, rows):
        self.rows, self.upserts = rows, []

    def cursor(self, row_factory=None):
        return _ReconcileCur(self)

    def commit(self):
        pass


def test_reconcile_stamps_a_freshly_ingested_live_session(monkeypatch):
    """The second half of the fix: once the live session is in the archive, the
    kmcp ledger match stamps it summarized at its current size."""
    monkeypatch.setattr(reconcile, "fetch_kmcp_session_map",
                        lambda dsn: ({SID: ("claudecode", "session/live")}, [], {}))
    row = {"session_id": SID, "first_prompt": "fix the stamp", "message_count": 40,
           "user_prompt_count": 5, "tool_use_count": 9,
           "last_prompt_leaf_uuid": "leaf-40", "cwd": "/tmp/x", "created_at": None,
           "entrypoint": "cli", "prev_state": None, "prev_watermark": None,
           "prev_leaf": None, "prev_app": None, "prev_path": None}
    conn = _ReconcileConn([row])
    stats = reconcile.reconcile(conn, "kmcp")
    assert stats.summarized == 1 and stats.pending == 0
    (v,) = conn.upserts
    assert v["state"] == "summarized"
    assert (v["kmcp_application"], v["kmcp_path"]) == ("claudecode", "session/live")
    assert v["message_count_at_summary"] == 40


# --- csd mark-summarized ingests on a miss ------------------------------------

class _Archive:
    def __init__(self, dsn):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def initialize(self):
        pass

    def connect(self):
        return object()


class _Sync:
    calls: list = []
    found = 1

    def __init__(self, dsn=None, verbose=False):
        pass

    def sync_session(self, sid):
        _Sync.calls.append(sid)
        st = type("S", (), {})()
        st.files_found, st.errors = _Sync.found, 0
        return st

    def sync_sessions(self, ids):
        _Sync.calls.append(set(ids))
        st = type("S", (), {})()
        st.files_found = st.files_synced = len(ids)
        st.errors = 0
        return st


@pytest.fixture
def fakes(monkeypatch):
    _Sync.calls, _Sync.found = [], 1
    monkeypatch.setattr(cli, "SessionArchive", _Archive)
    monkeypatch.setattr(cli, "SessionSync", _Sync)
    return _Sync


def _stamped(sid):
    return {"session_id": sid, "message_count_at_summary": 40,
            "leaf_uuid_at_summary": "m-40", "kmcp_application": "claudecode",
            "kmcp_path": "session/live"}


def test_mark_summarized_ingests_a_live_session_then_stamps(monkeypatch, fakes):
    archived: set = set()

    def mark(conn, sid, app, path):
        if sid not in archived:
            raise ValueError(f"session {sid} not found in archive — ingest first")
        return _stamped(sid)

    orig = _Sync.sync_session

    def sync_session(self, sid):
        archived.add(sid)
        return orig(self, sid)

    monkeypatch.setattr(cli, "mark_summarized", mark)
    monkeypatch.setattr(_Sync, "sync_session", sync_session, raising=False)
    r = CliRunner().invoke(cli.main, DSN + ["mark-summarized", SID, "--app",
                                            "claudecode", "--path", "session/live"])
    assert r.exit_code == 0, r.output
    assert _Sync.calls == [SID]
    assert f"summarized  {SID}  watermark=40msg" in r.output


def test_mark_summarized_archived_session_never_ingests(monkeypatch, fakes):
    monkeypatch.setattr(cli, "mark_summarized", lambda c, s, a, p: _stamped(s))
    r = CliRunner().invoke(cli.main, DSN + ["mark-summarized", SID, "--app",
                                            "claudecode", "--path", "session/live"])
    assert r.exit_code == 0, r.output
    assert _Sync.calls == []


def test_mark_summarized_no_transcript_is_a_clear_error(monkeypatch, fakes):
    def mark(conn, sid, app, path):
        raise ValueError(f"session {sid} not found in archive — ingest first")

    monkeypatch.setattr(cli, "mark_summarized", mark)
    _Sync.found = 0
    r = CliRunner().invoke(cli.main, DSN + ["mark-summarized", SID, "--app",
                                            "claudecode", "--path", "session/live"])
    assert r.exit_code != 0
    assert "no transcript for it on this machine" in r.output
    assert _Sync.calls == [SID]


# --- csd reconcile-summaries ingests claimed sessions first --------------------

def _reconcile_fakes(monkeypatch, order):
    monkeypatch.setattr(cli, "resolve_kmcp_dsn", lambda dsn, explicit=None: "kmcp")
    monkeypatch.setattr(cli, "claimed_but_unarchived", lambda conn, k: {SID})

    class Arch(_Archive):
        def ensure_gate_objects(self):
            return False

    monkeypatch.setattr(cli, "SessionArchive", Arch)

    def fake_reconcile(conn, kmcp, slack, log=None):
        order.append("reconcile")
        return reconcile.ReconcileStats(summarized=1)

    monkeypatch.setattr(cli, "reconcile", fake_reconcile)
    orig = _Sync.sync_sessions

    def sync_sessions(self, ids):
        order.append("ingest")
        return orig(self, ids)

    monkeypatch.setattr(_Sync, "sync_sessions", sync_sessions)


def test_reconcile_summaries_ingests_missing_claims_before_classifying(monkeypatch, fakes):
    order: list = []
    _reconcile_fakes(monkeypatch, order)
    r = CliRunner().invoke(cli.main, DSN + ["reconcile-summaries"])
    assert r.exit_code == 0, r.output
    assert order == ["ingest", "reconcile"]
    assert _Sync.calls == [{SID}]
    assert "missing from the archive (1 ids)" in r.output


def test_reconcile_summaries_no_ingest_missing_skips_it(monkeypatch, fakes):
    order: list = []
    _reconcile_fakes(monkeypatch, order)
    r = CliRunner().invoke(cli.main, DSN + ["reconcile-summaries", "--no-ingest-missing"])
    assert r.exit_code == 0, r.output
    assert order == ["reconcile"] and _Sync.calls == []


def test_reconcile_summaries_ingest_failure_does_not_block_the_gate(monkeypatch, fakes):
    order: list = []
    _reconcile_fakes(monkeypatch, order)

    def boom(conn, k):
        raise RuntimeError("kmcp down")

    monkeypatch.setattr(cli, "claimed_but_unarchived", boom)
    r = CliRunner().invoke(cli.main, DSN + ["reconcile-summaries"])
    assert r.exit_code == 0, r.output
    assert order == ["reconcile"]
