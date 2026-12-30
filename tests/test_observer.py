"""The caller owns the tool result. Only the private staging area can change."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from deerflow_extension_api import EXTENSION_TASK_STORE_KEY, ExtensionData, TaskInfo
from langchain_core.messages import RemoveMessage, ToolMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from deerflow_extension_research_evidence import observer
from deerflow_extension_research_evidence.observer import Capture, VisibleObserver
from deerflow_extension_research_evidence.selection import LINES, Selection

INFO = TaskInfo("task", "run", "thread", "lead")
PATH = "/mnt/user-data/uploads/fixture.md"


def request_for(store):
    def function(name):
        return SimpleNamespace(__name__=name, __module__="deerflow.sandbox.tools")

    return SimpleNamespace(
        runtime=SimpleNamespace(
            context={
                "thread_id": "thread",
                "thread_incarnation": "incarnation-1",
                "run_id": "run",
                EXTENSION_TASK_STORE_KEY: store,
            }
        ),
        tool=SimpleNamespace(
            name="read_file", func=function("read_file_tool"), coroutine=function("_read_file_tool_async")
        ),
        tool_call={
            "name": "read_file",
            "id": "shared-call",
            "args": {"path": PATH, "start_line": 2, "end_line": 2},
        },
    )


def result(identity="first", text=LINES[1], **kw):
    fields = dict(
        id=identity,
        name="read_file",
        tool_call_id="shared-call",
        content=text,
        additional_kwargs={"deerflow_tool_meta": {"status": "success"}},
    )
    return ToolMessage(**(fields | kw))


@pytest.fixture
def bound():
    store = ExtensionData(INFO.task_id)
    store.set(INFO)
    cap = Capture(INFO, Selection(PATH, ("q1",)), time.monotonic() + 10)
    store.set(cap)
    return request_for(store), cap


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.asyncio
async def test_handler_once_and_unchanged(bound, wrapped, asynchronous):
    req, cap = bound
    message = result()
    response = Command(update={"messages": [message]}) if wrapped else message
    before = message.model_dump()
    middleware = VisibleObserver()
    if asynchronous:
        handler = AsyncMock(return_value=response)
        assert await middleware.awrap_tool_call(req, handler) is response
        handler.assert_awaited_once_with(req)
    else:
        handler = Mock(return_value=response)
        assert middleware.wrap_tool_call(req, handler) is response
        handler.assert_called_once_with(req)
    assert message.model_dump() == before
    assert cap.pending["first"].excerpts == (("q1", LINES[1]),)


def test_command_reduces_ordered_writes_without_mutation(bound):
    req, cap = bound
    old = result()
    final = result("final")
    cmd = Command(
        update=(
            ("messages", [old]),
            ("messages", RemoveMessage(id=REMOVE_ALL_MESSAGES)),
            ("messages", [result("replaced", text="old"), result("deleted")]),
            ("messages", [result("replaced"), RemoveMessage(id="deleted"), final]),
            ("messages", [result("other", tool_call_id="another-call")]),
        )
    )
    VisibleObserver.observe(req, cmd)
    assert list(cap.pending) == ["replaced", "final"]
    assert cap.pending["replaced"].excerpts == cap.pending["final"].excerpts
    VisibleObserver.observe(req, Command(goto="another"))
    assert len(cap.pending) == 2


def test_replay_and_conflict_are_scoped_by_message(bound):
    req, cap = bound
    for msg in (result(), result(), result("second")):
        VisibleObserver.observe(req, msg)
    assert len(cap.pending) == 2
    VisibleObserver.observe(req, result(text="different"))
    VisibleObserver.observe(req, result())
    assert list(cap.pending) == ["second"]
    assert cap.conflicts == {"first"} and "identity_conflict" in cap.reasons


@pytest.mark.parametrize("changed", [{"kind": "externalized"}, {"kind": "truncated", "version": "2"}])
def test_same_text_with_changed_transform_is_a_conflict(bound, changed):
    req, cap = bound
    for transform in ({"kind": "truncated"}, changed):
        msg = result()
        msg.additional_kwargs["deerflow_tool_transforms"] = [transform]
        VisibleObserver.observe(req, msg)
    assert not cap.pending and cap.conflicts == {"first"}


@pytest.mark.parametrize(
    "bad",
    [
        {"thread_id": "other"},
        {"run_id": "other"},
        {"thread_incarnation": ""},
        {"thread_incarnation": "new"},
    ],
)
def test_instance_change_discards_staging(bound, bad):
    req, cap = bound
    VisibleObserver.observe(req, result())
    req.runtime.context.update(bad)
    VisibleObserver.observe(req, result("second"))
    assert not cap.pending and cap.closed and "identity_gap" in cap.reasons


@pytest.mark.parametrize(
    "bad",
    [
        {"path": None},
        {"start_line": 0},
        {"start_line": 7, "end_line": 8},
        {"start_column": 2},
        {"end_line": True},
        {"start_line": 3},
    ],
)
def test_receipt_and_read_scope(bound, bad):
    req, cap = bound
    req.tool_call["args"].update(bad)
    VisibleObserver.observe(req, result())
    assert not cap.pending and cap.reasons == {"scope_mismatch"}


@pytest.mark.parametrize("path", ["/other", PATH + "/../fixture.md"])
def test_unrelated_reads_are_ignored_and_sample_range_stops_at_eof(bound, path):
    req, cap = bound
    req.tool_call["args"]["path"] = path
    VisibleObserver.observe(req, result())
    assert not cap.pending and not cap.reasons and cap.incarnation is None
    req.tool_call["args"].update(path=PATH, end_line=100)
    VisibleObserver.observe(req, result(text="\n".join(LINES[1:])))
    assert cap.pending["first"].excerpts == (("q1", LINES[1]),) and not cap.reasons


def test_matching_name_alone_is_insufficient(bound):
    req, cap = bound
    req.tool.func.__module__ = "untrusted"
    VisibleObserver.observe(req, result())
    assert not cap.pending and cap.incarnation is None


@pytest.mark.parametrize(
    "msg,reason",
    [
        (result(status="error"), "tool_error"),
        (result(additional_kwargs={"deerflow_tool_meta": {"status": "error"}}), "tool_error"),
        (result(additional_kwargs={"deerflow_tool_meta": {"status": "partial_success"}}), "partial_result"),
        (result(None), "missing_result_identity"),
        (result(text="x" * (observer.MAX_SCAN + 1)), "over_budget"),
        (result(text=[{"type": "image", "url": "test"}]), "parse_error"),
    ],
)
def test_invalid_messages_never_become_evidence(bound, msg, reason):
    req, cap = bound
    VisibleObserver.observe(req, Command(update={"messages": [msg]}))
    assert cap.reasons == {reason} and not cap.pending
    if reason == "tool_error":
        assert cap.incarnation is None


def test_externalized_result_ignores_artifact_and_ambiguous_text(bound):
    req, cap = bound
    msg = result(text="Saved full output to a file", artifact={"text": LINES[1]})
    msg.additional_kwargs["deerflow_tool_transforms"] = [{"kind": "externalized"}]
    VisibleObserver.observe(req, msg)
    assert "truncated" in cap.reasons and not cap.pending["first"].excerpts
    other = msg.model_copy(update={"id": "second", "content": ([{"type": "text", "text": LINES[1]}])})
    VisibleObserver.observe(req, other)
    assert cap.pending["second"].excerpts == (("q1", LINES[1]),)
    duplicate = other.model_copy(update={"id": "third", "content": LINES[1] + "\n" + LINES[1]})
    VisibleObserver.observe(req, duplicate)
    assert not cap.pending["third"].excerpts


@pytest.mark.parametrize(
    "limit,value",
    [
        ("MAX_BYTES", len(LINES[1].encode())),
        ("MAX_OBSERVATIONS", 1),
        ("MAX_FRAGMENTS", 1),
    ],
)
def test_queue_limit_preserves_stop_and_dedup(bound, monkeypatch, limit, value):
    req, cap = bound
    monkeypatch.setattr(observer, limit, value)
    VisibleObserver.observe(req, result())
    VisibleObserver.observe(req, result())
    assert not cap.reasons
    VisibleObserver.observe(req, result("second"))
    assert cap.reasons == {"over_budget"} and len(cap.pending) == 1
    cap.seal(discard=True)
    VisibleObserver.observe(req, result("late"))
    assert not cap.pending


def test_staging_expires(bound):
    req, cap = bound
    VisibleObserver.observe(req, result())
    cap.deadline = 0
    VisibleObserver.observe(req, result("late"))
    assert cap.closed and not cap.pending and "over_budget" in cap.reasons


@pytest.mark.asyncio
async def test_observer_failure_does_not_repeat_or_mask_handler(bound, monkeypatch):
    req, cap = bound
    middleware = VisibleObserver()
    monkeypatch.setattr(cap, "_observe", Mock(side_effect=RuntimeError("private error")))
    response = result()
    handler = Mock(return_value=response)
    assert middleware.wrap_tool_call(req, handler) is response
    handler.assert_called_once()
    async_handler = AsyncMock(return_value=response)
    assert await middleware.awrap_tool_call(req, async_handler) is response
    async_handler.assert_awaited_once()
    assert cap.reasons == {"parse_error"}
    error = RuntimeError("tool failure")
    failed = Mock(side_effect=error)
    with pytest.raises(RuntimeError) as caught:
        middleware.wrap_tool_call(req, failed)
    assert caught.value is error
    failed.assert_called_once()
    async_failed = AsyncMock(side_effect=error)
    with pytest.raises(RuntimeError) as caught:
        await middleware.awrap_tool_call(req, async_failed)
    assert caught.value is error
    async_failed.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_and_graph_control_propagate(bound):
    from asyncio import CancelledError

    from langgraph.errors import GraphInterrupt

    req, cap = bound
    for error in (CancelledError(), GraphInterrupt(())):
        handler = AsyncMock(side_effect=error)
        with pytest.raises(type(error)) as caught:
            await VisibleObserver().awrap_tool_call(req, handler)
        assert caught.value is error
        handler.assert_awaited_once()
    assert not cap.pending and not cap.reasons


def test_single_fragment_limit_and_late_writes(bound, monkeypatch):
    req, cap = bound
    monkeypatch.setattr(observer, "MAX_FRAGMENT_BYTES", len(LINES[1].encode()) - 1)
    VisibleObserver.observe(req, result())
    assert not cap.pending and "over_budget" in cap.reasons
