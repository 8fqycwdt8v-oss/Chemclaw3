"""Projects and per-person placement, and renaming a conversation.

The contract is about whose rows a request can reach: a project is its creator's alone, a member of
a shared conversation files it in their own project without touching the owner's, only the owner
renames, and deleting a project unplaces and never deletes. The store contract runs in process; the
routes run in process and over Postgres (skipped without it, `tests/pg.py`).
"""

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage

from chemclaw.agent import job_launches, projects
from chemclaw.agent.projects import (
    InMemoryProjectStore,
    PostgresProjectStore,
    ProjectLimitReached,
)
from chemclaw.agent.session_members import session_member_store
from chemclaw.agent.session_store import (
    PostgresHistoryProvider,
    SessionOwnerStore,
    SessionTurnClaims,
)
from chemclaw.api.app import create_app
from chemclaw.api.auth import Principal, require_principal
from chemclaw.api.schemas import ProjectIn, SessionPatchIn
from chemclaw.core import db
from chemclaw.core.config import settings
from tests.pg import migrated_db_or_skip

pytestmark = pytest.mark.usefixtures("leaves_no_conversations")


_RUN = uuid.uuid4().hex[:8]
_ALICE = Principal(oid=f"alice-prj-{_RUN}", upn="alice@corp", roles=frozenset())
_BOB = Principal(oid=f"bob-prj-{_RUN}", upn="bob@corp", roles=frozenset())


def _no_connectors(_profile: str | None = None) -> list[Any]:
    """No connectors: these routes never run a turn, and dialling a fleet would be a hang."""
    return []


class _AsPrincipal(TestClient):
    """A client that authenticates as one person, though several share an app.

    The auth gate is an app-wide dependency override, so two clients on one app would both act as
    whoever was made last; this sets the caller before every request instead.
    """

    def __init__(self, app: FastAPI, principal: Principal) -> None:
        """Bind the client to `app` as `principal`."""
        super().__init__(app)
        self._principal = principal

    def request(self, *args: Any, **kwargs: Any) -> Any:
        """Send the request as this client's person."""
        self.app.dependency_overrides[require_principal] = lambda: self._principal  # type: ignore[attr-defined]
        return super().request(*args, **kwargs)


def _client(app: FastAPI, principal: Principal) -> TestClient:
    """A client whose requests arrive as `principal`."""
    return _AsPrincipal(app, principal)


@pytest.fixture
def in_process() -> Iterator[None]:
    """A fresh in-process project and membership registry, as in a memory-store deployment."""
    projects.project_store.cache_clear()
    session_member_store.cache_clear()
    yield
    projects.project_store.cache_clear()
    session_member_store.cache_clear()


@pytest.fixture
def durable(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Process-wide stores on Postgres, as a durable deployment has them."""
    monkeypatch.setattr(settings, "session_store", "postgres")
    for factory in (session_member_store, projects.project_store, job_launches.job_launch_store):
        factory.cache_clear()
    yield
    for factory in (session_member_store, projects.project_store, job_launches.job_launch_store):
        factory.cache_clear()


def _durable_app() -> FastAPI:
    """The front door over the real session store."""
    return create_app(
        owner_store=SessionOwnerStore(),
        turn_claims=SessionTurnClaims(),
        connector_factory=_no_connectors,
        graph_factory=lambda *args, **kwargs: None,
    )


def _memory_app() -> FastAPI:
    """The front door with in-process sessions."""
    return create_app(connector_factory=_no_connectors, graph_factory=lambda *a, **k: None)


# --- the store contract (in process) ---------------------------------------------------------


async def test_a_project_is_its_creators_alone() -> None:
    """Another person's id reads as absent for every operation."""
    store = InMemoryProjectStore()
    mine = await store.create("alice", "Suzuki", "#112233", None)
    assert await store.get("bob", mine.id) is None
    assert await store.update("bob", mine.id, name="stolen") is None
    assert await store.delete("bob", mine.id) is False
    assert await store.place("bob", "s-1", mine.id) is False
    assert (await store.get("alice", mine.id)) is not None
    assert await store.for_owner("bob", include_archived=True) == []


async def test_update_changes_only_the_fields_given_and_archive_is_reversible() -> None:
    """A partial update leaves the rest alone; `archived` sets and clears `archived_at`."""
    store = InMemoryProjectStore()
    made = await store.create("alice", "Suzuki", "#112233", 3)
    renamed = await store.update("alice", made.id, name="Heck")
    assert renamed is not None and (renamed.name, renamed.color, renamed.position) == (
        "Heck",
        "#112233",
        3,
    )
    archived = await store.update("alice", made.id, archived=True)
    assert archived is not None and archived.archived_at is not None
    assert [p.id for p in await store.for_owner("alice", include_archived=False)] == []
    unarchived = await store.update("alice", made.id, archived=False)
    assert unarchived is not None and unarchived.archived_at is None


async def test_projects_are_capped_per_person_and_ordered_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cap is per owner, and a project made without a position goes last."""
    monkeypatch.setattr(projects, "PROJECTS_MAX_PER_USER", 2)
    store = InMemoryProjectStore()
    first = await store.create("alice", "a", "", None)
    second = await store.create("alice", "b", "", None)
    assert second.position == first.position + 1
    with pytest.raises(ProjectLimitReached):
        await store.create("alice", "c", "", None)
    await store.create("bob", "bobs", "", None)  # another person's cap is their own


async def test_deleting_a_project_unplaces_its_conversations() -> None:
    """Filing is per person and survives nothing the project does not."""
    store = InMemoryProjectStore()
    mine = await store.create("alice", "p", "", None)
    assert await store.place("alice", "s-1", mine.id)
    assert (await store.get("alice", mine.id)) is not None
    assert (await store.placements("alice", ["s-1", "s-2"])) == {"s-1": mine.id}
    assert await store.delete("alice", mine.id)
    assert await store.placements("alice", ["s-1"]) == {}


# --- the routes, in process ------------------------------------------------------------------


def test_project_crud_over_http(in_process: None) -> None:
    """Create, list, patch and delete one's own projects; nobody else's is reachable."""
    app = _memory_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)

    created = alice.post("/projects", json={"name": "  Suzuki   screen ", "color": "#aabbcc"})
    assert created.status_code == 201
    project = created.json()
    assert project["name"] == "Suzuki screen" and project["session_count"] == 0

    assert [p["id"] for p in alice.get("/projects").json()] == [project["id"]]
    assert bob.get("/projects").json() == []

    path = f"/projects/{project['id']}"
    assert bob.patch(path, json={"name": "x"}).status_code == 404
    assert bob.delete(path).status_code == 404
    patched = alice.patch(path, json={"archived": True, "position": 4})
    assert patched.json()["archived_at"] is not None and patched.json()["position"] == 4
    assert alice.get("/projects").json() == []
    assert len(alice.get("/projects", params={"include_archived": True}).json()) == 1

    assert alice.delete(path).status_code == 204
    assert alice.delete(path).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 121},
        {"name": "bad\x00name"},
        {"name": "ok", "color": "red; drop table"},
        {"name": "ok", "color": "#12345"},
        {"name": "ok", "position": -1},
        {"name": "ok", "position": "first"},
    ],
)
def test_a_project_is_refused_when_its_fields_are_out_of_bounds(
    in_process: None, body: dict[str, Any]
) -> None:
    """Lengths, characters and colours are bounded at the door, not by a database error."""
    assert _client(_memory_app(), _ALICE).post("/projects", json=body).status_code == 422


def test_a_patch_must_send_something_and_may_not_null_a_field(in_process: None) -> None:
    """Absent means unchanged; `null` is not a value for any field."""
    app = _memory_app()
    alice = _client(app, _ALICE)
    project = alice.post("/projects", json={"name": "p"}).json()
    path = f"/projects/{project['id']}"
    assert alice.patch(path, json={}).status_code == 422
    assert alice.patch(path, json={"name": None}).status_code == 422
    assert alice.patch(path, json={"color": ""}).json()["color"] == ""


def test_the_project_cap_is_a_409(in_process: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the cap a create says so."""
    monkeypatch.setattr(projects, "PROJECTS_MAX_PER_USER", 1)
    alice = _client(_memory_app(), _ALICE)
    assert alice.post("/projects", json={"name": "one"}).status_code == 201
    assert alice.post("/projects", json={"name": "two"}).status_code == 409


def test_a_member_files_a_shared_conversation_in_their_own_project_but_cannot_rename_it(
    in_process: None,
) -> None:
    """Filing is the caller's own; the title is the owner's, and a refused patch applies nothing."""
    app = _memory_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    session_id = alice.post("/sessions").json()["session_id"]
    assert alice.put(f"/sessions/{session_id}/members/{_BOB.oid}").status_code == 204
    alices = alice.post("/projects", json={"name": "alice's"}).json()["id"]
    bobs = bob.post("/projects", json={"name": "bob's"}).json()["id"]
    path = f"/sessions/{session_id}"

    # A member's filing works, and is theirs alone.
    assert bob.patch(path, json={"project_id": bobs}).json()["project_id"] == bobs
    assert alice.patch(path, json={"project_id": alices}).json()["project_id"] == alices
    assert bob.patch(path, json={"project_id": bobs}).json()["project_id"] == bobs

    # A project that is not the caller's is a 404, whoever owns the conversation.
    assert bob.patch(path, json={"project_id": alices}).status_code == 404
    assert alice.patch(path, json={"project_id": bobs}).status_code == 404

    # The title is the owner's: refused whole, so the project in the same body is not applied.
    other = bob.post("/projects", json={"name": "another"}).json()["id"]
    refused = bob.patch(path, json={"title": "mine now", "project_id": other})
    assert refused.status_code == 403
    assert bob.patch(path, json={"project_id": bobs}).json()["project_id"] == bobs

    # Unfiling is `null`; an unknown conversation is a 404 for everybody.
    assert bob.patch(path, json={"project_id": None}).json()["project_id"] is None
    assert bob.patch("/sessions/nope", json={"project_id": bobs}).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"title": None},
        {"title": ""},
        {"title": "  "},
        {"title": "x" * 201},
        {"title": "a\x07b"},
    ],
)
def test_a_rename_must_be_a_real_name(in_process: None, body: dict[str, Any]) -> None:
    """Nothing sent, a null, a blank, an over-long or a control-character title are all 422."""
    alice = _client(_memory_app(), _ALICE)
    session_id = alice.post("/sessions").json()["session_id"]
    assert alice.patch(f"/sessions/{session_id}", json=body).status_code == 422


def test_renaming_needs_the_durable_store(in_process: None) -> None:
    """In process there is no stored title to change: a clear 501 rather than a silent no-op."""
    alice = _client(_memory_app(), _ALICE)
    session_id = alice.post("/sessions").json()["session_id"]
    assert alice.patch(f"/sessions/{session_id}", json={"title": "new"}).status_code == 501


# --- over Postgres ---------------------------------------------------------------------------


async def _conversation(session_id: str, owner: str) -> None:
    """A session that exists and has been spoken in."""
    await SessionOwnerStore().record(session_id, owner)
    await PostgresHistoryProvider().save_messages(session_id, [HumanMessage(content="hello")])


async def test_the_owner_renames_and_everyone_in_the_conversation_sees_the_new_title(
    durable: None,
) -> None:
    """The title is shared: the owner's rename is what a member then reads."""
    await migrated_db_or_skip()
    sid = f"prj-rename-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    assert alice.put(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 204

    assert bob.patch(f"/sessions/{sid}", json={"title": "hijack"}).status_code == 403
    done = alice.patch(f"/sessions/{sid}", json={"title": "  Ligand   screen "})
    assert done.status_code == 200 and done.json()["title"] == "Ligand screen"
    assert [r["title"] for r in alice.get("/sessions").json() if r["session_id"] == sid] == [
        "Ligand screen"
    ]
    shared = [r for r in bob.get("/sessions/shared").json() if r["session_id"] == sid]
    assert shared[0]["title"] == "Ligand screen"
    # A stranger cannot even tell the conversation exists.
    stranger = _client(app, Principal(oid=f"eve-{_RUN}"))
    assert stranger.patch(f"/sessions/{sid}", json={"title": "x"}).status_code == 404


async def test_placement_is_per_person_and_listed_by_project_for_owner_and_member(
    durable: None,
) -> None:
    """Alice's and Bob's filings of one conversation are independent, in every listing."""
    await migrated_db_or_skip()
    sid = f"prj-place-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    alice.put(f"/sessions/{sid}/members/{_BOB.oid}")
    a_proj = alice.post("/projects", json={"name": "alice's"}).json()["id"]
    b_proj = bob.post("/projects", json={"name": "bob's"}).json()["id"]

    assert alice.patch(f"/sessions/{sid}", json={"project_id": a_proj}).status_code == 200
    assert bob.patch(f"/sessions/{sid}", json={"project_id": b_proj}).status_code == 200

    own = {r["session_id"]: r for r in alice.get("/sessions").json()}
    assert own[sid]["project_id"] == a_proj
    shared = {r["session_id"]: r for r in bob.get("/sessions/shared").json()}
    assert shared[sid]["project_id"] == b_proj

    in_alice = alice.get("/sessions", params={"project": a_proj}).json()
    assert [(r["session_id"], r["owned"], r["project_id"]) for r in in_alice] == [
        (sid, True, a_proj)
    ]
    in_bob = bob.get("/sessions", params={"project": b_proj}).json()
    assert [(r["session_id"], r["owned"], r["project_id"]) for r in in_bob] == [
        (sid, False, b_proj)
    ]
    # Somebody else's project, or none at all, is a 404 and never an empty list.
    assert alice.get("/sessions", params={"project": b_proj}).status_code == 404
    assert alice.get("/sessions", params={"project": "nope"}).status_code == 404
    # The project's count is the caller's own filing.
    counts = {p["id"]: p["session_count"] for p in alice.get("/projects").json()}
    assert counts[a_proj] == 1

    # A member removed from the conversation no longer lists it, though the filing row remains.
    alice.delete(f"/sessions/{sid}/members/{_BOB.oid}")
    assert bob.get("/sessions", params={"project": b_proj}).json() == []


async def test_deleting_a_project_unplaces_and_deleting_a_conversation_removes_its_filings(
    durable: None,
) -> None:
    """Neither deletion reaches the other side: the conversation survives a project delete."""
    await migrated_db_or_skip()
    keep, gone = f"prj-keep-{_RUN}", f"prj-gone-{_RUN}"
    await _conversation(keep, _ALICE.oid)
    await _conversation(gone, _ALICE.oid)
    app = _durable_app()
    alice = _client(app, _ALICE)
    project = alice.post("/projects", json={"name": "doomed"}).json()["id"]
    for sid in (keep, gone):
        alice.patch(f"/sessions/{sid}", json={"project_id": project})

    assert alice.delete(f"/sessions/{gone}").status_code == 204
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT session_id FROM session_placement WHERE project_id = %s", (project,)
        )
        assert [r[0] for r in await cursor.fetchall()] == [keep], (
            "deleting a session kept its filing"
        )
    assert alice.get("/projects").json()[0]["session_count"] == 1

    assert alice.delete(f"/projects/{project}").status_code == 204
    surviving = {r["session_id"]: r for r in alice.get("/sessions").json()}
    assert keep in surviving and surviving[keep]["project_id"] is None


async def test_the_database_itself_refuses_a_placement_in_somebody_elses_project() -> None:
    """The composite foreign key makes cross-person placement impossible whatever the route does."""
    await migrated_db_or_skip()
    sid = f"prj-fk-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    store = PostgresProjectStore()
    theirs = await store.create(_BOB.oid, "bobs", "", None)
    async with db.connection(settings.postgres_dsn) as conn:
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            await conn.execute(
                "INSERT INTO session_placement (actor, session_id, project_id) VALUES (%s, %s, %s)",
                (_ALICE.oid, sid, theirs.id),
            )
    assert await store.place(_ALICE.oid, sid, theirs.id) is False


async def test_the_durable_project_cap_holds_per_person(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cap is part of the insert, so it holds without a read-then-write race."""
    await migrated_db_or_skip()
    store = PostgresProjectStore()
    owner = f"capped-{_RUN}"
    monkeypatch.setattr(projects, "PROJECTS_MAX_PER_USER", 2)
    await store.create(owner, "a", "", None)
    await store.create(owner, "b", "", None)
    with pytest.raises(ProjectLimitReached):
        await store.create(owner, "c", "", None)
    assert [p.name for p in await store.for_owner(owner, include_archived=True)] == ["a", "b"]
    await store.create(f"other-{_RUN}", "x", "", None)


# --- the cap under concurrency ---------------------------------------------------------------


async def test_concurrent_creates_cannot_pass_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Twice as many simultaneous creates as the cap allows still leave exactly the cap.

    Each create counts the rows committed when its statement began, so without the per-owner lock
    every one of a simultaneous burst sees the same count and all pass.
    """
    await migrated_db_or_skip()
    monkeypatch.setattr(projects, "PROJECTS_MAX_PER_USER", 3)
    store = PostgresProjectStore()
    owner = f"burst-{_RUN}"

    outcomes = await asyncio.gather(
        *(store.create(owner, f"p{n}", "", None) for n in range(12)), return_exceptions=True
    )

    made = [o for o in outcomes if not isinstance(o, BaseException)]
    refused = [o for o in outcomes if isinstance(o, ProjectLimitReached)]
    assert len(made) == 3 and len(refused) == 9, outcomes
    assert len(await store.for_owner(owner, include_archived=True)) == 3
    # One person's burst never holds up or counts against another's.
    await store.create(f"calm-{_RUN}", "x", "", None)


# --- filing: who may, and what a refusal leaves behind ---------------------------------------


def _count(client: TestClient, project_id: str) -> int:
    """How many conversations the caller has filed in `project_id`."""
    return int(
        next(p["session_count"] for p in client.get("/projects").json() if p["id"] == project_id)
    )


async def _placements(session_id: str) -> list[tuple[str, str]]:
    """`(actor, project_id)` of every filing of a conversation."""
    async with db.connection(settings.postgres_dsn) as conn:
        cursor = await conn.execute(
            "SELECT actor, project_id FROM session_placement WHERE session_id = %s", (session_id,)
        )
        return [(str(r[0]), str(r[1])) for r in await cursor.fetchall()]


async def test_removing_a_member_removes_their_filing_of_the_conversation(durable: None) -> None:
    """A filing they can no longer reach would otherwise keep counting in their project."""
    await migrated_db_or_skip()
    sid = f"prj-leave-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    alice.put(f"/sessions/{sid}/members/{_BOB.oid}")
    a_proj = alice.post("/projects", json={"name": "a"}).json()["id"]
    b_proj = bob.post("/projects", json={"name": "b"}).json()["id"]
    alice.patch(f"/sessions/{sid}", json={"project_id": a_proj})
    bob.patch(f"/sessions/{sid}", json={"project_id": b_proj})
    assert _count(bob, b_proj) == 1

    assert alice.delete(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 204

    assert await _placements(sid) == [(_ALICE.oid, a_proj)], "Alice's filing must stay"
    assert _count(bob, b_proj) == 0


async def test_a_member_who_leaves_takes_their_filing_with_them(in_process: None) -> None:
    """The same on the in-process store, where leaving is the member's own act."""
    app = _memory_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    sid = alice.post("/sessions").json()["session_id"]
    alice.put(f"/sessions/{sid}/members/{_BOB.oid}")
    mine = bob.post("/projects", json={"name": "b"}).json()["id"]
    bob.patch(f"/sessions/{sid}", json={"project_id": mine})
    assert _count(bob, mine) == 1

    assert bob.delete(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 204
    assert _count(bob, mine) == 0


@pytest.mark.parametrize("durable_app", [False, True], ids=["in-process", "postgres"])
async def test_a_stranger_and_a_removed_member_can_file_nothing(
    durable_app: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Filing needs access to the conversation: 404, and not one row written."""
    if durable_app:
        await migrated_db_or_skip()
        monkeypatch.setattr(settings, "session_store", "postgres")
    for factory in (session_member_store, projects.project_store, job_launches.job_launch_store):
        factory.cache_clear()
    try:
        app = _durable_app() if durable_app else _memory_app()
        alice, bob = _client(app, _ALICE), _client(app, _BOB)
        stranger = _client(app, Principal(oid=f"eve-prj-{_RUN}"))
        if durable_app:
            sid = f"prj-stranger-{_RUN}"
            await _conversation(sid, _ALICE.oid)
        else:
            sid = alice.post("/sessions").json()["session_id"]
        alice.put(f"/sessions/{sid}/members/{_BOB.oid}")
        alice.delete(f"/sessions/{sid}/members/{_BOB.oid}")  # a member who was removed
        mine = stranger.post("/projects", json={"name": "mine"}).json()["id"]
        bobs = bob.post("/projects", json={"name": "bobs"}).json()["id"]

        assert stranger.patch(f"/sessions/{sid}", json={"project_id": mine}).status_code == 404
        assert bob.patch(f"/sessions/{sid}", json={"project_id": bobs}).status_code == 404

        store = projects.project_store()
        assert await store.placements(f"eve-prj-{_RUN}", [sid]) == {}
        assert await store.placements(_BOB.oid, [sid]) == {}
        if durable_app:
            assert await _placements(sid) == []
            # The store refuses on its own account too, whatever route called it.
            assert await store.place(_BOB.oid, sid, bobs) is False
    finally:
        for factory in (
            session_member_store,
            projects.project_store,
            job_launches.job_launch_store,
        ):
            factory.cache_clear()


async def test_a_refused_filing_leaves_the_title_as_it_was(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The project is written first, so a request that cannot be filed renames nothing."""
    await migrated_db_or_skip()
    sid = f"prj-atomic-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    alice = _client(_durable_app(), _ALICE)
    project = alice.post("/projects", json={"name": "p"}).json()["id"]
    assert alice.patch(f"/sessions/{sid}", json={"title": "Before"}).status_code == 200

    # The project goes between the request starting and the write.
    async def vanished(self: Any, actor: str, session_id: str, project_id: str | None) -> bool:
        return False

    monkeypatch.setattr(PostgresProjectStore, "place", vanished)
    refused = alice.patch(f"/sessions/{sid}", json={"title": "After", "project_id": project})

    assert refused.status_code == 404
    assert [r["title"] for r in alice.get("/sessions").json() if r["session_id"] == sid] == [
        "Before"
    ]


async def test_a_foreign_or_unknown_project_is_a_404_before_anything_is_renamed(
    durable: None,
) -> None:
    """Someone else's project id is refused the same way as a made-up one, with no rename."""
    await migrated_db_or_skip()
    sid = f"prj-foreign-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    theirs = bob.post("/projects", json={"name": "bobs"}).json()["id"]
    alice.patch(f"/sessions/{sid}", json={"title": "Before"})

    for project_id in (theirs, "made-up"):
        refused = alice.patch(f"/sessions/{sid}", json={"title": "After", "project_id": project_id})
        assert refused.status_code == 404
    assert await _placements(sid) == []
    assert [r["title"] for r in alice.get("/sessions").json() if r["session_id"] == sid] == [
        "Before"
    ]


# --- bounds ----------------------------------------------------------------------------------


def test_project_ids_in_requests_are_bounded(in_process: None) -> None:
    """A made-up id of any length is refused outright rather than compared and echoed."""
    alice = _client(_memory_app(), _ALICE)
    sid = alice.post("/sessions").json()["session_id"]
    long = "x" * (projects.PROJECT_ID_MAX_CHARS + 1)
    assert alice.patch(f"/sessions/{sid}", json={"project_id": long}).status_code == 422
    assert alice.get("/sessions", params={"project": long}).status_code == 422
    fits = "x" * projects.PROJECT_ID_MAX_CHARS
    assert alice.patch(f"/sessions/{sid}", json={"project_id": fits}).status_code == 404
    assert alice.get("/sessions", params={"project": fits}).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 121},
        {"name": "bad\x00name"},
        {"color": "red; drop table"},
        {"color": "#12345"},
        {"position": -1},
        {"position": 1_000_001},
        {"position": "first"},
        {"archived": None},
    ],
)
def test_a_project_patch_is_bounded_like_a_create(in_process: None, body: dict[str, Any]) -> None:
    """PATCH holds the same limits as POST: a refused field is a 422, not a database error."""
    alice = _client(_memory_app(), _ALICE)
    path = f"/projects/{alice.post('/projects', json={'name': 'p'}).json()['id']}"
    assert alice.patch(path, json=body).status_code == 422


def test_the_limits_themselves_are_accepted(in_process: None) -> None:
    """The boundary values are fine: name 120, position 0 and 1,000,000, title 200."""
    app = _memory_app()
    alice = _client(app, _ALICE)
    name = "n" * 120
    made = alice.post("/projects", json={"name": name, "position": 1_000_000})
    assert made.status_code == 201 and made.json()["name"] == name
    path = f"/projects/{made.json()['id']}"
    assert alice.patch(path, json={"position": 0}).json()["position"] == 0
    assert alice.patch(path, json={"position": 1_000_000, "name": name}).status_code == 200
    assert alice.post("/projects", json={"name": "x", "position": 0}).status_code == 201


async def test_a_title_of_exactly_the_longest_length_is_accepted(durable: None) -> None:
    """200 characters renames; 201 does not."""
    await migrated_db_or_skip()
    sid = f"prj-title-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    alice = _client(_durable_app(), _ALICE)
    assert alice.patch(f"/sessions/{sid}", json={"title": "t" * 200}).json()["title"] == "t" * 200
    assert alice.patch(f"/sessions/{sid}", json={"title": "t" * 201}).status_code == 422


# --- one person cannot reach another's projects ----------------------------------------------


async def test_another_persons_project_is_untouched_by_every_project_route(durable: None) -> None:
    """Bob's PATCH, DELETE, filing and listing of Alice's project change and reveal nothing."""
    await migrated_db_or_skip()
    sid = f"prj-iso-{_RUN}"
    await _conversation(sid, _BOB.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    theirs = alice.post("/projects", json={"name": "alices", "color": "#112233"}).json()
    async with db.connection(settings.postgres_dsn) as conn:
        before = await (
            await conn.execute("SELECT t::text FROM projects t WHERE id = %s", (theirs["id"],))
        ).fetchall()

    assert bob.patch(f"/projects/{theirs['id']}", json={"name": "taken"}).status_code == 404
    assert bob.delete(f"/projects/{theirs['id']}").status_code == 404
    assert bob.patch(f"/sessions/{sid}", json={"project_id": theirs["id"]}).status_code == 404
    assert bob.get("/sessions", params={"project": theirs["id"]}).status_code == 404
    assert theirs["id"] not in str(bob.get("/projects", params={"include_archived": True}).json())

    async with db.connection(settings.postgres_dsn) as conn:
        after = await (
            await conn.execute("SELECT t::text FROM projects t WHERE id = %s", (theirs["id"],))
        ).fetchall()
    assert after == before and before, "Bob's requests changed or removed Alice's project"
    assert await _placements(sid) == [], "nothing was filed in Alice's project"


def test_a_foreign_project_listing_is_a_404_on_the_in_process_store_too(in_process: None) -> None:
    """The same answer on both backends, so the id is no oracle on either."""
    app = _memory_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    theirs = alice.post("/projects", json={"name": "alices"}).json()["id"]
    assert bob.get("/sessions", params={"project": theirs}).status_code == 404
    assert bob.get("/sessions", params={"project": "made-up"}).status_code == 404


# --- paging a project's conversations --------------------------------------------------------


async def test_a_projects_conversations_page_by_keyset_even_when_activity_times_tie(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Equal `updated_at` values order by id, and no row is repeated or skipped across pages."""
    await migrated_db_or_skip()
    monkeypatch.setattr(settings, "service_max_listed_sessions", 2)
    app = _durable_app()
    alice = _client(app, _ALICE)
    project = alice.post("/projects", json={"name": "paged"}).json()["id"]
    ids = [f"prj-page-{n}-{_RUN}" for n in range(5)]
    for sid in ids:
        await _conversation(sid, _ALICE.oid)
        alice.patch(f"/sessions/{sid}", json={"project_id": project})
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "UPDATE session_owners SET updated_at = '2026-01-01T00:00:00Z' "
            "WHERE session_id = ANY(%s)",
            (ids,),
        )
        await conn.commit()

    seen: list[str] = []
    cursor = ""
    for _ in range(6):
        page = alice.get("/sessions", params={"project": project, "after": cursor})
        assert page.status_code == 200
        seen += [r["session_id"] for r in page.json()]
        cursor = page.headers.get("X-Next-Cursor", "")
        if not cursor:
            break
    assert sorted(seen) == sorted(ids) and len(seen) == len(set(seen)), seen
    assert seen == sorted(ids, reverse=True), "ties must come out in id order"

    assert (
        alice.get("/sessions", params={"project": project, "after": "garbage"}).status_code == 422
    )


async def test_a_short_page_advertises_no_next_cursor_and_a_full_one_does(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`X-Next-Cursor` appears only when a full page might have more behind it."""
    await migrated_db_or_skip()
    monkeypatch.setattr(settings, "service_max_listed_sessions", 2)
    alice = _client(_durable_app(), _ALICE)
    project = alice.post("/projects", json={"name": "short"}).json()["id"]
    for n in range(2):
        sid = f"prj-short-{n}-{_RUN}"
        await _conversation(sid, _ALICE.oid)
        alice.patch(f"/sessions/{sid}", json={"project_id": project})
    full = alice.get("/sessions", params={"project": project})
    assert len(full.json()) == 2 and "X-Next-Cursor" in full.headers
    end = alice.get(
        "/sessions", params={"project": project, "after": full.headers["X-Next-Cursor"]}
    )
    assert end.json() == [] and "X-Next-Cursor" not in end.headers


async def test_the_count_is_what_the_listing_shows_not_every_filing_row(durable: None) -> None:
    """A filing left by a lost membership, or of a never-used conversation, is not counted."""
    await migrated_db_or_skip()
    shared, unused = f"prj-count-shared-{_RUN}", f"prj-count-unused-{_RUN}"
    await _conversation(shared, _ALICE.oid)
    await SessionOwnerStore().record(unused, _BOB.oid)  # never spoken in
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    assert alice.put(f"/sessions/{shared}/members/{_BOB.oid}").status_code in (200, 204)
    project = bob.post("/projects", json={"name": "bobs"}).json()["id"]
    assert bob.patch(f"/sessions/{shared}", json={"project_id": project}).status_code == 200
    assert await PostgresProjectStore().place(_BOB.oid, unused, project) is True
    assert _count(bob, project) == 1  # the shared one; the unused conversation is not listed

    # The membership goes without the filing following it (as any path that deletes the row).
    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute(
            "DELETE FROM session_members WHERE session_id = %s AND actor = %s",
            (shared, _BOB.oid),
        )
        await conn.commit()
    assert (_BOB.oid, project) in await _placements(shared), "the stale filing is the premise"
    assert bob.get("/sessions", params={"project": project}).json() == []
    assert _count(bob, project) == 0


# --- names ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "Lab \U0001f9d1‍\U0001f52c",  # a ZWJ emoji sequence
        "می‌خواهم",  # Persian, ZWNJ inside the word
        "اردو‌نام",  # Urdu
        "क्‍ष",  # Devanagari with ZWJ
        "A‏B‎",  # right/left marks
        "Café – résumé",
    ],
)
def test_real_scripts_and_emoji_with_joiners_are_valid_names(name: str) -> None:
    assert ProjectIn(name=name).name == name
    assert SessionPatchIn(title=name).title == name


@pytest.mark.parametrize(
    "name",
    [
        "a\x07b",
        "a\u0000b",
        "a\ud800b",
        "ab",
        "a͸b",  # unassigned
        "‮txt.exe",  # right-to-left override
        "a‪b‬",
        "a⁦b⁩",
        "⠀",  # braille blank
        "ㅤㅤ",  # hangul filler
        "​‍",  # only zero-width characters
        "́",  # a lone combining mark
    ],
)
def test_control_direction_override_and_blank_looking_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        ProjectIn(name=name)
    with pytest.raises(ValueError):
        SessionPatchIn(title=name)


# --- the summary a PATCH returns ---------------------------------------------------------------


async def test_a_members_patch_says_it_is_not_theirs_and_a_vanished_row_is_a_404(
    durable: None,
) -> None:
    """`owned` comes from the stored owner; there is no summary to invent for a deleted row."""
    await migrated_db_or_skip()
    sid = f"prj-owned-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    assert alice.put(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 204
    mine = bob.post("/projects", json={"name": "b"}).json()["id"]

    as_member = bob.patch(f"/sessions/{sid}", json={"project_id": mine})
    as_owner = alice.patch(f"/sessions/{sid}", json={"project_id": None})
    assert as_member.status_code == 200 and as_member.json()["owned"] is False
    assert as_owner.status_code == 200 and as_owner.json()["owned"] is True

    async with db.connection(settings.postgres_dsn) as conn:
        await conn.execute("DELETE FROM session_owners WHERE session_id = %s", (sid,))
        await conn.commit()
    from chemclaw.api.routes import sessions as routes_sessions

    with pytest.raises(HTTPException) as gone:
        await routes_sessions._summary_of(
            SessionOwnerStore(), projects.project_store(), _BOB, sid, _ALICE.oid
        )
    assert gone.value.status_code == 404


async def test_a_rename_is_the_owners_in_the_statement_itself(durable: None) -> None:
    """Even a caller that forgot the gate cannot rename another person's conversation."""
    await migrated_db_or_skip()
    sid = f"prj-rename-sql-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    store = SessionOwnerStore()
    assert await store.rename(sid, _BOB.oid, "taken") is False
    assert (await store.summary(sid)).title is None  # type: ignore[union-attr]
    assert await store.rename(sid, _ALICE.oid, "mine") is True
    assert (await store.summary(sid)).title == "mine"  # type: ignore[union-attr]


# --- the audit trail of writes -----------------------------------------------------------------


async def test_project_session_and_filing_writes_leave_an_audit_line(
    durable: None, caplog: pytest.LogCaptureFixture
) -> None:
    """Who did what to which object, for every write a person can make to their own structure."""
    await migrated_db_or_skip()
    sid = f"prj-audit-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    alice = _client(_durable_app(), _ALICE)
    caplog.set_level("INFO")

    project = alice.post("/projects", json={"name": "audited"}).json()["id"]
    alice.patch(f"/projects/{project}", json={"name": "renamed", "color": "teal"})
    alice.patch(f"/sessions/{sid}", json={"project_id": project, "title": "named"})
    alice.delete(f"/projects/{project}")

    events = {
        getattr(r, "event", None): r
        for r in caplog.records
        if getattr(r, "event", "").startswith(("project.", "session."))
    }
    assert set(events) >= {
        "project.created",
        "project.updated",
        "session.filed",
        "session.renamed",
        "project.deleted",
    }
    assert events["project.updated"].fields == ["color", "name"]  # type: ignore[attr-defined]
    for record in events.values():
        assert getattr(record, "actor", None) == _ALICE.oid


# --- removing a member --------------------------------------------------------------------------


async def test_a_failure_while_unfiling_leaves_the_member_a_member(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filing goes first: if that step fails, nobody is left removed with a stale filing."""
    await migrated_db_or_skip()
    sid = f"prj-order-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice = _client(app, _ALICE)
    alice.put(f"/sessions/{sid}/members/{_BOB.oid}")

    async def failing(self: Any, *args: Any) -> bool:
        raise ConnectionError("the database dropped")

    real_place = PostgresProjectStore.place
    monkeypatch.setattr(PostgresProjectStore, "place", failing)
    with pytest.raises(ConnectionError):
        alice.delete(f"/sessions/{sid}/members/{_BOB.oid}")

    members = await session_member_store().members(sid)
    assert [m.actor for m in members] == [_BOB.oid]
    monkeypatch.setattr(PostgresProjectStore, "place", real_place)
    assert alice.delete(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 204
    assert alice.delete(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 404


async def test_the_statement_refuses_a_members_rename_even_if_the_route_skipped_its_gate(
    durable: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route hands the statement the caller, not the stored owner, so it is a real check."""
    await migrated_db_or_skip()
    from chemclaw.api.routes import sessions as routes_sessions

    sid = f"prj-gate-{_RUN}"
    await _conversation(sid, _ALICE.oid)
    app = _durable_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    assert alice.put(f"/sessions/{sid}/members/{_BOB.oid}").status_code == 204
    monkeypatch.setattr(routes_sessions, "require_owner", lambda *args, **kwargs: None)

    assert bob.patch(f"/sessions/{sid}", json={"title": "hijack"}).status_code == 404
    assert (await SessionOwnerStore().summary(sid)).title is None  # type: ignore[union-attr]


def test_an_in_process_members_patch_does_not_claim_the_conversation(in_process: None) -> None:
    """`owned` is the caller's relation to the conversation on the in-process store too."""
    app = _memory_app()
    alice, bob = _client(app, _ALICE), _client(app, _BOB)
    sid = alice.post("/sessions").json()["session_id"]
    alice.put(f"/sessions/{sid}/members/{_BOB.oid}")
    mine = bob.post("/projects", json={"name": "b"}).json()["id"]

    assert bob.patch(f"/sessions/{sid}", json={"project_id": mine}).json()["owned"] is False
    assert alice.patch(f"/sessions/{sid}", json={"project_id": None}).json()["owned"] is True
