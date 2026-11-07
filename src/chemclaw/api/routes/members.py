"""Who may reach a session besides its owner — admitting, listing and removing members.

(`D-2026-09-27-in-a-shared-session-the-sender-governs`.) A member may read and send; every message
runs as its sender (roles, memories, spend caps). Membership grants reach, not authority: a plan is
decided by the person whose turn wrote it, and deleting or forking stays the owner's. Anyone the
session gate admits may list members; only the owner admits; the owner removes, or a member leaves.
A stranger gets the gate's 404.
"""

import logging
from typing import Annotated

from fastapi import BackgroundTasks, FastAPI, HTTPException, Path, Request, Response

from chemclaw.agent.activity import (
    QUIET_FLAGS,
    ActivityReader,
    SessionFlags,
    page_flags,
    reconcile_open_launches,
)
from chemclaw.agent.projects import project_store
from chemclaw.agent.session_members import session_member_store
from chemclaw.agent.session_store import SessionOwnerStore, owner_permits
from chemclaw.api import app as front_door
from chemclaw.api.deps import CurrentSession, CurrentUser, require_owner
from chemclaw.api.schemas import SessionMemberOut, SessionMembersOut, SharedSessionSummary
from chemclaw.api.state import state
from chemclaw.core.logging import log_event

logger = logging.getLogger(__name__)

# The member's Entra object id, as the owner names it. Stripped for `Principal.oid`'s reason: the
# turn reads its actor stripped, so a padded id stored here would name a person no request can be.
MemberId = Annotated[str, Path(min_length=1)]


async def list_members(session_id: str, live: CurrentSession) -> SessionMembersOut:
    """The session's owner and the members that owner admitted, earliest first."""
    members = await session_member_store().members(session_id)
    return SessionMembersOut(
        owner=live.owner,
        members=[SessionMemberOut(actor=m.actor, added_at=m.added_at) for m in members],
    )


async def add_member(
    session_id: str, actor: MemberId, principal: CurrentUser, live: CurrentSession
) -> Response:
    """Let `actor` into this session — the owner's act, and only the owner's.

    Idempotent. The owner cannot be admitted to their own session (409). A session with no recorded
    owner admits nobody.
    """
    require_owner(live, principal, session_id, "admit somebody")
    member = actor.strip()
    if not member:
        raise HTTPException(status_code=422, detail="a member is named by a non-blank actor id")
    if owner_permits(live.owner, member):
        raise HTTPException(status_code=409, detail="the owner is not a member of their session")
    await session_member_store().add(session_id, member)
    return Response(status_code=204)


async def remove_member(
    session_id: str, actor: MemberId, principal: CurrentUser, live: CurrentSession
) -> Response:
    """Take `actor` out of this session — the owner's act, or a member leaving.

    Effective on their next request (membership is read per request); a turn they already started
    runs to its end. 404 when `actor` was not a member.
    """
    member = actor.strip()
    if member != principal.oid:
        require_owner(live, principal, session_id, "remove somebody else")
    members = session_member_store()
    if member not in {m.actor for m in await members.members(session_id)}:
        raise HTTPException(status_code=404, detail="not a member of this session")
    # Their filing of it goes with their access: a placement they can no longer reach would still
    # count in their project. Unfiled first, so a failure between the two leaves a member who can
    # retry rather than a removed one whose stale filing nothing would ever clear.
    await project_store().place(member, session_id, None)
    if not await members.remove(session_id, member):
        raise HTTPException(status_code=404, detail="not a member of this session")
    log_event(
        logger,
        "session.member_removed",
        "%s removed %s from session %s",
        principal.oid or "-",
        member,
        session_id,
        actor=principal.oid,
        member=member,
        session=session_id,
    )
    return Response(status_code=204)


async def shared_sessions(
    request: Request, principal: CurrentUser, background: BackgroundTasks
) -> list[SharedSessionSummary]:
    """Every session somebody else owns that the caller has been let into, newest admission first.

    The counterpart to `GET /sessions`, which lists only owned sessions. Unpaged. Each row says
    whether a turn is running on it, how many of its jobs run, and where the caller filed it. A run
    Temporal has ended is closed after the response is sent, as on `GET /sessions`.
    """
    shared = await session_member_store().shared_with(principal.oid)
    flags: dict[str, SessionFlags] = {}
    if shared and isinstance(state(request).session_owners, SessionOwnerStore):
        ids = [row.session_id for row in shared]
        flags = await page_flags(principal.oid, ids)
        background.add_task(
            reconcile_open_launches, ActivityReader(), principal.oid, front_door.run_state, ids
        )
    return [
        SharedSessionSummary(
            session_id=row.session_id,
            owner=row.owner,
            title=row.title,
            added_at=row.added_at,
            turn_running=(row_flags := flags.get(row.session_id, QUIET_FLAGS)).turn_running,
            jobs_running=row_flags.jobs_running,
            project_id=row_flags.project_id,
        )
        for row in shared
    ]


def register(app: FastAPI) -> None:
    """Attach this module's routes to `app` — called once, by `create_app` only.

    App decorators, not an `APIRouter`; see `chemclaw/api/routes/jobs.py`'s `register`.
    """
    app.get("/sessions/shared")(shared_sessions)
    app.get("/sessions/{session_id}/members")(list_members)
    app.put("/sessions/{session_id}/members/{actor}", status_code=204)(add_member)
    app.delete("/sessions/{session_id}/members/{actor}", status_code=204)(remove_member)
