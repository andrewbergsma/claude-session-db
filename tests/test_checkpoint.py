"""csd live checkpoint (3.34.0): candidates, stamp gate, bundle packing, safe injection."""

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1] / "scripts"
SID = "11111111-2222-3333-4444-555555555555"
SID2 = "22222222-2222-3333-4444-555555555555"


@pytest.fixture()
def cp(tmp_path, monkeypatch):
    def load(name, file):
        spec = importlib.util.spec_from_file_location(name, ROOT / file)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    auto = load("auto_cp_under_test", "autosummary.py")
    mod = load("cp_under_test", "checkpoint.py")
    mod.bind(auto)
    monkeypatch.setattr(auto, "STATE", tmp_path / "state")
    monkeypatch.setattr(auto, "LEDGER", tmp_path / "state" / "ledger.jsonl")
    monkeypatch.setattr(auto, "LIVE_DIR", tmp_path / "sessions")
    monkeypatch.setattr(auto, "PROJECTS", tmp_path / "projects")
    monkeypatch.setattr(auto, "WORK", tmp_path / "state" / "work")
    monkeypatch.setattr(auto, "log", lambda m: None)
    monkeypatch.delenv("CSD_CHECKPOINT", raising=False)
    monkeypatch.delenv("CSD_CHECKPOINT_INJECT", raising=False)
    (tmp_path / "state").mkdir()
    (tmp_path / "sessions").mkdir()
    (tmp_path / "projects" / "-repo").mkdir(parents=True)
    return mod


def cfg(**kw):
    base = dict(checkpoint_idle_min=30, min_prompts=2, min_delta_prompts=1, max_attempts=2, dry_run=False, any_entrypoint=True)
    return SimpleNamespace(**{**base, **kw})


def prompt(ts, text="do the thing", ep="cli"):
    return {"type": "user", "entrypoint": ep, "cwd": "/repo", "timestamp": ts,
            "message": {"role": "user", "content": text}}


def reg(tmp_path, pid, sid, **kw):
    (tmp_path / "sessions" / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "sessionId": sid, "kind": "interactive", "cwd": "/repo", **kw}))


def tx(tmp_path, sid, recs):
    p = tmp_path / "projects" / "-repo" / f"{sid}.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in recs))
    return p


TWO = [prompt("2026-12-01T10:00:00Z"), prompt("2026-12-01T10:05:00Z")]  # long idle by now


# --- candidates ---------------------------------------------------------------

def test_live_sessions_with_new_prompts_are_due_and_self_is_not(cp, tmp_path):
    reg(tmp_path, 101, SID, status="idle", tmux="s:@1.%5", entrypoint="cli")
    reg(tmp_path, 102, SID2, status="busy", entrypoint="cli")
    tx(tmp_path, SID, TWO)
    tx(tmp_path, SID2, TWO)
    due, notes = cp.candidates(cfg(), ledger={}, exclude_pids={102}, pid_alive=lambda p: True)
    assert [c.live.sid for c in due] == [SID]
    assert any("running this job" in n for n in notes)


def test_dead_pid_is_not_live(cp, tmp_path):
    reg(tmp_path, 101, SID)
    tx(tmp_path, SID, TWO)
    due, _ = cp.candidates(cfg(), ledger={}, exclude_pids=set(), pid_alive=lambda p: False)
    assert due == []


def test_remote_control_sdk_cli_session_is_a_candidate(cp, tmp_path):
    reg(tmp_path, 101, SID, status="idle", entrypoint="sdk-cli")
    tx(tmp_path, SID, [prompt("2026-12-01T10:00:00Z", ep="sdk-cli"), prompt("2026-12-01T10:05:00Z")])
    due, _ = cp.candidates(cfg(), ledger={}, exclude_pids=set(), pid_alive=lambda p: True)
    assert [c.live.sid for c in due] == [SID]
    assert cp.pane_of(due[0].live.tmux) is None          # summarize only


def test_nothing_new_since_last_pass_is_not_due(cp, tmp_path):
    reg(tmp_path, 101, SID)
    p = tx(tmp_path, SID, TWO)
    os.utime(p, (1_700_000_000,) * 2)
    ok = {"status": "ok", "pass": 1, "watermark": "2026-12-01T10:05:00Z", "result": "a:session/x"}
    due, notes = cp.candidates(cfg(), ledger={SID: [ok]}, exclude_pids=set(), pid_alive=lambda p: True)
    assert due == [] and "nothing new" in notes[0]


def test_off_switch_skips_the_session(cp, tmp_path):
    reg(tmp_path, 101, SID)
    tx(tmp_path, SID, TWO)
    cp.set_switch("off", SID, True)
    due, notes = cp.candidates(cfg(), ledger={}, exclude_pids=set(), pid_alive=lambda p: True)
    assert due == [] and "off" in notes[0]


# --- switches -------------------------------------------------------------------

def test_injection_is_opt_in(cp, monkeypatch):
    assert cp.inject_globally_disabled() is True
    cp.set_switch("inject.enabled", None, True)
    assert cp.inject_globally_disabled() is False
    monkeypatch.setenv("CSD_CHECKPOINT_INJECT", "0")
    assert cp.inject_globally_disabled() is True


def test_global_disable(cp, monkeypatch):
    assert cp.globally_disabled() is False
    monkeypatch.setenv("CSD_CHECKPOINT", "0")
    assert cp.globally_disabled() is True


# --- stamp gate -------------------------------------------------------------------

def test_stamp_confirmed_needs_written_row_for_that_entry(cp, monkeypatch):
    out = "status | application | path\nwritten | infra | session/2026-12-01/x\n"
    monkeypatch.setattr(cp.A, "csd_db", lambda a, timeout=0: SimpleNamespace(returncode=0, stdout=out, stderr=""))
    assert cp.stamp_confirmed(SID, 1, "infra:session/2026-12-01/x")
    assert not cp.stamp_confirmed(SID, 1, "infra:session/2026-12-01/other")
    monkeypatch.setattr(cp.A, "csd_db", lambda a, timeout=0: SimpleNamespace(returncode=1, stdout="", stderr="refused"))
    assert not cp.stamp_confirmed(SID, 1, "infra:session/2026-12-01/x")


def test_failed_stamp_never_compacts(cp, tmp_path, monkeypatch):
    reg(tmp_path, 101, SID, status="idle", tmux="s:@1.%5", entrypoint="cli")
    tx(tmp_path, SID, TWO)
    cp.set_switch("inject.enabled", None, True)

    def fake_summarize(c, job):
        cp.A.append_ledger({"session_id": SID, "status": "ok", "pass": 1,
                            "result": "infra:session/2026-12-01/x", "stamp": "failed",
                            "worker_session": "w1"})
        return True, True
    monkeypatch.setattr(cp.A, "summarize", fake_summarize)
    monkeypatch.setattr(cp, "ensure_stamp", lambda s, n, r: False)
    sent = []
    monkeypatch.setattr(cp, "inject_all", lambda ready, t: sent.extend(ready))
    monkeypatch.setattr(cp, "ancestor_pids", lambda: set())
    monkeypatch.setattr(cp, "_pid_alive", lambda p: True)
    c = SimpleNamespace(**{**vars(cfg()), **cp.CP_DEFAULTS})
    cp.run(c, exclude_pids=set())
    assert sent == []


# --- bundle -------------------------------------------------------------------------



@pytest.mark.parametrize("s,n", [("5.1K", 5100), ("999", 999), ("1.2M", 1_200_000), (None, 4000)])
def test_size_parse(cp, s, n):
    assert cp.size_chars(s) == n


def test_classify_groups(cp):
    assert cp.classify("a:task/x", {"etype": "task", "status": "pending"}) == "open_task"
    assert cp.classify("a:task/x", {"etype": "task", "status": "completed"}) is None
    assert cp.classify("a:lesson/x", {"etype": ""}) == "lesson"
    assert cp.classify("a:event/x", {"etype": "event"}) == "rest"
    assert cp.classify("a:x", {"missing": True}) is None


def test_pack_priority_and_budget(cp):
    R = cp.Ref
    summary = [R("a:session/p1", "summary", 2000), R("a:session/p2", "summary", 3000)]
    related = [R("a:event/e", "rest", 100), R("a:lesson/l", "lesson", 4000),
               R("a:task/t", "open_task", 2000)]
    load, rest = cp.pack(summary, related, budget=10000)   # target 0.85*10000-600 = 7900
    assert [r.ref for r in load] == ["a:session/p2", "a:session/p1", "a:task/t"]  # newest pass first
    assert [r.ref for r in rest] == ["a:lesson/l", "a:event/e"]   # strict: priority kept


def test_know_line_marks_path_only(cp):
    R = cp.Ref
    line = cp.know_line({"load": [R("a:session/p", "summary", 1)], "paths": [R("a:event/e", "rest", 9)], "tokens": 1})
    assert line.startswith("/know a:session/p ")
    assert "DO NOT LOAD" in line and "a:event/e" in line and "\n" not in line


def test_hook_context_is_capped(cp):
    R = cp.Ref
    b = {"load": [R(f"a:session/p{i}", "summary", 1) for i in range(500)], "paths": [], "tokens": 500}
    out = cp.hook_context(SID, bundle=b, max_chars=9000)
    assert len(out) <= 9000
    assert "omitted for length" in out and "know skill" in out


# --- safe injection ----------------------------------------------------------------

RULE = "─" * 40
EMPTY = f"done\n\n{RULE}\n❯ \n{RULE}\n  Opus  ~/repo\n"


def test_prompt_empty_detects_empty_box(cp):
    assert cp.prompt_empty(EMPTY)


@pytest.mark.parametrize("screen", [
    f"{RULE}\n❯ half a thought\n{RULE}\n",                       # a draft
    f"{RULE}\n❯ first line\n  second line\n{RULE}\n",            # multi-line draft
    "Do you want to proceed?\n❯ 1. Yes\n  2. No\n",               # a dialog
    "",                                                                # nothing captured
])
def test_prompt_not_empty(cp, screen):
    assert not cp.prompt_empty(screen)


def test_compact_seen_only_after_offset(cp, tmp_path):
    p = tmp_path / "t.jsonl"
    old = json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n"
    p.write_text(old)
    off = p.stat().st_size
    assert not cp.compact_seen(p, off)
    with p.open("a") as fh:
        fh.write(old)
    assert cp.compact_seen(p, off)


def test_recently_active_session_is_not_due(cp, tmp_path):
    reg(tmp_path, 101, SID)
    tx(tmp_path, SID, TWO)
    now = cp.A.parse_ts("2026-12-01T10:20:00Z")        # 15 min after the last turn
    due, notes = cp.candidates(cfg(), ledger={}, exclude_pids=set(), pid_alive=lambda p: True, now=now)
    assert due == [] and "idle 15 min < 30" in notes[0]
    now = cp.A.parse_ts("2026-12-01T10:36:00Z")
    due, _ = cp.candidates(cfg(), ledger={}, exclude_pids=set(), pid_alive=lambda p: True, now=now)
    assert [c.live.sid for c in due] == [SID]


def test_last_turn_ignores_non_turn_records(cp, tmp_path):
    p = tx(tmp_path, SID, TWO + [{"type": "system", "timestamp": "2026-12-01T11:00:00Z"},
                                 {"type": "user", "isSidechain": True, "timestamp": "2026-12-01T11:30:00Z"}])
    assert cp.last_turn_ts(p) == cp.A.parse_ts("2026-12-01T10:05:00Z")


def test_compact_summary_is_not_a_new_prompt(cp, tmp_path):
    summ = {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
            "timestamp": "2026-12-01T12:00:00Z",
            "message": {"role": "user", "content": "This session is being continued..."}}
    p = tx(tmp_path, SID, TWO + [summ])
    info = cp.A.inspect_transcript(p, cp.A.parse_ts("2026-12-01T10:05:00Z"))
    assert info.new_prompts == 0


def test_pack_never_reaches_the_ceiling(cp):
    R = cp.Ref
    related = [R(f"a:event/e{i}", "rest", 5000) for i in range(30)]
    load, rest = cp.pack([R("a:session/p", "summary", 3000)], related, budget=80000)
    used = sum(r.tokens for r in load)
    assert used + cp.LINE_OVERHEAD_TOK <= 80000 * cp.BUDGET_MARGIN
    assert rest


def test_oversized_summary_is_path_only(cp):
    R = cp.Ref
    load, rest = cp.pack([R("a:session/huge", "summary", 99999)], [], budget=80000)
    assert load == [] and [r.ref for r in rest] == ["a:session/huge"]


def test_know_line_says_no_hydration(cp):
    line = cp.know_line({"load": [cp.Ref("a:session/p", "summary", 1)], "paths": [], "tokens": 1})
    assert "do NOT hydrate" in line


def test_precompact_hook_text(cp, capsys):
    b = {"load": [cp.Ref("a:task/t", "open_task", 10)], "paths": [cp.Ref("a:lesson/l", "lesson", 5)], "tokens": 10}
    (cp.cp_dir() / "bundles").mkdir(parents=True)
    (cp.cp_dir() / "bundles" / f"{SID}.json").write_text(json.dumps(
        {"load": [list(r) for r in b["load"]], "paths": [list(r) for r in b["paths"]]}))
    c = SimpleNamespace(**cp.CP_DEFAULTS)
    cp.hook_main(c, "precompact", json.dumps({"session_id": SID, "cwd": "/nonexistent"}))
    out = capsys.readouterr().out
    assert out.startswith("COMPACT INSTRUCTIONS") and "a:task/t" in out and "a:lesson/l" in out
    assert len(out) <= 10000 and "DROP: tool output" in out


def test_sessionstart_hook_emits_additional_context(cp, capsys, monkeypatch):
    monkeypatch.setattr(cp, "hook_context", lambda sid, budget: "X" * 20000)
    c = SimpleNamespace(**cp.CP_DEFAULTS)
    cp.hook_main(c, "sessionstart", json.dumps({"session_id": SID, "source": "compact"}))
    out = json.loads(capsys.readouterr().out)
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "SessionStart" and len(ctx) <= 9000


def test_sessionstart_hook_defers_to_own_compact(cp, capsys, monkeypatch):
    monkeypatch.setattr(cp, "hook_context", lambda sid, budget: pytest.fail("must not build"))
    cp.mark_compacting(SID, True)
    cp.hook_main(SimpleNamespace(**cp.CP_DEFAULTS), "sessionstart", json.dumps({"session_id": SID}))
    assert "will send /know" in capsys.readouterr().out


def test_hook_log_lines_never_reach_stdout(cp, capsys, monkeypatch):
    def noisy(sid, budget):
        cp.A.log("bundle: something failed")
        return "ctx"
    monkeypatch.setattr(cp.A, "log", lambda m: print(m))
    monkeypatch.setattr(cp, "hook_context", noisy)
    cp.hook_main(SimpleNamespace(**cp.CP_DEFAULTS), "sessionstart", json.dumps({"session_id": SID}))
    json.loads(capsys.readouterr().out)          # still pure JSON


def test_post_compact_skips_own_compact_and_nothing_new(cp, tmp_path, monkeypatch):
    monkeypatch.setattr(cp.A, "summarize", lambda c, j: pytest.fail("must not summarize"))
    c = SimpleNamespace(**{**vars(cfg()), **cp.CP_DEFAULTS, "mode": "capture", "model": "sonnet"})
    cp.mark_compacting(SID, True)
    assert cp.post_compact(c, SID) == 0
    cp.mark_compacting(SID, False)
    p = tx(tmp_path, SID, TWO)
    os.utime(p, (1_700_000_000,) * 2)
    cp.A.append_ledger({"session_id": SID, "status": "ok", "pass": 1,
                        "watermark": "2026-12-01T10:05:00Z", "result": "a:session/x"})
    assert cp.post_compact(c, SID) == 0


# --- 3.36.11: batched rehydration, capped typed line --------------------------------

def test_load_batches_respect_the_fetch_cap(cp):
    R = cp.Ref
    load = [R(f"a:k/{i}", "rest", 6000) for i in range(11)]          # 24K chars each, ~264K
    batches = cp.load_batches(load)
    assert [r for b in batches for r in b] == load                   # order kept, none lost
    assert all(sum(r.tokens * 4 for r in b) <= cp.BATCH_MAX_CHARS for b in batches)
    assert len(batches) == 6


def test_oversized_ref_is_a_batch_of_its_own(cp):
    R = cp.Ref
    batches = cp.load_batches([R("a:s/p", "summary", 1000), R("a:k/big", "rest", 20000),
                               R("a:l/x", "lesson", 500)])
    assert [[r.ref for r in b] for b in batches] == [["a:s/p"], ["a:k/big"], ["a:l/x"]]


def test_hook_context_tells_claude_to_batch(cp):
    R = cp.Ref
    load = [R(f"a:k/{i}", "rest", 6000) for i in range(11)]
    out = cp.hook_context(SID, bundle={"load": load, "paths": [], "tokens": 66000})
    assert "in 6 batch(es)" in out and "never all refs in one call" in out
    assert "LOAD batch 1/6 rest ~6000 tok: a:k/0" in out
    assert "LOAD batch 6/6 rest ~6000 tok: a:k/10" in out
    assert "skip the know skill's hydrate step" in out and len(out) <= cp.HOOK_MAX_CHARS


def test_know_line_names_batches_by_position(cp):
    R = cp.Ref
    load = [R("a:s/p", "summary", 10000), R("a:t/t", "open_task", 4000),
            R("a:k/k", "rest", 12000), R("a:l/l", "lesson", 4000)]
    line = cp.know_line({"load": load, "paths": [], "tokens": 30000})
    assert "in 3 get_entries calls" in line and "1-2, 3, 4." in line and "\n" not in line
    one = cp.know_line({"load": load[:1], "paths": [], "tokens": 10000})
    assert "get_entries calls" not in one


def test_know_line_caps_the_path_only_tail(cp):
    R = cp.Ref
    paths = [R(f"claude_session_db:knowledge/some/long/entry/path/{i:04d}", "rest", 1000)
             for i in range(400)]
    line = cp.know_line({"load": [R("a:s/p", "summary", 1)], "paths": paths, "tokens": 1})
    tail = line.split("fetch only if needed: ", 1)[1]
    assert len(tail) <= cp.KNOW_PATHS_MAX_CHARS + 20
    shown = tail.split(" (+")[0].count(", ") + 1
    assert tail.endswith(f" (+{400 - shown} more)") and shown < 400
    few = cp.know_line({"load": [R("a:s/p", "summary", 1)], "paths": paths[:3], "tokens": 1})
    assert "more)" not in few and paths[2].ref in few
