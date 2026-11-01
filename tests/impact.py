"""Change-based test selection for pull requests: which test files does a diff need?

`build` turns a coverage run recorded with `--cov-context=test` into `tests/impact_map.json`,
`{source file: [test files that executed it]}`. `select` reads a diff and prints either `FULL`
(run the whole pull-request tier) or the test files to run. `main` and the weekly run never use
this: they run every test, which is what makes a missed edge in the map a late answer and never a
missing one.

The selection is deliberately conservative. It answers `FULL` for anything it cannot place: a new
source file, a changed file outside `src/chemclaw/` and `tests/` that is not on the short list of
paths whose only readers are structure tests, a missing or stale map, or a diff it cannot compute.
Only a diff made entirely of known `src/chemclaw/*.py` edits, test edits, and the paths in
`_STRUCTURE_ONLY` is narrowed.
"""

from __future__ import annotations

import ast
import json
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAP_PATH = ROOT / "tests" / "impact_map.json"

#: A map older than this selects nothing: the answer is `FULL` and the tier runs whole.
MAX_MAP_AGE_DAYS = 14

#: Test files that read the source tree or the repository's structure rather than call into it, so
#: coverage does not link them to the files they guard. They are cheap and always run when a
#: narrowed selection runs.
ALWAYS = (
    "tests/test_layering.py",
    "tests/test_third_party_layering.py",
    "tests/test_upstream_surface.py",
    "tests/test_prose_contract.py",
    "tests/test_packaging.py",
)

#: Paths a diff may touch without forcing a full run, because only the structure tests
#: (`make test-meta`) read them. A change under one of these also runs `test-meta`.
_STRUCTURE_ONLY = (
    "docs/",
    "deploy/",
    "infra/",
    "schema/",
    "tasks/",
    ".github/",
    "README.md",
    "ARCHITECTURE.md",
    "CLAUDE.md",
)


def _rel(path: str) -> str:
    """A path as the repository spells it: relative, from `src/` or `tests/` down."""
    for anchor in ("src/chemclaw/", "tests/"):
        index = path.find(anchor)
        if index != -1:
            return path[index:]
    return path


def build(coverage_file: str, commit: str) -> dict[str, object]:
    """Read a `--cov-context=test` data file into the map, plus static edges for skipped tests.

    A test that was skipped in the recording run (no Postgres, no Temporal) has no coverage
    context, so it would never be selected. Its direct `chemclaw.*` imports stand in for the edges
    it would have had.
    """
    con = sqlite3.connect(coverage_file)
    contexts = {
        row[0]: row[1].split("|")[0] for row in con.execute("SELECT id, context FROM context")
    }
    files = {row[0]: _rel(row[1]) for row in con.execute("SELECT id, path FROM file")}
    edges: dict[str, set[str]] = defaultdict(set)
    seen_tests: set[str] = set()
    for file_id, context_id in con.execute("SELECT DISTINCT file_id, context_id FROM arc"):
        test = contexts.get(context_id, "")
        if test:
            edges[files[file_id]].add(test.split("::")[0])
    for context in contexts.values():
        if context:
            seen_tests.add(context.split("::")[0])
    for test_file in sorted((ROOT / "tests").glob("test_*.py")):
        rel = test_file.relative_to(ROOT).as_posix()
        if rel in seen_tests:
            continue
        for imported in _direct_imports(test_file):
            edges[imported].add(rel)
    return {
        "built_at": int(time.time()),
        "commit": commit,
        "src_to_tests": {src: sorted(tests) for src, tests in sorted(edges.items())},
    }


def _direct_imports(test_file: Path) -> set[str]:
    """`src/chemclaw/...py` paths a test file imports directly (any depth, lazy ones included)."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(test_file.read_text())):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
        for name in names:
            if name.split(".")[0] != "chemclaw":
                continue
            base = Path("src", *name.split("."))
            for candidate in (base.with_suffix(".py"), base / "__init__.py"):
                if (ROOT / candidate).exists():
                    found.add(candidate.as_posix())
    return found


def select(
    changed: list[str], impact: dict[str, object] | None, now: float | None = None
) -> list[str] | None:
    """The test files a diff needs, or `None` for "run the whole tier"."""
    if impact is None:
        return None
    built_at = impact.get("built_at")
    clock = time.time() if now is None else now
    if not isinstance(built_at, int) or clock - built_at > MAX_MAP_AGE_DAYS * 86400:
        return None
    raw = impact.get("src_to_tests")
    if not isinstance(raw, dict):
        return None
    src_to_tests: dict[str, list[str]] = raw
    chosen: set[str] = set()
    narrowed = False
    for path in changed:
        if path.startswith("src/chemclaw/") and path.endswith(".py"):
            if path not in src_to_tests:
                return None  # a new or never-executed source file: nothing says what covers it
            chosen.update(src_to_tests[path])
            narrowed = True
        elif path.startswith("tests/") and path.endswith(".py"):
            name = path.rsplit("/", 1)[-1]
            if name in {"conftest.py", "pg.py", "temporal_env.py", "__init__.py"}:
                return None  # a shared fixture can change every test
            if name.startswith("test_") and (ROOT / path).exists():
                chosen.add(path)
            elif (ROOT / path).exists():
                chosen.update(_importers(name.removesuffix(".py")))  # a shared helper module
            narrowed = True
        elif path.startswith(_STRUCTURE_ONLY):
            narrowed = True
        else:
            return None  # pyproject, lock file, Makefile, workflows, skills, data, ...
    if not narrowed:
        return []
    chosen.update(ALWAYS)
    return sorted(test for test in chosen if (ROOT / test).exists())


def _importers(stem: str) -> set[str]:
    """Test files that import the helper module `tests.<stem>` (or `from tests import <stem>`)."""
    found: set[str] = set()
    for test_file in (ROOT / "tests").glob("test_*.py"):
        text = test_file.read_text()
        if f"tests.{stem}" in text or f"from tests import {stem}" in text:
            found.add(test_file.relative_to(ROOT).as_posix())
    return found


def structure_changed(changed: list[str]) -> bool:
    """Whether the diff touches a path that only the structure tests read."""
    return any(path.startswith(_STRUCTURE_ONLY) for path in changed)


def shard(index: int, count: int, excluded: set[str]) -> list[str]:
    """Test file `index` of `count` balanced groups, by file size, leaving out `excluded` stems.

    Each group runs as its own pytest invocation, so the xdist workers start fresh per group: they
    grow by about a gigabyte over a whole-suite run and never restart on their own.
    """
    files = sorted(
        (p for p in (ROOT / "tests").glob("test_*.py") if p.stem not in excluded),
        key=lambda p: (-p.stat().st_size, p.name),
    )
    loads = [0] * count
    groups: list[list[str]] = [[] for _ in range(count)]
    for path in files:
        target = loads.index(min(loads))
        loads[target] += path.stat().st_size
        groups[target].append(path.relative_to(ROOT).as_posix())
    return sorted(groups[index])


def _changed_files(base: str) -> list[str] | None:
    result = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line]


def main(argv: list[str]) -> int:
    """`build COVERAGE_FILE COMMIT` writes the map; `select BASE` prints FULL or test files."""
    command = argv[1] if len(argv) > 1 else ""
    if command == "build" and len(argv) == 4:
        MAP_PATH.write_text(json.dumps(build(argv[2], argv[3]), separators=(",", ":")) + "\n")
        print(f"wrote {MAP_PATH.relative_to(ROOT)}")
        return 0
    if command == "select" and len(argv) == 3:
        changed = _changed_files(argv[2])
        impact = json.loads(MAP_PATH.read_text()) if MAP_PATH.exists() else None
        chosen = None if changed is None else select(changed, impact)
        if chosen is None:
            print("FULL")
        else:
            print("META" if structure_changed(changed or []) else "NO-META")
            print("\n".join(chosen))
        return 0
    if command == "shard" and len(argv) >= 4:
        print("\n".join(shard(int(argv[2]), int(argv[3]), set(argv[4:]))))
        return 0
    print(
        "usage: impact.py build COVERAGE_FILE COMMIT | select BASE_REF | shard I N [EXCLUDED...]",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
