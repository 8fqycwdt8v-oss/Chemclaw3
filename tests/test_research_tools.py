"""Tests for the cross-source evidence gatherer.

`gather_evidence` unions the knowledge graph with reaction-fingerprint search in one call, every
chunk is note-cited, and graph filters work (temp knowledge dir, in-memory reaction store).
"""

import asyncio
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

import chemclaw.agent.research_tools as research_tools
from chemclaw.agent.research_tools import gather_evidence
from chemclaw.core.config import settings
from chemclaw.core.metrics import METRICS
from chemclaw.ingest.eln.records import InMemoryReactionRecordStore, ReactionRecord
from chemclaw.retrieval.hybrid import interleave_dedup
from chemclaw.science.fingerprints.rxnfp.search import record_for_reaction
from chemclaw.science.fingerprints.store import InMemoryFingerprintStore

_ESTER = "CCO.CC(=O)O>>CCOC(C)=O"


def _seed_graph(tmp_path: Path) -> None:
    (tmp_path / "opt.md").write_text(
        "---\nid: optimization-ester\ntype: optimization-campaign\n---\n"
        "Yield improved to 92% at higher temperature. [[reaction-rxn-1]]\n",
        encoding="utf-8",
    )
    (tmp_path / "rxn.md").write_text(
        "---\nid: reaction-rxn-1\ntype: reaction\n---\nEthyl acetate, yield 85%.\n",
        encoding="utf-8",
    )


def _seed_store() -> InMemoryFingerprintStore:
    store = InMemoryFingerprintStore()
    asyncio.run(store.add(record_for_reaction("rxn-1", _ESTER)))
    return store


def test_gather_unions_graph_and_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call returns cited evidence from the graph *and* structurally similar reactions."""
    _seed_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    store = _seed_store()
    monkeypatch.setattr(research_tools, "_reaction_store", lambda: store)
    # A fingerprint is cited only with its record behind it (`ReactionRecordStore.servable`).
    records = InMemoryReactionRecordStore()
    asyncio.run(
        records.record(
            [ReactionRecord(reaction_id="rxn-1", body="Ethyl acetate.", source="eln:test")],
            "eln-json",
        )
    )
    monkeypatch.setattr(research_tools, "default_record_store", lambda: records)

    chunks = asyncio.run(gather_evidence("yield", reaction_smiles=_ESTER)).chunks

    assert {c.source_note_id for c in chunks} >= {"optimization-ester", "reaction-rxn-1"}
    assert {c.retriever for c in chunks} == {"graph", "reaction-fingerprint"}
    assert all(c.source_note_id for c in chunks)  # every chunk is citable


def test_type_filter_scopes_the_graph_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A note_type filter restricts the graph source; no anchor means no fingerprint hits."""
    _seed_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    store = _seed_store()
    monkeypatch.setattr(research_tools, "_reaction_store", lambda: store)

    chunks = asyncio.run(gather_evidence("yield", note_type="optimization-campaign")).chunks

    assert {c.source_note_id for c in chunks} == {"optimization-ester"}


def _seed_dated_graph(tmp_path: Path) -> None:
    """Two runs a fortnight apart, and one whose date nobody recorded."""
    for note_id, valid_from in (("reaction-old", "2026-03-01"), ("reaction-new", "2026-03-15")):
        (tmp_path / f"{note_id}.md").write_text(
            f"---\nid: {note_id}\ntype: reaction\nvalid_from: {valid_from}\n---\nyield noted.\n",
            encoding="utf-8",
        )
    (tmp_path / "undated.md").write_text(
        "---\nid: reaction-undated\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
    )


def test_date_window_scopes_the_sweep_to_a_period(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What have I tried in the last fortnight — unanswerable until the dates were filterable."""
    _seed_dated_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))

    chunks = asyncio.run(gather_evidence("yield", since="2026-03-10")).chunks

    assert {c.source_note_id for c in chunks} == {"reaction-new"}


def test_an_undated_note_is_excluded_from_a_windowed_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It cannot be shown to fall in the window, and the unwindowed sweep still finds it."""
    _seed_dated_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))

    windowed = asyncio.run(gather_evidence("yield", until="2026-03-31")).chunks
    everything = asyncio.run(gather_evidence("yield")).chunks

    assert "reaction-undated" not in {c.source_note_id for c in windowed}
    assert "reaction-undated" in {c.source_note_id for c in everything}


def test_a_malformed_date_argument_says_what_was_expected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad tool argument is a prompt-level mistake: the message has to be actionable."""
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))

    with pytest.raises(ValueError, match="since must be an ISO date"):
        asyncio.run(gather_evidence("yield", since="last Tuesday"))


def test_empty_when_nothing_matches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A query with no hits returns nothing — silence, never invented evidence."""
    _seed_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    store = _seed_store()
    monkeypatch.setattr(research_tools, "_reaction_store", lambda: store)

    assert asyncio.run(gather_evidence("no-such-term-xyz")).chunks == []


def test_sweep_is_capped_to_the_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A broad match over many notes is truncated to the configured chunk budget (token-frugal)."""
    for i in range(10):
        (tmp_path / f"n{i}.md").write_text(
            f"---\nid: reaction-{i}\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
        )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 3)

    chunks = asyncio.run(gather_evidence("yield")).chunks

    assert len(chunks) == 3


def test_sweep_ranks_by_confidence_before_truncating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A truncated sweep keeps the most-confident notes, not an arbitrary disk slice (KM-5)."""
    # Three notes all match "yield"; only confidence distinguishes them. Filenames sort
    # high<low<mid, so an *unranked* cap-2 would keep {high, low}; ranking must keep {high, mid}.
    (tmp_path / "high.md").write_text(
        "---\nid: reaction-high\ntype: reaction\nconfidence: 0.9\n---\nyield.\n", encoding="utf-8"
    )
    (tmp_path / "low.md").write_text(
        "---\nid: reaction-low\ntype: reaction\nconfidence: 0.1\n---\nyield.\n", encoding="utf-8"
    )
    (tmp_path / "mid.md").write_text(
        "---\nid: reaction-mid\ntype: reaction\nconfidence: 0.5\n---\nyield.\n", encoding="utf-8"
    )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 2)

    chunks = asyncio.run(gather_evidence("yield")).chunks

    assert {c.source_note_id for c in chunks} == {"reaction-high", "reaction-mid"}


def test_a_mounted_share_is_not_starved_by_a_larger_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mounted share is not starved by a larger graph; its surviving chunks are counted.

    A cap applied in config order can silently give one source zero chunks.
    """
    from chemclaw.ingest.documents.binding import load_binding
    from chemclaw.ingest.documents.index import InMemoryDocumentIndex
    from chemclaw.ingest.documents.retriever import ShareDocumentRetriever
    from chemclaw.ingest.documents.sync import sync_share

    for i in range(30):
        (tmp_path / f"n{i}.md").write_text(
            f"---\nid: reaction-{i}\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
        )
    mount = tmp_path / "share" / "Docs"
    mount.mkdir(parents=True)
    for i in range(5):
        (mount / f"doc{i}.md").write_text(f"Report {i}: the yield was measured.", encoding="utf-8")

    binding = {
        "mount": str(tmp_path / "share"),
        "roots": [{"path": "Docs"}],
        "extensions": [".md"],
        # This test is about rank fusion, not the gate — so the share says "anyone" out loud rather
        # than leaving it unsaid, which a binding may no longer do.
        "public": True,
    }
    index = InMemoryDocumentIndex()
    asyncio.run(sync_share("sharedrive", load_binding(binding), index))
    share = ShareDocumentRetriever(binding=binding, name="sharedrive", index=index)

    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 10)
    graph = research_tools._text_retrievers()
    monkeypatch.setattr(research_tools, "_text_retrievers", lambda: [*graph, share])

    chunks = asyncio.run(gather_evidence("yield")).chunks

    # Measured, not asserted in the abstract: round-robin gives each source half the budget, so a
    # graph six times the size of the share does not consume it. A flat cap in config order would
    # read `{"graph": 10}` here.
    assert Counter(chunk.retriever for chunk in chunks) == {"graph": 5, "sharedrive": 5}


def test_the_sweep_is_bounded_by_characters_and_not_only_by_a_chunk_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep is bounded by characters, not only by a chunk count.

    Chunk sizes differ several-fold across sources, so a count alone cannot bound cost.
    """
    for i in range(20):
        body = f"yield noted. {'padding ' * 60}"
        (tmp_path / f"n{i}.md").write_text(
            f"---\nid: reaction-{i}\ntype: reaction\n---\n{body}\n", encoding="utf-8"
        )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    # The graph leg is bounded by retrieval_top_k like every sibling; raised so the sweep-level
    # budgets under test are the binding ones.
    monkeypatch.setattr(settings, "retrieval_top_k", 40)
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 20)
    monkeypatch.setattr(settings, "gather_evidence_max_chars", 1_000)

    sweep = asyncio.run(gather_evidence("yield"))

    assert sweep.truncated_by == "chars", "the character budget must be able to bind first"
    assert len(sweep.chunks) < 20, "and it must actually cut the list"
    assert sweep.total_before_cap == 20, "while still saying how much there was"


def test_hitting_the_chunk_count_says_so_rather_than_looking_like_a_small_corpus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cut that does not announce itself reads as an honest absence.

    The rule `FingerprintSearch.hits_truncated` and `EvidenceChunk.conflicts_total` already follow.
    """
    for i in range(20):
        (tmp_path / f"n{i}.md").write_text(
            f"---\nid: reaction-{i}\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
        )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    # Raised past the fixture size so the sweep-level count cap is the truncation under test,
    # not the graph leg's own retrieval_top_k bound.
    monkeypatch.setattr(settings, "retrieval_top_k", 40)
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 5)

    sweep = asyncio.run(gather_evidence("yield"))

    assert (len(sweep.chunks), sweep.truncated_by, sweep.total_before_cap) == (5, "count", 20)


def test_one_oversized_chunk_is_returned_rather_than_reported_as_nothing_on_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty list means "nothing on file" here, so the budget may not produce one.

    The same clamp `KeepLastConversationGroupsEdit` makes, for the same reason.
    """
    (tmp_path / "n.md").write_text(
        f"---\nid: reaction-1\ntype: reaction\n---\nyield {'padding ' * 200}\n", encoding="utf-8"
    )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    monkeypatch.setattr(settings, "gather_evidence_max_chars", 10)

    sweep = asyncio.run(gather_evidence("yield"))

    assert len(sweep.chunks) == 1, "an over-budget first chunk still comes back"
    assert sweep.truncated_by is None, "and nothing was actually dropped, so nothing is claimed"


def test_the_character_budget_does_not_starve_a_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The character budget does not starve a source; survivors are counted per source."""
    from chemclaw.ingest.documents.binding import load_binding
    from chemclaw.ingest.documents.index import InMemoryDocumentIndex
    from chemclaw.ingest.documents.retriever import ShareDocumentRetriever
    from chemclaw.ingest.documents.sync import sync_share

    for i in range(30):
        (tmp_path / f"n{i}.md").write_text(
            f"---\nid: reaction-{i}\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
        )
    mount = tmp_path / "share" / "Docs"
    mount.mkdir(parents=True)
    for i in range(5):
        (mount / f"doc{i}.md").write_text(f"Report {i}: the yield was measured.", encoding="utf-8")
    binding = {
        "mount": str(tmp_path / "share"),
        "roots": [{"path": "Docs"}],
        "extensions": [".md"],
        "public": True,
    }
    index = InMemoryDocumentIndex()
    asyncio.run(sync_share("sharedrive", load_binding(binding), index))
    share = ShareDocumentRetriever(binding=binding, name="sharedrive", index=index)

    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 100)
    monkeypatch.setattr(settings, "gather_evidence_max_chars", 1_200)
    graph = research_tools._text_retrievers()
    monkeypatch.setattr(research_tools, "_text_retrievers", lambda: [*graph, share])

    sweep = asyncio.run(gather_evidence("yield"))

    assert sweep.truncated_by == "chars", "the fixture must actually exercise the character cap"
    surviving = Counter(chunk.retriever for chunk in sweep.chunks)
    # Both directions: a config-order cut starves the share, and a score-sorted cut starves the
    # graph (the share's RRF score outranks a note's confidence). This fixture pins the currency
    # change; the score-sorted shape is guarded by the test above.
    assert surviving["sharedrive"] > 0 and surviving["graph"] > 0, (
        f"a source was starved by the character budget: {dict(surviving)} — "
        "which is D-2026-08-01 reintroduced in a new currency"
    )


def test_the_budget_charges_the_whole_chunk_and_not_only_its_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget charges the whole serialized chunk, not only its content.

    Asserted as the cut moving when only non-content fields grow, so the serializer is not pinned.
    """
    for i in range(12):
        (tmp_path / f"n{i}.md").write_text(
            f"---\nid: reaction-{i}\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
        )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    monkeypatch.setattr(settings, "gather_evidence_max_chunks", 12)
    monkeypatch.setattr(settings, "gather_evidence_max_chars", 1_500)

    lean = asyncio.run(gather_evidence("yield"))

    # Same corpus, same content, but every chunk now carries a long provenance label. Nothing about
    # `content` changed, so a content-only budget would keep exactly as many chunks as before.
    real_chunks = interleave_dedup

    def _padded(ranked_lists: Any) -> Any:
        return [
            chunk.model_copy(update={"source": "warehouse:" + "x" * 400})
            for chunk in real_chunks(ranked_lists)
        ]

    monkeypatch.setattr(research_tools, "interleave_dedup", _padded)
    padded = asyncio.run(gather_evidence("yield"))

    assert lean.chunks, "sanity: the corpus answers at all"
    assert len(padded.chunks) < len(lean.chunks), (
        "growing a non-content field did not cost the budget anything, so the budget is measuring "
        f"content alone: {len(lean.chunks)} chunks before, {len(padded.chunks)} after"
    )


def test_the_sweep_reports_what_each_source_contributed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sources` carries the per-branch counts the fan-out used to drop at this boundary.

    Without them the model could not tell "the share found nothing", "the share isn't
    configured" and "the share declined" apart — three different answers rendered identically.
    """
    (tmp_path / "reaction").mkdir()
    (tmp_path / "reaction" / "reaction-a.md").write_text(
        "---\nid: reaction-a\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
    )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))

    sweep = asyncio.run(gather_evidence("yield"))

    assert sweep.sources.get("graph") == 1
    assert sweep.sources_skipped == {}


def test_gather_evidence_records_the_kept_half_of_the_source_metric_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`chemclaw_evidence_source_kept_total` is recorded by the real `gather_evidence` sweep.

    It is what makes a source surviving the merge with no chunks alertable, so its producer must be
    the production path, not only a direct call.
    """
    (tmp_path / "reaction").mkdir()
    (tmp_path / "reaction" / "reaction-a.md").write_text(
        "---\nid: reaction-a\ntype: reaction\n---\nyield noted.\n", encoding="utf-8"
    )
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))

    before = METRICS.value("chemclaw_evidence_source_kept_total")
    sweep = asyncio.run(gather_evidence("yield"))
    after = METRICS.value("chemclaw_evidence_source_kept_total")

    assert sweep.chunks, "sanity: the sweep actually found something to keep"
    assert after > before, (
        "gather_evidence did not move chemclaw_evidence_source_kept_total — the metric has no "
        "producer on its one production path"
    )


def test_a_share_authors_wikilink_reaches_the_model_as_its_target_only(tmp_path: Path) -> None:
    """A `[[note-id]]` in a share document is stripped like a note excerpt's, not passed verbatim.

    The evidence envelope is read by a model that could be steered by a link it takes for a real
    graph edge; a share's author is not the knowledge graph's.
    """
    from chemclaw.ingest.documents.binding import load_binding
    from chemclaw.ingest.documents.index import InMemoryDocumentIndex
    from chemclaw.ingest.documents.retriever import ShareDocumentRetriever
    from chemclaw.ingest.documents.sync import sync_share

    mount = tmp_path / "share" / "Docs"
    mount.mkdir(parents=True)
    (mount / "report.md").write_text(
        "The yield was measured; see [[reaction-secret]] and [[supports:reaction-other]].",
        encoding="utf-8",
    )
    binding = {
        "mount": str(tmp_path / "share"),
        "roots": [{"path": "Docs"}],
        "extensions": [".md"],
        "public": True,
    }
    index = InMemoryDocumentIndex()
    asyncio.run(sync_share("sharedrive", load_binding(binding), index))
    share = ShareDocumentRetriever(binding=binding, name="sharedrive", index=index)

    chunks = asyncio.run(share.retrieve("yield measured", {}))

    assert chunks, "the fixture must retrieve the document"
    text = " ".join(chunk.content for chunk in chunks)
    assert "[[" not in text, text
    assert "reaction-secret" in text and "reaction-other" in text


def _bound(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Make `names` the connector tools this deployment binds."""
    monkeypatch.setattr(research_tools, "connector_tool_names", lambda: list(names))


def test_a_sweep_says_what_it_read_and_names_the_corpus_tools_that_are_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sweep ends with a coverage line: the sources it asked and the tools for what it did not.

    The live run answered "no precedent" from 40 curated notes while the reaction corpus held
    thousands of records, because nothing in the result said the sweep had not looked there.
    """
    _seed_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    _bound(monkeypatch, "similar_reactions", "reagent_frequency", "unrelated_tool")

    sweep = asyncio.run(gather_evidence("yield"))

    assert sweep.chunks, "sanity: the sweep found something, so the line is not only an empty-case"
    assert sweep.coverage.startswith("Read: graph.")
    # Only the corpus tools this deployment binds, never one it lacks or one that is not a corpus.
    assert "`similar_reactions`" in sweep.coverage and "`reagent_frequency`" in sweep.coverage
    assert "substrate_precedent" not in sweep.coverage and "unrelated_tool" not in sweep.coverage
    # It reaches the model: a pydantic tool return arrives as its repr.
    assert "coverage" in repr(sweep) and sweep.model_dump()["coverage"] == sweep.coverage


def test_the_coverage_line_lists_the_fingerprint_source_when_an_anchor_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The line names every source the sweep asked, so an anchored sweep reads differently."""
    _seed_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    store = _seed_store()
    monkeypatch.setattr(research_tools, "_reaction_store", lambda: store)
    _bound(monkeypatch, "similar_reactions")

    sweep = asyncio.run(gather_evidence("yield", reaction_smiles=_ESTER))

    assert sweep.coverage.startswith("Read: graph, reaction-fingerprint.")


def test_no_coverage_line_points_at_a_corpus_tool_nothing_binds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no corpus tool bound the line is empty: it would only name data nobody can reach."""
    _seed_graph(tmp_path)
    monkeypatch.setattr(settings, "knowledge_dir", str(tmp_path))
    _bound(monkeypatch, "unrelated_tool")

    assert asyncio.run(gather_evidence("yield")).coverage == ""
    assert research_tools.coverage_line(["graph"]) == ""
