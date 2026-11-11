"""`schema/api/openapi.json` is the published API contract, and this file keeps it true.

`Chemclaw3_ui` generates its types from the committed document, so it must equal what `create_app()`
serves, carry a semver in one constant, and describe every event the runner emits as one
discriminated union. The wire bytes themselves are pinned by `test_event_wire_golden.py`.
"""

import json
import re
import typing
from collections.abc import AsyncIterator
from typing import Any

from fastapi.testclient import TestClient

from chemclaw.agent.session import TurnSession
from chemclaw.api.app import create_app
from chemclaw.api.contract import (
    API_CONTRACT_VERSION,
    CONTRACT_PATH,
    REGENERATE_COMMAND,
    build_document,
    render_document,
)
from chemclaw.api.events import TURN_EVENT_ADAPTER, TURN_EVENT_SCHEMA, Event
from tests.event_samples import SAMPLES
from tests.fakes_turn import Piece, ScriptedTurn

_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _kinds() -> set[str]:
    """Every `type` the union declares, read off the members."""
    return {typing.get_args(m.model_fields["type"].annotation)[0] for m in typing.get_args(Event)}


def test_the_committed_document_is_what_the_app_serves() -> None:
    """A route, model or event change that was not regenerated fails here, with the command."""
    expected = render_document(build_document())
    committed = CONTRACT_PATH.read_text(encoding="utf-8") if CONTRACT_PATH.exists() else ""
    assert committed == expected, (
        f"{CONTRACT_PATH} is stale: the API surface changed and the published contract did not.\n"
        f"Regenerate it with `{REGENERATE_COMMAND}`, review the diff, and bump "
        "API_CONTRACT_VERSION in src/chemclaw/api/contract.py per schema/api/README.md "
        "(major: a removal, rename or type change; minor: additive)."
    )


def test_the_version_is_one_semver_constant_published_as_info_version() -> None:
    """`API_CONTRACT_VERSION` is the only place the version is written."""
    assert _SEMVER.match(API_CONTRACT_VERSION), API_CONTRACT_VERSION
    committed = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    assert committed["info"]["version"] == API_CONTRACT_VERSION


def test_the_event_union_is_published_as_a_discriminated_oneof_of_every_kind() -> None:
    """One `oneOf` on `type`; each kind maps to a component declaring that literal."""
    schemas = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    union = schemas[TURN_EVENT_SCHEMA]
    assert union["discriminator"]["propertyName"] == "type"
    mapping = union["discriminator"]["mapping"]
    assert set(mapping) == _kinds()
    assert {"capability_degraded", "tool_failed", "job_failed"} <= set(mapping)
    for kind, ref in mapping.items():
        member = schemas[ref.rsplit("/", 1)[1]]
        assert member["properties"]["type"]["const"] == kind


def test_every_sampled_event_validates_against_the_union_and_round_trips() -> None:
    """Each kind's frame parses through the discriminated union to its own class, byte-identical."""
    for key, event in SAMPLES.items():
        data = json.dumps(json.loads(event.model_dump_json()))
        parsed = TURN_EVENT_ADAPTER.validate_json(data)
        assert type(parsed) is type(event), key
        assert parsed.model_dump_json() == event.model_dump_json(), key


class _AnsweringTurn(ScriptedTurn):
    """One token and an answer: the smallest real turn."""

    def create_session(self, *, session_id: str) -> TurnSession:
        return TurnSession(session_id=session_id)

    async def stream(self, message: str) -> AsyncIterator[Piece]:
        yield "ok"


def test_every_frame_of_a_real_turn_validates_against_the_union() -> None:
    """The runner's actual output, over the real route, parses as the published union."""
    app = create_app(graph_factory=_AnsweringTurn().graph_factory, connector_factory=lambda *_: [])
    frames: list[tuple[str, Any]] = []
    with TestClient(app) as client:
        session_id = client.post("/sessions").json()["session_id"]
        with client.stream("POST", f"/sessions/{session_id}/messages", json={"message": "hi"}) as r:
            assert r.status_code == 200
            name = ""
            for line in r.iter_lines():
                if line.startswith("event:"):
                    name = line[len("event:") :].strip()
                elif line.startswith("data:"):
                    frames.append((name, line[len("data:") :].strip()))
    assert frames, "the turn streamed nothing"
    for name, data in frames:
        event = TURN_EVENT_ADAPTER.validate_json(data)
        assert event.type == name, f"the SSE event name {name!r} differs from the body's type"
    assert frames[-1][0] == "answer"


def test_the_refusals_a_client_must_handle_are_published_with_their_headers() -> None:
    """The statuses and headers the activity and project surface answers with are in the contract.

    A client generated from the document cannot learn of a status that is not in it: the budget
    scope header, the event-stream cap, the project cap and what a member's rename gets.
    """
    paths = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["paths"]

    def answers(path: str, method: str) -> dict[str, Any]:
        responses: dict[str, Any] = paths[path][method]["responses"]
        return responses

    turn = answers("/sessions/{session_id}/messages", "post")["429"]
    assert set(turn["headers"]) == {"Retry-After", "X-Budget-Scope"}
    assert turn["headers"]["X-Budget-Scope"]["schema"]["enum"] == ["session", "account"]

    events = answers("/events", "get")
    assert "Retry-After" in events["429"]["headers"] and "422" in events
    assert "stream_ready" in events["200"]["description"]

    assert {"403", "404", "501"} <= set(answers("/sessions/{session_id}", "patch"))
    assert "404" in answers("/sessions", "get")
    assert "409" in answers("/projects", "post")
    assert "404" in answers("/projects/{project_id}", "patch")
    assert "404" in answers("/projects/{project_id}", "delete")
    # Declaring a status must not replace the validation error FastAPI documents for the route.
    assert answers("/sessions", "get")["422"]["content"]["application/json"]["schema"]


def test_the_activity_snapshot_always_says_whether_it_is_a_record() -> None:
    """`ActivityOut.durable` is a required boolean: a client never has to guess its absence."""
    schema = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    activity = schema["ActivityOut"]
    assert activity["properties"]["durable"]["type"] == "boolean"
    assert "durable" in activity["required"]


def test_the_budget_scope_is_a_closed_pair_on_the_error_event() -> None:
    """`ErrorEvent.scope` is `session`, `account` or absent: no free text reaches a client."""
    schema = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    scope = schema["ErrorEvent"]["properties"]["scope"]
    assert {"type": "null"} in scope["anyOf"], "absent on every other error"
    assert any(branch.get("enum") == ["session", "account"] for branch in scope["anyOf"])
