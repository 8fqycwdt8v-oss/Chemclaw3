"""Let the model name an uploaded picture where a fleet tool takes the picture's bytes.

A fleet tool such as `ocsr.structure_from_image` takes an image as base64 text; the model must
never type that. `IMAGE_ARGUMENTS` names each such argument and the one the model sees instead:
the bound tool's schema shows the upload's name (`model_facing`), and an interceptor
(`attached_image_interceptor`) replaces the name with the base64 of the picture the turn's session
holds (D-2026-11-01-an-image-upload-keeps-its-bytes-for-the-structure-reader).

Invariants: the interceptor is outermost (`transport._interceptors`), so a queued call's workflow
input and id carry the bytes, never a session-local name; every middleware, the audit row and the
checkpoint see the model's call, which names the upload only; a call that names no held picture is
refused as the tool's error and never reaches the server.
"""

import base64
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.tools import BaseTool
from langchain_mcp_adapters.interceptors import (
    MCPToolCallRequest,
    MCPToolCallResult,
    ToolCallInterceptor,
)
from mcp.types import CallToolResult, TextContent

from chemclaw.agent.attachments import attached_image

logger = logging.getLogger(__name__)

Handler = Callable[[MCPToolCallRequest], Awaitable[MCPToolCallResult]]


@dataclass(frozen=True)
class ImageArgument:
    """One tool argument that carries a picture: the server's name for it and the model's."""

    server: str
    model: str


#: Every connector tool that takes a picture's bytes, by `(connector, tool)`. A new one is a row
#: here: the fleet's manifest cannot say "this string is an upload"; this system holds the bytes.
IMAGE_ARGUMENTS: dict[tuple[str, str], ImageArgument] = {
    ("ocsr", "structure_from_image"): ImageArgument(
        server="image_base64", model="image_attachment"
    ),
}

_MODEL_ARGUMENT_DESCRIPTION = (
    "The name of a picture (PNG or JPEG) the chemist uploaded to this conversation, exactly as "
    "list_attachments shows it. This system sends the picture itself; never pass image data."
)


def model_facing(connector: str, tool: BaseTool) -> None:
    """Show the model the upload's name in place of the picture's bytes, on `tool`'s schema.

    The rewritten argument keeps its position and its required-ness; a sentence on the description
    says which argument is meant, since the server's own text names the bytes. A server whose
    schema does not name the expected argument is left as advertised and logged: its calls are then
    refused by the interceptor until the table follows.
    """
    argument = IMAGE_ARGUMENTS.get((connector, tool.name))
    schema = tool.args_schema
    if argument is None or not isinstance(schema, dict):
        return
    properties = schema.get("properties") or {}
    if argument.server not in properties:
        logger.warning(
            "%s.%s no longer advertises %r; the image argument cannot be bound",
            connector,
            tool.name,
            argument.server,
        )
        return
    rewritten: dict[str, Any] = {
        **schema,
        "properties": {
            (argument.model if key == argument.server else key): (
                {"type": "string", "description": _MODEL_ARGUMENT_DESCRIPTION}
                if key == argument.server
                else value
            )
            for key, value in properties.items()
        },
    }
    if "required" in schema:
        rewritten["required"] = [
            argument.model if key == argument.server else key for key in schema["required"]
        ]
    tool.args_schema = rewritten
    tool.description = (
        f"{tool.description or ''}\n\nIn this system, pass `{argument.model}`: the name of the "
        f"uploaded picture. The picture's bytes are sent as `{argument.server}` for you."
    )


def attached_image_interceptor(connector: str) -> ToolCallInterceptor | None:
    """The interceptor resolving `connector`'s picture arguments, or `None` when it has none."""
    if not any(name == connector for name, _ in IMAGE_ARGUMENTS):
        return None

    async def intercept(request: MCPToolCallRequest, handler: Handler) -> MCPToolCallResult:
        argument = IMAGE_ARGUMENTS.get((connector, request.name))
        if argument is None:
            return await handler(request)
        args = dict(request.args)
        name = args.pop(argument.model, None)
        if argument.server in args:
            return _refusal(
                f"{request.name} takes `{argument.model}`, the name of an uploaded picture; "
                f"image data typed into `{argument.server}` is not accepted."
            )
        if not isinstance(name, str) or not name:
            return _refusal(
                f"{request.name} needs `{argument.model}`: the name of a picture the chemist "
                "uploaded to this conversation, as list_attachments shows it."
            )
        try:
            image = await attached_image(name)
        except ValueError as exc:
            return _refusal(f"{request.name} was not called: {exc}")
        args[argument.server] = base64.b64encode(image).decode("ascii")
        return await handler(request.override(args=args))

    return intercept


def _refusal(message: str) -> CallToolResult:
    """The tool's error, so the model reads why and the server is never called."""
    return CallToolResult(content=[TextContent(type="text", text=message)], isError=True)
