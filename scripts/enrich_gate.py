#!/usr/bin/env python3
"""PreToolUse hook for the autosummary ENRICH worker: the task caps, in code.

Env CSD_ENRICH_GATE names a JSON file {sid, tasks_left, owner_left, granted,
state}. A task create over budget, without the sweep's tag, or in any form this
hook cannot count is blocked (exit 2). Every error blocks: fail closed.
`granted` (JSONL, one line per permitted task) is the ledger the daily caps and
the unanswered-decision cap are counted from.
"""
import datetime as dt
import fcntl
import json
import os
import re
import sys

TAG = "autosummary-enrich"
YAML_TASK_RE = re.compile(r"""entity_type["']?\s*:\s*["']?task\b""")


class Block(Exception):
    pass


def _walk(v):
    if isinstance(v, dict):
        yield v
        for x in v.values():
            yield from _walk(x)
    elif isinstance(v, list):
        for x in v:
            yield from _walk(x)
    elif isinstance(v, str):
        s = v.strip()
        if s[:1] in "{[":
            try:
                yield from _walk(json.loads(s))
            except ValueError:
                pass


def _strings(v):
    if isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)
    elif isinstance(v, str):
        yield v


def single_task(tool: str, inp: dict):
    """(ref, entry) when this call creates exactly one countable task, else None.
    Raises Block when it creates tasks in a form that cannot be counted."""
    if tool == "create" and str(inp.get("kind", "")).startswith("relationship"):
        return None
    entry, ref = None, ""
    if tool == "create" and inp.get("kind") == "entry":
        body = inp.get("body")
        if isinstance(body, str):
            body = json.loads(body)
        app, _, path = str(inp.get("ref") or "").partition(":")
        entry = {"application": app, "path": path, **(body or {})}
    elif tool == "create_entry":
        entry = inp
    if entry is not None:
        ref = f"{entry.get('application')}:{entry.get('path')}"
    tasks = [d for d in _walk(inp) if d.get("entity_type") == "task"]
    is_task = bool(entry) and (entry.get("entity_type") == "task"
                               or str(entry.get("path", "")).startswith("task/"))
    if any(YAML_TASK_RE.search(s) and "\n" in s for s in _strings(inp) if not is_task) \
            or len(tasks) > 1 or (tasks and not is_task):
        raise Block("create tasks one per call, with create (kind=entry) or create_entry")
    return (ref, entry) if is_task else None


def is_owner_decision(entry: dict) -> bool:
    c = entry.get("content") or {}
    if isinstance(c, str):
        c = json.loads(c)
    return bool(c.get("requires_human_approval") or c.get("status") == "pending_approval"
                or c.get("assigned_reviewer") == "owner" or c.get("decision"))


def reserve(gate: dict, ref: str, owner: bool) -> None:
    """Count one task against the run's budget (idempotent by ref: a retry after
    a schema error costs nothing extra)."""
    with open(gate["state"], "a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.seek(0)
        st = json.loads(fh.read() or "{}")
        refs, denied = st.get("refs", {}), st.get("denied", [])
        if ref not in refs:
            over = None
            if len(refs) >= gate["tasks_left"]:
                over = f"task cap reached ({gate['tasks_left']} this run)"
            elif owner and sum(refs.values()) >= gate["owner_left"]:
                over = f"owner-decision cap reached ({gate['owner_left']} this run)"
            if over:
                denied.append(ref)
            else:
                refs[ref] = bool(owner)
                with open(gate["granted"], "a") as g:
                    g.write(json.dumps({"ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                                        "sid": gate["sid"], "ref": ref, "owner": bool(owner)}) + "\n")
            fh.seek(0)
            fh.truncate()
            fh.write(json.dumps({"refs": refs, "denied": denied}))
            if over:
                raise Block(f"{over}. Do not create it: leave the item in follow_up suffixed "
                            f"'(deferred: cap)' and keep the capture-only tag.")


def check(gate: dict, name: str, inp: dict) -> None:
    if name == "Bash":
        cmd = str(inp.get("command", ""))
        if "knowledge-cli" in cmd or "kmcp" in cmd and "curl" in cmd:
            raise Block("write and read kmcp through the MCP tools only")
        return
    if not name.startswith("mcp__"):
        return
    tool = name.rsplit("__", 1)[-1]
    if tool.startswith("delete") or tool == "do_action":
        raise Block("an enrich pass never deletes or runs actions")
    if tool not in ("create", "create_entry", "import_entries"):
        return
    hit = single_task(tool, inp)
    if hit is None:
        return
    ref, entry = hit
    tags = entry.get("tags") or []
    if TAG not in tags:
        raise Block(f"tag every task you create with '{TAG}'")
    reserve(gate, ref, is_owner_decision(entry))


def main() -> int:
    try:
        with open(os.environ["CSD_ENRICH_GATE"]) as fh:
            gate = json.load(fh)
        ev = json.load(sys.stdin)
        check(gate, ev.get("tool_name", ""), ev.get("tool_input") or {})
    except Block as exc:
        print(f"enrich gate: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - an unreadable call is not let through
        print(f"enrich gate failed ({type(exc).__name__}: {exc}); call refused", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
