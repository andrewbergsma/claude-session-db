#!/usr/bin/env python3
"""claude-session-db autosummary: summarize finished Claude Code sessions off-session.

Stopgap (2026-11-26) so the owner never has to type /session-summary. Runs under
launchd (com.claude-session-db.autosummary). Per run:

  1. Find candidate main transcripts in ~/.claude/projects/*/<uuid>.jsonl:
     interactive (entrypoint "cli"), idle >= MIN_IDLE, last activity after SINCE,
     not open in a live process (~/.claude/sessions/<pid>.json), at least
     MIN_PROMPTS real user prompts, and not already in the local ledger.
     A session already summarized is a candidate again (continuation pass) once
     it has MIN_DELTA_PROMPTS real prompts after its watermark, or a substantive
     agent-driven tail (tail_skip_reason, floor MIN_DELTA_RECORDS records).
  2. For up to MAX_PER_RUN of them (oldest first): render `csd digest --cr` to a
     file (`--since <watermark>` for a continuation), then run ONE headless
     `claude -p` as the /session-summary worker over that file. Pass N > 1 files a
     `Session (cont. N)` entry tagged delta-capture (skill/session-summary W2).
  3. Append the outcome to the ledger (JSONL). The ledger, not the csd archive,
     is the source of truth for "already done": the archive's mark-summarized
     stamp is best-effort while its ingest is stalled. Each ok record carries
     `pass` and `watermark` (the last transcript timestamp the pass covered); a
     kmcp session entry for the same session_id (a hand-run pass) moves the
     watermark to its ended_at.

DB-free: needs only the transcripts, csd digest (reads JSONL) and claude.
Docs: claude_session_db:reference/autosummary (kmcp). Installed copy: ~/.local/libexec/claude-session-db-autosummary (see launchd/claude-session-db-autosummary.wrapper).
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

from claude_session_db.session_mgmt import classify_delta, load_jsonl, tail_skip_reason
from claude_session_db.summarize import MIN_DELTA_RECORDS

HOME = Path.home()
PROJECTS = HOME / ".claude" / "projects"
LIVE_DIR = HOME / ".claude" / "sessions"
STATE = HOME / ".local" / "state" / "claude-session-db" / "autosummary"
WORK = STATE / "work"  # claude -p cwd; its own transcripts land in a project dir we skip
DIGESTS = STATE / "digests"
RUNS = STATE / "runs"
LEDGER = STATE / "ledger.jsonl"
LOCK = STATE / "run.lock"
CLAIMS = STATE / "claims"          # per-session flock: shared by every path that runs a worker
DRAIN_LOCK = STATE / "drain.lock"  # one backlog drain at a time
REHYDRATED = HOME / ".local" / "state" / "claude-session-db" / "rehydrated"  # csd rehydrate output
CSD = "/Users/andrew/GitHub/claude-session-db/.venv/bin/csd"
CLAUDE = str(HOME / ".local" / "bin" / "claude")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
WATERMARK_SLACK_S = 1  # same slack as session_digest --since
# app:path of a session entry. Older entries live at non-session/ paths
# (infrastructure:2026-09-23/x, bc_corp:clients/<c>/session/<d>/x); any app:path counts.
REF_RE = re.compile(r"^[a-z0-9_]+:[A-Za-z0-9_][^\s:]*$")
SKIP_PROJECT_DIRS = {str(WORK).replace("/", "-").replace(".", "-")}

DEFAULTS = dict(
    min_idle_min=120,
    since="2026-11-25T00:00:00Z",
    max_per_run=3,
    min_prompts=2,
    min_delta_prompts=1,
    min_delta_records=MIN_DELTA_RECORDS,  # floor for a tail with no new prompt
    model="sonnet",
    mode="capture",
    timeout_s=1500,
    max_attempts=2,
)

FULL_PROMPT = """SESSION-SUMMARY WORKER — you are the worker for /session-summary. Do not invoke that skill. You run unattended under launchd (com.claude-session-db.autosummary): no human will answer, so never ask a question; decide and report.
0. Load the kmcp tools with ToolSearch (query "select:mcp__claude_ai_kmcp__search,mcp__claude_ai_kmcp__get_entry,mcp__claude_ai_kmcp__get_entries,mcp__claude_ai_kmcp__get_entity_schema,mcp__claude_ai_kmcp__import_entries,mcp__claude_ai_kmcp__create_entry,mcp__claude_ai_kmcp__create_relationship,mcp__claude_ai_kmcp__update_entry,mcp__claude_ai_kmcp__patch_content"); ToolSearch waits for a connecting server. If they cannot be loaded, write nothing and reply only: RESULT: no-kmcp | stamp: skipped
   Then check for a duplicate: search kmcp (query "{sid}", entity_types ["session"]). If any hit's content.session_id equals {sid} exactly (get_entry to confirm), write nothing and reply only: RESULT: duplicate <app:path> | stamp: skipped
1. Load the procedure and follow it: claudecode:reference/session-summary/worker whole, then claudecode:reference/session-summary/full-flow (get_entry, or fetch with both refs in one call).
2. The conversation is ONLY the file {digest}. Read it. Do NOT open the raw transcript and do NOT run plain `csd digest`. Expand a stub only when it is load-bearing:
   {csd} digest {sid} --row <row-id>
   For any csd DB command (mark-summarized, query), first run in the same Bash call: set -a; source ~/.config/claude-session-db/env; set +a; unset DATABASE_URL
3. session_id = {sid}, character-for-character (it is also the digest header). Never your own id.
4. Trigger: uuid. {pass_line}. Degraded note: mark-summarized ingests a not-yet-archived session itself; if it still fails, report it and do not retry. Overrides: none. Stamp with --kind full. project_path: {project_path}.
5. Return only the Step 9 report, and end it with exactly one line:
   RESULT: <session entry app:path | events-only | none> | stamp: <ok|failed|skipped>
"""


CAPTURE_PROMPT = """SESSION CAPTURE WORKER (csd autosummary, capture mode). You run unattended: never ask a question; decide and report. Your one job is to file a faithful record of ONE finished Claude Code session in kmcp. Out of scope here (a later pass owns them): searching for owner entries to patch, writing lessons, creating tasks, editing any existing entry. Keep it to about 5 turns.
1. In ONE turn: ToolSearch (query "select:mcp__claude_ai_kmcp__get_entity_schema,mcp__claude_ai_kmcp__import_entries,mcp__claude_ai_kmcp__list_entries") and Read the digest file {digest} in full (it is the whole conversation: user prompts and assistant narration verbatim; tool calls are one-line stubs; KMCP READ/WRITE lines are references). ToolSearch waits for a connecting server; if the kmcp tools still cannot be loaded, write nothing and reply only: RESULT: no-kmcp | stamp: skipped
2. In ONE turn: get_entity_schema for "session" and for "event" (two parallel calls). Compose to the live schema, never from memory.
3. Pick the application: the kmcp app the session's work belongs to (from cwd {project_path} and the content; e.g. controltech, controltech_code, infrastructure, claudecode, knowledge_mcp, p6_eppm, ai_services, elford). If several, the primary one.
4. Write everything in ONE import_entries call (dry_run first only if unsure; on_conflict "fail"), YAML with every scalar quoted:
   - ONE session entry at session/<start YYYY-MM-DD>/<kebab-topic>, title "Session: <specific title>", tags [topical..., "auto-summary", "capture-only"]. content: summary (2-5 sentences, specific: what was asked, what was done, what state it ended in), session_id "{sid}" (exactly), project_path, started_at/ended_at from the digest span line, errors_encountered [{{error, resolution}}] (real stumbles only, may be empty), follow_up (every open item, unanswered owner question and unconfirmed result, one line each; mark owner decisions "OWNER:"), tools_used, linked_entries (app:path refs the session READ for understanding, from KMCP READ lines), resume_context (object of categorized {{path, relevance}} lists: implementation/supporting/open_tasks; only paths that appear in the digest).
   - One event per concrete state change or owner decision that the digest shows actually happened (merged PR, deploy, config change, kmcp entry written, decision): event/<YYYY-MM-DD>/<kebab-slug> in the same app, with summary, event_type (schema enum), details, actor "claude-code", occurred_at, scope (array). Skip events for pure Q&A. Before writing events, list_entries(application=<same app>, entity_type="event", path_prefix="event/<date>") once per date (NO trailing slash: a trailing slash returns 0 results) and skip any event the session itself already filed (its KMCP WRITE lines show them).
   - relationships on each event document: see_also to the session path.
   Never invent facts: if something is only in an unexpanded stub, say so in the summary or leave it out.
5. Stamp (best effort): one Bash call: set -a; source ~/.config/claude-session-db/env; set +a; unset DATABASE_URL; {csd} mark-summarized {sid} --app <app> --path <session path> --pass 1 --kind capture-only. If it fails, do not retry.
Reply with at most 5 lines, the last exactly: RESULT: <app:session path | none> | stamp: <ok|failed|skipped>
"""


DELTA_PROMPT = """SESSION CAPTURE WORKER, CONTINUATION PASS {n} (csd autosummary, capture mode). You run unattended: never ask a question; decide and report. ONE Claude Code session was already captured up to {since} (latest earlier pass: {prior}); more work followed (a new prompt, or background-task and agent results). Your one job is to file a faithful record of ONLY the work after {since}. Out of scope here (a later pass owns them): searching for owner entries to patch, writing lessons, creating tasks, editing any existing entry. Keep it to about 5 turns.
1. In ONE turn: ToolSearch (query "select:mcp__claude_ai_kmcp__search,mcp__claude_ai_kmcp__get_entity_schema,mcp__claude_ai_kmcp__import_entries,mcp__claude_ai_kmcp__list_entries") and Read the digest file {digest} in full. It holds ONLY the records after {since}; its "delta span:" line is the window. User prompts and assistant narration are verbatim, tool calls are one-line stubs, KMCP READ/WRITE lines are references. ToolSearch waits for a connecting server; if the kmcp tools still cannot be loaded, write nothing and reply only: RESULT: no-kmcp | stamp: skipped
2. In ONE turn: get_entity_schema for "session" and for "event", and search kmcp (query "{sid}", entity_types ["session"], detail "full"). If a session entry other than {prior} has content.session_id exactly "{sid}" and an ended_at after the window start, a later pass already exists: write nothing and reply only: RESULT: duplicate <app:path> | stamp: skipped
3. If the window holds no substantive work (only acknowledgements, a closing remark, a question answered with nothing done or decided), write nothing and reply only: RESULT: none | stamp: skipped
4. Application: the app of {prior}, unless the window's work clearly belongs to another kmcp app (cwd {project_path}).
5. Write everything in ONE import_entries call (dry_run first only if unsure; on_conflict "fail"), YAML with every scalar quoted:
   - ONE session entry at session/<window END YYYY-MM-DD>/<kebab-topic of the new work> (never {prior}'s path), title "Session (cont. {n}): <specific title of the new work>", tags [topical..., "auto-summary", "capture-only", "delta-capture"]. content: summary (2-5 sentences about the window only; name {prior} as the earlier pass), session_id "{sid}" (exactly), project_path, started_at/ended_at from the digest's delta span line (the window, not the whole session), errors_encountered [{{error, resolution}}] (real stumbles in the window, may be empty), follow_up (every open item, unanswered owner question and unconfirmed result, one line each; mark owner decisions "OWNER:"), tools_used, linked_entries ("{prior}" plus app:path refs READ in the window), resume_context (object of categorized {{path, relevance}} lists: implementation/supporting/open_tasks; only paths in the digest). No session-wide metrics.
   - relationships on the session document: see_also to {prior}, description "continues {prior}, pass {n} of this session" (skip it if the prior is "unknown").
   - One event per concrete state change or owner decision that the window shows actually happened (merged PR, deploy, config change, kmcp entry written, decision): event/<YYYY-MM-DD>/<kebab-slug> in the same app, with summary, event_type (schema enum), details, actor "claude-code", occurred_at, scope (array), relationships see_also to the new session path. Skip events for pure Q&A. Before writing events, list_entries(application=<same app>, entity_type="event", path_prefix="event/<date>") once per date (NO trailing slash: a trailing slash returns 0 results) and skip any event already filed (the window's KMCP WRITE lines show them).
   Never invent facts: if something is only in an unexpanded stub, say so in the summary or leave it out.
6. Stamp (best effort): one Bash call: set -a; source ~/.config/claude-session-db/env; set +a; unset DATABASE_URL; {csd} mark-summarized {sid} --app <app> --path <session path> --pass {n} --kind capture-only. If it fails, do not retry.
Reply with at most 5 lines, the last exactly: RESULT: <app:session path | duplicate app:path | none> | stamp: <ok|failed|skipped>
"""


# The claude.ai connector registers as mcp__claude_ai_kmcp-personal__* here, not
# mcp__claude_ai_kmcp__*; a worker told the wrong prefix sometimes gives up (RESULT: no-kmcp).
# Every prompt's ToolSearch select list is expanded to both prefixes plus a keyword fallback.
KMCP_PREFIXES = ("mcp__claude_ai_kmcp-personal__", "mcp__claude_ai_kmcp__")
_SELECT_RE = re.compile(r'ToolSearch \(query "select:((?:mcp__claude_ai_kmcp__\w+,?)+)"\)')
# no_kmcp: set when a run stopped on repeated no-kmcp; main/on_close then exit nonzero.
# no_kmcp_streak: consecutive no-kmcp replies this run. One is retried per session (the
# next session runs; the ledger row is status "no-kmcp", which does not count against
# --max-attempts); NO_KMCP_STOP_AFTER in a row stops the run (the connector is down).
# dry: a dry run writes nothing, the ledger included.
STATE_FLAGS = {"no_kmcp": False, "no_kmcp_streak": 0, "dry": False}
_MUTEX = threading.Lock()  # ledger appends and STATE_FLAGS under --drain --jobs N
NO_KMCP_EXIT = 3
NO_KMCP_STOP_AFTER = 2
# After such a stop, scheduled ticks start no worker for this long (each failed one
# is billed). on-close runs are unaffected: they carry the closing session's env.
KMCP_BACKOFF = dt.timedelta(hours=1)
# The user-scope `knowledge` server's verbs, for hosts without the claude.ai connector.
KNOWLEDGE_TOOLS = tuple("mcp__knowledge__" + v for v in
                        ("fetch", "search", "list", "create", "update", "get_schema"))
ENV_FILE = HOME / ".config" / "claude-session-db" / "env"


def _expand_select(m: "re.Match") -> str:
    names = [n.removeprefix("mcp__claude_ai_kmcp__") for n in m.group(1).split(",") if n]
    sel = ",".join(pfx + n for pfx in KMCP_PREFIXES for n in names)
    sel += "," + ",".join(KNOWLEDGE_TOOLS)
    return (f'ToolSearch (query "select:{sel}"; the connector may be named kmcp-personal or kmcp, '
            f'and a name that does not exist is ignored; if none load, retry once with query "kmcp")')


def kmcp_prompt(text: str) -> str:
    return _SELECT_RE.sub(_expand_select, text)


def start_kmcp_backoff() -> None:
    (STATE / "no_kmcp_until").write_text((now_utc() + KMCP_BACKOFF).isoformat() + "\n")


def kmcp_backoff_active() -> bool:
    try:
        until = parse_ts((STATE / "no_kmcp_until").read_text().strip())
    except OSError:
        return False
    return until is not None and now_utc() < until


def back_off_if_no_kmcp() -> None:
    """When the run's last worker could not reach kmcp (one is enough: a tick may
    have only one candidate)."""
    if STATE_FLAGS["no_kmcp_streak"]:
        start_kmcp_backoff()


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def log(msg: str) -> None:
    print(f"{now_utc().strftime('%Y-%m-%dT%H:%M:%SZ')} {msg}", flush=True)


def read_ledger() -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    if LEDGER.exists():
        for line in LEDGER.read_text().splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            out.setdefault(rec.get("session_id", ""), []).append(rec)
    return out


def append_ledger(rec: dict) -> None:
    if STATE_FLAGS.get("dry"):
        return
    rec = {"ts": now_utc().isoformat(), **rec}
    line = json.dumps(rec) + "\n"
    with _MUTEX:
        # one O_APPEND write per record: safe across threads and across processes
        fd = os.open(LEDGER, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)


class claim:
    """Per-session claim: a non-blocking flock on CLAIMS/<sid>.lock.

    Every worker path (hourly/600 s tick, on-close, checkpoint, post-compact, drain)
    goes through summarize(), which runs only while holding this claim and re-reads
    the ledger under it, so two processes or threads can never summarize the same
    session pass. Released by the OS if the holder dies."""

    def __init__(self, sid: str):
        self.sid, self.fh = sid, None

    def __enter__(self) -> bool:
        CLAIMS.mkdir(parents=True, exist_ok=True)
        self.fh = (CLAIMS / f"{self.sid}.lock").open("w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            self.fh.close()
            self.fh = None
            return False

    def __exit__(self, *exc) -> None:
        if self.fh is not None:
            fcntl.flock(self.fh, fcntl.LOCK_UN)
            self.fh.close()


def done_since_planned(sid: str, n: int) -> dict | None:
    """An ok ledger record covering pass >= n: another process finished it first."""
    for r in reversed(read_ledger().get(sid, [])):
        if r.get("status") == "ok" and _pass(r) >= n:
            return r
    return None


def live_session_ids() -> set[str]:
    ids: set[str] = set()
    for f in LIVE_DIR.glob("*.json"):
        try:
            pid = int(f.stem)
            os.kill(pid, 0)
        except (ValueError, ProcessLookupError):
            continue
        except PermissionError:
            pass
        try:
            ids.add(json.loads(f.read_text()).get("sessionId", ""))
        except (OSError, json.JSONDecodeError):
            continue
    return ids


def parse_ts(s) -> dt.datetime | None:
    if not s:
        return None
    try:
        t = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


# Bumped when the real-prompt rule changes: a "prompts=N" skip written under an older
# rule is re-evaluated once instead of being trusted (rule 2: list-content prompts,
# e.g. text + a pasted image, count; "[Request interrupted" markers do not).
PROMPT_RULE = 2


def is_real_prompt_text(c) -> bool:
    """A user record's content is a real prompt: string, or a list with text blocks
    (a prompt with an image is a list), not an injected <...> wrapper, not an interrupt."""
    if isinstance(c, list):
        c = "\n".join(b.get("text") or "" for b in c
                      if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(c, str):
        return False
    t = c.strip()
    return bool(t) and not t.startswith("<") and not t.startswith("[Request interrupted")


class Info(NamedTuple):
    interactive: bool
    prompts: int       # real user prompts in the whole transcript
    new_prompts: int   # real user prompts after `since` (== prompts when since is None)
    cwd: str
    last_ts: str       # LATEST timestamp in the transcript (the watermark a pass covers)


def inspect_transcript(path: Path, since: dt.datetime | None = None,
                       any_entrypoint: bool = False) -> Info:
    """One pass over the JSONL: interactivity, real prompt counts, cwd, last timestamp.

    any_entrypoint: count a non-cli session (Remote Control / Desktop, entrypoint
    sdk-cli) as interactive; the live checkpoint summarizes those too."""
    cutoff = since + dt.timedelta(seconds=WATERMARK_SLACK_S) if since else None
    interactive = False
    prompts = new_prompts = 0
    cwd = last_ts = ""
    last_dt: dt.datetime | None = None
    with path.open("rb") as fh:
        for raw in fh:
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            ep = rec.get("entrypoint")
            if ep == "cli" or (ep and any_entrypoint):
                interactive = True
            elif ep and ep != "cli" and not interactive and not any_entrypoint:
                # first entrypoint seen is not interactive (sdk-cli etc.)
                return Info(False, 0, 0, "", "")
            if not cwd and rec.get("cwd"):
                cwd = rec["cwd"]
            # The watermark is the MAX timestamp, not the last record's: a resumed or
            # rewound session can append records older than earlier ones (f857e895: the
            # file ends at 14:12 after a 14:35 prompt), and a last-record watermark then
            # sits before that prompt forever, re-running an empty pass every hour.
            rts = parse_ts(rec.get("timestamp"))
            if rts is not None and (last_dt is None or rts > last_dt):
                last_dt, last_ts = rts, rec["timestamp"]
            if rec.get("type") == "user" and not rec.get("isMeta") and not rec.get("isSidechain") \
                    and not rec.get("isCompactSummary") and not rec.get("isVisibleInTranscriptOnly"):
                # a compaction's summary record is not a prompt: counting it would make
                # every compact look like new work and re-trigger the checkpoint
                if is_real_prompt_text((rec.get("message") or {}).get("content")):
                    prompts += 1
                    ts = parse_ts(rec.get("timestamp"))
                    if cutoff is None or (ts is not None and ts > cutoff):
                        new_prompts += 1
    return Info(interactive, prompts, new_prompts, cwd, last_ts)


def pass_due(cfg, path: Path, since: dt.datetime, info: Info) -> bool:
    """Is there work past the watermark worth a continuation pass? A new typed
    prompt, or a substantive agent-driven tail (task notifications, background
    results, post-compaction work) by the same test `csd summary-scope` uses."""
    if info.new_prompts >= cfg.min_delta_prompts:
        return True
    floor = getattr(cfg, "min_delta_records", MIN_DELTA_RECORDS)
    return tail_skip_reason(classify_delta(load_jsonl(path), since), floor) is None


class Job(NamedTuple):
    sid: str
    path: Path
    cwd: str
    mtime: float
    n: int              # pass number; 1 = full session
    since: str | None   # watermark the window opens at (pass N > 1)
    prior: str | None   # app:path of the latest earlier pass, if known
    last_ts: str


def _pass(rec: dict) -> int:
    try:
        return int(rec.get("pass") or 1)
    except (TypeError, ValueError):
        return 1


def _ref(rec: dict) -> str | None:
    res = str(rec.get("result") or "").removeprefix("duplicate ").strip()
    return res if REF_RE.match(res) else None


def plan(cfg, sid: str, path: Path, recs: list[dict], via: str = "hourly") -> Job | None:
    """Decide what, if anything, this transcript needs: pass 1, a continuation, or nothing."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    anyep = bool(getattr(cfg, "any_entrypoint", False))
    oks = [r for r in recs if r.get("status") == "ok"]
    if not oks:
        skips = [r for r in recs if r.get("status") == "skip"]
        if any(r.get("reason") == "not-interactive" for r in skips):
            if not anyep:
                return None
            skips = [r for r in skips if r.get("reason") != "not-interactive"]
        if skips and mtime <= (skips[-1].get("mtime") or 0) + 1 \
                and (skips[-1].get("rule") or 1) >= PROMPT_RULE:
            return None  # too few prompts last time and nothing new since
        if sum(1 for r in recs if r.get("status") == "failed" and _pass(r) == 1) >= cfg.max_attempts:
            return None
        info = inspect_transcript(path, any_entrypoint=anyep)
        if not info.interactive or info.prompts < cfg.min_prompts:
            append_ledger({"session_id": sid, "status": "skip",
                           "reason": "not-interactive" if not info.interactive else f"prompts={info.prompts}",
                           "mtime": mtime, "via": via, "rule": PROMPT_RULE})
            return None
        return Job(sid, path, info.cwd, mtime, 1, None, None, info.last_ts)
    # Already summarized: a continuation is due only if the transcript gained work
    # past the watermark of its latest pass (pass_due).
    latest = max(oks, key=lambda r: (parse_ts(r.get("watermark") or r.get("ts")) or
                                     dt.datetime.min.replace(tzinfo=dt.timezone.utc)))
    since = latest.get("watermark") or latest.get("ts")
    since_dt = parse_ts(since)
    if since_dt is None or mtime <= since_dt.timestamp() + WATERMARK_SLACK_S:
        return None
    n = max(_pass(r) for r in oks) + 1
    if sum(1 for r in recs if r.get("status") == "failed" and _pass(r) == n) >= cfg.max_attempts:
        return None
    info = inspect_transcript(path, since_dt, any_entrypoint=anyep)
    if not info.interactive or not pass_due(cfg, path, since_dt, info):
        return None
    prior = next((_ref(r) for r in reversed(oks) if _ref(r)), None)
    return Job(sid, path, info.cwd, mtime, n, since, prior, info.last_ts)


def candidates(cfg, ledger) -> list[Job]:
    since = dt.datetime.fromisoformat(cfg.since.replace("Z", "+00:00")).timestamp()
    cutoff = time.time() - cfg.min_idle_min * 60
    live = live_session_ids()
    found = []
    for path in PROJECTS.glob("*/*.jsonl"):
        sid = path.stem
        if not UUID_RE.match(sid) or path.parent.name in SKIP_PROJECT_DIRS:
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < since or mtime > cutoff or sid in live:
            continue
        job = plan(cfg, sid, path, ledger.get(sid, []))
        if job:
            found.append(job)
    found.sort(key=lambda j: j.mtime)
    return found


KCLI = str(HOME / ".local" / "bin" / "knowledge-cli")


_KCLI_LOCK = threading.Lock()
KCLI_ATTEMPTS = 3


def _kcli(tool: str, args: dict):
    """One knowledge-cli call. Serialized in-process: concurrent knowledge-cli starts
    race on their own startup DDL (UniqueViolation on pg_type, seen with --drain
    --jobs 8); retried for the same race against another process (the 600 s tick)."""
    env = {**os.environ, "KNOWLEDGE_ALLOW_UNAUTH_LOCAL": "1"}  # local trusted read-only lookups
    err = ""
    for attempt in range(KCLI_ATTEMPTS):
        with _KCLI_LOCK:
            r = subprocess.run([KCLI, "call", tool, json.dumps(args)], capture_output=True,
                               text=True, timeout=60, env=env)
        if r.returncode == 0:
            return json.loads(r.stdout)
        err = (r.stderr or r.stdout)[-300:]
        time.sleep(1 + attempt * 2)
    raise RuntimeError(err)


def existing_summaries(sid: str) -> list[tuple[str, str]]:
    """Cheap pre-check (no model): kmcp session entries whose session_id is exactly sid.

    Returns [(app:path, watermark)], watermark = the entry's ended_at (else its
    updated_at), oldest first. Raises if kmcp is unreachable (caller then lets the
    worker do the check itself)."""
    hits = _kcli("search", {"query": sid, "entity_types": ["session"], "detail": "minimal", "limit": 10})
    out = []
    for h in hits.get("results", []):
        e = _kcli("get_entry", {"application": h["application"], "path": h["path"],
                                "entity_type": "session", "sections": ["session_id", "ended_at"],
                                "include_relationships": False})
        content = e.get("content") or {}
        if str(content.get("session_id") or "").strip() != sid:
            continue
        wm = content.get("ended_at") or e.get("updated_at") or ""
        if parse_ts(wm):
            out.append((f"{h['application']}:{h['path']}", str(wm)))
    out.sort(key=lambda x: parse_ts(x[1]))
    return out


def reconcile_with_kmcp(cfg, job: Job) -> Job | None:
    """Fold passes written outside this job (a hand-run /session-summary) into the plan.

    A kmcp entry for this session that ends after the job's window start is recorded as
    an ok pass and moves the watermark; returns the job still due, or None."""
    try:
        found = existing_summaries(job.sid)
    except Exception as exc:  # kmcp down or CLI drift: the worker does its own check
        log(f"precheck unavailable for {job.sid}: {exc}")
        return job
    start = parse_ts(job.since)
    known = {_ref(r) for r in read_ledger().get(job.sid, []) if r.get("status") == "ok"}
    later = [(ref, wm) for ref, wm in found
             if ref not in known and (start is None or parse_ts(wm) > start)]
    if not later:
        return job
    ref, wm = later[-1]
    n_done = max(job.n - 1 + len(later), len(found))
    append_ledger({"session_id": job.sid, "status": "ok", "result": f"duplicate {ref}",
                   "stamp": "skipped", "cost_usd": 0, "note": "precheck",
                   "pass": n_done, "watermark": wm})
    log(f"skip  {job.sid} pass {job.n} already in kmcp: {ref} (to {wm})")
    info = inspect_transcript(job.path, parse_ts(wm))
    if not pass_due(cfg, job.path, parse_ts(wm), info):
        return None
    log(f"      {job.sid} has {info.new_prompts} prompt(s) and more work after {wm}: "
        f"continuation pass {n_done + 1}")
    return job._replace(n=n_done + 1, since=wm, prior=ref, last_ts=info.last_ts, cwd=info.cwd or job.cwd)


def csd_db(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    """Run a csd DB subcommand with the archive env sourced in a child shell, so the
    DSN never passes through this process's output (the launchd env is bare)."""
    return subprocess.run(
        ["/bin/bash", "-c", 'set -a; . "$1"; set +a; unset DATABASE_URL; shift; exec "$@"',
         "csd-db", str(ENV_FILE), CSD, *args],
        capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def ingest_session(sid: str) -> bool:
    """Ingest the target before its worker runs: mark-summarized needs the session
    row, and the sweep's cold gate (6 h, never live) left most autosummary stamps
    failing with "not found in archive - ingest first" (28 of 129, 2026-12-01).
    Incremental `csd ingest --session`, never --force/--rebuild. Best effort."""
    try:
        r = csd_db(["ingest", "--session", sid, "-q"])
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"ingest {sid}: {type(exc).__name__}")
        return False
    if r.returncode != 0:
        log(f"ingest {sid}: exit {r.returncode}: {(r.stderr or r.stdout).strip()[-200:]}")
        return False
    return True


def pass_kind(cfg) -> str:
    """The kind of entry this job's own worker writes in cfg.mode."""
    return "capture-only" if cfg.mode == "capture" else "full"


def summarize(cfg, job: Job) -> tuple[bool, bool]:
    """Run one worker. Returns (keep_going, ran_worker); keep_going False on a usage limit
    or on NO_KMCP_STOP_AFTER consecutive no-kmcp replies."""
    with claim(job.sid) as held:
        if not held:
            log(f"skip  {job.sid}: claimed by another autosummary run")
            return True, False
        prior = done_since_planned(job.sid, job.n)
        if prior is not None:
            log(f"skip  {job.sid} pass {job.n}: already done ({prior.get('result')})")
            return True, False
        return _summarize_claimed(cfg, job)


def _summarize_claimed(cfg, job: Job) -> tuple[bool, bool]:
    job = reconcile_with_kmcp(cfg, job)
    if job is None:
        return True, False
    sid, path, cwd, n = job.sid, job.path, job.cwd, job.n
    if REHYDRATED not in path.parents:  # a rehydrated transcript is already archived
        ingest_session(sid)
    digest = DIGESTS / f"{sid}-p{n}.txt"
    cmd = [CSD, "digest", sid, "--cr", "--out", str(digest)]
    if n > 1:
        cmd[4:4] = ["--since", job.since]
    d = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if d.returncode != 0:
        append_ledger({"session_id": sid, "status": "failed", "stage": "digest", "pass": n,
                       "error": (d.stderr or d.stdout)[-400:]})
        return True, False
    accounting = (d.stderr.strip().splitlines() or [""])[-1]
    fmt = dict(sid=sid, digest=digest, csd=CSD, project_path=cwd or "unknown", n=n,
               since=job.since, prior=job.prior or "unknown")
    if cfg.mode == "capture":
        prompt = kmcp_prompt(CAPTURE_PROMPT if n == 1 else DELTA_PROMPT).format(**fmt)
    else:
        pass_line = "Pass 1: full" if n == 1 else f"Pass {n}: delta since {job.since}, prior {job.prior or 'unknown'}"
        prompt = kmcp_prompt(FULL_PROMPT).format(pass_line=pass_line, **fmt)
    (RUNS / f"{sid}-p{n}.prompt").write_text(prompt)
    log(f"start {sid} pass {n} ({path.parent.name}) {accounting}")
    append_ledger({"session_id": sid, "status": "started", "mtime": path.stat().st_mtime,
                   "accounting": accounting, "mode": cfg.mode, "model": cfg.model,
                   "pass": n, "since": job.since, "watermark": job.last_ts})
    t0 = time.time()
    try:
        r = subprocess.run(
            # --tools keeps ToolSearch so the claude.ai connectors stay deferred (naming
            # only Read,Bash loads every connector's schemas: 201K base context, measured
            # 2026-11-26); --disable-slash-commands drops the skills listing.
            [CLAUDE, "-p", prompt, "--model", cfg.model,
             "--permission-mode", "bypassPermissions",
             "--tools", "Read,Bash,ToolSearch", "--disable-slash-commands",
             "--output-format", "json"],
            cwd=WORK, capture_output=True, text=True, timeout=cfg.timeout_s,
            stdin=subprocess.DEVNULL, env={**os.environ, "CSD_AUTOSUMMARY": "1"},
        )
    except subprocess.TimeoutExpired:
        append_ledger({"session_id": sid, "status": "failed", "stage": "claude", "error": "timeout",
                       "pass": n, "secs": round(time.time() - t0)})
        return True, True
    (RUNS / f"{sid}-p{n}.json").write_text(r.stdout)
    (RUNS / f"{sid}-p{n}.err").write_text(r.stderr)
    secs = round(time.time() - t0)
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        out = {}
    text = out.get("result") or ""
    m = re.search(r"^RESULT:\s*(.+?)\s*\|\s*stamp:\s*(\S+)", text, re.M)
    rec = {"session_id": sid, "pass": n, "secs": secs, "exit": r.returncode,
           "cost_usd": out.get("total_cost_usd"), "turns": out.get("num_turns"),
           "worker_session": out.get("session_id")}
    no_kmcp = bool(m and m.group(1) == "no-kmcp")
    worker_ok = r.returncode == 0 and not out.get("is_error") and bool(m) and not no_kmcp
    # Only a failed run can be a limit: a good reply may itself mention "rate limit".
    limit_hit = not worker_ok and bool(re.search(
        r"usage limit|rate limit|spend limit|\b429\b|quota", text + r.stderr, re.I))
    if worker_ok:
        # "none" (nothing substantive in the window) is ok too: the watermark still advances.
        rec.update(status="ok", result=m.group(1), stamp=m.group(2), watermark=job.last_ts)
    elif no_kmcp:
        # The connector, not the session: retried next run, never counted against attempts.
        rec.update(status="no-kmcp", stage="claude", result="no-kmcp")
    else:
        rec.update(status="failed", stage="claude",
                   result=m.group(1) if m else None,
                   error=(text or r.stderr)[-400:])
    append_ledger(rec)
    log(f"done  {sid} pass {n} {rec['status']} {rec.get('result')} stamp={rec.get('stamp')} {secs}s cost={rec['cost_usd']}")
    if limit_hit:
        log(f"usage/rate limit reported by the worker for {sid}; stopping run")
    with _MUTEX:
        if no_kmcp:
            STATE_FLAGS["no_kmcp_streak"] += 1
            if STATE_FLAGS["no_kmcp_streak"] >= NO_KMCP_STOP_AFTER:
                log(f"kmcp tools unavailable to claude -p {NO_KMCP_STOP_AFTER} times in a row; stopping run")
                STATE_FLAGS["no_kmcp"] = True
                return False, True
            log(f"kmcp tools unavailable to claude -p for {sid}; retrying it next run, trying the next session")
            return (not limit_hit), True
        STATE_FLAGS["no_kmcp_streak"] = 0
    return (not limit_hit), True


# --- backlog drain ---------------------------------------------------------------

DRAIN_EXIT_STOPPED = 4
STAMP_FAIL_STOP_RATE = 0.05
STAMP_FAIL_MIN_SAMPLE = 10


def transcript_for(sid: str) -> tuple[Path | None, bool]:
    """(path, rehydrated): the on-disk JSONL, else one rebuilt from the archive."""
    paths = [p for p in PROJECTS.glob(f"*/{sid}.jsonl") if p.parent.name not in SKIP_PROJECT_DIRS]
    if paths:
        return paths[0], False
    cached = REHYDRATED / f"{sid}.jsonl"
    if cached.exists():
        return cached, True
    try:
        r = csd_db(["rehydrate", sid], timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f"rehydrate {sid}: {type(exc).__name__}")
        return None, False
    if r.returncode != 0:
        log(f"rehydrate {sid}: exit {r.returncode}: {(r.stderr or r.stdout).strip()[-200:]}")
        return None, False
    return (cached if cached.exists() else None), True


def covered_by(cfg, path: Path, recs: list[dict]) -> tuple[int, str] | None:
    """(pass, app:path) of the latest ok pass when it covers the transcript to its end
    (nothing due after its watermark); None when anything is still due or the
    latest ok pass names no entry."""
    oks = [r for r in recs if r.get("status") == "ok"]
    if not oks:
        return None
    latest = max(oks, key=lambda r: (parse_ts(r.get("watermark") or r.get("ts")) or
                                     dt.datetime.min.replace(tzinfo=dt.timezone.utc)))
    with_ref = [r for r in oks if _ref(r)]
    wm = parse_ts(latest.get("watermark") or latest.get("ts"))
    if not with_ref or wm is None:
        return None
    if pass_due(cfg, path, wm, inspect_transcript(path, wm)):
        return None
    best = max(with_ref, key=_pass)  # the newest pass that names an entry ("none" passes do not)
    return _pass(best), _ref(best)


class Drain:
    """Run a list of sessions through capture mode, N workers at a time.

    Shares the per-session claim and the ledger with the 600 s tick (which keeps its
    own run.lock and checkpoint), so neither can summarize a session the other holds
    or has finished. Stops dispatching on a usage/rate limit, repeated no-kmcp, any
    duplicate kmcp session entry, or a stamp-failure rate above 5%."""

    def __init__(self, cfg, sids: list[str], exclude: set[str]):
        self.cfg, self.sids, self.exclude = cfg, sids, exclude
        self.stop = threading.Event()
        self.reason = ""
        self.c: dict[str, int] = {}
        self.cp = None

    def bump(self, k: str) -> None:
        with _MUTEX:
            self.c[k] = self.c.get(k, 0) + 1

    def halt(self, why: str) -> None:
        if not self.stop.is_set():
            self.reason = why
            self.stop.set()
            log(f"drain STOP: {why}")

    def covered_in_kmcp(self, sid: str, path: Path) -> tuple[int, str] | None:
        """(pass, app:path) when kmcp already holds entries with this exact session_id
        and nothing due follows the newest one's ended_at (e.g. a grown session the
        ledger never saw, below the prompt floor for a pass of its own)."""
        try:
            found = existing_summaries(sid)
        except Exception:  # noqa: BLE001
            return None
        if not found:
            return None
        ref, wm = found[-1]
        if pass_due(self.cfg, path, parse_ts(wm), inspect_transcript(path, parse_ts(wm))):
            return None
        return len(found), ref

    def restamp(self, sid: str, n: int, ref: str) -> bool:
        """Stamp the archive from an existing kmcp pass even when summary_passes already
        has that row: a grown session's summary_state watermark is stale, and only
        mark-summarized moves it (ensure_stamp alone returns early on a known pass)."""
        app, _, path = ref.partition(":")
        ingest_session(sid)  # best effort; a gone transcript is already archived
        r = csd_db(["mark-summarized", sid, "--app", app, "--path", path, "--pass", str(n)])
        if r.returncode != 0:
            log(f"stamp {sid} pass {n}: mark-summarized exit {r.returncode}: "
                f"{(r.stderr or r.stdout).strip()[-200:]}")
        return self.cp.stamp_confirmed(sid, n, ref)

    def one(self, sid: str) -> None:
        if self.stop.is_set():
            return
        if sid in self.exclude:
            self.bump("excluded")
            return
        path, rehydrated = transcript_for(sid)
        if path is None:
            self.bump("no-transcript")
            return
        if not rehydrated and path.stat().st_mtime > time.time() - self.cfg.min_idle_min * 60:
            self.bump("not-idle")
            return
        recs = read_ledger().get(sid, [])
        job = plan(self.cfg, sid, path, recs, via="drain")
        if job is None:
            cov = covered_by(self.cfg, path, recs) or self.covered_in_kmcp(sid, path)
            if cov is None:
                self.bump("not-due")  # ledger skip/capped, or below the prompt floor
                return
            # Captured to its end in kmcp already (a later pass the archive never
            # stamped, so reconcile says grown): stamp it from that pass.
            n, ref = cov
            self.bump("skipped-duplicate")
            self.bump("stamp-ok" if self.restamp(sid, n, ref) else "stamp-failed")
            return
        try:
            before = {ref for ref, _ in existing_summaries(sid)}
        except Exception as exc:  # noqa: BLE001 - kmcp unreachable: do not write blind
            last = (str(exc).strip().splitlines() or [""])[-1][:200]
            log(f"drain {sid}: kmcp precheck unavailable ({last}); skipped, retry on a later drain")
            self.bump("precheck-unavailable")
            return
        t0 = now_utc()
        keep_going, ran = summarize(self.cfg, job)
        recs = [r for r in read_ledger().get(sid, []) if (parse_ts(r.get("ts")) or t0) >= t0
                and r.get("status") in ("ok", "failed", "no-kmcp")]
        rec = recs[-1] if recs else {}
        if not ran:
            pre = next((r for r in reversed(recs) if r.get("note") == "precheck"), None)
            if pre:  # already in kmcp, nothing new: clear the archive gate with that entry
                self.bump("skipped-duplicate")
                ref = _ref(pre)
                if ref and not self.restamp(sid, _pass(pre), ref):
                    self.bump("stamp-failed")
                else:
                    self.bump("stamp-ok")
            else:
                self.bump("skipped")
        elif rec.get("status") == "ok":
            ref = _ref(rec)
            if str(rec.get("result") or "").startswith("duplicate"):
                self.bump("skipped-duplicate")  # the worker's own check found it: nothing written
                if ref and self.restamp(sid, _pass(rec), ref):
                    self.bump("stamp-ok")
                elif ref:
                    self.bump("stamp-failed")
            elif not ref:
                self.bump("ok-none")  # trivial window: the prior pass still covers it
                cov = covered_by(self.cfg, path, read_ledger().get(sid, []))
                if cov:
                    self.bump("stamp-ok" if self.restamp(sid, *cov) else "stamp-failed")
            else:
                self.bump("summarized")
                try:
                    after = {r for r, _ in existing_summaries(sid)}
                except Exception:  # noqa: BLE001
                    after = None
                if after is not None:
                    new = after - before
                    if ref not in after:
                        self.bump("verify-missing")
                        log(f"drain {sid}: worker reported {ref} but kmcp has no entry with this session_id")
                    if len(new) > 1:
                        self.bump("duplicate")
                        self.halt(f"duplicate kmcp session entries for {sid}: {sorted(new)}")
                if self.cp.ensure_stamp(sid, _pass(rec), ref, kind=pass_kind(self.cfg)):
                    self.bump("stamp-ok")
                else:
                    self.bump("stamp-failed")
        elif rec.get("status") == "no-kmcp":
            self.bump("no-kmcp")
        else:
            self.bump("failed")
        with _MUTEX:
            ok, bad = self.c.get("stamp-ok", 0), self.c.get("stamp-failed", 0) + self.c.get("verify-missing", 0)
        if ok + bad >= STAMP_FAIL_MIN_SAMPLE and bad / (ok + bad) > STAMP_FAIL_STOP_RATE:
            self.halt(f"stamp/verify failures {bad}/{ok + bad} exceed {STAMP_FAIL_STOP_RATE:.0%}")
        if STATE_FLAGS["no_kmcp"]:
            self.halt("repeated no-kmcp")
        elif not keep_going:
            self.halt("usage/rate limit")

    def run(self) -> int:
        from concurrent.futures import ThreadPoolExecutor
        self.cp = _checkpoint()
        log(f"drain: {len(self.sids)} sessions, jobs={self.cfg.jobs}, model={self.cfg.model}, "
            f"mode={self.cfg.mode}")
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=self.cfg.jobs) as ex:
            for fut in [ex.submit(self.one, sid) for sid in self.sids]:
                try:
                    fut.result()
                except Exception as exc:  # noqa: BLE001 - one session never sinks the drain
                    log(f"drain worker error: {type(exc).__name__}: {exc}")
                    self.bump("error")
        log(f"drain done in {round(time.time() - t0)}s: "
            + " ".join(f"{k}={v}" for k, v in sorted(self.c.items()))
            + (f" STOPPED: {self.reason}" if self.reason else ""))
        print(json.dumps({"counts": self.c, "stopped": self.reason or None,
                          "secs": round(time.time() - t0)}), flush=True)
        return DRAIN_EXIT_STOPPED if self.reason else 0


def drain_main(cfg) -> int:
    lock = DRAIN_LOCK.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another drain is running; exiting")
        return 0
    src = sys.stdin if cfg.drain == "-" else open(cfg.drain)
    sids = [ln.split()[0] for ln in src.read().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#") and UUID_RE.match(ln.split()[0])]
    sids = list(dict.fromkeys(sids))[:cfg.limit or None]
    exclude = set(cfg.exclude or []) | live_session_ids()
    return Drain(cfg, sids, exclude).run()


def on_close(cfg, sid: str) -> int:
    """Called (detached) by the SessionEnd hook. The ledger and the hourly run are the
    safety net: anything skipped or failed here is retried by the fallback schedule.
    A session closed again after a resume gets a continuation pass for the new work."""
    if not UUID_RE.match(sid or ""):
        return 0
    # The hook fires while the process is still exiting; wait for its pid file to go.
    for _ in range(60):
        if sid not in live_session_ids():
            break
        time.sleep(2)
    else:
        log(f"on-close {sid}: still live after 120 s (resumed elsewhere?); leaving it to the hourly run")
        return 0
    time.sleep(5)  # let the final transcript writes land
    paths = [p for p in PROJECTS.glob(f"*/{sid}.jsonl") if p.parent.name not in SKIP_PROJECT_DIRS]
    if not paths:
        return 0  # never prompted: Claude Code writes no transcript
    path = paths[0]
    if not plan(cfg, sid, path, read_ledger().get(sid, []), via="on-close"):
        return 0
    lock = LOCK.open("w")
    deadline = time.time() + 1800
    while True:  # wait behind an hourly run or another close instead of dropping this one
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.time() > deadline:
                log(f"on-close {sid}: lock busy for 30 min; leaving it to the hourly run")
                return 0
            time.sleep(15)
    job = plan(cfg, sid, path, read_ledger().get(sid, []), via="on-close")  # re-plan under the lock
    if not job:
        return 0
    log(f"on-close {sid} pass {job.n} ({path.parent.name})")
    if cfg.dry_run:
        log(f"on-close {sid}: dry run, would summarize pass {job.n}")
        return 0
    summarize(cfg, job)
    return NO_KMCP_EXIT if STATE_FLAGS["no_kmcp"] else 0


def fallback_due(every_min: int) -> bool:
    try:
        last = parse_ts((STATE / "fallback_last_run").read_text().strip())
    except OSError:
        return True
    return last is None or (now_utc() - last) >= dt.timedelta(minutes=every_min)


def _checkpoint():
    """scripts/checkpoint.py bound to THIS module (one STATE_FLAGS, one ledger)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("csd_checkpoint", Path(__file__).with_name("checkpoint.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    me = sys.modules.get(__name__)
    if me is None:  # loaded from a file spec (tests): a live view of this module's globals
        g = globals()
        me = type("_Self", (), {"__getattr__": lambda self, k: g[k]})()
    mod.bind(me)
    return mod


def _enrich():
    """scripts/enrich.py bound to THIS module."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("csd_enrich", Path(__file__).with_name("enrich.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    me = sys.modules.get(__name__)
    if me is None:
        g = globals()
        me = type("_Self", (), {"__getattr__": lambda self, k: g[k]})()
    mod.bind(me)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cp = _checkpoint()
    en = _enrich()
    for k, v in {**DEFAULTS, **cp.CP_DEFAULTS, **en.CAP_DEFAULTS}.items():
        ap.add_argument("--" + k.replace("_", "-"), type=type(v), default=v)
    ap.add_argument("--checkpoint", action="store_true",
                    help="run the live checkpoint now (with --dry-run: print candidates, "
                         "bundles and what would be typed; write nothing)")
    ap.add_argument("--no-checkpoint", action="store_true",
                    help="hourly run: skip the scheduled checkpoint")
    ap.add_argument("--checkpoint-switch", nargs="+", metavar=("WHAT", "SID"),
                    help="WHAT on|off [SID]: WHAT is disabled or inject.enabled (global), "
                         "or off / noinject with a session uuid")
    ap.add_argument("--checkpoint-hook", metavar="SID",
                    help="print the SessionStart(compact) rehydration text for SID (<= 9K chars)")
    ap.add_argument("--checkpoint-inject", metavar="SID",
                    help="compact + /know ONE live tmux session whose latest pass is stamped")
    ap.add_argument("--post-compact", metavar="SID",
                    help="PostCompact-hook entry (detached): summarize the compacted work if new")
    ap.add_argument("--hook", choices=["precompact", "sessionstart"],
                    help="hook entry: read the hook JSON on stdin, print the hook output")
    ap.add_argument("--fallback-every-min", type=int, default=55,
                    help="launchd ticks every 600 s; the idle-transcript fallback runs this often")
    ap.add_argument("--dry-run", action="store_true", help="list candidates, run nothing")
    ap.add_argument("--drain", metavar="FILE",
                    help="backlog drain: summarize the session ids in FILE ('-' = stdin), "
                         "--jobs at a time; ignores since; a missing transcript is rebuilt "
                         "from the archive (csd rehydrate). Exit 4 when a stop condition fired")
    ap.add_argument("--jobs", type=int, default=8, help="--drain: parallel workers (default 8)")
    ap.add_argument("--limit", type=int, default=0, help="--drain: only the first N ids (canary)")
    ap.add_argument("--exclude", action="append", metavar="SID",
                    help="--drain: never touch this session (repeatable; live ones are always excluded)")
    ap.add_argument("--only", help="summarize this one session id (ignores since/idle filters); "
                                   "a summarized session gets its next continuation pass")
    ap.add_argument("--enrich-switch", choices=["on", "off"],
                    help="let the hourly run do the capped enrich sweep (OFF unless the owner "
                         "approved its cost); --mode enrich runs it by hand")
    ap.add_argument("--on-close", metavar="SID",
                    help="SessionEnd-hook entry: wait for SID's process to exit, then run its "
                         "pass 1 or its next continuation pass if one is due")
    cfg = ap.parse_args()

    os.umask(0o077)  # ledger, digests (verbatim prompts), runs and log stay owner-only however we are invoked
    for d in (STATE, WORK, DIGESTS, RUNS):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)  # tighten dirs created earlier under a looser umask
    if cfg.checkpoint_switch:
        what, state, *rest = cfg.checkpoint_switch + [None] * 2
        print(cp.set_switch(what, rest[0] if rest else None, state == "on"))
        return 0
    if cfg.enrich_switch:
        print(en.set_switch(cfg.enrich_switch == "on"))
        return 0
    if cfg.checkpoint_hook:
        print(cp.hook_context(cfg.checkpoint_hook, cfg.checkpoint_budget_tokens), end="")
        return 0
    if cfg.hook:
        return cp.hook_main(cfg, cfg.hook, sys.stdin.read())
    if cfg.post_compact:
        return cp.post_compact(cfg, cfg.post_compact)
    if cfg.checkpoint_inject:
        lock = LOCK.open("w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("previous run still active; exiting")
            return 0
        return cp.inject_only(cfg, cfg.checkpoint_inject)
    if cfg.on_close:
        return on_close(cfg, cfg.on_close)
    if cfg.drain:
        return drain_main(cfg)
    lock = LOCK.open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("previous run still active; exiting")
        return 0

    if cfg.mode == "enrich":
        return en.sweep(cfg)
    if cfg.checkpoint:
        return cp.run(cfg, dry_run=cfg.dry_run)
    ledger = read_ledger()
    if not cfg.only and not cfg.dry_run and kmcp_backoff_active():
        return 0  # no kmcp last time: nothing billed until the backoff ends
    if not cfg.only and not cfg.dry_run and not fallback_due(cfg.fallback_every_min):
        work = None  # 600 s tick: only the checkpoint this time
    elif cfg.only:
        paths = [p for p in PROJECTS.glob(f"*/{cfg.only}.jsonl") if p.parent.name not in SKIP_PROJECT_DIRS]
        if not paths:
            log(f"no transcript for {cfg.only}")
            return 1
        job = plan(cfg, cfg.only, paths[0], ledger.get(cfg.only, []), via="only")
        if not job:
            log(f"nothing due for {cfg.only} (see the ledger)")
            return 0
        work = [job]
    else:
        work = candidates(cfg, ledger)
        if not cfg.dry_run:
            (STATE / "fallback_last_run").write_text(now_utc().isoformat() + "\n")
    if work is None:
        if not cfg.no_checkpoint:
            try:
                cp.scheduled(cfg)
            except Exception as exc:  # noqa: BLE001
                log(f"checkpoint failed: {type(exc).__name__}: {exc}")
            back_off_if_no_kmcp()
        return 0
    log(f"candidates={len(work)} max_per_run={cfg.max_per_run} model={cfg.model}")
    if cfg.dry_run:
        for j in work:
            what = "pass 1" if j.n == 1 else f"pass {j.n} since {j.since}"
            print(f"  {dt.datetime.fromtimestamp(j.mtime):%m-%d %H:%M}  {j.sid}  {j.path.parent.name}  {what}")
        return 0
    ran = 0
    for job in work:
        if ran >= cfg.max_per_run:
            break
        keep_going, ran_worker = summarize(cfg, job)
        ran += ran_worker
        if not keep_going:
            break
    if not cfg.only and en.switch_file().exists() and not STATE_FLAGS["no_kmcp_streak"]:
        try:
            en.sweep(cfg)  # after capture, under this run's lock, within the daily caps
        except Exception as exc:  # noqa: BLE001 - the capture run's own result stands
            log(f"enrich failed: {type(exc).__name__}: {exc}")
    if not cfg.only and not cfg.no_checkpoint and not STATE_FLAGS["no_kmcp"]:
        try:
            cp.scheduled(cfg)  # every --checkpoint-interval-min, under this run's lock
        except Exception as exc:  # noqa: BLE001 - the hourly run's own result stands
            log(f"checkpoint failed: {type(exc).__name__}: {exc}")
    if not cfg.only:
        back_off_if_no_kmcp()
    return NO_KMCP_EXIT if STATE_FLAGS["no_kmcp"] else 0


if __name__ == "__main__":
    sys.exit(main())
