"""Synchronous CPU work must not run on the event loop that serves other requests.

The front door and each connector are one process on one event loop, so blocking work stops every
other turn. The tests assert that the blocking call runs on a different thread than the awaiting
coroutine, rather than measuring wall clock; each fails if the `asyncio.to_thread` hop is removed.
The chem tools' equivalents live with the `chem` server in `Chemclaw3-mcp`.
"""

import asyncio
import contextlib
import gc
import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from chemclaw.agent.subscriptions import Subscription
from chemclaw.kg import graph as corpus
from chemclaw.kg.note import Note, Relation
from chemclaw.science.calc.store import InMemoryStore


def _thread_recording(target: Any, seen: list[int]) -> Any:
    """Wrap `target` so every call records the thread it ran on, then delegates unchanged."""

    def _spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(threading.get_ident())
        return target(*args, **kwargs)

    return _spy


def test_the_rrho_arithmetic_runs_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The RRHO arithmetic runs off the event loop.

    Turning a Hessian into a free energy diagonalizes a 3N x 3N matrix, inside the connector's
    single-loop server and inside coroutine activities. Asserted on the thread it ran on.
    """
    from chemclaw.connectors.calc import compose
    from chemclaw.science.calc import thermo
    from tests.calc_server_fake import FakeCalcServer, install

    install(monkeypatch, FakeCalcServer())
    threads: list[int] = []
    monkeypatch.setattr(
        compose,
        "thermochemistry_from_hessian",
        _thread_recording(thermo.thermochemistry_from_hessian, threads),
    )

    async def _run() -> int:
        await compose.relax_to_minimum(InMemoryStore(), await compose.embed("CCO"), None)
        return threading.get_ident()

    loop_thread = asyncio.run(_run())
    assert threads and all(thread != loop_thread for thread in threads)


def test_gather_evidence_runs_its_sources_concurrently() -> None:
    """Independent retrievers are gathered, so the sweep costs the slowest source, not their sum.

    Asserted as overlap in time rather than a wall-clock threshold.
    """
    from chemclaw.agent import research_tools

    running = 0
    peak = 0

    class _SlowRetriever:
        """A retriever that reports how many of its peers were in flight alongside it."""

        source_id = "slow"
        # `SourceRetriever` declares `name`, which the fan-out reads to label each branch; the
        # double supplies it rather than the production path tolerating its absence.
        name = "slow"

        async def retrieve(self, query: str, filters: dict[str, str]) -> list[Any]:
            """Sleep like a real I/O-bound source, tracking concurrent occupancy."""
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            return []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            research_tools, "_text_retrievers", lambda: [_SlowRetriever(), _SlowRetriever()]
        )
        assert asyncio.run(research_tools.gather_evidence("anything")).chunks == []
    assert peak == 2


def _worst_loop_stall(coro_factory: Any) -> tuple[float, list[int]]:
    """Run a coroutine while sampling the loop, returning the worst stall in ms and the loop thread.

    The sampler wakes every 5 ms; actual wait minus requested wait is time the loop was held. That
    distinguishes a slow activity (fine) from one that stops the others sharing its loop.

    The garbage collector is frozen and off for the run. A full collection holds the interpreter
    lock for its whole pass, whichever thread triggers it: on the suite's heap of a few million
    objects (more under coverage) that is 1.5 s, and it falls in whichever test happens to cross
    the collector's threshold. That stalls every loop in the process whatever the code under test
    does, so it would turn this measurement into a measurement of the rest of the suite.
    """
    stalls: list[float] = []

    async def _sample(stop: asyncio.Event) -> None:
        while not stop.is_set():
            before = time.perf_counter()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), 0.005)
            stalls.append((time.perf_counter() - before - 0.005) * 1000)

    async def _run() -> list[int]:
        stop = asyncio.Event()
        sampler = asyncio.create_task(_sample(stop))
        await asyncio.sleep(0.02)  # let the sampler settle before the work starts
        await coro_factory()
        stop.set()
        await sampler
        return [threading.get_ident()]

    was_enabled = gc.isenabled()
    gc.freeze()
    gc.disable()
    try:
        loop_thread = asyncio.run(_run())
    finally:
        if was_enabled:
            gc.enable()
        gc.unfreeze()
    return max(stalls, default=0.0), loop_thread


#: How long a blocking stand-in waits for the event loop to answer before it concludes the loop is
#: held. Generous, so a starved runner still answers; well under the per-test timeout, so a held
#: loop fails as this file's assertion rather than as a timeout dump.
_LOOP_ANSWER_SECONDS = 30.0


class _LoopWitness:
    """A blocking stand-in that records whether the event loop served a callback while it ran.

    A stub calls `block()` where real work would block. It asks the loop to run a callback and
    waits for it: off the loop the callback runs as soon as the loop is scheduled, however loaded
    the machine; on the loop, or while the loop's thread waits synchronously on the call, it cannot
    run, so the wait runs out. "The loop stayed free" is an event here, not a wall-clock bound, so a
    shared runner's scheduling noise cannot fail it and no amount of it can pass a held loop.
    """

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.loop_thread: int | None = None
        self.answered: list[bool] = []

    def block(self) -> None:
        """Wait for the loop to run a callback; record whether it did."""
        assert self.loop is not None, "the witness was called outside `run`"
        if threading.get_ident() == self.loop_thread or not all(self.answered):
            # The loop is this thread, or it already failed to answer: the verdict is decided,
            # and waiting again could only spend the timeout once more.
            self.answered.append(False)
            return
        served = threading.Event()
        self.loop.call_soon_threadsafe(served.set)
        self.answered.append(served.wait(_LOOP_ANSWER_SECONDS))

    def run(self, coro_factory: Any) -> int:
        """Run `coro_factory()` on a fresh loop the stubs can reach; return the loop's thread."""

        async def _run() -> int:
            self.loop = asyncio.get_running_loop()
            self.loop_thread = threading.get_ident()
            await coro_factory()
            return self.loop_thread

        return asyncio.run(_run())

    def loop_stayed_free(self) -> bool:
        """Every blocking call saw the loop answer, and at least one call happened."""
        return bool(self.answered) and all(self.answered)


def test_the_digest_reads_and_matches_the_corpus_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`collect_digests` reads and matches the corpus off the event loop.

    `load_notes` and the O(subscriptions x notes) match are blocking, on a loop shared with other
    activities' heartbeats, including long searches that are costly to redeliver. The corpus holds
    a note the subscription matches, so the matching is observable: `_matches` records its thread
    and blocks like the read.
    """
    from chemclaw.durable import digest

    threads: list[int] = []
    matched_on: list[int] = []
    witness = _LoopWitness()

    def _slow_load(*args: Any, **kwargs: Any) -> list[Any]:
        threads.append(threading.get_ident())
        witness.block()
        return [Note(id="suzuki-run", type="reaction", created_by="agent", body="A Suzuki run.")]

    # One subscription, not zero: with none, `_match_corpus` returns before touching the corpus, so
    # a zero-subscription fixture would assert the offload of work the activity does not do.
    async def _one_subscription() -> list[Any]:
        return [Subscription(id=1, owner="u-1", query="suzuki")]

    async def _no_disputes(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(corpus, "load_notes", _slow_load)
    monkeypatch.setattr(digest, "all_subscriptions", _one_subscription)
    monkeypatch.setattr(digest, "conflict_index", _no_disputes)
    real_matches = digest._matches

    def _blocking_match(*args: Any, **kwargs: Any) -> Any:
        matched_on.append(threading.get_ident())
        witness.block()
        return real_matches(*args, **kwargs)

    monkeypatch.setattr(digest, "_matches", _blocking_match)

    loop_thread = witness.run(digest.collect_digests)

    assert threads, "the corpus read never happened"
    assert matched_on, "the subscription matched nothing, so the matching hop is not exercised"
    assert all(thread != loop_thread for thread in matched_on), (
        "collect_digests matched subscriptions against notes on the event loop"
    )
    assert witness.loop_stayed_free(), (
        "collect_digests held the worker's loop while it read or matched the corpus"
    )
    assert all(thread != loop_thread for thread in threads), (
        "collect_digests read the note corpus on the event loop"
    )


@pytest.mark.parametrize(
    "activity_name",
    [
        "build_campaign_notes_activity",
        "build_playbook_notes_activity",
        "build_optimization_notes_activity",
    ],
)
def test_the_memory_note_builders_run_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, activity_name: str
) -> None:
    """The memory note builders run off the event loop.

    Each ends in a corpus read after CPU-bound clustering over the reaction corpus. The builder
    puts the clustering and the retirement pairing in worker threads, and the store keeps its read
    off the loop. The clustering yields a note, so the read and the pairing both happen, and each
    blocks on its recorded thread until the loop answers.
    """
    from chemclaw.durable import memory_jobs
    from chemclaw.memory import jobs

    clustering = {
        "build_campaign_notes_activity": "_campaign_notes",
        "build_playbook_notes_activity": "_playbook_notes",
        "build_optimization_notes_activity": "_optimization_notes",
    }[activity_name]
    threads: list[int] = []
    reads: list[int] = []
    pairings: list[int] = []
    witness = _LoopWitness()

    def _blocking(seen: list[int], result: Any) -> Any:
        def _slow(*args: Any, **kwargs: Any) -> Any:
            seen.append(threading.get_ident())
            witness.block()
            return result

        return _slow

    built = Note(id="memory-note", type="campaign", created_by="agent", body="A built note.")

    async def _no_reactions() -> memory_jobs.CorpusRead:
        return memory_jobs.CorpusRead(reactions=[], complete=True)

    monkeypatch.setattr(memory_jobs, "read_corpus", _no_reactions)
    monkeypatch.setattr(jobs, clustering, _blocking(threads, [built]), raising=True)
    monkeypatch.setattr(corpus, "load_notes", _blocking(reads, []))
    monkeypatch.setattr(jobs, "supersede_updates", _blocking(pairings, []))

    loop_thread = witness.run(getattr(memory_jobs, activity_name))

    assert threads, "the clustering never ran"
    assert reads, "the corpus was never read, so the retirement pass was not exercised"
    assert pairings, "the retirement pairing never ran"
    assert witness.loop_stayed_free(), (
        f"{activity_name} held the worker's loop while it built its notes"
    )
    for stage, seen in (("clustering", threads), ("corpus read", reads), ("pairing", pairings)):
        assert all(thread != loop_thread for thread in seen), (
            f"{activity_name} ran its {stage} on the event loop"
        )


def _drop_directory(root: Any, files: int, payload: dict[str, Any]) -> Any:
    """`files` copies of one export payload in `root`, which is what a drop directory is."""
    import json as _json

    for index in range(files):
        (root / f"export-{index:03d}.json").write_text(_json.dumps(payload), encoding="utf-8")
    return root


#: How many export files each scan below reads. Three, because the block is injected per file
#: rather than measured off real parsing: what is being asserted is that the loop answers during
#: *every* file's work, and one file would not distinguish a threaded scan from a lucky yield.
_EXPORT_FILES = 3


def test_the_eln_json_adapter_scans_its_drop_directory_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The `eln-json` adapter scans its drop directory off the event loop.

    The glob, reads and parses ran as one block on the worker loop that also carries heartbeats and
    health endpoints, so a large corpus starves the heartbeat. The per-file cost is injected, so the
    assertion is whether the loop answers during it, not disk speed.
    """
    import chemclaw.ingest.eln.json_adapter as json_adapter

    _drop_directory(
        tmp_path,
        _EXPORT_FILES,
        {
            "id": "e",
            "timestamp": "2026-01-01T00:00:00Z",
            "reactants": [{"smiles": "CCO"}],
            "products": [{"smiles": "CCO"}],
        },
    )
    threads: list[int] = []
    witness = _LoopWitness()
    real = json_adapter._parse_timestamp

    def _slow(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        witness.block()
        return real(*args, **kwargs)

    monkeypatch.setattr(json_adapter, "_parse_timestamp", _slow)
    adapter = json_adapter.JsonExportAdapter(str(tmp_path))

    loop_thread = witness.run(lambda: adapter.fetch_new_entries(datetime(2020, 1, 1, tzinfo=UTC)))

    assert len(threads) == _EXPORT_FILES, "the drop directory was never read"
    assert witness.loop_stayed_free(), (
        "the ELN adapter held the worker's loop while it scanned its drop directory"
    )
    assert all(thread != loop_thread for thread in threads), (
        "the ELN adapter read its drop directory on the event loop"
    )


def test_the_ord_adapter_scans_its_drop_directory_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The same seam and the same scan, over the heavier files: 937.4 ms at 10,000 messages."""
    import chemclaw.ingest.eln.ord_adapter as ord_adapter

    _drop_directory(
        tmp_path,
        _EXPORT_FILES,
        {"reaction_id": "r", "provenance": {"record_created": {"time": {"value": "2026-01-01"}}}},
    )
    threads: list[int] = []
    witness = _LoopWitness()
    real = ord_adapter._created_at

    def _slow(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        witness.block()
        return real(*args, **kwargs)

    monkeypatch.setattr(ord_adapter, "_created_at", _slow)
    adapter = ord_adapter.OrdJsonAdapter(str(tmp_path))

    loop_thread = witness.run(lambda: adapter.fetch_new_entries(datetime(2020, 1, 1, tzinfo=UTC)))

    assert len(threads) == _EXPORT_FILES, "the drop directory was never read"
    assert witness.loop_stayed_free(), (
        "the ORD adapter held the worker's loop while it scanned its drop directory"
    )
    assert all(thread != loop_thread for thread in threads), (
        "the ORD adapter read its drop directory on the event loop"
    )


def test_the_commitment_export_is_read_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The portfolio mirror reads its whole export every sync: 595.1 ms at 10,000 files."""
    import chemclaw.ingest.commitments.json_export as json_export
    from chemclaw.ingest.commitments.models import Commitment

    _drop_directory(
        tmp_path,
        _EXPORT_FILES,
        {"commitments": [{"external_id": "c", "title": "t", "owner": "o"}]},
    )
    threads: list[int] = []
    witness = _LoopWitness()

    def _slow(*args: Any, **kwargs: Any) -> Any:
        threads.append(threading.get_ident())
        witness.block()
        return Commitment(*args, **kwargs)

    monkeypatch.setattr(json_export, "Commitment", _slow)
    source = json_export.JsonCommitmentExport(name="portfolio", path=str(tmp_path))

    loop_thread = witness.run(lambda: source.fetch_commitments(None))

    assert len(threads) == _EXPORT_FILES, "the export was never read"
    assert witness.loop_stayed_free(), (
        "the commitment export held the worker's loop while it was read"
    )
    assert all(thread != loop_thread for thread in threads), (
        "the commitment export was read on the event loop"
    )


def test_the_bo_activities_fit_their_surrogate_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The BO activities fit their surrogate off the event loop.

    A GP fit is pure synchronous CPU. Drives the two activities `BoCampaignWorkflow` runs every
    round, with BoFire stubbed: the property is where the fit runs, not its result.
    """
    import chemclaw.connectors.bo.activities as activities
    from chemclaw.science.bo.problem import (
        Candidate,
        ContinuousParameter,
        Objective,
        Observation,
        OptimizationProblem,
    )

    threads: list[int] = []
    witness = _LoopWitness()

    def _slow(*args: Any, **kwargs: Any) -> list[Candidate]:
        threads.append(threading.get_ident())
        witness.block()
        return [Candidate(params={"t": 1.0 * len(threads)})]

    monkeypatch.setattr(activities, "initial_candidates", _slow)
    monkeypatch.setattr(activities, "propose_candidates", _slow)

    problem = OptimizationProblem(
        parameters=[ContinuousParameter(name="t", lower=0.0, upper=100.0)],
        objectives=[Objective(name="y", direction="maximize")],
    )
    observations = [
        Observation(params={"t": float(i)}, value=float(i), provenance="measured") for i in range(5)
    ]

    async def _both() -> None:
        await activities.propose_initial(problem, 3, 1)
        await activities.propose_next(problem, observations, 1, 1)

    loop_thread = witness.run(_both)

    assert len(threads) == 2, "neither BoFire call ran"
    assert witness.loop_stayed_free(), "the campaign held its loop while it fitted its surrogate"
    assert all(thread != loop_thread for thread in threads), (
        "the campaign fitted its surrogate on the event loop"
    )


# A hub note: a few thousand neighbours, a tenth of them compounds that were retired and replaced.
_HUB_NEIGHBOURS = 3000
# Generous against the assembly's linear cost (a few ms on the loop's thread at worst, from sharing
# the interpreter with a worker), and far under what a pass quadratic in the neighbours costs on a
# loop (~700 ms at this size).
_HUB_STALL_BOUND_MS = 200.0


def test_expanding_a_hub_note_assembles_its_neighbours_off_the_event_loop(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`expand_note` on a hub does its assembly in a worker thread and keeps the loop responsive.

    Measured by a ticker on the loop while the tool runs over a warm corpus, so what is timed is
    the work done after the reads: indexing the links, building each neighbour's reference, and
    resolving the retired compounds to their successors.
    """
    from datetime import date

    from chemclaw.agent import graph_tools
    from chemclaw.core.config import settings
    from chemclaw.kg.store import note_store
    from tests.kg_repo import write_notes

    retired_every = 10

    def _is_retired(i: int) -> bool:
        return i % retired_every == 0

    # Retired compounds are `x<i>`, which sort after every current `n<i>`: the assembly visits ids
    # in order, so the current ones are one unbroken run with no await to hand the loop back.
    neighbour_ids = [f"x{i}" if _is_retired(i) else f"n{i}" for i in range(_HUB_NEIGHBOURS)]
    notes = [
        Note(
            id="hub",
            type="campaign",
            created_by="agent",
            relations=[Relation(rel="uses", to=target) for target in neighbour_ids],
            body="The hub.",
        )
    ]
    for i, neighbour in enumerate(neighbour_ids):
        if _is_retired(i):
            notes.append(
                Note(
                    id=neighbour,
                    type="compound",
                    created_by="agent",
                    valid_to=date(2020, 1, 1),
                    relations=[Relation(rel="superseded-by", to=f"s{i}")],
                    body="Retired.",
                )
            )
            notes.append(
                Note(
                    id=f"s{i}",
                    type="compound",
                    created_by="agent",
                    relations=[Relation(rel="supersedes", to=neighbour)],
                    body="Its replacement.",
                )
            )
        else:
            notes.append(Note(id=neighbour, type="reaction", created_by="agent", body="A run."))
    write_notes(tmp_path, *notes)
    monkeypatch.setattr(settings, "note_repo_dir", str(tmp_path))
    monkeypatch.setattr(settings, "knowledge_dir", ".")
    monkeypatch.setattr(settings, "graph_max_hops", 1)
    asyncio.run(note_store().graph())  # warm: the parse is not what is being timed

    assembled_on: list[int] = []
    monkeypatch.setattr(
        graph_tools, "_neighbor_ref", _thread_recording(graph_tools._neighbor_ref, assembled_on)
    )
    views: list[Any] = []

    async def _expand() -> None:
        views.append(await graph_tools.expand_note("hub", 1))

    # A pass that holds the loop does so on every pass (~700 ms at this size); a scheduler
    # preemption on a loaded runner lands on one pass. The least of three names the first, not
    # the second, so the bound can stay far under the regression and still not flake.
    passes = [_worst_loop_stall(_expand) for _ in range(3)]
    stall_ms = min(stall for stall, _thread in passes)
    loop_thread = passes[-1][1]

    view = views[-1]
    assert len(views) == len(passes)
    assert len(view.neighbors) == _HUB_NEIGHBOURS, "a retired compound stands for its successor"
    assert {ref.id for ref in view.neighbors if ref.id.startswith("s")} == {
        f"s{i}" for i in range(0, _HUB_NEIGHBOURS, retired_every)
    }
    assert assembled_on, "no neighbour reference was built"
    assert all(thread not in loop_thread for thread in assembled_on), (
        "expand_note built its neighbours on the event loop"
    )
    assert stall_ms < _HUB_STALL_BOUND_MS, (
        f"expand_note held the loop for {stall_ms:.0f} ms expanding a hub of {_HUB_NEIGHBOURS}"
    )


def test_the_stall_measurement_runs_with_the_collector_off_and_leaves_it_as_it_found_it() -> None:
    """No collection falls inside a measured run, and none is lost for later tests."""
    states: list[bool] = []

    async def _probe() -> None:
        states.append(gc.isenabled())

    assert gc.isenabled(), "a test left the collector off"
    _worst_loop_stall(_probe)
    assert states == [False]
    assert gc.isenabled()
    assert gc.get_freeze_count() == 0
