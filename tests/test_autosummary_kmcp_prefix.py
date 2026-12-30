"""autosummary: connector-prefix tolerance and nonzero exit when kmcp tools are unavailable."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "autosummary.py"
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture()
def auto(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("autosummary_prefix_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "LEDGER", tmp_path / "ledger.jsonl")
    return mod


def test_prompts_name_both_kmcp_prefixes(auto):
    for raw in (auto.FULL_PROMPT, auto.CAPTURE_PROMPT, auto.DELTA_PROMPT):
        out = auto.kmcp_prompt(raw)
        assert "select:mcp__claude_ai_kmcp-personal__" in out
        assert ",mcp__claude_ai_kmcp__" in out
        assert 'retry once with query "kmcp"' in out


def test_no_kmcp_result_exits_nonzero(auto, tmp_path, monkeypatch):
    path = tmp_path / "x.jsonl"
    path.write_text("{}")
    job = auto.Job(SID, path, "/repo", 0.0, 1, None, None, None)
    monkeypatch.setattr(auto, "reconcile_with_kmcp", lambda c, j: j)
    monkeypatch.setattr(auto, "DIGESTS", tmp_path)
    monkeypatch.setattr(auto, "RUNS", tmp_path)
    monkeypatch.setattr(auto, "CSD", "csd")
    monkeypatch.setattr(auto, "log", lambda m: None)
    monkeypatch.setitem(auto.STATE_FLAGS, "no_kmcp", False)

    def fake(cmd, **kw):
        if cmd[0] == "csd":
            return SimpleNamespace(returncode=0, stdout="", stderr="acct")
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"result": "RESULT: no-kmcp | stamp: skipped", "is_error": False}))

    monkeypatch.setattr(auto.subprocess, "run", fake)
    monkeypatch.setitem(auto.STATE_FLAGS, "no_kmcp_streak", 0)
    cfg = SimpleNamespace(mode="capture", model="sonnet", timeout_s=5)
    # one no-kmcp reply: that session is retried next run, the run goes on
    assert auto.summarize(cfg, job) == (True, True)
    assert auto.STATE_FLAGS["no_kmcp"] is False
    rec = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert rec["status"] == "no-kmcp"          # not "failed": no attempt is spent
    # a second in a row: the connector is down, stop the run and exit nonzero
    assert auto.summarize(cfg, job) == (False, True)
    assert auto.STATE_FLAGS["no_kmcp"] is True
    assert auto.NO_KMCP_EXIT != 0


def test_prompts_name_the_knowledge_server_verbs(auto):
    for raw in (auto.FULL_PROMPT, auto.CAPTURE_PROMPT, auto.DELTA_PROMPT):
        out = auto.kmcp_prompt(raw)
        for verb in ("fetch", "search", "list", "create", "update", "get_schema"):
            assert f"mcp__knowledge__{verb}" in out


def test_no_kmcp_stop_backs_off_scheduled_runs(auto, tmp_path, monkeypatch):
    monkeypatch.setattr(auto, "STATE", tmp_path)
    assert auto.kmcp_backoff_active() is False
    auto.start_kmcp_backoff()
    assert auto.kmcp_backoff_active() is True
    later = auto.now_utc() + auto.KMCP_BACKOFF
    monkeypatch.setattr(auto, "now_utc", lambda: later)
    assert auto.kmcp_backoff_active() is False


@pytest.mark.parametrize("backoff, ran", [(True, []), (False, [SID])])
def test_scheduled_run_skips_workers_while_backing_off(auto, tmp_path, monkeypatch, backoff, ran):
    for name in ("STATE", "WORK", "DIGESTS", "RUNS"):
        monkeypatch.setattr(auto, name, tmp_path)
    monkeypatch.setattr(auto, "LOCK", tmp_path / "run.lock")
    monkeypatch.setattr(auto, "log", lambda m: None)
    job = auto.Job(SID, tmp_path / "x.jsonl", "/repo", 0.0, 1, None, None, None)
    monkeypatch.setattr(auto, "candidates", lambda c, l: [job])
    seen = []
    monkeypatch.setattr(auto, "summarize", lambda c, j: (seen.append(j.sid) or True, True))
    if backoff:
        auto.start_kmcp_backoff()
    monkeypatch.setattr(auto.sys, "argv", ["autosummary", "--no-checkpoint"])
    assert auto.main() == 0
    assert seen == ran


def test_checkpoint_tick_backs_off_after_one_no_kmcp(auto, tmp_path, monkeypatch):
    for name in ("STATE", "WORK", "DIGESTS", "RUNS"):
        monkeypatch.setattr(auto, name, tmp_path)
    monkeypatch.setattr(auto, "LOCK", tmp_path / "run.lock")
    monkeypatch.setattr(auto, "fallback_due", lambda m: False)  # a checkpoint-only tick

    def scheduled(cfg):
        auto.STATE_FLAGS["no_kmcp_streak"] = 1

    monkeypatch.setattr(auto, "_checkpoint",
                        lambda: SimpleNamespace(CP_DEFAULTS={}, scheduled=scheduled))
    monkeypatch.setitem(auto.STATE_FLAGS, "no_kmcp_streak", 0)
    monkeypatch.setattr(auto.sys, "argv", ["autosummary"])
    assert auto.main() == 0
    assert auto.kmcp_backoff_active() is True
