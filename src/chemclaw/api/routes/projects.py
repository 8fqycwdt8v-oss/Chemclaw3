"""A person's projects: folders for their conversations, visible to nobody else.

Every route acts on the caller's own rows only; a project id that is not the caller's is a 404, the
same as an unknown one, so ids are no oracle. Filing a conversation in a project is
`PATCH /sessions/{id}` (`api/routes/sessions.py`), because it is a fact about that conversation as
this person sees it. Deleting a project unplaces its conversations and deletes none of them.
"""

import logging
from typing import Any

from fastapi import FastAPI, HTTPException, Response

from chemclaw.agent.projects import (
    UNSET,
    Project,
    ProjectLimitReached,
    project_store,
)
from chemclaw.api.deps import CurrentUser
from chemclaw.api.schemas import ProjectIn, ProjectOut, ProjectPatchIn
from chemclaw.core.config import settings
from chemclaw.core.logging import log_event

logger = logging.getLogger(__name__)


def project_out(project: Project) -> ProjectOut:
    """A stored project as the wire shape (its owner is the caller and is not repeated)."""
    return ProjectOut(
        id=project.id,
        name=project.name,
        color=project.color,
        position=project.position,
        created_at=project.created_at,
        archived_at=project.archived_at,
        session_count=project.session_count,
    )


async def list_projects(principal: CurrentUser, include_archived: bool = False) -> list[ProjectOut]:
    """The caller's projects in their order, hiding archived ones unless asked."""
    projects = await project_store().for_owner(principal.oid, include_archived=include_archived)
    return [project_out(p) for p in projects]


async def create_project(body: ProjectIn, principal: CurrentUser) -> ProjectOut:
    """Make a project for the caller; 409 once they hold the most a person may."""
    try:
        created = await project_store().create(principal.oid, body.name, body.color, body.position)
    except ProjectLimitReached as exc:
        raise HTTPException(
            status_code=409,
            detail=f"you already have {settings.projects_max_per_user} projects, the most allowed; "
            "delete or reuse one",
        ) from exc
    log_event(
        logger,
        "project.created",
        "%s created project %s",
        principal.oid or "-",
        created.id,
        actor=principal.oid,
        project=created.id,
    )
    return project_out(created)


async def patch_project(
    project_id: str, body: ProjectPatchIn, principal: CurrentUser
) -> ProjectOut:
    """Rename, recolour, reorder or archive one of the caller's projects; sent fields change."""
    sent = body.model_fields_set
    updated = await project_store().update(
        principal.oid,
        project_id,
        name=body.name if "name" in sent and body.name is not None else UNSET,
        color=body.color if "color" in sent and body.color is not None else UNSET,
        position=body.position if "position" in sent and body.position is not None else UNSET,
        archived=body.archived if "archived" in sent and body.archived is not None else UNSET,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="no such project")
    changed = sorted(sent & {"name", "color", "position", "archived"})
    log_event(
        logger,
        "project.updated",
        "%s changed %s of project %s",
        principal.oid or "-",
        ",".join(changed) or "nothing",
        project_id,
        actor=principal.oid,
        project=project_id,
        fields=changed,
    )
    return project_out(updated)


async def delete_project(project_id: str, principal: CurrentUser) -> Response:
    """Delete one of the caller's projects. Its conversations are unplaced, never deleted."""
    if not await project_store().delete(principal.oid, project_id):
        raise HTTPException(status_code=404, detail="no such project")
    log_event(
        logger,
        "project.deleted",
        "%s deleted project %s",
        principal.oid or "-",
        project_id,
        actor=principal.oid,
        project=project_id,
    )
    return Response(status_code=204)


def register(app: FastAPI) -> None:
    """Attach this module's routes to `app` — called once, by `create_app` only.

    App decorators, not an `APIRouter`; see `chemclaw/api/routes/jobs.py`'s `register`.
    """
    app.get("/projects")(list_projects)
    app.post(
        "/projects",
        status_code=201,
        responses={409: {"description": "The caller already holds the most projects allowed."}},
    )(create_project)
    not_theirs: dict[int | str, dict[str, Any]] = {
        404: {"description": "No such project of the caller's."}
    }
    app.patch("/projects/{project_id}", responses=not_theirs)(patch_project)
    app.delete("/projects/{project_id}", status_code=204, responses=not_theirs)(delete_project)
