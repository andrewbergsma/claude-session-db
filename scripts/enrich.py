"""csd autosummary ENRICH sweep: the later pass over capture-only entries.

Loaded by autosummary.py (bind). OFF unless run by hand (`--mode enrich`) or
switched on (`--enrich-switch on`, after the owner approved the spend). The
procedure is /session-summary worker rule W5, loaded from kmcp by the worker.
Caps are enforced here and in enrich_gate.py (a PreToolUse hook), never only in
the prompt.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

A = None  # the autosummary module (bind)

CAP_DEFAULTS = dict(
    enrich_max_sessions=3,   # workers started per day
    enrich_max_tasks=10,     # new tasks per day
    enrich_max_owner=3,      # new owner-decision tasks per day
    enrich_max_pending=10,   # no run at all while this many of ours are unanswered
    enrich_max_age_days=7,
    enrich_timeout_s=1500,
)
TAG = "autosummary-enrich"
UNANSWERED = (None, "", "pending", "pending_approval")

PROMPT = """SESSION-SUMMARY WORKER — you are the worker for /session-summary, running an ENRICH pass unattended (csd autosummary). Do not invoke that skill. No human will answer, so never ask a question; decide and report.
0. Load the kmcp tools with ToolSearch (query "select:mcp__knowledge__fetch,mcp__knowledge__search,mcp__knowledge__list,mcp__knowledge__get_schema,mcp__knowledge__create,mcp__knowledge__update"); if none load, retry once with query "kmcp". If they still cannot be loaded, write nothing and reply only: RESULT: no-kmcp
1. Load the procedure and follow it: fetch claudecode:reference/session-summary/worker whole, then claudecode:reference/session-summary/full-flow. This is rule W5.
2. Handoff: enrich {prior}. <OUT> = none (no window: no new session entry, no stamp). session_id = {sid}. Trigger: uuid. Overrides: none. project_path: {project_path}.
3. Limits for this run, enforced by a tool hook: at most {tasks_left} new tasks, of which at most {owner_left} owner-decision tasks. Tag every task you create "autosummary-enrich", one task per create call. An item over a limit stays in follow_up suffixed "(deferred: cap)", and the entry then KEEPS capture-only (do not add enriched). Apps of client work are in bounds only for this session's own follow-ups.
4. Return the Step 9 report, and end it with exactly two lines:
ACCOUNT: follow_up_in=<n> created=<n> owner=<n> reused=<n> bundled=<n> noted=<n> deferred=<n>
RESULT: <enriched|partial|no-kmcp|failed>
"""


def bind(mod) -> None:
    global A
    A = mod


def state_dir() -> Path:
    return A.STATE / "enrich"


def switch_file() -> Path:
    return state_dir() / "enabled"


def set_switch(on: bool) -> str:
    if on:
        state_dir().mkdir(parents=True, exist_ok=True)
        switch_file().touch()
    else:
        switch_file().unlink(missing_ok=True)
    return f"enrich sweep: {'ON (hourly run)' if on else 'off'}"


def _jsonl(path: Path) -> list[dict]:
    out = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    return out


def ledger() -> list[dict]:
    return _jsonl(state_dir() / "ledger.jsonl")


def granted() -> list[dict]:
    return _jsonl(state_dir() / "granted.jsonl")


def record(rec: dict) -> None:
    state_dir().mkdir(parents=True, exist_ok=True)
    with (state_dir() / "ledger.jsonl").open("a") as fh:
        fh.write(json.dumps({"ts": A.now_utc().isoformat(), **rec}) + "\n")


def today(rec: dict) -> bool:
    t = A.parse_ts(rec.get("ts"))
    return bool(t) and t.astimezone().date() == A.now_utc().astimezone().date()


def get(ref: str) -> dict | None:
    """The live entry, None when there is none; raises when kmcp cannot be read."""
    app, _, path = ref.partition(":")
    try:
        e = A._kcli("get_entry", {"application": app, "path": path})
    except RuntimeError as exc:  # knowledge-cli exits 1 on a missing entry
        if "No entry found" in str(exc):
            return None
        raise
    if e.get("error"):
        if str(e["error"]).lower().startswith("not found"):
            return None
        raise RuntimeError(f"{ref}: {e['error']}")
    return e


def pending_owner_decisions() -> int:
    """Owner decisions this sweep created that are still unanswered (kmcp status).
    One that cannot be read counts as unanswered."""
    n = 0
    for ref in sorted({g["ref"] for g in granted() if g.get("owner")}):
        try:
            e = get(ref)
        except Exception:  # noqa: BLE001
            n += 1
            continue
        if e is not None and (e.get("content") or {}).get("status") in UNANSWERED:
            n += 1
    return n


def budget(cfg) -> dict:
    """What is left today. `stop` names the cap that forbids another worker."""
    mine = [g for g in granted() if today(g)]
    tasks = len({g["ref"] for g in mine})
    owners = len({g["ref"] for g in mine if g.get("owner")})
    sessions = sum(1 for r in ledger() if today(r) and r.get("status") not in ("no-kmcp", None))
    pending = pending_owner_decisions()
    out = {"sessions_today": sessions, "tasks_today": tasks, "owner_today": owners,
           "pending": pending,
           "tasks_left": max(0, cfg.enrich_max_tasks - tasks),
           "owner_left": max(0, min(cfg.enrich_max_owner - owners, cfg.enrich_max_pending - pending)),
           "stop": None}
    if pending >= cfg.enrich_max_pending:
        out["stop"] = f"{pending} owner decisions unanswered (cap {cfg.enrich_max_pending})"
    elif sessions >= cfg.enrich_max_sessions:
        out["stop"] = f"session cap {cfg.enrich_max_sessions} a day reached"
    elif out["tasks_left"] == 0:
        out["stop"] = f"task cap {cfg.enrich_max_tasks} a day reached"
    return out


def captures(since: dt.datetime | None) -> list[dict]:
    """Un-enriched capture entries, newest first."""
    out, offset = [], 0
    while True:
        args = {"entity_type": "session", "tags": ["capture-only"], "detail": "full", "limit": 200,
                "offset": offset, "sort_by": "created_at", "sort_order": "desc"}
        if since:
            args["updated_after"] = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        page = A._kcli("list_entries", args)
        if page.get("error"):
            raise RuntimeError(page["error"])
        rows = page.get("results", [])
        out += rows
        offset += len(rows)
        if not rows or not page.get("truncated"):
            break
    return [r for r in out if "enriched" not in (r.get("tags") or [])
            and (since is None or (A.parse_ts(r.get("created_at")) or since) >= since)]


def describe(entry: dict) -> dict:
    c = entry.get("content") or {}
    follow = [str(x) for x in (c.get("follow_up") or [])]
    owner = [f for f in follow if f.lstrip().upper().startswith("OWNER")]
    edge = any(r.get("entity_type") == "task" or str(r.get("path", "")).startswith("task/")
               for r in entry.get("relationships") or [])
    return {"ref": f"{entry['application']}:{entry['path']}",
            "sid": str(c.get("session_id") or ""), "project_path": c.get("project_path") or "unknown",
            "follow": len(follow), "owner": len(owner), "task_edge": edge,
            "first": len(follow) > len(owner) and not edge}


def busy(sid: str, min_idle_min: int, live: set[str]) -> str | None:
    if sid in live:
        return "session is live"
    for p in A.PROJECTS.glob(f"*/{sid}.jsonl"):
        if p.stat().st_mtime > time.time() - min_idle_min * 60:
            return "session not idle yet"
    return None


def spent(ref: str, cfg) -> bool:
    """Already tried enough: done, failed max_attempts times, or capped today."""
    mine = [r for r in ledger() if r.get("ref") == ref]
    return (any(r.get("status") == "ok" for r in mine)
            or sum(r.get("status") == "failed" for r in mine) >= cfg.max_attempts
            or any(r.get("status") == "partial" and today(r) for r in mine))


def select(cfg, n: int) -> list[dict]:
    """Up to n entries to enrich: those with non-OWNER follow-ups and no task
    edge first, newest first inside each group. --only picks that session's
    newest capture, whatever its age."""
    since = None if cfg.only else A.now_utc() - dt.timedelta(days=cfg.enrich_max_age_days)
    live = A.live_session_ids()
    first, later, seen = [], [], set()
    for row in captures(since):
        if len(first) >= n or (cfg.only and (first or later)):
            break
        ref = f"{row['application']}:{row['path']}"
        if spent(ref, cfg):
            continue
        entry = get(ref)
        if entry is None:
            continue
        d = describe(entry)
        if not d["sid"] or d["sid"] in seen or (cfg.only and d["sid"] != cfg.only):
            continue
        seen.add(d["sid"])
        if not d["follow"] or busy(d["sid"], cfg.min_idle_min, live):
            continue
        d["why"] = ("open non-OWNER follow-ups and no task edge" if d["first"]
                    else "has follow-ups" + (", already has a task edge" if d["task_edge"] else ""))
        (first if d["first"] else later).append(d)
    return (first + later)[:n]


def gate_settings(run_dir: Path) -> Path:
    path = run_dir / "settings.json"
    hook = f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).with_name('enrich_gate.py')))}"
    path.write_text(json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "mcp__.*|Bash", "hooks": [{"type": "command", "command": hook}]}]}}))
    return path


def usage_of(out: dict) -> dict:
    models = out.get("modelUsage") or {}
    keys = {"in": "inputTokens", "out": "outputTokens",
            "cache_read": "cacheReadInputTokens", "cache_write": "cacheCreationInputTokens"}
    tok = {k: sum(int(m.get(v) or 0) for m in models.values()) for k, v in keys.items()}
    return {"models": sorted(models), "tokens": tok}


def account(text: str) -> dict:
    m = re.search(r"^ACCOUNT:\s*(.+)$", text, re.M)
    return {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", m.group(1))} if m else {}


def retag(ref: str, enriched: bool) -> None:
    e = get(ref)
    tags = [t for t in e["tags"] if t not in ("enriched", "capture-only")]
    r = A._kcli("update_entry", {"application": e["application"], "path": e["path"],
                                 "tags": tags + ["enriched" if enriched else "capture-only"],
                                 "expected_version": e["version"],
                                 "change_summary": "enrich sweep: capped run keeps capture-only"})
    if r.get("error"):
        raise RuntimeError(f"retag {ref}: {r['error']}")


def run_one(cfg, pick: dict, left: dict) -> dict:
    """One capped enrich worker; the outcome is read back from kmcp, not believed."""
    sid, ref = pick["sid"], pick["ref"]
    stamp = A.now_utc().strftime("%Y%m%dT%H%M%S")
    run_dir = state_dir() / "runs" / f"{stamp}-{sid[:8]}"
    run_dir.mkdir(parents=True, exist_ok=True)
    gate = run_dir / "gate.json"
    state = run_dir / "state.json"
    gate.write_text(json.dumps({"sid": sid, "tasks_left": left["tasks_left"],
                                "owner_left": left["owner_left"],
                                "granted": str(state_dir() / "granted.jsonl"), "state": str(state)}))
    prompt = PROMPT.format(prior=ref, sid=sid, project_path=pick["project_path"],
                           tasks_left=left["tasks_left"], owner_left=left["owner_left"])
    (run_dir / "prompt").write_text(prompt)
    A.log(f"enrich start {ref} follow_up={pick['follow']} owner={pick['owner']} model={cfg.model}")
    rec = {"session_id": sid, "ref": ref, "follow_up_in": pick["follow"], "model": cfg.model,
           "run": run_dir.name}
    t0 = time.time()
    out, stderr, code = {}, "", None
    try:
        r = subprocess.run(
            [A.CLAUDE, "-p", prompt, "--model", cfg.model, "--permission-mode", "bypassPermissions",
             "--tools", "Read,Bash,ToolSearch", "--disable-slash-commands",
             "--settings", str(gate_settings(run_dir)), "--output-format", "json"],
            cwd=A.WORK, capture_output=True, text=True, timeout=cfg.enrich_timeout_s,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "CSD_AUTOSUMMARY": "1", "CSD_ENRICH_GATE": str(gate)})
        stderr, code = r.stderr, r.returncode
        (run_dir / "out.json").write_text(r.stdout)
        out = json.loads(r.stdout)
    except subprocess.TimeoutExpired:
        stderr = "timeout"
    except ValueError:
        pass
    text = out.get("result") or ""
    st = json.loads(state.read_text()) if state.exists() else {}
    m = re.search(r"^RESULT:\s*(\S+)", text, re.M)
    result = m.group(1) if m else None
    rec.update(secs=round(time.time() - t0), exit=code, cost_usd=out.get("total_cost_usd"),
               turns=out.get("num_turns"), worker_session=out.get("session_id"),
               account=account(text), created=sorted(st.get("refs", {})),
               owner_created=sorted(k for k, v in st.get("refs", {}).items() if v),
               denied=st.get("denied", []), result=result, **usage_of(out))
    try:
        tags = (get(ref) or {}).get("tags") or []
        done = "enriched" in tags and "capture-only" not in tags
        capped = bool(rec["denied"] or rec["account"].get("deferred"))
        if done and (capped or result != "enriched" or code != 0):
            retag(ref, enriched=False)
            done = False
    except Exception as exc:  # noqa: BLE001
        A.log(f"enrich {ref}: could not verify the entry: {exc}")
        done, capped, rec["verify_error"] = False, False, str(exc)[:300]
    if done:
        rec["status"] = "ok"
        app, _, path = ref.partition(":")
        k = A.csd_db(["mark-kind", sid, "--app", app, "--path", path, "--kind", "enriched"])
        if k.returncode != 0:
            A.log(f"enrich {ref}: mark-kind exit {k.returncode}: {(k.stderr or k.stdout).strip()[-200:]}")
    elif result == "no-kmcp":
        rec["status"] = "no-kmcp"  # nothing changed; not an attempt, retried later
    elif capped:
        rec["status"] = "partial"
    else:
        rec["status"], rec["error"] = "failed", (text or stderr)[-400:]
    record(rec)
    A.log(f"enrich done {ref} {rec['status']} created={len(rec['created'])} "
          f"owner={len(rec['owner_created'])} denied={len(rec['denied'])} {rec['secs']}s "
          f"cost={rec['cost_usd']}")
    return rec


def sweep(cfg) -> int:
    """Enrich until a cap, the selection or kmcp stops it. --dry-run writes nothing."""
    try:
        left = budget(cfg)
        room = max(0, cfg.enrich_max_sessions - left["sessions_today"])
        picks = select(cfg, cfg.limit or max(room, 1)) if not left["stop"] or cfg.dry_run else []
    except Exception as exc:  # noqa: BLE001 - unreadable kmcp: never run blind
        A.log(f"enrich: kmcp unreadable, nothing run: {str(exc).strip()[-200:]}")
        return 1
    A.log(f"enrich: today sessions={left['sessions_today']}/{cfg.enrich_max_sessions} "
          f"tasks={left['tasks_today']}/{cfg.enrich_max_tasks} "
          f"owner={left['owner_today']}/{cfg.enrich_max_owner} "
          f"unanswered={left['pending']}/{cfg.enrich_max_pending}"
          + (f" STOP: {left['stop']}" if left["stop"] else ""))
    if cfg.dry_run:
        for p in picks:
            print(f"  would enrich {p['ref']}  sid={p['sid']}  follow_up={p['follow']} "
                  f"(OWNER {p['owner']})  why: {p['why']}")
        return 0
    for i, pick in enumerate(picks):
        if i:
            left = budget(cfg)
        if left["stop"]:
            A.log(f"enrich: stop, {left['stop']}")
            break
        with A.claim(pick["sid"]) as held:
            if not held:
                continue
            rec = run_one(cfg, pick, left)
        if rec["status"] == "no-kmcp":
            A.log("enrich: worker has no kmcp; stopping run")
            return A.NO_KMCP_EXIT
    return 0
