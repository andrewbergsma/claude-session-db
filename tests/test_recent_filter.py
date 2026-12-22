"""csd recent hides autosummary worker sessions unless --all is given."""

import importlib.util
from pathlib import Path

from claude_session_db.cli import AUTOSUMMARY_WORKER_PREFIX, recent_sql

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "autosummary.py"


def test_prefix_matches_every_autosummary_worker_prompt():
    spec = importlib.util.spec_from_file_location("autosummary_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.CAPTURE_PROMPT.startswith(AUTOSUMMARY_WORKER_PREFIX)
    assert mod.DELTA_PROMPT.startswith(AUTOSUMMARY_WORKER_PREFIX)


def test_default_listing_filters_workers_with_one_extra_param():
    sql = recent_sql(include_workers=False)
    assert "starts_with(coalesce(first_prompt, ''), %s)" in sql
    assert sql.count("%s") == 2


def test_all_listing_has_no_worker_filter():
    sql = recent_sql(include_workers=True)
    assert "first_prompt, ''), %s" not in sql
    assert sql.count("%s") == 1
