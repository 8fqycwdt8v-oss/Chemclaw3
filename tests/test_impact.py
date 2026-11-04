"""The pull-request selector narrows a run only when it can justify it; otherwise it says FULL."""

from __future__ import annotations

from tests import impact

_NOW = 1_000_000_000.0
_MAP: dict[str, object] = {
    "built_at": int(_NOW),
    "src_to_tests": {
        "src/chemclaw/core/db.py": ["tests/test_db_pool.py", "tests/test_layering.py"],
        "src/chemclaw/agent/profiles.py": ["tests/test_routing_corpus.py"],
    },
}


def test_a_known_source_edit_selects_the_tests_that_executed_it_plus_the_structure_guards() -> None:
    chosen = impact.select(["src/chemclaw/agent/profiles.py"], _MAP, now=_NOW)
    assert chosen is not None
    assert "tests/test_routing_corpus.py" in chosen
    assert set(impact.ALWAYS) <= set(chosen)


def test_a_new_or_never_executed_source_file_runs_everything() -> None:
    assert impact.select(["src/chemclaw/brand_new.py"], _MAP, now=_NOW) is None


def test_dependency_and_build_files_run_everything() -> None:
    for path in ("uv.lock", "pyproject.toml", "Makefile", "data/corpus.json", "skills/x/SKILL.md"):
        assert impact.select([path], _MAP, now=_NOW) is None, path


def test_a_shared_fixture_runs_everything() -> None:
    for path in ("tests/conftest.py", "tests/pg.py", "tests/temporal_env.py"):
        assert impact.select([path], _MAP, now=_NOW) is None, path


def test_one_unplaceable_path_makes_the_whole_diff_full() -> None:
    mixed = ["src/chemclaw/agent/profiles.py", "uv.lock"]
    assert impact.select(mixed, _MAP, now=_NOW) is None


def test_a_missing_or_stale_map_runs_everything() -> None:
    changed = ["src/chemclaw/agent/profiles.py"]
    assert impact.select(changed, None, now=_NOW) is None
    stale = _NOW + (impact.MAX_MAP_AGE_DAYS + 1) * 86400
    assert impact.select(changed, _MAP, now=stale) is None
    assert impact.select(changed, {"built_at": "yesterday", "src_to_tests": {}}, now=_NOW) is None


def test_a_changed_test_file_selects_itself() -> None:
    chosen = impact.select(["tests/test_impact.py"], _MAP, now=_NOW)
    assert chosen is not None and "tests/test_impact.py" in chosen


def test_a_shared_helper_selects_the_tests_that_import_it() -> None:
    chosen = impact.select(["tests/fakes_langgraph.py"], _MAP, now=_NOW)
    assert chosen is not None
    assert any(name.startswith("tests/test_") for name in chosen)


def test_workflow_and_docs_edits_narrow_to_the_structure_tests() -> None:
    changed = [".github/workflows/ci.yml", "docs/planning/BACKLOG.md"]
    assert impact.select(changed, _MAP, now=_NOW) == sorted(impact.ALWAYS)
    assert impact.structure_changed(changed)
    assert not impact.structure_changed(["src/chemclaw/agent/profiles.py"])
