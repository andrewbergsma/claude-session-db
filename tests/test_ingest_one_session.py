"""csd ingest --session (3.34.0): ingest ONE session past the cold gate.

The checkpoint job summarizes LIVE sessions; mark-summarized needs the session
row, and the sweep never ingests a live or warm transcript. So the job ingests
its target first, incrementally (mtime-gated, never --force/--rebuild), and
nothing else.
"""
from __future__ import annotations

import json
import os

from click.testing import CliRunner

from claude_session_db import cli
from tests.test_cold_archive import NOW, _FakeArchive, _sync, _write, claude_dir  # noqa: F401


def test_sync_session_takes_a_live_warm_session_and_only_it(claude_dir):
    proj = claude_dir / "projects" / "-tmp-x"
    live = _write(proj / "live.jsonl", "live", 60, NOW)                 # 1 min old
    sub = _write(proj / "live" / "subagents" / "agent-q.jsonl", "live", 30, NOW)
    other = _write(proj / "other.jsonl", "other", 30 * 3600, NOW)      # cold, not asked for
    (claude_dir / "sessions" / f"{os.getpid()}.json").write_text(
        json.dumps({"pid": os.getpid(), "sessionId": "live"}))
    arch = _FakeArchive()
    stats = _sync(claude_dir, arch).sync_session("live")
    assert sorted(arch.cleared) == sorted([str(live), str(sub)])
    assert str(other) not in arch.cleared
    assert stats.files_synced == 2 and stats.files_found == 2
    assert arch.recompute_calls == [{"live"}]
    assert arch.init_kwargs.get("force_ddl") is False


def test_sync_session_is_incremental(claude_dir):
    proj = claude_dir / "projects" / "-tmp-x"
    f = _write(proj / "s1.jsonl", "s1", 60, NOW)
    arch = _FakeArchive(synced={str(f): f.stat().st_mtime_ns})
    stats = _sync(claude_dir, arch).sync_session("s1")
    assert arch.cleared == [] and stats.files_synced == 0
    assert arch.recompute_calls == []


def test_sync_session_unknown_id_finds_nothing(claude_dir):
    arch = _FakeArchive()
    stats = _sync(claude_dir, arch).sync_session("nope")
    assert stats.files_found == 0 and arch.cleared == []


def test_cli_refuses_session_with_force_or_rebuild():
    r = CliRunner().invoke(cli.main, ["--dsn", "postgresql://u@h/claude_sessions",
                                      "ingest", "--session", "x", "--force"])
    assert r.exit_code != 0
    assert "--session" in r.output
