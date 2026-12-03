"""Incremental sync of Claude Code session JSONL into the Postgres archive.

Phase 3 of claudecode:design/claude-session-db-postgres-archive.

- Discovery is glob-based: every `*.jsonl` under ~/.claude/projects (main
  sessions + subagent sidechains). sessions-index.json is NOT consulted.
- Sync signal is filesystem mtime (st_mtime_ns); a file is re-ingested only when
  its mtime changes (or --force).
- Cold-archive gate (3.30.0): a changed file is taken only once its mtime is
  older than --min-idle (default 6 h) and its session has no live pid in
  ~/.claude/sessions; anything warmer waits for a later run.
- Aggregates are recomputed only for the sessions a run actually rewrote, and
  not at all when nothing changed (full recompute on --force/--rebuild).
- Ingest is idempotent: messages/attachments/system_events upsert by uuid; all
  child rows are cleared per source_file before re-insert.
- No truncation: content blocks and tool results are stored verbatim; the
  largest tool results are pulled from the tool-results/ overflow files.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .jsonl_records import (
    JSONLParser,
    UserMessage,
    AssistantMessage,
    SystemMessage,
    ThinkingBlock,
    TextBlock,
    ToolUseBlock,
    UnknownBlock,
)
from .postgres import SessionArchive, resolve_dsn
from .subagent import load_external_tool_results, read_agent_meta
from .tool_tldr import tldr_result
from .transcript_analyzer import classify_error


# Volatile background-task outputs live at
# /private/tmp/claude-<uid>/<proj-encoded>/<session-uuid>/tasks/<task>.output
# and are wiped on reboot — the sweep below is their only durable copy.
TASKS_TMP_BASE = Path("/private/tmp")
TASK_OUTPUT_MAX_BYTES = 5 * 1024 * 1024

# The cold-archive gate (3.30.0). The archive takes a transcript only once it
# has stopped changing: a file whose mtime is younger than this is left for a
# later run. Live views of running sessions are not the archive's job (digest,
# angles and the console read the JSONL directly), and re-ingesting a live
# session meant deleting and re-inserting the whole file on every sweep.
# 0 disables the gate (the pre-3.30.0 behaviour).
DEFAULT_MIN_IDLE_S = 6 * 3600


def parse_duration(value) -> int:
    """`6h` / `90m` / `45s` / `0` / bare number (minutes) -> seconds.

    Used by `--min-idle` on `csd ingest` and `csd sweep`.
    """
    if isinstance(value, (int, float)):
        return int(value * 60)
    text = str(value).strip().lower()
    if not text:
        raise ValueError("empty duration")
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if text[-1] in units:
        number, mult = text[:-1].strip(), units[text[-1]]
    else:
        number, mult = text, 60
    seconds = float(number) * mult
    if seconds < 0:
        raise ValueError(f"negative duration: {value!r}")
    return int(seconds)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, owned by someone else
    except (OverflowError, ValueError, OSError):
        return False
    return True


def live_session_ids(claude_dir: Path, pid_alive=_pid_alive) -> set[str]:
    """Session ids of running Claude Code processes.

    Claude Code writes `~/.claude/sessions/<pid>.json` ({"pid", "sessionId",
    ...}) for every running session, interactive or headless. A file whose pid
    is still alive means that session is in progress, however long it has
    been idle, so its transcript is not archived yet. Stale files left by a
    crashed process fail the pid check and do not block anything.
    """
    out: set[str] = set()
    sessions_dir = Path(claude_dir) / "sessions"
    try:
        candidates = list(sessions_dir.glob("*.json"))
    except OSError:
        return out
    for f in candidates:
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        sid, pid = data.get("sessionId"), data.get("pid")
        if not sid:
            continue
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            continue
        if pid > 0 and pid_alive(pid):
            out.add(sid)
    return out


def encode_project_path(path: str) -> str:
    """Claude Code's own project-dir encoding: every `/` AND `.` becomes `-`.

    This is why the decode below cannot be exact — see `decode_project_path`.
    """
    return path.replace("/", "-").replace(".", "-")


def decode_project_path(encoded: str, cwd_hint: Optional[str] = None) -> str:
    """Decode a project dir name: `-Users-me-GitHub-x` -> `/Users/me/GitHub/x`.

    THE ENCODING IS NOT INVERTIBLE. Claude Code maps both `/` and `.` to `-`,
    so a `-` in the directory name is three different characters and the naive
    decode is a guess. It guesses wrong for, among others:

      * dot-directories — `-Users-andrew--claude` decodes to
        `/Users/andrew//claude`, which normalises to `/Users/andrew/claude`,
        not `/Users/andrew/.claude`. Every worktree project
        (`…-infrastructure--claude-worktrees-net-v1`) is in this family.
      * hyphens in a real directory name — `claude-session-db` becomes three
        path segments.
      * scratchpad projects that embed an encoded path inside an encoded path
        (`-private-tmp-claude-501--Users-…-scratchpad`).
      * `CLAUDE_CODE_PROJECT_DIR_NAME` — an arbitrary operator-supplied name
        with no path relationship at all.
      * the v2.1.224 long-path scheme, which shortens/hashes very long paths.

    Two mitigations, in order:

      1. `cwd_hint` — the transcript's OWN `cwd`, which is ground truth. If it
         encodes to this exact directory name it IS the answer, and no guessing
         is needed. This is the only reliable inversion available.
      2. otherwise the naive decode, which is kept because `decoded_path` and
         `project_name` are descriptive only — `projects.encoded_path` is the
         unique key and is never derived.

    Callers that care should ask `project_path_is_decodable()` and flag rather
    than trust the result. `SessionSync` does, and reports the count.
    """
    if cwd_hint and encode_project_path(cwd_hint) == encoded:
        return cwd_hint
    if encoded.startswith("-"):
        encoded = encoded[1:]
    return "/" + encoded.replace("-", "/")


def project_path_is_decodable(encoded: str, decoded: str) -> bool:
    """True when `decoded` is a believable inversion of `encoded`.

    Two conditions, and the second is the one that catches the dot-directory
    family: the decode must RE-ENCODE to the same directory name, and it must
    actually exist on disk. `/Users/andrew//claude` re-encodes correctly and is
    still wrong — only the existence check knows that.
    """
    if encode_project_path(decoded) != encoded:
        return False
    try:
        return Path(decoded).is_dir()
    except OSError:
        return False


@dataclass
class SyncStats:
    files_found: int = 0
    files_synced: int = 0
    files_skipped: int = 0
    messages: int = 0
    content_blocks: int = 0
    tool_results: int = 0
    attachments: int = 0
    system_events: int = 0
    queue_operations: int = 0
    file_snapshots: int = 0
    pr_links: int = 0
    agent_tasks: int = 0
    session_records: int = 0
    overflow_results: int = 0
    task_outputs: int = 0
    errors: int = 0
    # Block/result rows NOT written because their message row is owned by a
    # different source file (schema v10 cross-file de-duplication).
    duplicate_rows_skipped: int = 0

    # --- the cold-archive gate (3.30.0) ------------------------------------
    # files_deferred: changed files whose mtime is younger than --min-idle;
    # files_live: changed files belonging to a session with a live pid in
    # ~/.claude/sessions. Both are picked up by a later run. Neither counts
    # as skipped (skipped = unchanged since the last sync).
    files_deferred: int = 0
    files_live: int = 0
    # Session ids whose rows this run rewrote — the scope of the aggregate
    # recompute. Empty => the recompute is skipped entirely.
    changed_sessions: set = field(default_factory=set)

    # --- the unmodelled-record tripwire -----------------------------------
    # The parser has always collected `records["unknown"]` and nothing has ever
    # read it, so the TEN record types Claude Code added between v2.1.161 and
    # v2.1.258 were dropped in silence. These two fields are what makes a NEW
    # record type visible on the next sweep instead of on the next audit.
    # `unknown` counts records; `unknown_types` is the census by type.
    # (Since schema v9 these are also CAPTURED, in `session_records` — the
    # counter now says "we do not model this yet", not "we lost this".)
    unknown: int = 0
    unknown_types: dict = field(default_factory=dict)

    # Project directory names csd could not believably decode. The encoding
    # maps both `/` and `.` to `-`, so it is not invertible; before this the
    # naive decode produced a wrong `decoded_path` for every dot-directory and
    # every worktree project, silently. See decode_project_path.
    undecodable_projects: set = field(default_factory=set)

    def note_undecodable_project(self, encoded: str) -> None:
        self.undecodable_projects.add(encoded)

    def note_unknown(self, record_type: str, n: int = 1) -> None:
        self.unknown += n
        self.unknown_types[record_type] = self.unknown_types.get(record_type, 0) + n

    def unknown_census(self, limit: int = 8) -> str:
        """`type×n, type×n` ordered by frequency — empty string when there are
        none, so callers can append it unconditionally."""
        if not self.unknown_types:
            return ""
        items = sorted(self.unknown_types.items(), key=lambda kv: -kv[1])
        shown = ", ".join(f"{t}×{n:,}" for t, n in items[:limit])
        if len(items) > limit:
            shown += f", +{len(items) - limit} more"
        return shown

    def __str__(self) -> str:
        out = (
            "Sync complete:\n"
            f"  Files: {self.files_found} found, {self.files_synced} synced, "
            f"{self.files_skipped} skipped"
            + (f", {self.files_deferred} deferred (younger than --min-idle)"
               if self.files_deferred else "")
            + (f", {self.files_live} deferred (session still running)"
               if self.files_live else "")
            + "\n"
            f"  Sessions recomputed: {len(self.changed_sessions)}\n"
            f"  Messages: {self.messages:,}\n"
            f"  Content blocks: {self.content_blocks:,}\n"
            f"  Tool results: {self.tool_results:,} ({self.overflow_results:,} from overflow)\n"
            f"  Attachments: {self.attachments:,}\n"
            f"  System events: {self.system_events:,}\n"
            f"  Queue ops: {self.queue_operations:,}  File snapshots: {self.file_snapshots:,}\n"
            f"  PR links: {self.pr_links}  Agent tasks: {self.agent_tasks}\n"
            f"  Session records: {self.session_records:,}\n"
            f"  Task outputs: {self.task_outputs}\n"
            f"  Errors: {self.errors}"
        )
        if self.duplicate_rows_skipped:
            out += (f"\n  Duplicate block/result rows skipped: "
                    f"{self.duplicate_rows_skipped:,}\n"
                    f"    (their message row is owned by another source file;"
                    f" see v_duplicate_blocks)")
        if self.unknown:
            out += (f"\n  UNMODELLED record types: {self.unknown:,} records — "
                    f"{self.unknown_census(20)}\n"
                    f"    (captured verbatim in session_records; no dedicated table yet)")
        if self.undecodable_projects:
            names = sorted(self.undecodable_projects)
            out += (f"\n  UNDECODABLE project dirs: {len(names)} — "
                    + ", ".join(names[:5])
                    + (f", +{len(names) - 5} more" if len(names) > 5 else "")
                    + "\n    (projects.decoded_path is a best-effort guess for these;"
                      " encoded_path is the key and is exact)")
        return out

    def oneline(self) -> str:
        """Compact single-line summary — only non-zero record counts (errors always)."""
        counts = [
            ("msg", self.messages), ("blocks", self.content_blocks),
            ("results", self.tool_results), ("attach", self.attachments),
            ("sysevents", self.system_events), ("queueops", self.queue_operations),
            ("snapshots", self.file_snapshots), ("prs", self.pr_links),
            ("agents", self.agent_tasks), ("sessrec", self.session_records),
            ("taskout", self.task_outputs),
        ]
        parts = [f"{n:,} {label}" for label, n in counts if n]
        body = ", ".join(parts) if parts else "no new records"
        line = (f"Synced {self.files_synced}/{self.files_found} files · "
                f"{body} ({self.errors} errors)")
        if self.files_deferred or self.files_live:
            line += (f" · deferred {self.files_deferred} warm, "
                     f"{self.files_live} live")
        if self.unknown:
            line += f" · UNMODELLED {self.unknown:,}: {self.unknown_census()}"
        if self.undecodable_projects:
            line += f" · {len(self.undecodable_projects)} undecodable project dirs"
        return line


class SessionSync:
    """Sync Claude Code session JSONL into the Postgres archive."""

    def __init__(self, dsn: Optional[str] = None, claude_dir: Optional[Path] = None,
                 verbose: bool = False):
        self.dsn = resolve_dsn(dsn)
        self.claude_dir = claude_dir or Path.home() / ".claude"
        self.projects_dir = self.claude_dir / "projects"
        self.verbose = verbose
        self.parser = JSONLParser(self.claude_dir)
        self.archive = SessionArchive(self.dsn)
        # encoded_path -> (project_id, decoded_from) — the provenance is
        # cached too, so a later file with a real cwd hint can still UPGRADE
        # a path this run first resolved by guessing (schema v10).
        self._project_cache: dict[str, tuple[int, str]] = {}

    def log(self, msg: str) -> None:
        if self.verbose:
            print(msg)

    # -- discovery ----------------------------------------------------------

    def enumerate_files(self) -> list[tuple[Path, bool]]:
        """Return [(path, is_subagent)] for all session + subagent JSONL files.

        Main session files are flat at the project level (`<proj>/<uuid>.jsonl`).
        Subagent sidechains live anywhere under a `subagents/` directory — both
        the flat `subagents/agent-*.jsonl` and the nested workflow form
        `subagents/workflows/wf_*/agent-*.jsonl`.
        """
        files: list[tuple[Path, bool]] = []
        if not self.projects_dir.exists():
            return files
        mains = set(self.projects_dir.glob("*/*.jsonl"))
        for main in mains:
            files.append((main, False))
        for p in self.projects_dir.rglob("*.jsonl"):
            if p not in mains and "subagents" in p.parts:
                files.append((p, True))
        return files

    # -- entry point --------------------------------------------------------

    def sync_all(self, force: bool = False, rebuild: bool = False,
                 min_idle_s: int = DEFAULT_MIN_IDLE_S,
                 now: Optional[float] = None) -> SyncStats:
        """Sync every cold transcript, then recompute aggregates for the
        sessions that changed.

        `min_idle_s` is the cold-archive gate: a changed file whose mtime is
        younger than this is deferred, and so is every file of a session with
        a live pid in ~/.claude/sessions. 0 turns both off. `force` re-syncs
        unchanged files and `rebuild` drops the schema first; either one also
        forces the schema DDL and makes the recompute cover every session.
        """
        stats = SyncStats()
        gate_on = min_idle_s > 0
        cutoff_ns = (int(((time.time() if now is None else now) - min_idle_s) * 1e9)
                     if gate_on else None)
        live = live_session_ids(self.claude_dir) if gate_on else set()
        with self.archive:
            if rebuild:
                self.log("Rebuilding schema (DROP + CREATE)...")
                self.archive.drop_all()
            self.archive.initialize(backfill_log=self.log,
                                    force_ddl=force or rebuild)

            files = self.enumerate_files()
            stats.files_found = len(files)
            self.log(f"Found {len(files)} JSONL files"
                     + (f" (cold gate {min_idle_s // 60} min, "
                        f"{len(live)} live sessions)" if gate_on else ""))

            for path, is_sub in files:
                try:
                    outcome = self._sync_file(path, is_sub, stats, force,
                                              cutoff_ns=cutoff_ns, live=live)
                    if outcome is True:
                        stats.files_synced += 1
                    elif outcome == "warm":
                        stats.files_deferred += 1
                    elif outcome == "live":
                        stats.files_live += 1
                    else:
                        stats.files_skipped += 1
                    if not is_sub and path.stem not in live:
                        # Task outputs are swept even for mtime-skipped sessions:
                        # a background task can finish after the JSONL settles.
                        self._sweep_task_outputs(path.stem, path.parent.name, stats)
                except Exception as e:  # noqa: BLE001 — keep going on per-file errors
                    # Roll back the aborted transaction so the connection recovers
                    # and subsequent files aren't poisoned by InFailedSqlTransaction.
                    try:
                        if self.archive.conn is not None:
                            self.archive.conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    self.log(f"  ERROR syncing {path}: {type(e).__name__}: {e}")
                    stats.errors += 1

            if force or rebuild:
                self.log("Recomputing session aggregates (all sessions)...")
                self.archive.recompute_session_aggregates()
            elif stats.changed_sessions:
                self.log(f"Recomputing session aggregates "
                         f"({len(stats.changed_sessions)} sessions)...")
                self.archive.recompute_session_aggregates(stats.changed_sessions)
            else:
                self.log("No session changed; aggregates untouched.")
        return stats

    def sync_session(self, session_id: str) -> SyncStats:
        """Sync ONE session's transcripts (main file + sidechains) past the
        cold gate, incrementally (unchanged files are skipped by mtime).

        For the live checkpoint and the autosummary worker: mark-summarized
        needs the session row, and the sweep never takes a live or warm file.
        Never forces, never rebuilds, never runs the forced schema DDL.
        """
        return self.sync_sessions({session_id})

    def sync_sessions(self, session_ids) -> SyncStats:
        """`sync_session` for a SET of ids, enumerating the transcripts once.

        `csd reconcile-summaries` uses it to ingest every session kmcp already
        holds a summary for but the archive lacks (a live session the sweep's
        cold gate never takes), so the gate can stamp it. Ids with no transcript
        on this machine simply find nothing (files_found stays 0 for them).
        """
        wanted = {s for s in session_ids if s}
        stats = SyncStats()
        if not wanted:
            return stats
        with self.archive:
            self.archive.initialize(backfill_log=self.log, force_ddl=False)
            files = []
            for p, sub in self.enumerate_files():
                if sub:
                    owner = p.parts[p.parts.index("subagents") - 1]
                    if owner in wanted:
                        files.append((p, sub, owner))
                elif p.stem in wanted:
                    files.append((p, sub, p.stem))
            stats.files_found = len(files)
            for path, is_sub, _owner in files:
                try:
                    if self._sync_file(path, is_sub, stats, False) is True:
                        stats.files_synced += 1
                    else:
                        stats.files_skipped += 1
                except Exception as e:  # noqa: BLE001 — same isolation as sync_all
                    try:
                        if self.archive.conn is not None:
                            self.archive.conn.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    self.log(f"  ERROR syncing {path}: {type(e).__name__}: {e}")
                    stats.errors += 1
            for path, is_sub, owner in files:
                if not is_sub:
                    self._sweep_task_outputs(owner, path.parent.name, stats)
            if stats.changed_sessions:
                self.archive.recompute_session_aggregates(stats.changed_sessions)
        return stats

    # -- per-file -----------------------------------------------------------

    def _project_id_for(self, project_encoded: str, stats: Optional[SyncStats] = None,
                        cwd_hint: Optional[str] = None) -> int:
        """project_id for an encoded project dir name.

        `cwd_hint` is the transcript's own `cwd` — ground truth, and the only
        reliable way to invert an encoding that maps both `/` and `.` to `-`.
        When neither the hint nor the naive decode is believable, the project
        is FLAGGED (see SyncStats.undecodable_projects) rather than silently
        recorded with a garbage `decoded_path`. The flag is the point: the
        naive decode fails on every dot-directory and every worktree project,
        and nothing said so.
        """
        cached = self._project_cache.get(project_encoded)
        # `decoded_from` is the provenance of the path (schema v10): 'cwd' when
        # the transcript's own cwd re-encodes to this directory name (ground
        # truth), else 'encoded' (the naive guess). It is what lets the upsert
        # UPGRADE a stored guess and never downgrade ground truth.
        decoded_from = ("cwd" if cwd_hint
                        and encode_project_path(cwd_hint) == project_encoded
                        else "encoded")
        # Re-resolve when this file can do better than the cached resolution:
        # the run's FIRST file for a project may have had no usable cwd hint,
        # and caching that guess would suppress the upgrade for the whole run.
        if cached is not None and (cached[1] == "cwd" or decoded_from == "encoded"):
            return cached[0]
        decoded = decode_project_path(project_encoded, cwd_hint=cwd_hint)
        if stats is not None and not project_path_is_decodable(project_encoded, decoded):
            stats.note_undecodable_project(project_encoded)
        pid = self.archive.get_or_create_project(
            project_encoded, decoded, decoded_from=decoded_from)
        self._project_cache[project_encoded] = (pid, decoded_from)
        return pid

    def _sync_file(self, path: Path, is_subagent: bool, stats: SyncStats, force: bool,
                   cutoff_ns: Optional[int] = None, live: frozenset = frozenset()):
        """Sync one transcript. Returns True (synced), False (unchanged),
        "warm" (changed but younger than the cold gate) or "live" (its session
        has a running process). Only True writes anything."""
        source_file = str(path)
        st = path.stat()
        mtime_ns = st.st_mtime_ns

        if not force and not self.archive.needs_sync(source_file, mtime_ns):
            return False

        # Owning session id + project + session dir (for overflow + file-history).
        # Subagents may nest arbitrarily under `subagents/` (e.g. workflow agents
        # at <uuid>/subagents/workflows/wf_*/agent-*.jsonl), so locate the
        # `subagents` path component rather than assuming a fixed depth.
        if is_subagent:
            parts = path.parts
            idx = parts.index("subagents")
            owning_session_id = parts[idx - 1]       # <uuid> dir before subagents/
            project_encoded = parts[idx - 2]
            session_dir = Path(*parts[:idx])         # <proj>/<uuid>/
        else:
            session_dir = path.parent / path.stem    # <proj>/<uuid>/
            owning_session_id = path.stem
            project_encoded = path.parent.name

        # The cold-archive gate. A running session (main file and its
        # sidechains alike) waits however idle it looks; any other file waits
        # until its mtime is older than the threshold. Nothing is written for
        # a deferred file, so its sync_state still lags and a later run takes
        # it.
        if owning_session_id in live:
            return "live"
        if cutoff_ns is not None and mtime_ns > cutoff_ns:
            return "warm"

        self.log(f"  syncing {'[sub] ' if is_subagent else ''}{path.name}")
        previous = self.archive.clear_file_data(source_file) or set()
        records = self.parser.parse_file(path)

        # Overflow tool results (full content for the largest results)
        overflow = load_external_tool_results(session_dir)

        touched = self._insert_records(records, source_file, owning_session_id,
                                       overflow, stats) or set()
        # Every session whose rows this file removed or wrote. Sidechain rows
        # carry the PARENT session_id, which is also the child pass's scope
        # key, so a subagent file scopes to its parent here too.
        stats.changed_sessions |= previous | touched | {owning_session_id}

        # A main file defines a session row (subagent messages roll up into it);
        # a subagent file additionally defines a CHILD session row keyed
        # "<parent>:<agent_id>" so the sidechain is a navigable identity.
        if not is_subagent:
            # The transcript's own cwd is ground truth for the project dir name
            # the encoding cannot be inverted from.
            ctx = next((m for m in records.get("user", []) + records.get("assistant", [])),
                       None)
            project_id = self._project_id_for(
                project_encoded, stats, cwd_hint=getattr(ctx, "cwd", None))
            self._upsert_session(records, owning_session_id, project_id, source_file, st)
        else:
            self._upsert_subagent_session(records, path, owning_session_id,
                                          project_encoded, source_file, st)

        self.archive.commit()

        record_count = sum(len(v) for v in records.values())
        self.archive.update_sync_state(source_file, mtime_ns, record_count, st.st_size)
        return True

    def _sweep_task_outputs(self, session_id: str, project_encoded: str,
                            stats: SyncStats) -> None:
        """Sweep /private/tmp/claude-*/<proj>/<sid>/tasks/*.output into the
        archive — the existing external-overflow capture pattern applied to the
        VOLATILE task-output files (wiped on reboot; this is the only durable
        copy). Verbatim, keyed (session_id, task filename), idempotent by
        mtime, bounded at TASK_OUTPUT_MAX_BYTES with a truncation note.
        Symlinks resolving into ~/.claude/projects are skipped: their target IS
        a subagent transcript the archive already holds losslessly."""
        dirs = list(TASKS_TMP_BASE.glob(
            f"claude-*/{project_encoded}/{session_id}/tasks"))
        if not dirs:
            return
        known = self.archive.get_task_output_mtimes(session_id)
        for d in dirs:
            for f in sorted(d.glob("*.output")):
                try:
                    if f.is_symlink() and self.projects_dir in f.resolve().parents:
                        continue
                    st = f.stat()
                except OSError:
                    continue
                if known.get(f.name) == st.st_mtime_ns:
                    continue
                truncated = st.st_size > TASK_OUTPUT_MAX_BYTES
                try:
                    with open(f, "rb") as fh:
                        data = fh.read(TASK_OUTPUT_MAX_BYTES)
                except OSError:
                    continue
                content = data.decode("utf-8", errors="replace")
                if truncated:
                    content += (f"\n\n[csd: truncated at {TASK_OUTPUT_MAX_BYTES}"
                                f" of {st.st_size} bytes]")
                self.log(f"  task output {session_id[:8]}/{f.name}"
                         f" ({st.st_size:,}b{' truncated' if truncated else ''})")
                self.archive.upsert_task_output({
                    "session_id": session_id,
                    "task_name": f.name,
                    "content": content,
                    "char_count": len(content),
                    "truncated": truncated,
                    "file_size": st.st_size,
                    "file_mtime_ns": st.st_mtime_ns,
                    "source_path": str(f),
                })
                stats.task_outputs += 1

    # -- record -> row builders --------------------------------------------

    def _insert_records(self, records: dict, source_file: str, owning_session_id: str,
                        overflow: dict[str, str], stats: SyncStats) -> set[str]:
        msg_rows: list[dict] = []
        cb_rows: list[dict] = []
        tr_rows: list[dict] = []
        att_rows: list[dict] = []
        sys_rows: list[dict] = []
        qo_rows: list[dict] = []
        pr_rows: list[dict] = []
        agent_rows: list[dict] = []

        # tool_use_id -> tool_name, so error results can be classified with the
        # correct tool (classify_error needs the name to suppress the phantom_tool
        # false-positive on Bash output).
        tool_name_by_id: dict[str, str] = {}
        for msg in records.get("assistant", []):
            for blk in msg.content_blocks:
                if isinstance(blk, ToolUseBlock):
                    tool_name_by_id[blk.id] = blk.name

        for msg in records.get("user", []):
            msg_rows.append(self._user_row(msg, owning_session_id, source_file))
            for blk in msg.tool_result_blocks:
                tr_rows.append(self._tool_result_row(msg, blk, owning_session_id,
                                                     source_file, overflow, stats,
                                                     tool_name_by_id))

        for msg in records.get("assistant", []):
            msg_rows.append(self._assistant_row(msg, owning_session_id, source_file))
            sid = msg.session_id or owning_session_id
            for idx, blk in enumerate(msg.content_blocks):
                cb_rows.append(self._content_block_row(msg.uuid, sid, idx, blk, source_file))

        for att in records.get("attachment", []):
            att_rows.append({
                "uuid": att.uuid,
                "session_id": att.session_id or owning_session_id,
                "parent_uuid": att.parent_uuid,
                "ts": att.timestamp,
                "attachment_type": att.attachment_type,
                "attachment": att.attachment,
                "is_sidechain": att.is_sidechain,
                "source_file": source_file,
                "source_line": None,
                # schema v10: the whole record. `attachment` is only the
                # payload sub-object; the record's own top-level fields (cwd,
                # gitBranch, version, entrypoint, sessionKind, ...) used to be
                # parsed and then dropped.
                "raw": att.raw,
            })

        for ev in records.get("system", []):
            sys_rows.append(self._system_row(ev, owning_session_id, source_file))

        for op in records.get("queue_operation", []):
            qo_rows.append({
                "session_id": op.session_id or owning_session_id,
                "ts": op.timestamp,
                "operation": op.operation,
                "content": op.content,
                "source_file": source_file,
                "source_line": None,
            })

        for pr in records.get("pr_link", []):
            pr_rows.append({
                "session_id": pr.session_id or owning_session_id,
                "pr_number": pr.pr_number,
                "pr_url": pr.pr_url,
                "pr_repository": pr.pr_repository,
                "ts": pr.timestamp,
                "source_file": source_file,
                "source_line": None,
            })

        # Generic session-scoped records (schema v9): the ten modelled types
        # with no dedicated table, plus anything csd has never seen. Verbatim
        # payloads, keyed (source_file, source_line) — nothing is dropped.
        sr_rows: list[dict] = [{
            "session_id": rec.session_id or owning_session_id,
            "record_type": rec.kind,
            "ts": rec.timestamp,
            "agent_id": rec.agent_id,
            "is_modelled": rec.modelled,
            "payload": rec.raw,
            "source_file": source_file,
            "source_line": rec.line_num,
        } for rec in records.get("session_record", [])]

        # The tripwire. `records["unknown"]` is [(line_num, record_type)] for
        # every record type csd has NO handling for at all. It has existed
        # since the first parser and nothing has ever read it, which is how
        # ten Claude Code record types were dropped in silence between
        # v2.1.161 and v2.1.258. Counting it here puts a new type on the very
        # next sweep line and on the sweep heartbeat.
        for _line_num, record_type in records.get("unknown", []):
            stats.note_unknown(record_type)

        for al in records.get("agent_lifecycle", []):
            agent_rows.append({
                "key": al.key,
                "agent_id": al.agent_id,
                "started": al.kind == "started",
                "result": al.result,
                "source_file": source_file,
            })

        # Batched inserts. Messages FIRST: the block/result de-duplication below
        # asks the archive who owns each message row, and this file's own
        # messages have to be in place before that question means anything.
        self.archive.insert_messages(msg_rows)

        # De-duplicate across source files (schema v10). `messages` upserts ON
        # CONFLICT (uuid) DO NOTHING, so a record present in two transcripts
        # keeps ONE message row — owned by whichever file wrote it first — but
        # content_blocks/tool_results had no uniqueness and clear_file_data
        # deletes only by source_file, so the second file appended a SECOND set
        # of blocks and results. 2.7% of recent assistant messages carried
        # them, and they inflated sessions.tool_use_count / error_count.
        #
        # The rule, consistent with per-file clear semantics: a message's child
        # rows belong to the file that owns the message row. Rows for a message
        # owned elsewhere are skipped, not written and not deleted — deleting
        # them here would destroy rows another file's clear/insert cycle owns.
        owned_elsewhere = self.archive.message_uuids_owned_elsewhere(
            [r["message_uuid"] for r in cb_rows] +
            [r["message_uuid"] for r in tr_rows],
            source_file,
        )
        if owned_elsewhere:
            n_cb, n_tr = len(cb_rows), len(tr_rows)
            cb_rows = [r for r in cb_rows if r["message_uuid"] not in owned_elsewhere]
            tr_rows = [r for r in tr_rows if r["message_uuid"] not in owned_elsewhere]
            skipped = (n_cb - len(cb_rows)) + (n_tr - len(tr_rows))
            stats.duplicate_rows_skipped += skipped
            self.log(f"    skipped {skipped:,} block/result rows for "
                     f"{len(owned_elsewhere):,} messages owned by another file")

        self.archive.insert_content_blocks(cb_rows)
        self.archive.insert_tool_results(tr_rows)
        self.archive.insert_attachments(att_rows)
        self.archive.insert_system_events(sys_rows)
        self.archive.insert_queue_operations(qo_rows)
        self.archive.insert_pr_links(pr_rows)
        self.archive.insert_agent_tasks(agent_rows)
        self.archive.insert_session_records(sr_rows)

        # File-history snapshots need per-row generated ids
        for snap in records.get("file_history", []):
            self._insert_snapshot(snap, owning_session_id, source_file)
            stats.file_snapshots += 1

        stats.messages += len(msg_rows)
        stats.content_blocks += len(cb_rows)
        stats.tool_results += len(tr_rows)
        stats.attachments += len(att_rows)
        stats.system_events += len(sys_rows)
        stats.queue_operations += len(qo_rows)
        stats.pr_links += len(pr_rows)
        stats.agent_tasks += len(agent_rows)
        stats.session_records += len(sr_rows)

        # The aggregate inputs this file wrote, by session — the recompute's
        # scope (a record can carry a sessionId other than the file's own).
        return {r["session_id"] for rows in (msg_rows, cb_rows, tr_rows, sys_rows)
                for r in rows if r.get("session_id")}

    def _user_row(self, msg: UserMessage, owning_session_id: str, source_file: str) -> dict:
        return {
            "uuid": msg.uuid,
            "session_id": msg.session_id or owning_session_id,
            "parent_uuid": msg.parent_uuid,
            "ts": msg.timestamp,
            "role": "user",
            # Classify on POSITIVE evidence, not on content shape. The old
            # `"prompt" if msg.is_direct_prompt else "tool_result"` typed every
            # list-content user record as a tool_result, and `is_direct_prompt`
            # is True only for a bare string — so an image paste, a document
            # attachment, or any multi-block prompt was filed as a tool result.
            # Those rows then vanished from `user_prompt_count`, from
            # `first_prompt`, from the reconcile gate's empty/trivial
            # heuristics, and from every "what did the user ask" query.
            "message_type": "tool_result" if msg.is_tool_result else "prompt",
            "prompt_text": msg.prompt_text,
            "prompt_id": msg.prompt_id,
            "permission_mode": msg.permission_mode,
            "is_meta": msg.is_meta,
            "is_compact_summary": msg.is_compact_summary,
            "source_tool_assistant_uuid": msg.source_tool_assistant_uuid,
            "source_tool_use_id": msg.source_tool_use_id,
            "is_sidechain": msg.is_sidechain,
            "agent_id": msg.agent_id,
            "slug": msg.slug,
            "cwd": msg.cwd,
            "git_branch": msg.git_branch,
            "cc_version": msg.version,
            "entrypoint": msg.entrypoint,
            "session_kind": msg.session_kind,
            "forked_from": msg.forked_from,   # legacy; dead since CC v2.1.212
            "source_file": source_file,
            "source_line": None,
            "raw": msg.raw,
        }

    def _assistant_row(self, msg: AssistantMessage, owning_session_id: str, source_file: str) -> dict:
        u = msg.usage
        return {
            "uuid": msg.uuid,
            "session_id": msg.session_id or owning_session_id,
            "parent_uuid": msg.parent_uuid,
            "ts": msg.timestamp,
            "role": "assistant",
            "message_type": "response",
            "model": msg.model,
            "api_message_id": msg.message_id,
            "request_id": msg.request_id,
            "stop_reason": msg.stop_reason,
            "stop_details": msg.stop_details,
            "is_api_error": msg.is_api_error_message,
            "api_error_status": msg.api_error_status,
            "error_text": msg.error,
            "diagnostics": msg.diagnostics,
            "attribution_agent": msg.attribution_agent,
            "attribution_skill": msg.attribution_skill,
            "attribution_mcp_server": msg.attribution_mcp_server,
            "attribution_mcp_tool": msg.attribution_mcp_tool,
            "attribution_plugin": msg.attribution_plugin,
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_read_tokens": u.cache_read_input_tokens,
            "cache_creation_tokens": u.cache_creation_input_tokens,
            "ephemeral_5m_tokens": u.ephemeral_5m_tokens,
            "ephemeral_1h_tokens": u.ephemeral_1h_tokens,
            "service_tier": u.service_tier,
            "inference_geo": u.inference_geo,
            "speed": u.speed,
            "usage": u.raw or None,
            # schema v9: promoted usage sub-fields + the top-level effort level
            "thinking_tokens": u.thinking_tokens,
            "server_tool_use": u.server_tool_use,
            "iterations": u.iterations,
            "iteration_count": u.iteration_count,
            "effort": msg.effort,
            "session_kind": msg.session_kind,
            "is_sidechain": msg.is_sidechain,
            "agent_id": msg.agent_id,
            "slug": msg.slug,
            "cwd": msg.cwd,
            "git_branch": msg.git_branch,
            "cc_version": msg.version,
            "entrypoint": msg.entrypoint,
            "forked_from": msg.forked_from,
            "source_file": source_file,
            "source_line": None,
            "raw": msg.raw,
        }

    def _content_block_row(self, message_uuid: str, session_id: str, idx: int,
                          blk, source_file: str) -> dict:
        row = {
            "message_uuid": message_uuid, "session_id": session_id, "block_index": idx,
            "block_type": "", "content": None, "char_count": None, "signature": None,
            "tool_use_id": None, "tool_name": None, "tool_input": None,
            "tool_type": None, "mcp_server": None, "block_payload": None,
            "caller": None,
            "source_file": source_file, "source_line": None,
        }
        if isinstance(blk, ThinkingBlock):
            row["block_type"] = "thinking"
            row["content"] = blk.thinking
            row["char_count"] = blk.char_count
            row["signature"] = blk.signature
        elif isinstance(blk, TextBlock):
            row["block_type"] = "text"
            row["content"] = blk.text
            row["char_count"] = blk.char_count
        elif isinstance(blk, ToolUseBlock):
            row["block_type"] = "tool_use"
            row["tool_use_id"] = blk.id
            row["tool_name"] = blk.name
            row["tool_input"] = blk.input
            row["tool_type"] = blk.tool_type
            row["mcp_server"] = blk.mcp_server
            # schema v10: verbatim, and NULL when the block carried no caller
            # at all (parsed since forever, written by nobody until now).
            row["caller"] = blk.caller.raw or None
        elif isinstance(blk, UnknownBlock):
            # Kept under its OWN type (e.g. "fallback"), payload verbatim. The
            # block used to be dropped, which also shifted every later
            # block_index in the message.
            row["block_type"] = blk.block_type
            row["block_payload"] = blk.payload
            row["char_count"] = blk.char_count
        return row

    def _tool_result_row(self, msg: UserMessage, blk, owning_session_id: str,
                        source_file: str, overflow: dict[str, str], stats: SyncStats,
                        tool_name_by_id: dict[str, str]) -> dict:
        content = blk.content_text
        from_overflow = False
        # Prefer the verbatim overflow file when present (the largest results)
        full = overflow.get(blk.tool_use_id)
        if full is not None and len(full) > len(content):
            content = full
            from_overflow = True
            stats.overflow_results += 1
        is_error = bool(blk.is_error)
        error_class = (
            classify_error(tool_name_by_id.get(blk.tool_use_id, ""), content)
            if is_error else None
        )
        # Phase-2 derive-at-ingest: the free heuristic tldr (zero model calls).
        # The hybrid Haiku route for structured/multi-line-error bodies is a
        # later layer; see claudecode:design/session-archive-and-recompact.
        return {
            "message_uuid": msg.uuid,
            "session_id": msg.session_id or owning_session_id,
            "tool_use_id": blk.tool_use_id,
            "content_text": content,
            "tldr": tldr_result(content, is_error=is_error, error_class=error_class),
            "char_count": len(content),
            "is_error": is_error,
            "error_class": error_class,
            "block_count": len(blk.content_blocks),
            "tool_use_result": msg.tool_use_result,
            "from_overflow_file": from_overflow,
            "source_file": source_file,
            "source_line": None,
        }

    def _system_row(self, ev: SystemMessage, owning_session_id: str, source_file: str) -> dict:
        row = {
            "uuid": ev.uuid,
            "session_id": ev.session_id or owning_session_id,
            "parent_uuid": ev.parent_uuid,
            "ts": ev.timestamp,
            "subtype": ev.subtype,
            "level": ev.level,
            "content": ev.content,
            "duration_ms": ev.duration_ms,
            "message_count": ev.message_count,
            "url": ev.url,
            "compact_trigger": None,
            "compact_pre_tokens": None,
            "logical_parent_uuid": ev.logical_parent_uuid,
            "error_status": None,
            "error_type": None,
            "error_message": None,
            "retry_in_ms": ev.retry_in_ms,
            "retry_attempt": ev.retry_attempt,
            "max_retries": ev.max_retries,
            "is_sidechain": ev.is_sidechain,
            "slug": ev.slug,
            "source_file": source_file,
            "source_line": None,
            "raw": ev.raw,
        }
        if ev.compact_metadata:
            row["compact_trigger"] = ev.compact_metadata.trigger
            row["compact_pre_tokens"] = ev.compact_metadata.pre_tokens
        if ev.error_info:
            row["error_status"] = ev.error_info.status
            row["error_type"] = ev.error_info.error_type
            row["error_message"] = ev.error_info.error_message
        return row

    def _insert_snapshot(self, snap, owning_session_id: str, source_file: str) -> None:
        snapshot_row = {
            "session_id": owning_session_id,
            "message_id": snap.message_id,
            "snapshot_message_id": snap.snapshot_message_id,
            "ts": snap.timestamp,
            "file_count": snap.file_count,
            "has_backups": snap.has_backups,
            "is_snapshot_update": snap.is_snapshot_update,
            "source_file": source_file,
            "source_line": None,
        }
        backups = [{
            "file_path": b.file_path,
            "backup_file_name": b.backup_file_name,
            "content_hash": b.content_hash,
            "version": b.version,
            "backup_time": b.backup_time,
        } for b in snap.tracked_file_backups]
        self.archive.insert_file_history(snapshot_row, backups)

    # -- session metadata derivation ---------------------------------------

    @staticmethod
    def _first_prompt(users: list) -> Optional[str]:
        """The session's first real user prompt, by the v9 classification rule.

        A user record is one of exactly two things — an answer to a tool call,
        or a prompt — and the only positive evidence for the first is a
        `tool_result` block (`UserMessage.is_tool_result`). `is_direct_prompt`
        is NOT that rule: it is True only for bare STRING content, so every
        prompt carrying an image, a document, or any list-shaped content
        answered False and was skipped here. `messages.message_type` was fixed
        for exactly this in v9 (`v9_relabel_list_content_prompts`) and
        `first_prompt` was left behind on the string-only predicate — 132 of
        2,684 main sessions carried the wrong first prompt as a result.

        `prompt_text` already joins every text block of a list-shaped prompt in
        order, so a multi-block prompt is not truncated to its first paragraph.
        """
        for u in users:
            if not u.is_tool_result and not u.is_meta and u.prompt_text:
                return u.prompt_text
        return None

    @staticmethod
    def _derive_from_session_records(records: dict, ctx_last=None) -> dict:
        """Derive the schema-v9 `sessions` columns from the generic records.

        Every field here comes from a record type Claude Code added in
        v2.1.161-258 that csd used to drop. Latest-wins throughout: a
        transcript is append-only, so the last record of a kind is the current
        state (a session can relocate more than once, and `cost-state` is
        rewritten as the session runs).

        `ctx_last` is the LAST conversation record, used as the fallback for
        current_cwd when the session never emitted a `relocated`.
        """
        out: dict = {}
        latest: dict = {}
        for rec in records.get("session_record", []):
            if rec.modelled:
                latest[rec.kind] = rec.raw

        # -- fork lineage (fork-context-ref, v2.1.212+) --------------------
        # Replaces the dead `forkedFrom`. Observed only on sidechain files, so
        # in practice this lands on the child session row.
        fork = latest.get("fork-context-ref")
        if fork:
            out["forked_from_session_id"] = fork.get("parentSessionId")
            out["forked_from_uuid"] = fork.get("parentLastUuid")
            length = fork.get("contextLength")
            out["fork_context_length"] = length if isinstance(length, int) else None
            out["fork_agent_id"] = fork.get("agentId")

        # -- relocation (relocated, v2.1.169 `/cd`) ------------------------
        # `cwd` keeps its meaning (where the session STARTED); this is where it
        # ended up. Without it a /cd'd or worktree-moved session stays filed
        # under a directory it left hours ago.
        reloc = latest.get("relocated")
        current_cwd = reloc.get("relocatedCwd") if reloc else None
        if not current_cwd and ctx_last is not None:
            current_cwd = getattr(ctx_last, "cwd", None) or None
        if current_cwd:
            out["current_cwd"] = current_cwd

        # -- worktree binding (worktree-state) -----------------------------
        # THREE payload shapes, all real, all handled:
        #   a) the full binding — originalCwd, preEnterOriginalCwd,
        #      worktreePath, worktreeName, worktreeBranch, originalBranch,
        #      originalHeadCommit, sessionId;
        #   b) `enteredExisting: true` — the session joined a worktree that
        #      already existed, so there is no originalBranch/originalHeadCommit
        #      to record. It is a binding like any other and must not be
        #      rejected for the missing keys;
        #   c) `worktreeSession: null` — the EXIT signal, 38% of the records.
        #
        # The binding is kept verbatim as JSONB (the escape hatch absorbs field
        # drift without a migration) and keeps its "last binding ever seen"
        # meaning. The exit lives in the separate boolean `worktree_active`,
        # because a COALESCE-ing upsert can never write a null payload and so
        # could never say a session had LEFT (schema v10; a session that had
        # ever entered a worktree read as still inside it forever).
        #
        # Two different "latest" questions, so two passes: the STATE is the last
        # worktree-state record of any shape; the BINDING is the last one that
        # actually carried an object. Taking both off `latest` would drop the
        # binding the moment a session exited.
        wt = latest.get("worktree-state")
        if isinstance(wt, dict) and "worktreeSession" in wt:
            out["worktree_active"] = isinstance(wt["worktreeSession"], dict)
            for rec in reversed(records.get("session_record", [])):
                if rec.kind != "worktree-state":
                    continue
                ws = (rec.raw or {}).get("worktreeSession")
                if isinstance(ws, dict):
                    out["worktree_session"] = ws
                    break

        # -- Claude Code's own cost ledger (cost-state) --------------------
        # The harness's number, kept beside csd's computed one so the two can be
        # compared (v_session_cost_drift) rather than silently disagreeing.
        cost = latest.get("cost-state")
        if isinstance(cost, dict):
            out["cost_state"] = cost
            out["reported_cost_usd"] = cost.get("totalCostUSD")
            out["reported_total_duration_ms"] = cost.get("totalDuration")
            out["reported_api_duration_ms"] = cost.get("totalAPIDuration")
            out["reported_tool_duration_ms"] = cost.get("totalToolDuration")
            out["reported_lines_added"] = cost.get("totalLinesAdded")
            out["reported_lines_removed"] = cost.get("totalLinesRemoved")
            unknown = cost.get("hasUnknownModelCost")
            out["has_unknown_model_cost"] = (
                bool(unknown) if unknown is not None else None)

        return out

    @staticmethod
    def _derive_session_kind(records: dict) -> Optional[str]:
        """`sessionKind` ("bg", ...) off any record that carries it.

        Measured CONSTANT per session across user/assistant/attachment/system
        records (0 of 2 sessions in a 30-day scan carried more than one value),
        so this is a session ATTRIBUTE and `sessions.session_kind` is its home.

        `messages.session_kind` exists too (v9 added the column and the
        `v9_message_effort_usage` backfill filled it from `raw->>'sessionKind'`)
        — the constancy is what lets `v10_session_kind` recompute the session
        column from it without re-reading the transcripts. An earlier version
        of this docstring claimed there was deliberately no per-message column;
        there is, and the sessions column was the one left NULL on every row.
        """
        for bucket in ("user", "assistant", "attachment", "system"):
            for rec in records.get(bucket, []):
                kind = (getattr(rec, "raw", None) or {}).get("sessionKind")
                if kind:
                    return kind
        return None

    def _upsert_subagent_session(self, records: dict, path: Path,
                                 parent_session_id: str, project_encoded: str,
                                 source_file: str, st) -> None:
        """Upsert the CHILD session row for one sidechain file.

        Keyed "<parent_session_id>:<agent_id>" — sidechain MESSAGES stay under
        the parent session_id exactly as before (source never re-shaped); the
        child row is the navigable identity. agentType/description come from the
        adjacent meta.json sidecar (tolerated absent on older sessions);
        aggregates are filled by recompute_session_aggregates.
        """
        from datetime import datetime, timezone

        if not path.stem.startswith("agent-"):
            return  # workflows journal.jsonl etc. — lifecycle records, no identity
        agent_id = path.stem[len("agent-"):]
        meta = read_agent_meta(path)

        users = records.get("user", [])
        assts = records.get("assistant", [])
        # The sidechain seed prompt (the Agent dispatch prompt) is the child's
        # first_prompt — the same shape as a main session's first real prompt,
        # and picked by the same v9 rule (see _first_prompt).
        first_prompt = self._first_prompt(users)
        ctx = next((m for m in users + assts), None)
        ts_list = [m.timestamp for m in users + assts if getattr(m, "timestamp", None)]

        # Schema v9. `fork-context-ref` is observed ONLY on sidechain files, so
        # this is where fork lineage actually lands: a forked subagent inherits
        # its parent session's context, and these columns say whose and how much.
        ordered = sorted((m for m in users + assts if getattr(m, "timestamp", None)),
                         key=lambda m: m.timestamp)
        derived = self._derive_from_session_records(
            records, ctx_last=ordered[-1] if ordered else None)
        derived["session_kind"] = self._derive_session_kind(records)

        self.archive.upsert_session({
            **derived,
            "session_id": f"{parent_session_id}:{agent_id}",
            "project_id": self._project_id_for(
                project_encoded, cwd_hint=getattr(ctx, "cwd", None)),
            "file_path": source_file,
            "is_subagent": True,
            "parent_session_id": parent_session_id,
            "agent_id": agent_id,
            "agent_name": meta.get("agentType"),
            "custom_title": meta.get("description"),
            "first_prompt": first_prompt,
            "git_branch": ctx.git_branch if ctx else None,
            "cwd": ctx.cwd if ctx else None,
            "cc_version": ctx.version if ctx else None,
            "entrypoint": getattr(ctx, "entrypoint", None) if ctx else None,
            "created_at": min(ts_list) if ts_list else None,
            "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc),
            "message_count": len(users) + len(assts),
        })

    def _upsert_session(self, records: dict, session_id: str, project_id: int,
                       source_file: str, st) -> None:
        from datetime import datetime, timezone

        users = records.get("user", [])
        assts = records.get("assistant", [])

        # First real user prompt (v9 rule — see _first_prompt)
        first_prompt = self._first_prompt(users)

        # Context fields from any conversation record
        ctx = next((m for m in users + assts), None)

        # Session-scoped metadata (latest-wins)
        meta: dict[str, Optional[str]] = {}
        last_prompt_leaf = None
        for rec in records.get("session_meta", []):
            meta[rec.kind] = rec.value
            if rec.kind == "last-prompt":
                last_prompt_leaf = rec.raw.get("leafUuid")

        # Timestamps
        ts_list = [m.timestamp for m in users + assts if getattr(m, "timestamp", None)]
        created_at = min(ts_list) if ts_list else None
        modified_at = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)

        # Schema v9: fork lineage / relocation / worktree binding / cost-state,
        # all off record types that used to be dropped. `ctx_last` is the LAST
        # conversation record — the current_cwd fallback for a session that
        # moved without emitting a `relocated`.
        ordered = sorted((m for m in users + assts if getattr(m, "timestamp", None)),
                         key=lambda m: m.timestamp)
        derived = self._derive_from_session_records(
            records, ctx_last=ordered[-1] if ordered else None)
        derived["session_kind"] = self._derive_session_kind(records)

        self.archive.upsert_session({
            **derived,
            "session_id": session_id,
            "project_id": project_id,
            "file_path": source_file,
            "is_subagent": False,
            "parent_session_id": None,
            "agent_id": None,
            "ai_title": meta.get("ai-title"),
            "custom_title": meta.get("custom-title"),
            "first_prompt": first_prompt,
            "last_prompt": meta.get("last-prompt"),
            "last_prompt_leaf_uuid": last_prompt_leaf,
            "permission_mode": meta.get("permission-mode"),
            "mode": meta.get("mode"),
            "bridge_session_id": meta.get("bridge-session"),
            "agent_name": meta.get("agent-name"),
            "git_branch": ctx.git_branch if ctx else None,
            "cwd": ctx.cwd if ctx else None,
            "cc_version": ctx.version if ctx else None,
            "entrypoint": getattr(ctx, "entrypoint", None) if ctx else None,
            "created_at": created_at,
            "modified_at": modified_at,
            "message_count": len(users) + len(assts),
        })


# --- one-shot backfill -------------------------------------------------------

_BF_CHILDREN_SQL = """
    SELECT m.session_id AS parent, m.agent_id,
           max(m.source_file) FILTER (WHERE m.source_file LIKE '%%/subagents/%%')
               AS sub_file,
           max(m.source_file) AS any_file,
           min(m.ts) AS created_at, max(m.ts) AS modified_at,
           count(*) AS message_count
    FROM messages m
    WHERE m.is_sidechain AND m.agent_id IS NOT NULL
    GROUP BY 1, 2
"""

_BF_FIRST_PROMPT_SQL = """
    SELECT DISTINCT ON (session_id, agent_id)
           session_id AS parent, agent_id, prompt_text,
           cwd, git_branch, cc_version, entrypoint
    FROM messages
    WHERE is_sidechain AND agent_id IS NOT NULL
      AND message_type = 'prompt' AND NOT is_meta AND prompt_text IS NOT NULL
    ORDER BY session_id, agent_id, ts
"""

# Parent -> child linkage from the ledger: the Agent tool_use joined to its
# tool_result, whose tool_use_result JSONB carries {agentId, agentType, ...}.
_BF_AGENT_RESULTS_SQL = """
    SELECT cb.session_id AS parent,
           tr.tool_use_result->>'agentId' AS agent_id,
           coalesce(tr.tool_use_result->>'agentType',
                    cb.tool_input->>'subagent_type') AS agent_type,
           cb.tool_input->>'description' AS description
    FROM content_blocks cb
    JOIN tool_results tr ON tr.tool_use_id = cb.tool_use_id
    WHERE cb.block_type = 'tool_use' AND cb.tool_name = 'Agent'
      AND tr.tool_use_result ? 'agentId'
"""


def backfill_subagent_sessions(archive: SessionArchive, log=None) -> dict:
    """Materialize child session rows for ALL already-ingested sidechain files.

    One-shot, idempotent (`csd backfill-subagents`). No re-ingest: everything is
    derived from rows already in the archive — messages define the child set,
    the adjacent meta.json sidecar (where still on disk) supplies
    agentType/description, else the Agent tool_result join does. Ends with a
    recompute so aggregates land on the new rows.
    """
    emit = log if callable(log) else (lambda _m: None)

    emit("scanning archived sidechain messages…")
    children = archive.query(_BF_CHILDREN_SQL)
    emit(f"  {len(children)} distinct (parent, agent_id) pairs")

    seeds = {(r["parent"], r["agent_id"]): r
             for r in archive.query(_BF_FIRST_PROMPT_SQL)}
    agent_results = {(r["parent"], r["agent_id"]): r
                     for r in archive.query(_BF_AGENT_RESULTS_SQL)
                     if r["agent_id"]}
    parents = {r["session_id"]: r["project_id"] for r in archive.query(
        "SELECT session_id, project_id FROM sessions WHERE NOT is_subagent")}

    rows: list[dict] = []
    meta_hits = result_hits = 0
    for c in children:
        parent, agent_id = c["parent"], c["agent_id"]
        source_file = c["sub_file"] or c["any_file"]
        meta = read_agent_meta(Path(source_file)) if source_file else {}
        agent_name = meta.get("agentType")
        description = meta.get("description")
        if agent_name or description:
            meta_hits += 1
        else:
            hit = agent_results.get((parent, agent_id))
            if hit:
                agent_name = hit["agent_type"]
                description = hit["description"]
                result_hits += 1
        seed = seeds.get((parent, agent_id), {})
        rows.append({
            "session_id": f"{parent}:{agent_id}",
            "project_id": parents.get(parent),
            "file_path": source_file,
            "is_subagent": True,
            "parent_session_id": parent,
            "agent_id": agent_id,
            "agent_name": agent_name,
            "custom_title": description,
            "first_prompt": seed.get("prompt_text"),
            "cwd": seed.get("cwd"),
            "git_branch": seed.get("git_branch"),
            "cc_version": seed.get("cc_version"),
            "entrypoint": seed.get("entrypoint"),
            "created_at": c["created_at"],
            "modified_at": c["modified_at"],
            "message_count": c["message_count"],
        })

    emit(f"upserting {len(rows)} child session rows "
         f"({meta_hits} via meta.json, {result_hits} via Agent-result join)…")
    archive.upsert_sessions(rows)
    emit("recomputing session aggregates…")
    archive.recompute_session_aggregates()
    return {"children": len(rows), "meta_hits": meta_hits,
            "result_hits": result_hits}
