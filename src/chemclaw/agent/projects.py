"""A person's own folders for their conversations, and where each conversation is filed.

A project belongs to one person (`projects.owner`) and is invisible to everyone else. Placement is
per person too: `session_placement` is keyed `(actor, session_id)`, so a member of a shared
conversation files it in *their* project without touching the owner's filing. The database makes a
cross-person placement impossible (the composite foreign key `(actor, project_id) -> (owner, id)`),
and every method here takes the acting person and scopes by it, so a project id that is not the
caller's reads as absent.

Deleting a project unplaces its conversations (the foreign key cascades the placements) and deletes
none. Durable where sessions are durable, in-process where they are not.
"""

import re
import uuid
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from functools import cache
from typing import Any, NamedTuple, Protocol

import psycopg
from psycopg.rows import TupleRow

from chemclaw.agent.session_store import _session_connection, _session_dsn
from chemclaw.core.config import settings

# The most projects one person may hold is `settings.projects_max_per_user`. The two lengths below
# stay constants: they are the `maxLength` of the published OpenAPI contract, so an environment
# variable must not move them.
#: Longest project id a request may name. Ids are minted here as 32 hex characters; the bound
#: keeps a made-up one from being compared, logged or echoed at any length.
PROJECT_ID_MAX_CHARS = 64
#: Longest project name, in characters.
PROJECT_NAME_MAX_CHARS = 120
#: A colour is a `#rrggbb` value or a short lower-case token a client maps to its palette; empty is
#: "no colour". Bounded so it cannot carry free text.
PROJECT_COLOR_PATTERN = re.compile(r"^(#[0-9a-fA-F]{6}|[a-z][a-z0-9-]{0,31})?$")


class ProjectLimitReached(Exception):
    """The person already holds `projects_max_per_user` projects."""


class Project(NamedTuple):
    """One project as its owner sees it."""

    id: str
    owner: str
    name: str
    color: str
    position: int
    created_at: datetime
    archived_at: datetime | None
    session_count: int = 0


class Unset:
    """The marker for "this field was not sent", distinct from `None` (a value some fields take)."""


UNSET = Unset()

_COLUMNS = "p.id, p.owner, p.name, p.color, p.position, p.created_at, p.archived_at"
# The count rides along so a sidebar needs no second request. One grouped read of the owner's
# placements (by the primary key) joins every project of theirs, rather than a
# count per project row. It counts what `_SESSIONS_IN` would list: a filing whose conversation the
# person still owns or belongs to, and that has been spoken in. A filing outlives a removed
# membership (it is the person's own row), so counting rows alone would count conversations they
# can no longer open.
_SELECT = (
    f"SELECT {_COLUMNS}, COALESCE(c.n, 0) FROM projects p "
    "LEFT JOIN (SELECT s.project_id, count(*) AS n FROM session_placement s "
    " JOIN session_owners o ON o.session_id = s.session_id "
    " WHERE s.actor = %(owner)s AND o.updated_at IS NOT NULL "
    "   AND EXISTS (SELECT 1 FROM session_messages m WHERE m.session_id = o.session_id) "
    "   AND (o.owner = %(owner)s OR EXISTS (SELECT 1 FROM session_members mm "
    "        WHERE mm.session_id = o.session_id AND mm.actor = %(owner)s)) "
    " GROUP BY s.project_id) c ON c.project_id = p.id"
)
# The cap is checked by the insert's own WHERE. That alone does not serialise two creates (each
# statement counts the rows committed when it began), so `create` takes a per-owner advisory lock
# first and holds it to the commit; the second create then counts the first's row.
_LOCK_OWNER = "SELECT pg_advisory_xact_lock(hashtext(%s))"
_CREATE = (
    "INSERT INTO projects (id, owner, name, color, position) "
    "SELECT %(id)s, %(owner)s, %(name)s, %(color)s, "
    "COALESCE(%(position)s, "
    "  (SELECT COALESCE(max(position), -1) + 1 FROM projects WHERE owner = %(owner)s)) "
    "WHERE (SELECT count(*) FROM projects WHERE owner = %(owner)s) < %(cap)s "
    "RETURNING id, owner, name, color, position, created_at, archived_at"
)  # fmt: skip
_LIST = (
    f"{_SELECT} WHERE p.owner = %(owner)s AND (%(archived)s OR p.archived_at IS NULL) "
    "ORDER BY p.position, p.created_at, p.id"
)
_GET = f"{_SELECT} WHERE p.owner = %(owner)s AND p.id = %(id)s"
_DELETE = "DELETE FROM projects WHERE owner = %s AND id = %s"
# The foreign key refuses a project that is not the actor's; the SELECT form lets the statement
# report "no such project" as no row rather than as an integrity error. Re-filing a conversation
# moves it. The actor must also own or have been let into the conversation, so a filing cannot name
# one they cannot reach even if a caller forgot to check.
_PLACE = (
    "INSERT INTO session_placement (actor, session_id, project_id) "
    "SELECT %(actor)s, %(session_id)s, p.id FROM projects p "
    "WHERE p.owner = %(actor)s AND p.id = %(project)s "
    "AND EXISTS (SELECT 1 FROM session_owners o WHERE o.session_id = %(session_id)s "
    "  AND (o.owner = %(actor)s OR EXISTS (SELECT 1 FROM session_members m "
    "       WHERE m.session_id = o.session_id AND m.actor = %(actor)s))) "
    "ON CONFLICT (actor, session_id) DO UPDATE "
    "SET project_id = EXCLUDED.project_id, placed_at = now() "
    "RETURNING project_id"
)  # fmt: skip
_UNPLACE = "DELETE FROM session_placement WHERE actor = %s AND session_id = %s"
_PLACEMENTS = (
    "SELECT session_id, project_id FROM session_placement WHERE actor = %s AND session_id = ANY(%s)"
)
# A page of the conversations `actor` filed in one project: their own and ones they were let into,
# newest activity first, in `GET /sessions`' keyset order and with its rule about empty sessions.
# `owner` comes back so the caller can say whether the conversation is theirs.
_SESSIONS_IN = (
    "SELECT o.session_id, o.created_at, o.updated_at, o.title, o.profile, o.owner "
    "FROM session_placement s JOIN session_owners o ON o.session_id = s.session_id "
    "WHERE s.actor = %s AND s.project_id = %s AND o.updated_at IS NOT NULL "
    "  AND (%s::timestamptz IS NULL OR (o.updated_at, o.session_id) < (%s::timestamptz, %s::text)) "
    "  AND EXISTS (SELECT 1 FROM session_messages m WHERE m.session_id = o.session_id) "
    "  AND (o.owner = %s OR EXISTS (SELECT 1 FROM session_members mm "
    "       WHERE mm.session_id = o.session_id AND mm.actor = %s)) "
    "ORDER BY o.updated_at DESC, o.session_id DESC LIMIT %s"
)  # fmt: skip


class SessionInProject(NamedTuple):
    """One conversation filed in a project: the listing columns plus who owns it."""

    session_id: str
    created_at: datetime
    updated_at: datetime
    title: str | None
    profile: str | None
    owner: str | None


class ProjectStore(Protocol):
    """The project registry and placement — durable or in-process, one contract."""

    async def create(self, owner: str, name: str, color: str, position: int | None) -> Project:
        """Make a project for `owner`; `ProjectLimitReached` past `projects_max_per_user`."""
        ...

    async def for_owner(self, owner: str, *, include_archived: bool) -> list[Project]:
        """`owner`'s projects in their order."""
        ...

    async def get(self, owner: str, project_id: str) -> Project | None:
        """One of `owner`'s projects, or `None` (also for somebody else's)."""
        ...

    async def update(
        self,
        owner: str,
        project_id: str,
        *,
        name: str | Unset = UNSET,
        color: str | Unset = UNSET,
        position: int | Unset = UNSET,
        archived: bool | Unset = UNSET,
    ) -> Project | None:
        """Change the fields given (and only those); `None` when it is not `owner`'s."""
        ...

    async def delete(self, owner: str, project_id: str) -> bool:
        """Remove one of `owner`'s projects and unplace its conversations; whether it existed."""
        ...

    async def place(self, actor: str, session_id: str, project_id: str | None) -> bool:
        """File `session_id` in `actor`'s project (`None` unfiles).

        `False` for no such project, and where the store knows its conversations (the durable one)
        for a conversation `actor` neither owns nor was let into.
        """
        ...

    async def placements(self, actor: str, session_ids: Sequence[str]) -> dict[str, str]:
        """`{session_id: project_id}` for those of `session_ids` that `actor` has filed."""
        ...

    async def sessions_in(
        self, actor: str, project_id: str, *, after: tuple[datetime, str] | None, limit: int
    ) -> list["SessionInProject"]:
        """One page of the conversations `actor` filed in `project_id`, newest activity first."""
        ...


class PostgresProjectStore:
    """`projects` and `session_placement`, on the session-store database."""

    def __init__(self) -> None:
        """Bind to the session-store database (falling back to the shared `postgres_dsn`)."""
        self._dsn = _session_dsn()

    def _connection(self) -> AbstractAsyncContextManager[psycopg.AsyncConnection[TupleRow]]:
        """Borrow a connection on this store's database."""
        return _session_connection(self._dsn)

    async def create(self, owner: str, name: str, color: str, position: int | None) -> Project:
        """Make a project for `owner`; see `_CREATE` for how the cap is held."""
        project_id = uuid.uuid4().hex
        async with self._connection() as conn:
            await conn.execute(_LOCK_OWNER, (f"projects:{owner}",))
            cursor = await conn.execute(
                _CREATE,
                {
                    "id": project_id,
                    "owner": owner,
                    "name": name,
                    "color": color,
                    "position": position,
                    "cap": settings.projects_max_per_user,
                },
            )
            created = await cursor.fetchone()
            await conn.commit()
        if created is None:
            raise ProjectLimitReached(owner)
        return Project(*created)

    async def for_owner(self, owner: str, *, include_archived: bool) -> list[Project]:
        """`owner`'s projects, by position then age."""
        async with self._connection() as conn:
            cursor = await conn.execute(_LIST, {"owner": owner, "archived": include_archived})
            return [Project(*row) for row in await cursor.fetchall()]

    async def get(self, owner: str, project_id: str) -> Project | None:
        """One of `owner`'s projects."""
        async with self._connection() as conn:
            cursor = await conn.execute(_GET, {"owner": owner, "id": project_id})
            row = await cursor.fetchone()
        return Project(*row) if row else None

    async def update(
        self,
        owner: str,
        project_id: str,
        *,
        name: str | Unset = UNSET,
        color: str | Unset = UNSET,
        position: int | Unset = UNSET,
        archived: bool | Unset = UNSET,
    ) -> Project | None:
        """Change only the fields given; the statement is built from a closed set of columns."""
        sets: list[str] = []
        params: dict[str, Any] = {"owner": owner, "id": project_id}
        if not isinstance(name, Unset):
            sets.append("name = %(name)s")
            params["name"] = name
        if not isinstance(color, Unset):
            sets.append("color = %(color)s")
            params["color"] = color
        if not isinstance(position, Unset):
            sets.append("position = %(position)s")
            params["position"] = position
        if not isinstance(archived, Unset):
            sets.append(
                "archived_at = CASE WHEN %(archived)s THEN COALESCE(archived_at, now()) END"
            )
            params["archived"] = archived
        if sets:
            async with self._connection() as conn:
                cursor = await conn.execute(
                    f"UPDATE projects SET {', '.join(sets)} "
                    "WHERE owner = %(owner)s AND id = %(id)s",
                    params,
                )
                await conn.commit()
                if cursor.rowcount == 0:
                    return None
        return await self.get(owner, project_id)

    async def delete(self, owner: str, project_id: str) -> bool:
        """Remove the project; the placements follow by cascade."""
        async with self._connection() as conn:
            cursor = await conn.execute(_DELETE, (owner, project_id))
            await conn.commit()
            return cursor.rowcount > 0

    async def place(self, actor: str, session_id: str, project_id: str | None) -> bool:
        """File or unfile `session_id` for `actor`."""
        async with self._connection() as conn:
            if project_id is None:
                await conn.execute(_UNPLACE, (actor, session_id))
                await conn.commit()
                return True
            cursor = await conn.execute(
                _PLACE, {"actor": actor, "session_id": session_id, "project": project_id}
            )
            placed = await cursor.fetchone()
            await conn.commit()
        return placed is not None

    async def placements(self, actor: str, session_ids: Sequence[str]) -> dict[str, str]:
        """`actor`'s filing of `session_ids`."""
        if not session_ids:
            return {}
        async with self._connection() as conn:
            cursor = await conn.execute(_PLACEMENTS, (actor, list(session_ids)))
            return {str(row[0]): str(row[1]) for row in await cursor.fetchall()}

    async def sessions_in(
        self,
        actor: str,
        project_id: str,
        *,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> list[SessionInProject]:
        """One page of the conversations `actor` filed in `project_id`, newest activity first."""
        stamp, last_id = after if after else (None, None)
        async with self._connection() as conn:
            cursor = await conn.execute(
                _SESSIONS_IN,
                (actor, project_id, stamp, stamp, last_id, actor, actor, limit),
            )
            return [SessionInProject(*row) for row in await cursor.fetchall()]


class InMemoryProjectStore:
    """The same contract for a deployment whose sessions are in-process too.

    Not a test double: `session_store="memory"` is a real deployment. It has no conversation list to
    page, so it has no `sessions_in`.
    """

    def __init__(self) -> None:
        """Start with no projects."""
        self._projects: dict[str, Project] = {}
        self._placed: dict[tuple[str, str], str] = {}

    def _count(self, project: Project) -> Project:
        """`project` with its current conversation count."""
        n = sum(
            1
            for (actor, _), pid in self._placed.items()
            if actor == project.owner and pid == project.id
        )  # fmt: skip
        return project._replace(session_count=n)

    async def create(self, owner: str, name: str, color: str, position: int | None) -> Project:
        """Make a project for `owner`."""
        mine = [p for p in self._projects.values() if p.owner == owner]
        if len(mine) >= settings.projects_max_per_user:
            raise ProjectLimitReached(owner)
        project = Project(
            uuid.uuid4().hex,
            owner,
            name,
            color,
            position if position is not None else max((p.position for p in mine), default=-1) + 1,
            datetime.now(UTC),
            None,
        )
        self._projects[project.id] = project
        return project

    async def for_owner(self, owner: str, *, include_archived: bool) -> list[Project]:
        """`owner`'s projects, by position then age."""
        rows = [
            p
            for p in self._projects.values()
            if p.owner == owner and (include_archived or p.archived_at is None)
        ]
        rows.sort(key=lambda p: (p.position, p.created_at, p.id))
        return [self._count(p) for p in rows]

    async def get(self, owner: str, project_id: str) -> Project | None:
        """One of `owner`'s projects."""
        project = self._projects.get(project_id)
        return self._count(project) if project and project.owner == owner else None

    async def update(
        self,
        owner: str,
        project_id: str,
        *,
        name: str | Unset = UNSET,
        color: str | Unset = UNSET,
        position: int | Unset = UNSET,
        archived: bool | Unset = UNSET,
    ) -> Project | None:
        """Change only the fields given."""
        project = self._projects.get(project_id)
        if project is None or project.owner != owner:
            return None
        changes: dict[str, Any] = {}
        if not isinstance(name, Unset):
            changes["name"] = name
        if not isinstance(color, Unset):
            changes["color"] = color
        if not isinstance(position, Unset):
            changes["position"] = position
        if not isinstance(archived, Unset):
            changes["archived_at"] = (
                (project.archived_at or datetime.now(UTC)) if archived else None
            )
        updated = project._replace(**changes)
        self._projects[project_id] = updated
        return self._count(updated)

    async def delete(self, owner: str, project_id: str) -> bool:
        """Remove the project and unplace its conversations."""
        project = self._projects.get(project_id)
        if project is None or project.owner != owner:
            return False
        del self._projects[project_id]
        for key in [k for k, pid in self._placed.items() if pid == project_id]:
            del self._placed[key]
        return True

    async def place(self, actor: str, session_id: str, project_id: str | None) -> bool:
        """File or unfile `session_id` for `actor`."""
        if project_id is None:
            self._placed.pop((actor, session_id), None)
            return True
        project = self._projects.get(project_id)
        if project is None or project.owner != actor:
            return False
        self._placed[(actor, session_id)] = project_id
        return True

    async def placements(self, actor: str, session_ids: Sequence[str]) -> dict[str, str]:
        """`actor`'s filing of `session_ids`."""
        return {
            sid: self._placed[(actor, sid)] for sid in session_ids if (actor, sid) in self._placed
        }

    async def sessions_in(
        self, actor: str, project_id: str, *, after: tuple[datetime, str] | None, limit: int
    ) -> list[SessionInProject]:
        """Nothing: this backend keeps no conversation list to page, as `GET /sessions` has none."""
        return []


@cache
def project_store() -> ProjectStore:
    """The project store this deployment gets: durable where its sessions are durable.

    One instance per process, so a write and the next read see one registry under the in-process
    backend.
    """
    if settings.session_store == "postgres":
        return PostgresProjectStore()
    return InMemoryProjectStore()
