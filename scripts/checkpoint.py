"""csd live checkpoint: keep LIVE Claude Code sessions summarized and lean.

A mode of autosummary (scripts/autosummary.py --checkpoint; the hourly launchd run
calls it every CHECKPOINT_INTERVAL). Per cycle:

  1. Candidates: live sessions in ~/.claude/sessions/<pid>.json (pid alive), never the
     session running the job (any ancestor pid), with real user prompts newer than
     their last pass. Non-tmux sessions (Desktop, Remote Control --sdk-url) are
     summarized only.
  2. Summarize out of band through autosummary's worker (model opus by default) after
     ingesting the target, then CONFIRM the pass is stamped `written` in
     summary_passes. No confirmed stamp, no compact: compacting an uncaptured session
     destroys its context.
  3. Rehydration bundle: the session's kmcp session entries (all passes) plus the
     entries they relate to (edges, resume_context, linked_entries), ordered summary >
     open tasks > lessons > rest, loaded in full up to a token budget (chars / 4);
     the remainder listed by path only, marked do-not-load.
  4. Inject (tmux only, only when safe): registry status idle AND the pane's prompt
     box empty. Send /compact, wait for the transcript's compact_boundary record and
     the registry to go idle again, then send /know <refs> plus the path-only list.
     Every injection is logged; injection is disable-able per session and globally.

Switches (files under STATE/checkpoint/, or env):
  disabled                 global: the whole checkpoint is off (env CSD_CHECKPOINT=0)
  inject.enabled           global OPT-IN for step 4 (env CSD_CHECKPOINT_INJECT=1); absent =
                           summarize, stamp and bundle only, never type. Off as shipped
                           (2026-12-01): the owner is choosing between typed /compact and
                           the hook path (hook_context(): a SessionStart(compact) hook prints
                           the ref list, <= 9K chars, so nothing is typed).
  off/<sid>                this session: skipped entirely
  noinject/<sid>           this session: summarized, never typed into
Docs: claude_session_db:reference/autosummary (kmcp).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

A = None  # the autosummary module, bound by bind(); never imported (one STATE_FLAGS)


def bind(mod) -> None:
    global A
    A = mod


def cp_dir() -> Path:
    return A.STATE / "checkpoint"


TMUX = "/opt/homebrew/bin/tmux"
OPEN_TASK_DONE = {"completed", "cancelled"}
GROUPS = ("summary", "open_task", "lesson", "rest")
PANE_RE = re.compile(r"(%\d+)$")
RULE_RE = re.compile(r"^\s*─{3,}")
PROMPT_CHARS = ("❯", ">")

CP_DEFAULTS = dict(
    checkpoint_model="opus",
    checkpoint_interval_min=120,
    checkpoint_max=8,
    checkpoint_budget_tokens=80000,
    compact_timeout_s=900,
)


# --- switches -----------------------------------------------------------------

def globally_disabled() -> bool:
    return os.environ.get("CSD_CHECKPOINT") == "0" or (cp_dir() / "disabled").exists()


def inject_globally_disabled() -> bool:
    """Injection is opt-in: on only with inject.enabled (or CSD_CHECKPOINT_INJECT=1)."""
    env = os.environ.get("CSD_CHECKPOINT_INJECT")
    if env is not None:
        return env != "1"
    return not (cp_dir() / "inject.enabled").exists()


def session_off(sid: str) -> bool:
    return (cp_dir() / "off" / sid).exists()


def session_noinject(sid: str) -> bool:
    return (cp_dir() / "noinject" / sid).exists()


def set_switch(what: str, sid: str | None, on: bool) -> str:
    """what: disabled | inject.enabled (global, sid None) | off | noinject (per session)."""
    if sid is None:
        f = cp_dir() / what
    else:
        if not A.UUID_RE.match(sid):
            raise ValueError(f"not a session uuid: {sid}")
        f = cp_dir() / what / sid
    f.parent.mkdir(parents=True, exist_ok=True)
    if on:
        f.write_text(A.now_utc().isoformat() + "\n")
    else:
        f.unlink(missing_ok=True)
    return str(f)


# --- 1. candidates ----------------------------------------------------------------

class Live(NamedTuple):
    pid: int
    sid: str
    status: str
    tmux: str          # registry "session:@win.%pane", "" when not in tmux
    entrypoint: str
    kind: str
    cwd: str


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def ancestor_pids(pid: int | None = None) -> set[int]:
    """This process and every ancestor: a registry entry among them is the session
    running the job, which is never checkpointed."""
    out, cur = set(), pid or os.getpid()
    for _ in range(64):
        if cur in out or cur <= 1:
            break
        out.add(cur)
        try:
            r = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(cur)],
                               capture_output=True, text=True, timeout=5)
            cur = int(r.stdout.strip() or 0)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            break
    return out


def live_sessions(pid_alive=_pid_alive) -> list[Live]:
    out = []
    for f in sorted(A.LIVE_DIR.glob("*.json")):
        try:
            d = json.loads(f.read_text())
            pid = int(d.get("pid") or f.stem)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        sid = str(d.get("sessionId") or "")
        if not A.UUID_RE.match(sid) or not pid_alive(pid):
            continue
        out.append(Live(pid, sid, str(d.get("status") or ""), str(d.get("tmux") or ""),
                        str(d.get("entrypoint") or ""), str(d.get("kind") or ""),
                        str(d.get("cwd") or "")))
    return out


def registry_status(pid: int) -> str:
    try:
        return str(json.loads((A.LIVE_DIR / f"{pid}.json").read_text()).get("status") or "")
    except (OSError, ValueError):
        return ""


def pane_of(tmux: str) -> str | None:
    m = PANE_RE.search(tmux or "")
    return m.group(1) if m else None


class Cand(NamedTuple):
    live: Live
    job: object        # autosummary.Job
    reason: str


def candidates(cfg, ledger=None, exclude_pids: set[int] | None = None,
               pid_alive=_pid_alive) -> tuple[list[Cand], list[str]]:
    """Live sessions with a pass due. Returns (due, notes on the ones left out)."""
    ledger = A.read_ledger() if ledger is None else ledger
    exclude = ancestor_pids() if exclude_pids is None else exclude_pids
    work = str(A.WORK)
    due, notes = [], []
    for lv in live_sessions(pid_alive):
        tag = f"{lv.sid[:8]} pid {lv.pid}"
        if lv.pid in exclude:
            notes.append(f"{tag}: the session running this job")
            continue
        if lv.cwd.startswith(work) or lv.kind not in ("", "interactive"):
            notes.append(f"{tag}: kind={lv.kind or '?'} cwd={lv.cwd} (worker/background)")
            continue
        if session_off(lv.sid):
            notes.append(f"{tag}: off/<sid> switch")
            continue
        paths = [p for p in A.PROJECTS.glob(f"*/{lv.sid}.jsonl")
                 if p.parent.name not in A.SKIP_PROJECT_DIRS]
        if not paths:
            notes.append(f"{tag}: no transcript yet")
            continue
        job = A.plan(cfg, lv.sid, paths[0], ledger.get(lv.sid, []), via="checkpoint")
        if job is None:
            notes.append(f"{tag}: nothing new since its last pass")
            continue
        due.append(Cand(lv, job, "pass 1" if job.n == 1 else f"pass {job.n} since {job.since}"))
    due.sort(key=lambda c: c.job.mtime)
    return due, notes


# --- 2. confirm the stamp ----------------------------------------------------------

def stamp_row(sid: str, n: int) -> dict | None:
    """The summary_passes row for (sid, pass n), or None (absent or unreachable)."""
    if not A.UUID_RE.match(sid):
        return None
    r = A.csd_db(["query", "SELECT status, application, path FROM summary_passes "
                           f"WHERE session_id = '{sid}' AND pass = {int(n)}"], timeout=120)
    if r.returncode != 0:
        A.log(f"stamp check {sid} pass {n}: query exit {r.returncode}")
        return None
    lines = [ln for ln in r.stdout.splitlines() if " | " in ln]
    if len(lines) < 2:
        return None
    vals = [v.strip() for v in lines[1].split(" | ")]
    return dict(zip(("status", "application", "path"), vals))


def stamp_confirmed(sid: str, n: int, ref: str) -> bool:
    row = stamp_row(sid, n)
    return bool(row and row["status"] == "written"
                and f"{row['application']}:{row['path']}" == ref)


def ensure_stamp(sid: str, n: int, ref: str) -> bool:
    """Confirm the worker's stamp; if absent, ingest + mark-summarized once ourselves."""
    if stamp_confirmed(sid, n, ref):
        return True
    app, _, path = ref.partition(":")
    A.ingest_session(sid)
    r = A.csd_db(["mark-summarized", sid, "--app", app, "--path", path, "--pass", str(n)])
    if r.returncode != 0:
        A.log(f"stamp {sid} pass {n}: mark-summarized exit {r.returncode}: "
              f"{(r.stderr or r.stdout).strip()[-200:]}")
    return stamp_confirmed(sid, n, ref)


def last_ok(sid: str) -> dict | None:
    recs = [r for r in A.read_ledger().get(sid, []) if r.get("status") in ("ok", "failed", "no-kmcp")]
    return recs[-1] if recs else None


# --- 3. the rehydration bundle ------------------------------------------------------

def size_chars(s) -> int:
    """kmcp context_size ('5.1K', '999', '1.2M') -> characters."""
    m = re.match(r"^\s*([\d.]+)\s*([KkMm]?)", str(s or ""))
    if not m:
        return 4000
    v = float(m.group(1))
    return int(v * {"": 1, "k": 1000, "m": 1_000_000}[m.group(2).lower()])


def tokens(chars: int) -> int:
    return int(math.ceil(chars / 4))


class Ref(NamedTuple):
    ref: str
    group: str
    tokens: int


def _split(ref: str) -> tuple[str, str]:
    app, _, path = ref.partition(":")
    return app, path


def _etype_from_path(path: str) -> str:
    head = path.split("/", 1)[0]
    return {"task": "task", "lesson": "lesson", "lessons": "lesson", "session": "session"}.get(head, "")


def collect_related(session_refs: list[str]) -> dict[str, dict]:
    """ref -> {etype, chars, order} from the session entries' edges and their
    resume_context / linked_entries."""
    found: dict[str, dict] = {}
    order = 0

    def add(ref, etype="", chars=None, hint=""):
        nonlocal order
        if not isinstance(ref, str) or ":" not in ref or ref in session_refs:
            return
        ref = ref.strip()
        cur = found.setdefault(ref, {"etype": "", "chars": None, "order": order, "hint": ""})
        order += 1
        cur["etype"] = cur["etype"] or etype
        cur["chars"] = cur["chars"] if cur["chars"] is not None else chars
        cur["hint"] = cur["hint"] or hint

    for sref in reversed(session_refs):  # newest pass first: its refs are the current ones
        app, path = _split(sref)
        try:
            e = A._kcli("get_entry", {"application": app, "path": path, "entity_type": "session",
                                      "include_relationships": True})
        except Exception as exc:  # noqa: BLE001
            A.log(f"bundle: {sref} unreadable: {exc}")
            continue
        content = e.get("content") or {}
        rc = content.get("resume_context") or {}
        if isinstance(rc, dict):
            for cat, items in rc.items():
                for it in items or []:
                    p = it.get("path") if isinstance(it, dict) else it
                    add(p, hint=cat)
        for le in content.get("linked_entries") or []:
            add(le if isinstance(le, str) else (le or {}).get("path"))
        for rel in e.get("relationships") or []:
            add(f"{rel.get('application')}:{rel.get('path')}", rel.get("entity_type") or "",
                size_chars(rel.get("context_size")) if rel.get("context_size") else None)
    return found


def _fill_meta(found: dict[str, dict]) -> None:
    """Entity type and size for refs the edges did not describe; status for tasks."""
    need = [r for r, v in found.items() if not v["etype"] or v["chars"] is None]
    for i in range(0, len(need), 40):
        batch = need[i:i + 40]
        try:
            res = A._kcli("get_entries", {"entries": [
                {"application": _split(r)[0], "path": _split(r)[1], "summary": True} for r in batch],
                "include_relationships": False})
        except Exception as exc:  # noqa: BLE001
            A.log(f"bundle: meta lookup failed: {exc}")
            continue
        for r, ent in zip(batch, res.get("entries") or []):
            if not isinstance(ent, dict) or ent.get("error"):
                found[r]["missing"] = True
                continue
            found[r]["etype"] = found[r]["etype"] or ent.get("entity_type") or ""
            if found[r]["chars"] is None:
                found[r]["chars"] = size_chars(ent.get("context_size"))
    tasks = [r for r, v in found.items() if (v["etype"] or _etype_from_path(_split(r)[1])) == "task"
             and not v.get("missing")]
    for i in range(0, len(tasks), 40):
        batch = tasks[i:i + 40]
        try:
            res = A._kcli("get_entries", {"entries": [
                {"application": _split(r)[0], "path": _split(r)[1], "entity_type": "task",
                 "sections": ["status"]} for r in batch], "include_relationships": False})
        except Exception as exc:  # noqa: BLE001
            A.log(f"bundle: task status lookup failed: {exc}")
            continue
        for r, ent in zip(batch, res.get("entries") or []):
            if isinstance(ent, dict):
                found[r]["status"] = str((ent.get("content") or {}).get("status") or "")


def classify(ref: str, meta: dict) -> str | None:
    """Bundle group, or None to leave the ref out (a closed task, a dead ref)."""
    if meta.get("missing"):
        return None
    etype = meta.get("etype") or _etype_from_path(_split(ref)[1])
    if etype == "task" or meta.get("hint") == "open_tasks":
        return None if meta.get("status") in OPEN_TASK_DONE else "open_task"
    if etype == "lesson" or meta.get("hint") == "lessons":
        return "lesson"
    return "rest"


def pack(summary: list[Ref], related: list[Ref], budget: int) -> tuple[list[Ref], list[Ref]]:
    """Strict priority fill: the newest summary always loads; after the first ref that
    does not fit, everything else is path-only (priority is kept, never reshuffled)."""
    ordered = sorted(summary, key=lambda r: 0) + sorted(
        related, key=lambda r: GROUPS.index(r.group))
    load, rest, used, spilled = [], [], 0, False
    for i, r in enumerate(ordered):
        must = r.group == "summary" and i == len(summary) - 1 and not load
        if not spilled and (used + r.tokens <= budget or must):
            load.append(r)
            used += r.tokens
        else:
            spilled = True
            rest.append(r)
    return load, rest


def build_bundle(sid: str, budget: int, session_refs: list[tuple[str, str]] | None = None) -> dict:
    """{'load': [Ref], 'paths': [Ref], 'tokens': int}. session_refs: [(app:path, wm)]."""
    if session_refs is None:
        session_refs = A.existing_summaries(sid)
    srefs = [r for r, _ in session_refs]
    summary = []
    if srefs:
        sizes = {}
        try:
            res = A._kcli("get_entries", {"entries": [
                {"application": _split(r)[0], "path": _split(r)[1], "entity_type": "session",
                 "summary": True} for r in srefs], "include_relationships": False})
            for r, ent in zip(srefs, res.get("entries") or []):
                if isinstance(ent, dict):
                    sizes[r] = size_chars(ent.get("context_size"))
        except Exception as exc:  # noqa: BLE001
            A.log(f"bundle: session sizes unavailable: {exc}")
        summary = [Ref(r, "summary", tokens(sizes.get(r, 4000))) for r in srefs]
    found = collect_related(srefs)
    _fill_meta(found)
    related = []
    for ref, meta in sorted(found.items(), key=lambda kv: kv[1]["order"]):
        g = classify(ref, meta)
        if g:
            related.append(Ref(ref, g, tokens(meta.get("chars") or 4000)))
    load, rest = pack(summary, related, budget)
    return {"load": load, "paths": rest, "tokens": sum(r.tokens for r in load)}


HOOK_MAX_CHARS = 9000  # SessionStart hook output is capped at 10,000 characters


def hook_context(sid: str, budget: int = 80000, max_chars: int = HOOK_MAX_CHARS,
                 bundle: dict | None = None) -> str:
    """Text for a SessionStart(compact) hook: the ref list and a /know directive,
    never more than max_chars (the hook caps at 10K; anything longer is shown as a
    file path only). Refs that do not fit the character cap move to the path-only
    list, then are dropped with a count."""
    if bundle is None:
        bundle = build_bundle(sid, budget)
    head = (f"CHECKPOINT REHYDRATION for session {sid} (csd checkpoint). This session was "
            f"compacted; its kmcp record and related entries are below.\n"
            f"Run now: /know <the LOAD refs> (load only those; do not hydrate related).\n")
    load = [f"LOAD {r.group} ~{r.tokens} tok: {r.ref}" for r in bundle["load"]]
    paths = [f"PATH-ONLY {r.group} (do not load; fetch only if needed): {r.ref}"
             for r in bundle["paths"]]
    out, dropped = head, 0
    for ln in load + paths:
        if len(out) + len(ln) + 1 > max_chars - 80:
            dropped += 1
            continue
        out += ln + "\n"
    if dropped:
        out += f"(+{dropped} more related refs omitted for length)\n"
    return out[:max_chars]


def know_line(bundle: dict) -> str:
    """The one line typed after /compact (no newline: Enter would submit early)."""
    refs = " ".join(r.ref for r in bundle["load"])
    line = f"/know {refs}"
    if bundle["paths"]:
        line += (" -- checkpoint rehydration: load ONLY the refs above. Also related, "
                 "DO NOT LOAD; fetch only if needed: " + ", ".join(r.ref for r in bundle["paths"]))
    return line


# --- 4. inject -------------------------------------------------------------------------

def capture(pane: str) -> str:
    r = subprocess.run([TMUX, "capture-pane", "-p", "-t", pane], capture_output=True,
                       text=True, timeout=10)
    return r.stdout if r.returncode == 0 else ""


def prompt_empty(screen: str) -> bool:
    """True only for Claude Code's input box with nothing in it: a rule line, ONE
    prompt line holding only the prompt glyph, a rule line. A draft (one line or
    many), a dialog, a menu or anything unrecognised is False: never type into it."""
    lines = [ln.rstrip() for ln in screen.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    idx = [i for i, ln in enumerate(lines) if ln.lstrip().startswith(PROMPT_CHARS)]
    if not idx:
        return False
    i = idx[-1]
    if i == 0 or i + 1 >= len(lines):
        return False
    if not (RULE_RE.match(lines[i - 1]) and RULE_RE.match(lines[i + 1])):
        return False
    body = lines[i].lstrip()[1:].replace(" ", " ").strip()
    return body == ""


def safe_to_type(lv: Live) -> tuple[bool, str]:
    pane = pane_of(lv.tmux)
    if not pane:
        return False, "not in tmux"
    st = registry_status(lv.pid)
    if st != "idle":
        return False, f"status {st or '?'}"
    if not prompt_empty(capture(pane)):
        return False, "prompt not empty (a draft, a dialog or an unrecognised screen)"
    return True, "idle, prompt empty"


def send_line(pane: str, text: str) -> None:
    subprocess.run([TMUX, "send-keys", "-t", pane, "-l", text], check=True, timeout=10)
    time.sleep(0.3)
    subprocess.run([TMUX, "send-keys", "-t", pane, "Enter"], check=True, timeout=10)


def compact_seen(path: Path, offset: int) -> bool:
    try:
        with path.open("rb") as fh:
            fh.seek(offset)
            tail = fh.read()
    except OSError:
        return False
    for raw in tail.splitlines():
        if b"compact_boundary" not in raw:
            continue
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        if rec.get("type") == "system" and rec.get("subtype") == "compact_boundary":
            return True
    return False


def log_injection(rec: dict) -> None:
    f = cp_dir() / "injections.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a") as fh:
        fh.write(json.dumps({"ts": A.now_utc().isoformat(), **rec}) + "\n")


def inject_all(ready: list[tuple[Cand, dict]], timeout_s: int) -> None:
    """Send /compact to each ready pane, wait for them together, then /know."""
    pending = []
    for c, bundle in ready:
        lv, pane = c.live, pane_of(c.live.tmux)
        ok, why = safe_to_type(lv)
        if not ok:
            A.log(f"checkpoint {lv.sid}: not typed ({why}); retry next cycle")
            log_injection({"session_id": lv.sid, "pane": pane, "action": "skipped", "why": why})
            continue
        offset = c.job.path.stat().st_size
        send_line(pane, "/compact")
        A.log(f"checkpoint {lv.sid}: /compact sent to {pane}")
        log_injection({"session_id": lv.sid, "pane": pane, "action": "compact"})
        pending.append((c, bundle, pane, offset, time.time()))
    while pending:
        time.sleep(5)
        still = []
        for c, bundle, pane, offset, t0 in pending:
            lv = c.live
            if compact_seen(c.job.path, offset) and registry_status(lv.pid) == "idle" \
                    and prompt_empty(capture(pane)):
                line = know_line(bundle)
                send_line(pane, line)
                A.log(f"checkpoint {lv.sid}: /know sent to {pane}: {len(bundle['load'])} refs "
                      f"~{bundle['tokens']} tok, {len(bundle['paths'])} path-only")
                log_injection({"session_id": lv.sid, "pane": pane, "action": "know",
                               "refs": [r.ref for r in bundle["load"]],
                               "path_only": [r.ref for r in bundle["paths"]],
                               "token_estimate": bundle["tokens"]})
            elif time.time() - t0 > timeout_s:
                A.log(f"checkpoint {lv.sid}: compact not confirmed in {timeout_s}s; /know not sent")
                log_injection({"session_id": lv.sid, "pane": pane, "action": "compact-timeout"})
            else:
                still.append((c, bundle, pane, offset, t0))
        pending = still


# --- the cycle -------------------------------------------------------------------------

def worker_cfg(cfg):
    from types import SimpleNamespace
    d = dict(vars(cfg))
    d.update(model=cfg.checkpoint_model, any_entrypoint=True)
    return SimpleNamespace(**d)


def describe(c: Cand, bundle: dict | None, inject_note: str) -> list[str]:
    lv = c.live
    out = [f"- {lv.sid}  pid {lv.pid}  {lv.entrypoint or '?'}  status {lv.status or '?'}  "
           f"tmux {lv.tmux or '-'}  {c.reason}  ({c.job.path.parent.name})"]
    if bundle is not None:
        out.append(f"    bundle: {len(bundle['load'])} refs ~{bundle['tokens']} tok loaded, "
                   f"{len(bundle['paths'])} path-only")
        for r in bundle["load"]:
            out.append(f"      load  {r.group:9} ~{r.tokens:>6} tok  {r.ref}")
        for r in bundle["paths"]:
            out.append(f"      path  {r.group:9} ~{r.tokens:>6} tok  {r.ref}")
    out.append(f"    inject: {inject_note}")
    return out


def run(cfg, dry_run: bool = False, exclude_pids: set[int] | None = None) -> int:
    for d in (cp_dir(), cp_dir() / "off", cp_dir() / "noinject"):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    if globally_disabled():
        A.log("checkpoint: globally disabled")
        return 0
    wcfg = worker_cfg(cfg)
    if dry_run:
        A.STATE_FLAGS["dry"] = True
    due, notes = candidates(wcfg, exclude_pids=exclude_pids)
    A.log(f"checkpoint: {len(due)} due of {len(due) + len(notes)} live, max {cfg.checkpoint_max}, "
          f"model {cfg.checkpoint_model}, budget {cfg.checkpoint_budget_tokens} tok"
          + (" (DRY RUN)" if dry_run else ""))
    for n in notes:
        print(f"  skip {n}", flush=True)
    inject_off = inject_globally_disabled()
    ready = []
    for c in due[:cfg.checkpoint_max]:
        sid = c.live.sid
        tmux_ok = bool(pane_of(c.live.tmux))
        if dry_run:
            job = A.reconcile_with_kmcp(wcfg, c.job)
            if job is None:
                print(f"- {sid}: already captured in kmcp past its last activity; nothing due")
                continue
            c = c._replace(job=job, reason="pass 1" if job.n == 1 else f"pass {job.n} since {job.since}")
            try:
                bundle = build_bundle(sid, cfg.checkpoint_budget_tokens)
            except Exception as exc:  # noqa: BLE001
                bundle = None
                print(f"    bundle unavailable: {exc}")
            typed = ("'/compact', then: " + (know_line(bundle) if bundle else "?")
                     + " [bundle rebuilt after the new pass is written]")
            if not tmux_ok:
                note = "never (not in tmux: summarize only)"
            else:
                ok, why = safe_to_type(c.live)
                gate = ("OFF (inject.enabled absent or noinject/<sid>): nothing typed; if enabled, "
                        if inject_off or session_noinject(sid) else "")
                note = (f"{gate}{'would type now' if ok else 'would wait'} ({why}) after the "
                        f"stamp is confirmed: {typed}")
            if bundle is not None:
                note += f"\n    hook text (SessionStart compact): {len(hook_context(sid, bundle=bundle))} chars"
            print("\n".join(describe(c, bundle, note)), flush=True)
            continue
        t_start = A.now_utc()
        keep_going, ran = A.summarize(wcfg, c.job)
        rec = last_ok(sid) or {}
        fresh = (ran and rec.get("worker_session") and rec.get("note") != "precheck"
                 and (A.parse_ts(rec.get("ts")) or t_start) >= t_start)
        ref = A._ref(rec) if fresh and rec.get("status") == "ok" else None
        if not fresh:
            A.log(f"checkpoint {sid}: no worker pass this cycle (already captured in kmcp or "
                  f"skipped); no compact")
        elif not ref:
            A.log(f"checkpoint {sid}: no new session entry ({rec.get('status')} {rec.get('result')}); no compact")
        elif not ensure_stamp(sid, int(rec.get("pass") or c.job.n), ref):
            A.log(f"checkpoint {sid}: stamp NOT confirmed in summary_passes; STOP (no compact)")
        elif tmux_ok and not inject_off and not session_noinject(sid):
            ready.append((c, build_bundle(sid, cfg.checkpoint_budget_tokens)))
        else:
            A.log(f"checkpoint {sid}: stamped {ref}; summarize only "
                  f"({'not in tmux' if not tmux_ok else 'injection off'})")
        if not keep_going:
            break
    if ready:
        inject_all(ready, cfg.compact_timeout_s)
    if not dry_run:
        (cp_dir() / "last_run").write_text(A.now_utc().isoformat() + "\n")
    return 0


def due_now(interval_min: int) -> bool:
    f = cp_dir() / "last_run"
    try:
        last = A.parse_ts(f.read_text().strip())
    except OSError:
        return True
    if last is None:
        return True
    # 5 min slack so an hourly :41 launchd tick lands every second run
    return (A.now_utc() - last) >= dt.timedelta(minutes=interval_min - 5)


def scheduled(cfg) -> int:
    """Called by the hourly launchd run after its own work, under its lock."""
    if globally_disabled() or not due_now(cfg.checkpoint_interval_min):
        return 0
    return run(cfg)
