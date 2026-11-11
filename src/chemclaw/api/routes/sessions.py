"""Creating, listing and reading conversations — everything about a session except running it.

The turn stream itself is `chemclaw/api/routes/turns.py`; this module is the surrounding
lifecycle: mint a session (on a profile), list the caller's own, read a transcript back, attach a
working file, and discover which profiles exist. Every session-scoped route resolves ownership
through `chemclaw.api.deps` before doing anything (404 for a non-owner, no existence leak).
"""

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)

from chemclaw.agent.activity import (
    QUIET_FLAGS,
    ActivityReader,
    page_flags,
    reconcile_open_launches,
)
from chemclaw.agent.attachments import (
    AttachmentError,
    AttachmentSummary,
    AttachmentUnavailable,
    default_attachment_store,
    parse_attachment_off_loop,
    summarize,
)
from chemclaw.agent.profiles import DEFAULT_PROFILE, get_profile, registered_profile_names
from chemclaw.agent.projects import PROJECT_ID_MAX_CHARS, ProjectStore, project_store
from chemclaw.agent.session import TurnSession
from chemclaw.agent.session_fork import SessionForkError, fork_session
from chemclaw.agent.session_store import (
    SessionOwnerStore,
    decode_session_cursor,
    encode_session_cursor,
    owner_permits,
)
from chemclaw.api import app as front_door
from chemclaw.api.auth import Principal
from chemclaw.api.deps import (
    CurrentSession,
    CurrentUser,
    OwnedSession,
    require_owner,
    resolve_owned_session,
    resolve_session,
)
from chemclaw.api.runner import settle_interrupted_turns
from chemclaw.api.schemas import (
    SessionIn,
    SessionOut,
    SessionPatchIn,
    SessionSummary,
    TranscriptMessage,
    _transcript,
)
from chemclaw.api.state import (
    SessionOwners,
    SessionTurns,
    _claim_turn_slot,
    _release_turn_claim,
    _release_turn_slot,
    claim_holder,
    state,
)
from chemclaw.core.access_policy import active_policy
from chemclaw.core.config import settings
from chemclaw.core.logging import log_event

logger = logging.getLogger(__name__)

# Where the next page's cursor is returned. `GET /sessions` answers a bare JSON array that clients
# parse as one, so a header is the additive place for it. A bare cursor rather than an RFC 8288
# `Link` URL: the service sits behind the UI's BFF, so any URL built here would name a path the
# browser cannot use.
_NEXT_CURSOR = "X-Next-Cursor"


def _tombstone_owner() -> str:
    """An owner string a deleted session's cached handle can be parked under, matching nobody.

    Random per delete so it cannot collide with any `oid`, and truthy so `_owner_authorizes`
    compares it rather than taking the dev-mode "no recorded owner, so anyone" branch.
    """
    return f"deleted:{uuid.uuid4().hex}"


async def create_session(
    request: Request,
    principal: CurrentUser,
    body: SessionIn | None = None,
) -> SessionOut:
    """Start a new conversation session and return its id (requires an authenticated user).

    An optional `profile` picks the configured agent. It is resolved here so an unknown name is a
    400 now rather than a 500 on the first turn, and it is fixed for the session's life so the
    thread keeps matching its own history.
    """
    front = state(request)
    session_id = uuid.uuid4().hex
    profile = body.profile if body is not None else None
    _refuse_unentitled_profile(profile or DEFAULT_PROFILE.name, principal)
    if profile is not None:
        try:
            # Resolved against the registry here, so a test's injected factory cannot make an
            # unknown name look valid.
            get_profile(profile)
        except ValueError as exc:  # a caller error, not a server fault
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Persist ownership first (durable path only), so the session reattaches after a restart
    # even if the pod dies before the first turn writes any history.
    if front.session_owners is not None:
        await front.session_owners.record(session_id, principal.oid, profile)
    front.live_sessions.add(session_id, TurnSession(session_id=session_id), principal.oid, profile)
    return SessionOut(session_id=session_id)


def _refuse_unentitled_profile(profile: str, principal: Principal) -> None:
    """403 when the access policy opens `profile` to none of the caller's roles.

    A profile only narrows an agent, so what it guards is the harness autonomy and the tool subset
    a deployment chose to put behind it. The default profile is a name like any other.
    """
    policy = active_policy()
    if settings.entra_required and policy is not None:
        if not policy.permits_profile(principal.roles, profile):
            raise HTTPException(status_code=403, detail="this profile is not open to your roles")


async def fork_session_route(
    request: Request,
    session_id: str,
    principal: CurrentUser,
    live: OwnedSession,
) -> SessionOut:
    """Branch this session onto a new one carrying its whole history, and return the new id.

    Owner only: a shared session holds other people's words, so a member gets 403 (a stranger 404).
    The fork inherits the parent's profile, never one from the request. Durable stores only. A turn
    in flight is a 409: the copy spans several statements, so the route holds the turn slot
    (in-process, then durable) and releases both in a `finally`.
    """
    front = state(request)
    if front.session_owners is None:
        raise HTTPException(
            status_code=501,
            detail="forking needs a durable session store; this deployment has none configured",
        )
    # Nothing may sit between this claim and the `try`: the reservation never expires, so only that
    # `finally` gives it back. `actor=None`: a hold that excludes a turn is not a turn and must not
    # count against the per-actor cap.
    slot = _claim_turn_slot(front.active_turns, session_id, actor=None)
    if slot is None:
        raise HTTPException(
            status_code=409,
            detail="a turn is running on this session; stop it before forking the session",
        )
    claims: SessionTurns | None = front.turn_claims
    claimed = False
    try:
        if claims is not None:
            claimed = await claims.claim(
                session_id, claim_holder(slot), settings.service_turn_claim_lease_seconds
            )
            if not claimed:
                raise HTTPException(
                    status_code=409,
                    detail="a turn is running on this session; stop it before forking the session",
                )
        child_id = await fork_session(session_id, principal.oid, live.profile)
    except SessionForkError as exc:  # a caller error: nothing to fork from yet
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    finally:
        # Release the in-process slot first: it never expires, so losing it is permanent, while a
        # second cancellation inside the awaited durable release below costs at most one lease.
        _release_turn_slot(front.active_turns, session_id, slot)
        if claimed and claims is not None:
            # Shielded release: this `finally` also runs on cancellation, where a bare `await` would
            # raise at its first suspension point.
            await _release_turn_claim(claims, session_id, claim_holder(slot))
    front.live_sessions.add(child_id, TurnSession(session_id=child_id), principal.oid, live.profile)
    log_event(
        logger,
        "session.forked",
        "session %s forked onto %s",
        session_id,
        child_id,
        session_id=session_id,
        forked_session_id=child_id,
    )
    return SessionOut(session_id=child_id)


async def list_sessions(
    request: Request,
    principal: CurrentUser,
    response: Response,
    background: BackgroundTasks,
    after: str = "",
    project: Annotated[str | None, Query(max_length=PROJECT_ID_MAX_CHARS)] = None,
) -> list[SessionSummary]:
    """One page of the caller's own sessions, newest first — the conversation list.

    Read from the durable ownership registry `resolve_session` authorizes against (empty under the
    in-memory store), ordered by last activity; never-used sessions are not listed.
    `service_max_listed_sessions` is the page; `after` resumes from a keyset cursor, and
    `X-Next-Cursor` on a full page says there may be more. Each row says whether a turn is running
    on it, how many of its jobs are running and which of the caller's projects it is filed in.

    `project` lists instead the conversations the caller filed in that project of theirs, shared
    ones included (`owned` says which); a project that is not theirs is a 404.

    The row flags are read as stored; a run Temporal has ended is closed after the response is sent
    (the next read shows it), so a slow broker never delays the list.
    """
    owners: SessionOwners | None = state(request).session_owners
    if project is not None:
        return await _project_sessions(owners, principal, response, background, project, after)
    if owners is None:
        return []
    # Paging needs `page_for_owner`, which only the durable `SessionOwnerStore` has. Every shipped
    # configuration builds one; the other arm serves registries injected through `create_app` in
    # tests, answers one page, and advertises no cursor it could not honour.
    if isinstance(owners, SessionOwnerStore):
        try:
            rows = await owners.page_for_owner(principal.oid, after=after or None)
        except ValueError as exc:  # a cursor this service did not mint
            raise HTTPException(status_code=422, detail="not a session cursor") from exc
        if len(rows) == settings.service_max_listed_sessions:
            # A full page is the only evidence there might be more; the next request answers for
            # free.
            last_id, _, last_activity = rows[-1][:3]
            response.headers[_NEXT_CURSOR] = encode_session_cursor(last_activity, last_id)
        ids = [row[0] for row in rows]
        flags = await page_flags(principal.oid, ids)
        _reconcile_after_response(background, principal, ids)
    elif after:
        raise HTTPException(status_code=422, detail="this session registry cannot resume a listing")
    else:
        rows = await owners.list_for_owner(principal.oid)
        flags = {}
    # The profile is not part of a session's summary (it feeds `GET /plans/pending`), so drop it.
    return [
        SessionSummary(
            session_id=session_id,
            created_at=created_at,
            updated_at=updated_at,
            title=title,
            turn_running=(row_flags := flags.get(session_id, QUIET_FLAGS)).turn_running,
            jobs_running=row_flags.jobs_running,
            project_id=row_flags.project_id,
        )
        for session_id, created_at, updated_at, title, _ in rows
    ]


def _reconcile_after_response(
    background: BackgroundTasks, principal: Principal, session_ids: list[str]
) -> None:
    """Close the page's launches that Temporal says have ended, once the response has gone out.

    Bounded and never raising (`reconcile_open_launches`); only the next read shows the result.
    """
    if session_ids:
        background.add_task(
            reconcile_open_launches,
            ActivityReader(),
            principal.oid,
            front_door.run_state,
            session_ids,
        )


async def _project_sessions(
    owners: SessionOwners | None,
    principal: Principal,
    response: Response,
    background: BackgroundTasks,
    project: str,
    after: str,
) -> list[SessionSummary]:
    """The conversations `principal` filed in their project `project`, one keyset page.

    404 for a project that is not theirs, before anything else is read, so the answer is the same
    for a stranger's project and a made-up id.
    """
    store = project_store()
    if await store.get(principal.oid, project) is None:
        raise HTTPException(status_code=404, detail="no such project")
    if not isinstance(owners, SessionOwnerStore):
        return []
    try:
        cursor = decode_session_cursor(after) if after else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="not a session cursor") from exc
    rows = await store.sessions_in(
        principal.oid, project, after=cursor, limit=settings.service_max_listed_sessions
    )
    if len(rows) == settings.service_max_listed_sessions:
        response.headers[_NEXT_CURSOR] = encode_session_cursor(
            rows[-1].updated_at, rows[-1].session_id
        )
    ids = [row.session_id for row in rows]
    flags = await page_flags(principal.oid, ids)
    _reconcile_after_response(background, principal, ids)
    return [
        SessionSummary(
            session_id=row.session_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
            title=row.title,
            turn_running=flags.get(row.session_id, QUIET_FLAGS).turn_running,
            jobs_running=flags.get(row.session_id, QUIET_FLAGS).jobs_running,
            project_id=project,
            owned=row.owner == principal.oid,
        )
        for row in rows
    ]


async def patch_session(
    request: Request,
    session_id: str,
    body: SessionPatchIn,
    principal: CurrentUser,
    live: CurrentSession,
) -> SessionSummary:
    """Rename a conversation (its owner) and/or file it in one of the caller's own projects.

    `title` is shared by everyone in the conversation, so a member who sends it gets 403 and
    nothing is applied, even if `project_id` came with it. `project_id` is the caller's own filing:
    their project or `null`, and a project that is not theirs is a 404. Renaming needs the durable
    store (501 without it); filing works on either. The filing is written first and is the only
    write that can be refused, so a refused request has renamed nothing.
    """
    sent = body.model_fields_set
    owners = state(request).session_owners
    if "title" in sent:
        require_owner(live, principal, session_id, "rename it")
        if not isinstance(owners, SessionOwnerStore):
            raise HTTPException(
                status_code=501,
                detail="renaming needs a durable session store; this deployment has none",
            )
    store = project_store()
    if "project_id" in sent:
        if not await store.place(principal.oid, session_id, body.project_id):
            raise HTTPException(status_code=404, detail="no such project")
        log_event(
            logger,
            "session.filed",
            "%s filed session %s in project %s",
            principal.oid or "-",
            session_id,
            body.project_id or "(none)",
            actor=principal.oid,
            session=session_id,
            project=body.project_id,
        )
    if "title" in sent and body.title is not None and isinstance(owners, SessionOwnerStore):
        # The caller is the expected owner, so the statement itself refuses anyone else; an
        # owner-less dev-mode row (which the gate opened to anyone) is expected to have none.
        if not await owners.rename(session_id, principal.oid if live.owner else None, body.title):
            raise HTTPException(status_code=404, detail="no such session")
        log_event(
            logger,
            "session.renamed",
            "%s renamed session %s",
            principal.oid or "-",
            session_id,
            actor=principal.oid,
            session=session_id,
            title_chars=len(body.title),
        )
    return await _summary_of(owners, store, principal, session_id, live.owner)


async def _summary_of(
    owners: SessionOwners | None,
    store: ProjectStore,
    principal: Principal,
    session_id: str,
    live_owner: str | None,
) -> SessionSummary:
    """The session as the caller now sees it, from the durable row where there is one.

    404 when the durable store has no such row (deleted meanwhile): there is no summary to invent.
    Without a durable store only the filing and the live handle's owner are known, so the session's
    times are unknown and reported as now.
    """
    placed = (await store.placements(principal.oid, [session_id])).get(session_id)
    if isinstance(owners, SessionOwnerStore):
        found = await owners.summary(session_id)
        if found is None:
            raise HTTPException(status_code=404, detail="no such session")
        flags = (await page_flags(principal.oid, [session_id])).get(session_id, QUIET_FLAGS)
        return SessionSummary(
            session_id=session_id,
            created_at=found.created_at,
            updated_at=found.updated_at or found.created_at,
            title=found.title,
            turn_running=flags.turn_running,
            jobs_running=flags.jobs_running,
            project_id=placed,
            owned=owner_permits(found.owner, principal.oid),
        )
    now = datetime.now(UTC)
    return SessionSummary(
        session_id=session_id,
        created_at=now,
        updated_at=now,
        project_id=placed,
        owned=owner_permits(live_owner, principal.oid),
    )


async def get_messages(
    request: Request,
    session_id: str,
    live: CurrentSession,
) -> list[TranscriptMessage]:
    """One session's stored transcript, in order — what a client reads back after a reload.

    Gated by `resolve_session`; read through the agent's own history provider so read and write
    cannot drift. Each message carries its tool calls; a `result_ref` is advertised only if
    `fetchable_refs` (read once) says the full result can still be served.
    """
    history = state(request).history
    # Mark a turn whose process died as `interrupted`; a turn whose claim is still live is left
    # alone.
    await settle_interrupted_turns(history, session_id, state=live.session.state)
    stored = await history.get_messages(session_id, state=live.session.state)
    return _transcript(stored, fetchable=await front_door.fetchable_refs(session_id))


async def delete_session(
    request: Request,
    session_id: str,
    principal: CurrentUser,
) -> Response:
    """Delete one conversation and everything keyed by it — the owner's own erasure.

    `resolve_owned_session` gates it: a non-reader gets the same 404 as an unknown id, a member 403.
    Removes only what belongs to the conversation, never the person's memory or the retained audit
    tier. A turn in flight is a 409 (the turn slot is held for the sweep), and the live handle is
    replaced by an unmatchable one (`_tombstone_owner`).
    """
    front = state(request)
    # Nothing may sit between this claim and the `try`: only that `finally` gives it back.
    # `actor=None`: this hold excludes a turn, it is not one.
    slot = _claim_turn_slot(front.active_turns, session_id, actor=None)
    if slot is None:
        raise HTTPException(
            status_code=409,
            detail="a turn is running on this session; stop it before deleting the session",
        )
    claims: SessionTurns | None = front.turn_claims
    claimed = False
    try:
        lease = settings.service_turn_claim_lease_seconds
        if claims is not None:
            claimed = await claims.claim(session_id, claim_holder(slot), lease)
            if not claimed:
                raise HTTPException(
                    status_code=409,
                    detail="a turn is running on this session; stop it before deleting the session",
                )
        owners = front.session_owners
        removed = (
            await owners.delete_session(session_id) if isinstance(owners, SessionOwnerStore) else {}
        )
        # `_resolve_session` consults the live handle first and the cache has no invalidation
        # channel, so overwrite it with an unmatchable owner; otherwise this pod would keep serving
        # the deleted conversation. Sibling pods find out on their next durable lookup.
        front.live_sessions.add(session_id, TurnSession(session_id=session_id), _tombstone_owner())
        log_event(
            logger,
            "session.deleted",
            "deleted session %s for %s: %d durable row(s)",
            session_id,
            principal.oid or "-",
            sum(removed.values()),
            actor=principal.oid,
            session=session_id,
            rows=sum(removed.values()),
        )
    finally:
        # The slot first, for the reason `fork_session_route`'s `finally` gives.
        _release_turn_slot(front.active_turns, session_id, slot)
        if claimed and claims is not None:
            # Ordinarily a no-op (the sweep deleted the claim row); here for when the sweep raised,
            # so the session does not refuse its owner's turns for a whole lease. Shielded, as in
            # the fork route.
            await _release_turn_claim(claims, session_id, claim_holder(slot))
    return Response(status_code=204)


async def upload_attachment(
    session_id: str,
    file: UploadFile,
    principal: CurrentUser,
) -> AttachmentSummary:
    """Attach a working file to a conversation.

    Stored in `session_attachments` when sessions are durable, so any replica can serve it;
    `principal` is recorded so an erasure reaches it. Working material, not knowledge. A PNG or
    JPEG (by its bytes) is kept as a picture and summarized without an excerpt. Unsupported
    formats are a 422 naming what is supported; oversize bodies a 413 from `BodySizeLimit`. Parsing
    runs in a bounded worker thread (`parse_attachment_off_loop`), since a hostile file can hold a
    CPU for seconds; past the cap an upload gets a retryable 503.
    """
    raw = await file.read()
    try:
        attachment = await parse_attachment_off_loop(
            file.filename or "upload", raw, file.content_type
        )
    except AttachmentError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AttachmentUnavailable as exc:
        # 503, not 422: the file is fine and the client should retry.
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    await default_attachment_store().add(session_id, attachment, uploaded_by=principal.oid)
    return summarize(attachment, attachment.text[: settings.note_excerpt_chars])


async def profiles(
    principal: CurrentUser,
) -> list[str]:
    """The specialized agents a session may be started as.

    Read from the in-memory profile registry, not `load_profiles()`: that returns only newly
    registered profiles (empty after startup) and does blocking file I/O. The registry is already
    sorted and includes `default`, which no file declares. Under an access policy only the profiles
    the caller's roles open are listed.
    """
    names = registered_profile_names()
    policy = active_policy()
    if settings.entra_required and policy is not None:
        return [n for n in names if policy.permits_profile(principal.roles, n)]
    return names


def register(app: FastAPI) -> None:
    """Attach this module's routes to `app` — called once, by `create_app` only.

    Registered on the app rather than via the lazy `include_router`, which would hide routes from
    tests that walk the route table and disable `app.dependency_overrides`.
    """
    app.post("/sessions")(create_session)
    app.get(
        "/sessions",
        responses={
            404: {"description": "`project` names no project of the caller's."},
        },
    )(list_sessions)
    app.patch(
        "/sessions/{session_id}",
        responses={
            403: {"description": "`title` sent by a member: only the owner renames."},
            404: {"description": "No such conversation, or `project_id` is not the caller's."},
            501: {"description": "`title` needs the durable session store; none is configured."},
        },
    )(patch_session)
    app.get("/sessions/{session_id}/messages")(get_messages)
    app.delete(
        "/sessions/{session_id}", status_code=204, dependencies=[Depends(resolve_owned_session)]
    )(delete_session)
    app.post("/sessions/{session_id}/fork")(fork_session_route)
    app.post("/sessions/{session_id}/attachments", dependencies=[Depends(resolve_session)])(
        upload_attachment
    )
    app.get("/profiles")(profiles)
