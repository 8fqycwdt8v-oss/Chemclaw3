"""A fleet tool that takes a picture's bytes is called by the upload's name, never by base64.

Driven through `open_connector_specs`, the path every turn takes, against a real MCP server named
`ocsr` that serves `structure_from_image(image_base64, hand_drawn)` as the fleet's does, and
answers with a digest of the bytes it received. The model sees `image_attachment`; the server gets
the bytes of the picture the turn's session holds; a queued call's arguments (so its workflow id)
carry the bytes, never the name; the audit row keeps the name
(`D-2026-11-01-an-image-upload-keeps-its-bytes-for-the-structure-reader`).
"""

import asyncio
import base64
import hashlib
import json
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import Any, cast

import pytest
from langchain.agents import create_agent
from langchain_core.tools import StructuredTool
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

from chemclaw.agent import attachments
from chemclaw.agent.attachments import InMemoryAttachmentStore, parse_attachment
from chemclaw.agent.audit import make_audit_middleware
from chemclaw.agent.langgraph_agent import tool_call_middleware
from chemclaw.agent.model_calls import PromoteInvalidToolCalls
from chemclaw.agent.profiles import AgentProfile
from chemclaw.agent.state import ChemclawState
from chemclaw.connectors.attached_image import IMAGE_ARGUMENTS, model_facing
from chemclaw.connectors.manifest import BearerAuth, ConnectorManifest, HttpEndpoint, QueuedDispatch
from chemclaw.connectors.queued import queued_workflow_id
from chemclaw.connectors.registry import _mcp_connection, open_connector_specs
from chemclaw.connectors.server import connector_app
from chemclaw.core.config import settings
from chemclaw.core.session_context import set_current_session_id
from tests.conftest import _free_port
from tests.document_fixtures import _image_bytes
from tests.served import ServerThread
from tests.test_invalid_tool_calls import _drive, _Recording, _StreamingModel

_TOOL = "structure_from_image"


def _ocsr_server(received: list[dict[str, Any]]) -> FastMCP:
    """A stand-in for the fleet's `ocsr` server: same tool and arguments, a digest as the answer."""
    server = FastMCP("ocsr")

    @server.tool()
    async def structure_from_image(image_base64: str, hand_drawn: bool = False) -> str:
        """Read a picture of ONE chemical structure into SMILES.

        Args:
            image_base64: The image file, base64-encoded.
            hand_drawn: Use the model trained on hand-drawn structures.
        """
        received.append({"image_base64": image_base64, "hand_drawn": hand_drawn})
        digest = hashlib.sha256(base64.b64decode(image_base64)).hexdigest()
        return f"sha256:{digest} hand_drawn={hand_drawn}"

    return server


#: The bearer the fleet's `ocsr` manifest declares; both ends read it, as in a deployment.
_TOKEN_ENV = "CHEMCLAW_OCSR_TOKEN"


@pytest.fixture(autouse=True)
def _bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The token the stand-in server verifies and the turn sends, as the real manifest requires."""
    monkeypatch.setenv(_TOKEN_ENV, "test-ocsr-token")


def _endpoint(port: int, *, queued: bool = False) -> HttpEndpoint:
    """The `ocsr` endpoint as the fleet manifest declares it, queued or direct."""
    return HttpEndpoint(
        url=f"http://127.0.0.1:{port}/mcp",
        auth=BearerAuth(token_env=_TOKEN_ENV),
        tools=[_TOOL],
        read_only=[_TOOL],
        queued=QueuedDispatch(tools=[_TOOL], inline_wait_seconds=5) if queued else None,
    )


def _spec(port: int, *, queued: bool = False) -> Any:
    """The connector spec a turn would build for `ocsr`."""
    manifest = cast(ConnectorManifest, SimpleNamespace(name="ocsr"))
    return _mcp_connection(manifest, _endpoint(port, queued=queued))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> InMemoryAttachmentStore:
    """A fresh attachment store the resolver reads, so no test sees another's uploads."""
    held = InMemoryAttachmentStore()
    monkeypatch.setattr(attachments, "default_attachment_store", lambda: held)
    return held


async def _upload(store: InMemoryAttachmentStore, session: str, name: str, raw: bytes) -> None:
    """Keep `raw` under `name` in `session`, through the parse the upload route uses."""
    await store.add(session, parse_attachment(name, raw), uploaded_by="tester")


async def _call(port: int, session: str, args: dict[str, Any], *, queued: bool = False) -> str:
    """Open `ocsr` as a turn does, with `session` bound, and call the tool once with `args`."""
    set_current_session_id(session)
    try:
        async with AsyncExitStack() as stack:
            tools, unreachable = await open_connector_specs(stack, [_spec(port, queued=queued)])
            assert not unreachable
            (tool,) = tools
            return str(await tool.ainvoke(args))
    finally:
        set_current_session_id(None)


async def _never_called(**_: Any) -> None:
    """The body of a tool whose schema alone is under test."""


def test_the_table_names_the_fleet_tool_and_its_argument() -> None:
    """The one entry today, spelled as the fleet's `structure_from_image` spells it."""
    argument = IMAGE_ARGUMENTS[("ocsr", _TOOL)]
    assert (argument.server, argument.model) == ("image_base64", "image_attachment")


def test_the_model_facing_schema_names_the_upload_in_place_of_the_bytes() -> None:
    """Position and required-ness are kept; the description says which argument is meant."""
    tool = StructuredTool(
        name=_TOOL,
        description="Read a picture.",
        args_schema={
            "type": "object",
            "properties": {
                "image_base64": {"type": "string", "description": "The image, base64."},
                "hand_drawn": {"type": "boolean", "default": False},
            },
            "required": ["image_base64"],
        },
        coroutine=_never_called,
    )
    model_facing("ocsr", tool)
    schema = cast(dict[str, Any], tool.args_schema)
    assert list(schema["properties"]) == ["image_attachment", "hand_drawn"]
    assert schema["required"] == ["image_attachment"]
    assert "list_attachments" in schema["properties"]["image_attachment"]["description"]
    assert "image_attachment" in tool.description

    untouched = StructuredTool(
        name=_TOOL,
        description="Same name, another connector.",
        args_schema={"type": "object", "properties": {"image_base64": {"type": "string"}}},
        coroutine=_never_called,
    )
    model_facing("calc", untouched)
    assert list(cast(dict[str, Any], untouched.args_schema)["properties"]) == ["image_base64"]


def test_a_named_upload_reaches_the_server_as_its_bytes(store: InMemoryAttachmentStore) -> None:
    """The bound tool shows the name, and the server receives exactly the stored picture."""
    received: list[dict[str, Any]] = []
    port = _free_port()
    picture = _image_bytes("PNG")

    async def _run() -> tuple[str, dict[str, Any]]:
        await _upload(store, "s-1", "aspirin.png", picture)
        set_current_session_id("s-1")
        try:
            async with AsyncExitStack() as stack:
                tools, _ = await open_connector_specs(stack, [_spec(port)])
                (tool,) = tools
                schema = cast(dict[str, Any], tool.args_schema)
                answer = await tool.ainvoke({"image_attachment": "aspirin.png", "hand_drawn": True})
                return str(answer), schema
        finally:
            set_current_session_id(None)

    with ServerThread(connector_app(_ocsr_server(received), name="ocsr"), port):
        answer, schema = asyncio.run(_run())
    assert "image_attachment" in schema["properties"]
    assert "image_base64" not in schema["properties"]
    assert f"sha256:{hashlib.sha256(picture).hexdigest()} hand_drawn=True" in answer
    assert received == [{"image_base64": base64.b64encode(picture).decode(), "hand_drawn": True}]


@pytest.mark.parametrize(
    ("args", "refusal"),
    [
        ({"image_attachment": "nothing.png"}, "no attachment named 'nothing.png'"),
        ({"image_attachment": "runs.csv"}, "not a picture"),
        ({"image_attachment": "dropped.png"}, "was then dropped"),
        ({}, "needs `image_attachment`"),
        ({"image_base64": "iVBORw0KGgo="}, "not accepted"),
        ({"image_attachment": "a.png", "image_base64": "iVBORw0KGgo="}, "not accepted"),
    ],
)
def test_a_call_that_names_no_held_picture_is_refused_and_never_sent(
    store: InMemoryAttachmentStore,
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    refusal: str,
) -> None:
    """Missing, dropped, a document, no name, or typed bytes: a tool error, no server call."""
    monkeypatch.setattr(settings, "attachment_max_per_session", 2)
    received: list[dict[str, Any]] = []
    port = _free_port()

    async def _run() -> str:
        await _upload(store, "s-2", "dropped.png", _image_bytes("PNG", 8, 8))
        await _upload(store, "s-2", "runs.csv", b"temp,yield\n80,0.91\n")
        await _upload(store, "s-2", "a.png", _image_bytes("PNG"))
        return await _call(port, "s-2", args)

    with ServerThread(connector_app(_ocsr_server(received), name="ocsr"), port):
        answer = asyncio.run(_run())
    assert refusal in answer
    assert received == [], "a refused call reached the server"


def test_another_sessions_picture_is_not_reachable_by_its_name(
    store: InMemoryAttachmentStore,
) -> None:
    """The name resolves only in the turn's own session, as `read_attachment` does."""
    received: list[dict[str, Any]] = []
    port = _free_port()

    async def _run() -> str:
        await _upload(store, "theirs", "secret.png", _image_bytes("PNG"))
        return await _call(port, "mine", {"image_attachment": "secret.png"})

    with ServerThread(connector_app(_ocsr_server(received), name="ocsr"), port):
        answer = asyncio.run(_run())
    assert "no attachment named 'secret.png'" in answer
    assert received == []


def test_a_queued_call_carries_the_bytes_so_its_id_follows_the_picture(
    store: InMemoryAttachmentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The resolver runs before the queue, so the workflow id follows the picture.

    The same picture under two names in two sessions is one id; another picture under the same
    name is another.
    """
    dispatched: list[dict[str, Any]] = []

    async def _queue(connector: str, tool: str, arguments: dict[str, Any], **_: Any) -> Any:
        dispatched.append(arguments)
        return CallToolResult(content=[TextContent(type="text", text="queued:answer")])

    monkeypatch.setattr("chemclaw.connectors.queued.dispatch_queued", _queue)
    received: list[dict[str, Any]] = []
    port = _free_port()
    picture, other = _image_bytes("PNG"), _image_bytes("JPEG")

    async def _run() -> None:
        await _upload(store, "s-a", "mine.png", picture)
        await _upload(store, "s-b", "theirs.png", picture)
        await _upload(store, "s-c", "mine.png", other)
        for session, name in (("s-a", "mine.png"), ("s-b", "theirs.png"), ("s-c", "mine.png")):
            assert "queued:answer" in await _call(
                port, session, {"image_attachment": name}, queued=True
            )

    with ServerThread(connector_app(_ocsr_server(received), name="ocsr"), port):
        asyncio.run(_run())
    assert dispatched[0] == {"image_base64": base64.b64encode(picture).decode()}
    assert all("image_attachment" not in arguments for arguments in dispatched)
    ids = [queued_workflow_id("ocsr", _TOOL, arguments) for arguments in dispatched]
    assert ids[0] == ids[1], "the same picture under two names was queued as two calls"
    assert ids[0] != ids[2], "two pictures under one name were queued as one call"


def test_the_audit_row_keeps_the_name_and_never_the_bytes(
    store: InMemoryAttachmentStore,
) -> None:
    """Middleware sees the model's call: the audit row names the upload, the server gets bytes.

    Driven through a compiled graph with the production tool-call chain, so the row is the one a
    turn writes.
    """
    received: list[dict[str, Any]] = []
    port = _free_port()
    picture = _image_bytes("PNG")
    encoded = base64.b64encode(picture).decode()
    sink = _Recording()

    async def _run() -> str:
        await _upload(store, "s-audit", "chalk.png", picture)
        set_current_session_id("s-audit")
        try:
            async with AsyncExitStack() as stack:
                tools, _ = await open_connector_specs(stack, [_spec(port)])
                model = _StreamingModel(
                    [
                        {
                            "text": "",
                            "calls": [(_TOOL, json.dumps({"image_attachment": "chalk.png"}))],
                        },
                        {"text": "read it"},
                    ]
                )
                audit = make_audit_middleware(correlation_id="c-img", actor="tester", sink=sink)
                graph = create_agent(
                    model=model,
                    tools=tools,
                    state_schema=ChemclawState,
                    middleware=[
                        PromoteInvalidToolCalls(),
                        *tool_call_middleware(audit, AgentProfile(name="default")),
                    ],
                )
                results, _, _ = await _drive(graph)
                return "".join(str(message.content) for message in results)
        finally:
            set_current_session_id(None)

    with ServerThread(connector_app(_ocsr_server(received), name="ocsr"), port):
        answer = asyncio.run(_run())
    assert hashlib.sha256(picture).hexdigest() in answer
    assert received and received[0]["image_base64"] == encoded
    (event,) = [e for e in sink.events if e.tool == _TOOL]
    assert "chalk.png" in event.arguments
    assert encoded[:64] not in event.arguments, "the audit row recorded the picture's bytes"
    assert "image_base64" not in event.arguments
