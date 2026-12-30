"""`csd summary-scope` prior_kind: what KIND of pass the prior one was, from the
archive's summary_passes row (no kmcp call at scope time)."""
import json

import pytest

from claude_session_db import summarize as ph4
from tests.test_cli_digest_scope import (SID, _Gate, graded, no_db, run,  # noqa: F401
                                         transcript)

REF = "claude_session_db:session/2026-08-21/xyz"  # _Gate's prev_ref
PATH = "session/2026-08-21/xyz"


def _row(*passes):
    return {"session_id": SID, "prev_pass": max(1, len(passes)),
            "passes": [{"pass": i + 1, "path": p, "kind": k} for i, (p, k) in enumerate(passes)]}


@pytest.mark.parametrize("kind", ["capture-only", "enriched", "full"])
def test_prior_kind_is_the_recorded_kind_of_the_latest_pass(graded, kind):
    graded(row=_row((PATH, kind)))
    out = json.loads(run("summary-scope", SID, "--json").output)
    assert out["prior_kind"] == kind
    assert out["unenriched_passes"] == (1 if kind == "capture-only" else 0)


def test_older_unenriched_capture_is_counted_behind_a_full_pass(graded):
    graded(row=_row(("session/a", "capture-only"), (PATH, "full")))
    out = json.loads(run("summary-scope", SID, "--json").output)
    assert (out["prior_kind"], out["unenriched_passes"]) == ("full", 1)


@pytest.mark.parametrize("row", [
    {"session_id": SID, "prev_pass": 1},                 # no ledger rows at all
    _row((PATH, None)),                                  # row older than the column
    _row(("session/other", "full")),                     # prior is not the latest row
])
def test_unrecorded_is_unknown(graded, row):
    graded(row=row)
    out = json.loads(run("summary-scope", SID, "--json").output)
    assert out["prior_kind"] == "unknown" and out["unenriched_passes"] is None


def test_an_unknown_older_pass_makes_the_count_unknown(graded):
    graded(row=_row(("session/a", None), (PATH, "full")))
    out = json.loads(run("summary-scope", SID, "--json").output)
    assert (out["prior_kind"], out["unenriched_passes"]) == ("full", None)


def test_text_output_prints_it(graded):
    graded(row=_row((PATH, "capture-only")))
    assert "prior_kind: capture-only   un-enriched passes: 1" in run("summary-scope", SID).output


def test_no_prior_means_no_kind(graded):
    graded(row={"session_id": SID, "prev_pass": 0},
           gate=_Gate(pass_no=1, prev_ref=None, watermark=None, source="none"))
    res = run("summary-scope", SID)
    assert "prior_kind" not in res.output
    assert json.loads(run("summary-scope", SID, "--json").output)["prior_kind"] is None


def test_unreadable_archive_says_unknown_and_exits_zero(transcript, no_db):  # noqa: F811
    res = run("summary-scope", SID, "--json")
    out = json.loads(res.output)
    assert res.exit_code == 0 and out["prior_kind"] == "unknown"


class _Cur:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *e):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))


class _Conn:
    def __init__(self):
        self.log = []

    def cursor(self, **kw):
        return _Cur(self.log)

    def commit(self):
        pass


def test_record_pass_stores_the_kind_and_a_restamp_of_the_same_entry_keeps_it():
    c = _Conn()
    ph4.record_pass(c, SID, 1, "app", PATH, status="written", kind="capture-only")
    sql, params = c.log[-1]
    assert "capture-only" in params
    assert "coalesce(excluded.kind" in sql.lower()


def test_set_pass_kind_updates_only_the_named_entry_and_moves_no_watermark():
    c = _Conn()
    c.cursor = lambda **kw: type("C", (_Cur,), {"rowcount": 1})(c.log)
    assert ph4.set_pass_kind(c, SID, "app", PATH, "enriched") == 1
    sql, params = c.log[-1]
    assert "summary_state" not in sql and "watermark" not in sql and "leaf_uuid" not in sql
    assert params == ("enriched", SID, "app", PATH)


def test_kind_needs_a_pass(monkeypatch):
    from claude_session_db import cli
    monkeypatch.setattr(cli, "resolve_dsn", lambda explicit=None: "postgresql://x/y")
    res = run("mark-summarized", SID, "--app", "a", "--path", "p", "--kind", "full")
    assert res.exit_code != 0 and "--kind needs --pass" in res.output
