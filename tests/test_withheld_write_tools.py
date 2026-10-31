"""A deployment with no clone of the knowledge repo is not offered the tools that commit a note.

`record_knowledge_note`, `record_failure` and `record_confirmed_answer` write through
`GitNoteWriter`, which needs a dedicated clone at `note_repo_dir`. Without one the first call fails
with "cannot open submit lock", after the model has been told to record findings (the 2026-10-30
live run, where the kind lane has no `CHEMCLAW_KNOWLEDGE_REPO_URL`). The suite runs as a deployment
that has a clone (`tests/conftest.py::a_knowledge_writer_clone_exists`); these tests put the real
predicate back.
"""

from pathlib import Path

import pytest

import chemclaw.agent.chemclaw_agent as chemclaw_agent
from chemclaw.agent.chemclaw_agent import (
    GIT_NOTE_WRITE_TOOLS,
    _capability_tools,
    available_tool_names,
    declared_tool_names,
    instructions_for,
    withheld_note_writers,
    withheld_tool_names,
)
from chemclaw.agent.profiles import AgentProfile, get_profile
from chemclaw.core.config import settings
from chemclaw.kg import git_writer
from chemclaw.kg.git_writer import GitWriteError, has_writer_checkout
from chemclaw.skills.access import skill_permits
from chemclaw.skills.manifest import declared_tools, required_tools


@pytest.fixture
def real_predicate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo the suite-wide stand-in so the agent asks the real `has_writer_checkout`."""
    monkeypatch.setattr(chemclaw_agent, "has_writer_checkout", git_writer.has_writer_checkout)


def _clone(root: Path) -> Path:
    """A directory shaped like the dedicated clone a write needs: a real `.git` directory."""
    (root / ".git").mkdir(parents=True)
    return root


def test_the_predicate_agrees_with_what_a_write_would_refuse(tmp_path: Path) -> None:
    """`has_writer_checkout` rejects the directories a write fails on, and only those."""
    clone = _clone(tmp_path / "clone")
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: /elsewhere\n", encoding="utf-8")
    empty = tmp_path / "empty"
    empty.mkdir()

    assert has_writer_checkout(str(clone))
    assert not has_writer_checkout(str(empty)), "no .git: the submit lock cannot be opened"
    assert not has_writer_checkout(str(worktree)), "a linked worktree is refused by the writer"
    assert not has_writer_checkout(str(tmp_path / "absent"))
    # The process's own checkout is refused by the writer, and the default is `"."`.
    assert not has_writer_checkout(".")
    assert not has_writer_checkout("")
    with pytest.raises(GitWriteError):
        git_writer._require_dedicated_checkout(".")
    with pytest.raises(GitWriteError), git_writer._checkout_lock(str(empty)):
        pass
    with git_writer._checkout_lock(str(clone)):  # what the same clone does to a real write
        pass


def test_without_a_clone_the_three_writers_are_withheld_and_nothing_else(
    real_predicate: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The set is exactly the three tools that commit a note, and it follows the directory."""
    monkeypatch.setattr(settings, "note_repo_dir", str(tmp_path))
    before = withheld_tool_names()

    _clone(tmp_path)
    after = withheld_tool_names()

    assert GIT_NOTE_WRITE_TOOLS <= before
    assert not GIT_NOTE_WRITE_TOOLS & after
    assert before - after == GIT_NOTE_WRITE_TOOLS, "only the writers moved"


def test_a_withheld_writer_is_neither_bound_nor_advertised_in_prose(
    real_predicate: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The tools leave the bound surface, and the prompt stops telling the model to call them."""
    monkeypatch.setattr(settings, "note_repo_dir", str(tmp_path))
    profile = get_profile(None)

    def bound() -> set[str]:
        return {tool.__name__ for tool in _capability_tools(profile)}

    without_clone = bound()
    without_prompt = instructions_for(profile, available_tool_names())
    _clone(tmp_path)
    with_clone = bound()
    with_prompt = instructions_for(profile, available_tool_names())

    assert not GIT_NOTE_WRITE_TOOLS & without_clone
    assert GIT_NOTE_WRITE_TOOLS <= with_clone
    assert "record_knowledge_note" not in without_prompt
    assert "record_knowledge_note" in with_prompt


def test_the_skill_about_recording_notes_goes_with_the_tool() -> None:
    """`knowledge-graph-write` is hidden without `record_knowledge_note` and shown with it."""
    directories = list(settings.skills_dirs)
    permits = {
        bound: skill_permits(
            enabled=None,
            declared=declared_tools(directories),
            required=required_tools(directories),
            available=bound,
            gates=None,
        ).filed("knowledge-graph-write")
        # A peripheral tool of the skill still bound: only `requires:` hides it then.
        for bound in (frozenset({"suggest_next_experiment"}), frozenset({"record_knowledge_note"}))
    }

    assert permits == {
        frozenset({"suggest_next_experiment"}): False,
        frozenset({"record_knowledge_note"}): True,
    }


def test_the_declared_tree_still_names_the_writers_a_checkout_without_a_clone_withholds(
    real_predicate: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The validators ask what the tree declares: a missing clone must not make a name unknown."""
    monkeypatch.setattr(settings, "note_repo_dir", str(tmp_path))

    assert not GIT_NOTE_WRITE_TOOLS & available_tool_names(), "setup: withheld on this surface"
    assert GIT_NOTE_WRITE_TOOLS <= declared_tool_names()
    # A profile that lists one is offering it; one that lists others is not.
    listing = AgentProfile(name="lists-one", tool_names=frozenset({"record_knowledge_note"}))
    other = AgentProfile(name="lists-other", tool_names=frozenset({"gather_evidence"}))
    assert withheld_note_writers(listing) == {"record_knowledge_note"}
    assert withheld_note_writers(other) == frozenset()
    assert withheld_note_writers(None) == GIT_NOTE_WRITE_TOOLS
