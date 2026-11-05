"""A tool result carrying an integer wider than 64 bits must not fail the turn at its checkpoint.

The live Playwright run of 2026-11-04 asked for `2**100` through `run_python`. The MCP adapter
keeps a server's `structuredContent` in the `ToolMessage.artifact`, JSON gave it a Python `int`
of 2**100, and `ormsgpack` refuses an integer past 64 bits: the saver raised `Type is not msgpack
serializable: ToolMessage` and the chemist saw "internal error" for a correct answer. The failure
is intermittent from the outside because it needs a result that wide, which `run_python` produces
for any exact factorial, power or Fibonacci number.
"""

from typing import Any

import numpy as np
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables import RunnableConfig

from chemclaw.agent import checkpointer as ckpt

WIDE = 2**100


def _round_trip(value: Any) -> Any:
    serde = ckpt._strict_serde()
    return serde.loads_typed(serde.dumps_typed(value))


def test_a_wide_integer_in_a_tool_artifact_is_checkpointed() -> None:
    """The failing case, as the MCP adapter builds it."""
    message = ToolMessage(
        content="1267650600228229401496703205376",
        tool_call_id="call-1",
        artifact={"structured_content": {"result": WIDE, "stdout": ""}},
    )
    restored = _round_trip({"messages": [HumanMessage(content="2**100?"), message]})
    tool = restored["messages"][1]
    assert tool.content == "1267650600228229401496703205376", "the text the model reads is intact"
    # The number survives as its decimal text, which is exact; a float would not be.
    assert tool.artifact["structured_content"]["result"] == str(WIDE)
    assert tool.artifact["structured_content"]["stdout"] == ""


@pytest.mark.parametrize(
    "field",
    ["artifact", "additional_kwargs", "response_metadata"],
)
def test_a_wide_integer_is_coerced_wherever_a_message_carries_one(field: str) -> None:
    message = ToolMessage(content="x", tool_call_id="c", **{field: {"n": [WIDE, {"m": -WIDE}]}})
    restored = _round_trip([message])[0]
    assert getattr(restored, field) == {"n": [str(WIDE), {"m": str(-WIDE)}]}


def test_a_wide_integer_in_a_content_block_is_coerced() -> None:
    message = ToolMessage(content=[{"type": "text", "text": "t", "n": WIDE}], tool_call_id="c")
    assert _round_trip([message])[0].content == [{"type": "text", "text": "t", "n": str(WIDE)}]


def test_a_wide_integer_in_a_plain_channel_is_coerced() -> None:
    assert _round_trip({"totals": {"n": WIDE}, "t": (WIDE,)}) == {
        "totals": {"n": str(WIDE)},
        "t": [str(WIDE)],  # msgpack has no tuple: it reads back as a list, wide or not
    }


def test_a_numpy_scalar_is_stored_as_its_python_value() -> None:
    message = ToolMessage(
        content="x",
        tool_call_id="c",
        artifact={"k": np.float64(1.5), "n": np.int64(7), "ok": np.bool_(True)},
    )
    assert _round_trip([message])[0].artifact == {"k": 1.5, "n": 7, "ok": True}


def test_values_that_already_serialize_are_untouched() -> None:
    """The fast path: nothing is rebuilt when the first attempt succeeds."""
    state = {
        "messages": [AIMessage(content="ok"), ToolMessage(content="x", tool_call_id="c")],
        "edge": 2**63 - 1,
        "low": -(2**63),
        "unsigned": 2**64 - 1,
    }
    restored = _round_trip(state)
    assert restored["edge"] == 2**63 - 1
    assert restored["low"] == -(2**63)
    assert restored["unsigned"] == 2**64 - 1
    assert restored["messages"][1].tool_call_id == "c"


def test_an_unserializable_object_still_raises() -> None:
    """The coercion widens numbers only; it must not turn a genuine bug into a silent loss."""
    message = ToolMessage(content="x", tool_call_id="c", artifact={"handle": object()})
    with pytest.raises(TypeError):
        ckpt._strict_serde().dumps_typed([message])


def test_a_wide_integer_survives_the_real_postgres_checkpointer() -> None:
    """End to end: the saver the service opens writes the failing message, and a resume reads it.

    The serializer tests above prove the bytes; this is the path the live run died on
    (`AsyncPostgresSaver.aput` → `_dump_blobs` → `dumps_typed`), on a real graph whose node returns
    the `ToolMessage` an MCP call produces.
    """
    import asyncio
    from operator import add
    from typing import Annotated, TypedDict

    from langgraph.graph import END, START, StateGraph

    from tests.pg import migrated_db_or_skip

    class State(TypedDict):
        messages: Annotated[list[Any], add]

    def call_tool(state: State) -> dict[str, Any]:
        return {
            "messages": [
                ToolMessage(
                    content=str(WIDE),
                    tool_call_id="call-1",
                    artifact={"structured_content": {"result": WIDE}},
                )
            ]
        }

    async def _run() -> Any:
        await migrated_db_or_skip()
        saver = await ckpt.checkpointer()
        try:
            graph = (
                StateGraph(State)
                .add_node("tool", call_tool)
                .add_edge(START, "tool")
                .add_edge("tool", END)
                .compile(checkpointer=saver)
            )
            config: RunnableConfig = {"configurable": {"thread_id": "sess-wide-int"}}
            await graph.ainvoke({"messages": [HumanMessage(content="2**100?")]}, config)
            return (await graph.aget_state(config)).values["messages"][-1]
        finally:
            await ckpt.close_checkpointer()

    stored = asyncio.run(_run())
    assert stored.content == str(WIDE)
    assert stored.artifact["structured_content"]["result"] == str(WIDE)
