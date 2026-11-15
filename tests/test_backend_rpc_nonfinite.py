"""A backend's non-finite answer is a refusal on both transports, held against the real kit.

The fleet kit refuses a NaN or infinity a tool computes (`refuse_non_finite_answers`) and pins that
on its own side. This file pins what core *does with it*: a one-tool probe app is assembled by the
sibling's own `connector_app` (so the refusal is the kit's, not a stand-in's) and served from the
sibling's interpreter, and the same call over MCP and over `POST /rpc/<tool>` must reach the caller
as the same refusal class with the same wording, never as a retryable fault. Skipped (and counted by
`tests/conftest.py`'s epilogue) wherever no built `Chemclaw3-mcp` checkout is found.
"""

import os
import subprocess
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from chemclaw.core import backend_rpc, mcp_session
from tests.conftest import _free_port, timeout_scale
from tests.siblings import SIBLING_SKIP, sibling_python, sibling_root

TOKEN = "nonfinite-probe-token"
TOKEN_ENV = "CHEMCLAW_NONFINITE_PROBE_TOKEN"
STARTUP_SECONDS = 60.0

#: The probe, run by the sibling's interpreter: one tool whose answer overflows to infinity for any
#: argument above 1, mounted on both transports by the kit's own `connector_app`.
_PROBE = textwrap.dedent(
    """
    import sys
    from typing import ClassVar

    import uvicorn
    from chemclaw_contracts.rpc import WireRequest
    from mcp_server_kit import connector_app

    try:  # the sibling's mcp 2.x renamed FastMCP to MCPServer
        from mcp.server.mcpserver import MCPServer as FastMCP
    except ImportError:
        from mcp.server.fastmcp import FastMCP


    class OverflowRequest(WireRequest):
        tool_name: ClassVar[str] = "overflow"
        x: float


    server = FastMCP("nonfinite-probe")


    @server.tool()
    def overflow(x: float) -> dict[str, float]:
        \"\"\"Return `x` scaled past the largest double.\"\"\"
        return {"scaled": x * 1e308}


    app = connector_app(
        server,
        name="calc",  # a published name: /healthz reports that manifest's contract_version
        token_env=sys.argv[2],
        rpc={OverflowRequest.tool_name: OverflowRequest},
    )
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """
)


@contextmanager
def _probe_app(log: Path) -> Iterator[str]:
    """The probe on loopback (its MCP URL), or a skip saying why it could not run."""
    interpreter, reason = sibling_python("CHEMCLAW_MCP_REPO", "Chemclaw3-mcp")
    root, _ = sibling_root("CHEMCLAW_MCP_REPO", "Chemclaw3-mcp")
    if interpreter is None or root is None:
        pytest.skip(f"{SIBLING_SKIP} the real kit was NOT exercised: {reason}")
    port = _free_port()
    sources = os.pathsep.join(str(path) for path in root.glob("packages/*/src") if path.is_dir())
    with log.open("w", encoding="utf-8") as sink:
        server = subprocess.Popen(
            [str(interpreter), "-c", _PROBE, str(port), TOKEN_ENV],
            env={**os.environ, TOKEN_ENV: TOKEN, "PYTHONPATH": sources},
            stdout=sink,
            stderr=subprocess.STDOUT,
            cwd=str(root),
        )
        try:
            base = f"http://127.0.0.1:{port}"
            deadline = time.monotonic() + STARTUP_SECONDS * timeout_scale()
            while True:
                if server.poll() is not None:
                    pytest.skip(
                        f"{SIBLING_SKIP} the probe app did not start: "
                        f"{log.read_text(encoding='utf-8')[-400:]}"
                    )
                try:
                    ready = httpx.get(f"{base}/healthz", timeout=2.0).status_code == 200
                except httpx.HTTPError:
                    ready = False
                if ready:
                    break
                if time.monotonic() > deadline:
                    pytest.skip(f"{SIBLING_SKIP} the probe app was not ready in time")
                time.sleep(0.2)
            yield f"{base}/mcp"
        finally:
            server.terminate()
            server.wait(timeout=20)


@pytest.fixture(scope="module")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """One probe app for the module: its MCP URL."""
    with _probe_app(tmp_path_factory.mktemp("nonfinite") / "probe.log") as url:
        yield url


def _leaf(exc: BaseException) -> BaseException:
    """The exception inside whatever groups the MCP SDK's task group wrapped it in."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


async def _call(url: str, transport: str, arguments: dict[str, Any]) -> Any:
    """`overflow(arguments)` over `transport`."""
    if transport == "rpc":
        async with backend_rpc.rpc_session(url, token_env=TOKEN_ENV, timeout_seconds=30.0) as rpc:
            return await rpc.invoke("overflow", arguments)
    async with mcp_session.open_session(url, token_env=TOKEN_ENV, timeout_seconds=30.0) as mcp:
        return await mcp_session.invoke(mcp, "overflow", arguments)


async def test_a_finite_answer_is_served_on_both_transports(
    probe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: a finite answer is served, so the refusal below is about the answer.

    Otherwise a probe that never worked would pass the refusal test for the wrong reason.
    """
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    try:
        answers = [await _call(probe, transport, {"x": 0.5}) for transport in ("mcp", "rpc")]
    finally:
        await backend_rpc.close_pools_of_this_loop()
    assert answers[0] == answers[1] == {"scaled": 0.5e308}


async def test_a_non_finite_answer_is_the_same_refusal_on_both_transports(
    probe: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Infinity out of a finite request is a refusal (never retried), worded alike on both wires."""
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    outcomes = []
    try:
        for transport in ("mcp", "rpc"):
            with pytest.raises(BaseException) as raised:
                await _call(probe, transport, {"x": 10.0})
            leaf = _leaf(raised.value)
            outcomes.append((type(leaf), str(leaf)))
    finally:
        await backend_rpc.close_pools_of_this_loop()
    assert outcomes[0] == outcomes[1], outcomes
    assert outcomes[0][0] is mcp_session.McpRequestRefused, outcomes
    assert "finite" in outcomes[0][1], outcomes
