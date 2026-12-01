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
    cfg = SimpleNamespace(mode="capture", model="sonnet", timeout_s=5)
    assert auto.summarize(cfg, job) == (False, True)
    assert auto.STATE_FLAGS["no_kmcp"] is True
    assert auto.NO_KMCP_EXIT != 0
