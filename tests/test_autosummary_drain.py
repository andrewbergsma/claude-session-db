"""autosummary --drain: per-session claim shared with the tick, ledger re-check, archive gate."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_session_db import reconcile, session_mgmt

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "autosummary.py"
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def auto(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("autosummary_drain_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LEDGER", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(mod, "CLAIMS", tmp_path / "claims")
    return mod


def job(auto, tmp_path, n=1):
    return auto.Job(SID, tmp_path / f"{SID}.jsonl", "/repo", 0.0, n, None, None, "")


def test_claim_is_exclusive_and_released(auto):
    with auto.claim(SID) as first:
        assert first
        with auto.claim(SID) as second:
            assert not second
    with auto.claim(SID) as again:
        assert again


def test_summarize_skips_a_session_claimed_elsewhere(auto, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(auto, "_summarize_claimed", lambda cfg, j: called.append(j) or (True, True))
    with auto.claim(SID):
        assert auto.summarize(SimpleNamespace(), job(auto, tmp_path)) == (True, False)
    assert not called


def test_summarize_rechecks_the_ledger_under_the_claim(auto, tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(auto, "_summarize_claimed", lambda cfg, j: called.append(j) or (True, True))
    auto.append_ledger({"session_id": SID, "status": "ok", "pass": 1, "result": "x:session/a/b"})
    assert auto.summarize(SimpleNamespace(), job(auto, tmp_path, n=1)) == (True, False)
    assert auto.summarize(SimpleNamespace(), job(auto, tmp_path, n=2)) == (True, True)
    assert [j.n for j in called] == [2]


def test_ledger_append_is_one_line_per_record(auto, tmp_path):
    for i in range(3):
        auto.append_ledger({"session_id": SID, "status": "started", "pass": i})
    lines = (tmp_path / "ledger.jsonl").read_text().splitlines()
    assert [json.loads(ln)["pass"] for ln in lines] == [0, 1, 2]


@pytest.mark.parametrize("ep,prompts,tools,msgs,expect", [
    ("cli", 3, 5, 40, ("pending", None)),
    ("sdk-cli", 3, 5, 40, ("not_required", "headless")),
    ("claude-desktop", 3, 5, 40, ("not_required", "headless")),
    (None, 3, 5, 40, ("not_required", "headless")),
    ("cli", 1, 5, 40, ("not_required", "few_prompts")),
    ("cli", 0, 0, 1, ("not_required", "empty")),
    ("sdk-cli", 1, 0, 4, ("not_required", "trivial")),
])
def test_classify_uncaptured(ep, prompts, tools, msgs, expect):
    assert reconcile.classify_uncaptured("x", "hello", msgs, prompts, tools, ep) == expect


def test_resolve_transcript_falls_back_to_rehydrated(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mgmt, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(session_mgmt, "REHYDRATED_DIR", tmp_path / "rehydrated")
    assert session_mgmt.resolve_transcript(SID) is None
    (tmp_path / "rehydrated").mkdir()
    f = tmp_path / "rehydrated" / f"{SID}.jsonl"
    f.write_text("{}\n")
    assert session_mgmt.resolve_transcript(SID) == f
    assert session_mgmt.resolve_session_ref(SID[:8]) == (SID, str(f))


class _Conn:
    def __init__(self, rows):
        self.rows, self.sql = rows, None

    def execute(self, sql, params):
        self.sql = sql
        return SimpleNamespace(fetchall=lambda: self.rows)


def test_rehydrate_writes_raw_records_owner_only(tmp_path):
    rows = [({"type": "user", "uuid": "a"},), ('{"type": "assistant", "uuid": "b"}',)]
    dest = tmp_path / "r" / f"{SID}.jsonl"
    path, n = session_mgmt.rehydrate_transcript(_Conn(rows), SID, dest)
    assert (path, n) == (dest, 2)
    assert [json.loads(ln)["uuid"] for ln in dest.read_text().splitlines()] == ["a", "b"]
    assert dest.stat().st_mode & 0o777 == 0o600


def test_rehydrate_refuses_an_unarchived_session(tmp_path):
    with pytest.raises(ValueError):
        session_mgmt.rehydrate_transcript(_Conn([]), SID, tmp_path / "x.jsonl")


def test_gate_self_heal_sets_lock_timeout_without_bind_params():
    import inspect
    from claude_session_db import postgres
    src = inspect.getsource(postgres.SessionArchive.ensure_gate_objects)
    assert "lock_timeout = %s" not in src


def test_kcli_retries_a_startup_race(auto, monkeypatch):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        ok = len(calls) >= 2
        return SimpleNamespace(returncode=0 if ok else 1, stdout='{"results": []}' if ok else "",
                               stderr="" if ok else "UniqueViolationError")
    monkeypatch.setattr(auto.subprocess, "run", fake_run)
    monkeypatch.setattr(auto.time, "sleep", lambda s: None)
    assert auto._kcli("search", {}) == {"results": []}
    assert len(calls) == 2


def test_kcli_gives_up_after_its_attempts(auto, monkeypatch):
    monkeypatch.setattr(auto.subprocess, "run",
                        lambda cmd, **kw: SimpleNamespace(returncode=1, stdout="", stderr="boom"))
    monkeypatch.setattr(auto.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError):
        auto._kcli("search", {})


def _transcript(tmp_path, prompts_ts):
    recs = []
    for ts in prompts_ts:
        recs.append({"type": "user", "entrypoint": "cli", "cwd": "/r", "timestamp": ts,
                     "message": {"role": "user", "content": "do it"}})
    p = tmp_path / f"{SID}.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


def test_covered_by_latest_pass(auto, tmp_path):
    path = _transcript(tmp_path, ["2026-11-26T10:00:00Z", "2026-11-26T11:00:00Z"])
    recs = [{"status": "ok", "pass": 1, "result": "a:session/x/one", "watermark": "2026-11-26T10:30:00Z"},
            {"status": "ok", "pass": 2, "result": "duplicate a:session/x/two", "watermark": "2026-11-26T12:00:00Z"}]
    assert auto.covered_by(SimpleNamespace(min_delta_prompts=1), path, recs) == (2, "a:session/x/two")


def test_not_covered_when_prompts_follow_the_watermark(auto, tmp_path):
    path = _transcript(tmp_path, ["2026-11-26T10:00:00Z", "2026-11-26T13:00:00Z"])
    recs = [{"status": "ok", "pass": 1, "result": "a:session/x/one", "watermark": "2026-11-26T12:00:00Z"}]
    assert auto.covered_by(SimpleNamespace(min_delta_prompts=1), path, recs) is None
    assert auto.covered_by(SimpleNamespace(min_delta_prompts=1), path, []) is None


def test_restamp_always_runs_mark_summarized(auto, monkeypatch):
    calls = []
    monkeypatch.setattr(auto, "ingest_session", lambda sid: True)
    monkeypatch.setattr(auto, "csd_db", lambda args, timeout=600: calls.append(args) or
                        SimpleNamespace(returncode=0, stdout="", stderr=""))
    d = auto.Drain(SimpleNamespace(), [], set())
    d.cp = SimpleNamespace(stamp_confirmed=lambda sid, n, ref: True,
                           ensure_stamp=lambda *a: pytest.fail("ensure_stamp skips a known pass"))
    assert d.restamp(SID, 3, "a:session/x/y")
    assert calls == [["mark-summarized", SID, "--app", "a", "--path", "session/x/y", "--pass", "3"]]


def test_covered_by_skips_a_none_pass_for_the_pass_number(auto, tmp_path):
    path = _transcript(tmp_path, ["2026-11-26T10:00:00Z"])
    recs = [{"status": "ok", "pass": 1, "result": "a:session/x/one", "watermark": "2026-11-26T10:30:00Z"},
            {"status": "ok", "pass": 2, "result": "none", "watermark": "2026-11-26T12:00:00Z"}]
    assert auto.covered_by(SimpleNamespace(min_delta_prompts=1), path, recs) == (1, "a:session/x/one")
