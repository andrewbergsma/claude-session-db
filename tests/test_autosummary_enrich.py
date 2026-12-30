"""autosummary --mode enrich: selection, caps (in code), outcomes, off by default."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
TAG = "autosummary-enrich"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate_mod = _load("enrich_gate_under_test", SCRIPTS / "enrich_gate.py")


def _entry(n, follow=("do a thing",), tags=("auto-summary", "capture-only"), rels=()):
    return {"application": "infrastructure", "path": f"session/2026-12-30/s{n}", "version": 1,
            "tags": list(tags), "created_at": f"2026-12-30T1{n}:00:00Z",
            "relationships": list(rels),
            "content": {"session_id": f"sid-{n}", "follow_up": list(follow)}}


class Kmcp(dict):
    """ref -> entry; answers the calls the sweep makes."""

    def __init__(self, *entries):
        super().__init__({f"{e['application']}:{e['path']}": e for e in entries})
        self.writes = []

    def __call__(self, tool, args):
        if tool == "list_entries":
            rows = sorted((e for e in self.values() if "capture-only" in e["tags"]),
                          key=lambda e: e["created_at"], reverse=True)
            return {"results": rows, "truncated": False}
        ref = f"{args['application']}:{args['path']}"
        if tool == "get_entry":
            if ref not in self:
                raise RuntimeError('{"error": "Not found", "message": "No entry found"}')
            return self[ref]
        self.writes.append((tool, ref))
        self[ref]["tags"] = args["tags"]
        return {}


@pytest.fixture()
def en(tmp_path, monkeypatch):
    auto = _load("autosummary_enrich_under_test", SCRIPTS / "autosummary.py")
    for name in ("STATE", "WORK", "PROJECTS"):
        monkeypatch.setattr(auto, name, tmp_path / name.lower())
    auto.STATE.mkdir()
    monkeypatch.setattr(auto, "CLAIMS", tmp_path / "claims")
    monkeypatch.setattr(auto, "live_session_ids", set)
    monkeypatch.setattr(auto, "log", lambda m: None)
    monkeypatch.setattr(auto, "now_utc", lambda: auto.parse_ts("2026-12-30T20:00:00Z"))
    marks = []
    monkeypatch.setattr(auto, "csd_db", lambda a: marks.append(a) or SimpleNamespace(returncode=0))
    mod = auto._enrich()
    mod.marks = marks
    mod.kmcp = lambda *e: (k := Kmcp(*e), monkeypatch.setattr(auto, "_kcli", k))[0]
    mod.cfg = lambda **kw: SimpleNamespace(**{**auto.DEFAULTS, **mod.CAP_DEFAULTS,
                                              "dry_run": False, "only": None, "limit": 0, **kw})
    return mod


def _grant(en, n, owner=False, day="2026-12-30"):
    en.state_dir().mkdir(parents=True, exist_ok=True)
    with (en.state_dir() / "granted.jsonl").open("a") as fh:
        for i in range(n):
            fh.write(json.dumps({"ts": f"{day}T19:00:0{i % 10}Z", "owner": owner,
                                 "ref": f"x:task/{day}-{owner}-{i}"}) + "\n")


def _worker(en, monkeypatch, kmcp, result="enriched", retag=True, refs=(), denied=(), account=""):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        gate = json.loads(Path(kw["env"]["CSD_ENRICH_GATE"]).read_text())
        Path(gate["state"]).write_text(json.dumps({"refs": {r: False for r in refs},
                                                   "denied": list(denied)}))
        if retag:
            ref = cmd[2].split("Handoff: enrich ")[1].split(". <OUT>")[0]
            kmcp[ref]["tags"] = ["auto-summary", "enriched"]
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(
            {"result": f"{account}\nRESULT: {result}", "total_cost_usd": 1.5,
             "modelUsage": {"claude-sonnet": {"inputTokens": 10, "outputTokens": 5}}}))

    monkeypatch.setattr(en.subprocess, "run", run)
    return calls


# --- off by default ----------------------------------------------------------

def test_switch_is_off_and_nothing_enables_it(en):
    assert not en.switch_file().exists()
    for f in (SCRIPTS.parent / "launchd").iterdir():
        assert "enrich" not in f.read_text()
    en.set_switch(True)
    assert en.switch_file().exists()
    en.set_switch(False)
    assert not en.switch_file().exists()


# --- selection and dry run ---------------------------------------------------

def test_select_prefers_non_owner_follow_ups_without_a_task_edge(en):
    en.kmcp(_entry(1),
            _entry(2, follow=["OWNER: decide"]),
            _entry(3, rels=[{"entity_type": "task", "path": "task/t"}]),
            _entry(4, follow=[]),
            _entry(5, tags=["capture-only", "enriched"]))
    assert [p["sid"] for p in en.select(en.cfg(), 10)] == ["sid-1", "sid-3", "sid-2"]


def test_select_takes_only_recent_captures(en):
    old = _entry(1)
    old["created_at"] = "2026-12-01T00:00:00Z"
    en.kmcp(old)
    assert en.select(en.cfg(), 10) == []
    assert [p["sid"] for p in en.select(en.cfg(only="sid-1"), 1)] == ["sid-1"]


def test_dry_run_lists_picks_and_writes_nothing(en, monkeypatch, capsys):
    kmcp = en.kmcp(_entry(1, follow=["a", "OWNER: b"]))
    calls = _worker(en, monkeypatch, kmcp)
    assert en.sweep(en.cfg(dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "infrastructure:session/2026-12-30/s1" in out and "follow_up=2 (OWNER 1)" in out
    assert calls == [] and kmcp.writes == [] and not en.state_dir().exists()


def test_unreadable_kmcp_runs_nothing(en, monkeypatch):
    calls = _worker(en, monkeypatch, {})

    def down(tool, args):
        raise RuntimeError("502")

    monkeypatch.setattr(en.A, "_kcli", down)
    assert en.sweep(en.cfg()) == 1 and calls == []


# --- caps --------------------------------------------------------------------

def test_session_cap_stops_the_run(en, monkeypatch):
    kmcp = en.kmcp(*[_entry(n) for n in range(1, 6)])
    calls = _worker(en, monkeypatch, kmcp)
    en.sweep(en.cfg(enrich_max_sessions=2, limit=5))
    assert len(calls) == 2
    en.sweep(en.cfg(enrich_max_sessions=2))  # same day: no more
    assert len(calls) == 2


def test_task_cap_stops_the_run(en, monkeypatch):
    kmcp = en.kmcp(_entry(1))
    calls = _worker(en, monkeypatch, kmcp)
    _grant(en, 10)
    en.sweep(en.cfg())
    assert calls == [] and en.budget(en.cfg())["stop"].startswith("task cap 10")


def test_yesterdays_tasks_do_not_count(en):
    en.kmcp()
    _grant(en, 10, day="2026-12-28")
    assert en.budget(en.cfg())["tasks_left"] == 10


def test_owner_cap_leaves_no_owner_budget(en):
    en.kmcp()
    _grant(en, 3, owner=True)
    assert en.budget(en.cfg())["owner_left"] == 0


@pytest.mark.parametrize("status, stopped", [("pending_approval", True), ("completed", False)])
def test_no_run_while_ten_owner_decisions_are_unanswered(en, monkeypatch, status, stopped):
    decisions = [{"application": "x", "path": f"task/2026-12-28-True-{i}", "tags": [],
                  "content": {"status": status}} for i in range(10)]
    kmcp = en.kmcp(_entry(1), *decisions)
    calls = _worker(en, monkeypatch, kmcp)
    _grant(en, 10, owner=True, day="2026-12-28")
    en.sweep(en.cfg())
    assert (calls == []) is stopped


# --- the gate ----------------------------------------------------------------

def _gate(tmp_path, tasks=2, owner=1):
    return {"sid": "s", "tasks_left": tasks, "owner_left": owner,
            "granted": str(tmp_path / "granted.jsonl"), "state": str(tmp_path / "state.json")}


def _create(name, tags=(TAG,), **content):
    return ("mcp__knowledge__create", {"kind": "entry", "ref": f"app:task/{name}", "body": {
        "entity_type": "task", "tags": list(tags), "content": content}})


def test_gate_stops_at_the_task_cap_and_counts_a_retry_once(tmp_path):
    g = _gate(tmp_path)
    gate_mod.check(g, *_create("a"))
    gate_mod.check(g, *_create("a"))
    gate_mod.check(g, "mcp__x__create_entry",
                   {"application": "app", "path": "task/b", "entity_type": "task", "tags": [TAG]})
    with pytest.raises(gate_mod.Block, match="task cap"):
        gate_mod.check(g, *_create("c"))
    assert len((tmp_path / "granted.jsonl").read_text().splitlines()) == 2
    assert json.loads((tmp_path / "state.json").read_text())["denied"] == ["app:task/c"]


def test_gate_stops_at_the_owner_cap(tmp_path):
    g = _gate(tmp_path, tasks=5)
    gate_mod.check(g, *_create("a", status="pending_approval"))
    with pytest.raises(gate_mod.Block, match="owner-decision cap"):
        gate_mod.check(g, *_create("b", requires_human_approval=True))
    gate_mod.check(g, *_create("c"))


@pytest.mark.parametrize("name, inp", [
    _create("untagged", tags=()),
    ("mcp__k__import_entries", {"content": "- path: task/a\n  entity_type: \"task\"\n"}),
    ("mcp__k__create", {"kind": "entries", "body": [{"entity_type": "task"}]}),
    ("mcp__k__delete", {"ref": "a:b"}),
    ("mcp__k__do_action", {}),
    ("Bash", {"command": "knowledge-cli call create_entry '{}'"}),
])
def test_gate_refuses_what_it_cannot_count(tmp_path, name, inp):
    with pytest.raises(gate_mod.Block):
        gate_mod.check(_gate(tmp_path), name, inp)


@pytest.mark.parametrize("name, inp", [
    ("mcp__k__create", {"kind": "entry", "ref": "a:lesson/x", "body": {"entity_type": "lesson"}}),
    ("mcp__k__create", {"kind": "relationship", "body": {"entity_type": "task"}}),
    ("mcp__k__fetch", {"refs": ["a:task/x"]}),
    ("Bash", {"command": "git log"}),
])
def test_gate_lets_other_calls_through(tmp_path, name, inp):
    gate_mod.check(_gate(tmp_path), name, inp)


def test_gate_fails_closed(monkeypatch):
    monkeypatch.delenv("CSD_ENRICH_GATE", raising=False)
    assert gate_mod.main() == 2


# --- outcomes ----------------------------------------------------------------

def test_complete_run_marks_enriched_and_is_not_repeated(en, monkeypatch):
    kmcp = en.kmcp(_entry(1))
    calls = _worker(en, monkeypatch, kmcp, refs=["infrastructure:task/t"])
    en.sweep(en.cfg())
    en.sweep(en.cfg())
    assert len(calls) == 1 and "--settings" in calls[0]
    assert en.marks == [["mark-kind", "sid-1", "--app", "infrastructure", "--path",
                         "session/2026-12-30/s1", "--kind", "enriched"]]
    rec = en.ledger()[-1]
    assert (rec["status"], rec["cost_usd"], rec["tokens"]["in"]) == ("ok", 1.5, 10)


def test_capped_run_keeps_capture_only(en, monkeypatch):
    kmcp = en.kmcp(_entry(1))
    _worker(en, monkeypatch, kmcp, denied=["a:task/c"])
    en.sweep(en.cfg())
    assert "capture-only" in kmcp["infrastructure:session/2026-12-30/s1"]["tags"]
    assert en.ledger()[-1]["status"] == "partial" and en.marks == []


@pytest.mark.parametrize("result, status", [("failed", "failed"), ("no-kmcp", "no-kmcp")])
def test_failed_run_leaves_capture_only(en, monkeypatch, result, status):
    kmcp = en.kmcp(_entry(1))
    _worker(en, monkeypatch, kmcp, result=result, retag=False)
    en.sweep(en.cfg())
    assert "capture-only" in kmcp["infrastructure:session/2026-12-30/s1"]["tags"]
    assert en.ledger()[-1]["status"] == status and en.marks == []


def test_prompt_loads_rule_w5_and_does_not_restate_it(en):
    assert "claudecode:reference/session-summary/worker" in en.PROMPT
    assert "noted-not-tasked" not in en.PROMPT and "requires_human_approval" not in en.PROMPT


def test_only_stops_at_the_named_session(en, monkeypatch):
    kmcp = en.kmcp(_entry(1), _entry(2), _entry(3))
    calls = _worker(en, monkeypatch, kmcp)
    read = []
    inner = en.A._kcli
    monkeypatch.setattr(en.A, "_kcli", lambda t, a: (read.append(a["path"]) if t == "get_entry" else None, inner(t, a))[1])
    assert [p["sid"] for p in en.select(en.cfg(only="sid-3"), 3)] == ["sid-3"]
    assert read == ["session/2026-12-30/s3"]
