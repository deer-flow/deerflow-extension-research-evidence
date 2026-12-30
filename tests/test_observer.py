"""The caller owns the tool result. Only the private staging area can change."""

import hashlib
import json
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
from deerflow_extension_research_evidence.selection import HEADER, LINES, Selection
from deerflow_extension_research_evidence.sources import Batch, Source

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


WEEKLY = """# 平均响应时间（分钟）

| 组别 | 第1周 | 第2周 |
| --- | --- | --- |
| 甲组 | 10 | 8 |
| 乙组 | 10 | 11 |
"""
ROW = {"kind": "table", "line": 5}


def controlled(text=WEEKLY, selections=None):
    store = ExtensionData(INFO.task_id)
    store.set(INFO)
    raw = text.encode()
    source = Source(
        "source",
        "sample.md",
        dict(type="md", size=len(raw), selections=selections or [ROW]),
        bytearray(raw),
        len(raw),
        path=PATH,
    )
    batch = Batch("batch", "alice", "req", "signature", (source,), len(raw), time.monotonic() + 10)
    batch.seal()
    cap = Capture(INFO, batch, batch.deadline)
    store.set(cap)
    req = request_for(store)
    req.tool_call["args"] = {"path": PATH}
    return req, cap, source


def show(req, source, text, *, message="first", marked=True, trail=None, status="success"):
    meta = {"deerflow_tool_meta": {"status": status}}
    if marked:
        meta["deerflow_read_mark"] = {"path": source.path, "hash": source.digest if marked is True else marked}
    if trail:
        meta["deerflow_tool_transforms"] = trail
    VisibleObserver.observe(req, result(message, text, additional_kwargs=meta))


def test_controlled_table_byte_column_context_and_counterexample():
    req, cap, source = controlled(selections=[ROW, dict(ROW, line=6)])
    assert source.digest == "d43cb77eed7b7a928423caf1b0b90dc83fd75a3c22c08b46702bcec595f0974b"
    show(req, source, WEEKLY, marked=False)
    item = cap.pending["first"]
    assert item.read.result.basis == "full_visible"
    quotes = dict(item.excerpts)
    positions = []
    for t in source.targets:
        s = t.span
        value = quotes[t.id]
        assert (
            WEEKLY.encode()[s.start_byte : s.end_byte].decode()
            == WEEKLY.splitlines()[s.line - 1][s.start_column - 1 : s.end_column - 1]
            == value
        )
        if t.primary:
            positions.append((value, s.line, s.start_column, s.start_byte, s.end_byte))
            assert [quotes[k] for k in t.refs] == [
                "甲组" if s.line == 5 else "乙组",
                "| --- | --- | --- |",
                "平均响应时间",
                "分钟",
                "第1周" if t.column == 2 else "第2周",
            ]
    assert positions == [("10", 5, 8, 96, 98), ("8", 5, 13, 101, 102), ("10", 6, 8, 116, 118), ("11", 6, 13, 121, 123)]
    for _, quote, a, b in item.read.result.passages:
        assert WEEKLY[a:b] == quote


@pytest.mark.parametrize("ending", ["\n", "\r\n", ""])
@pytest.mark.parametrize("numbered", [True, False])
def test_unicode_coordinates_literal_labels_and_mixed_endings(ending, numbered):
    text = "\ufeff标题😀\r\n2 | 甲组\t10\nx\u0301😀乙组" + ending
    req, cap, source = controlled(text, [{"kind": "text", "line": 2, "end_line": 3}])
    req.tool_call["args"].update(start_line=2, end_line=200)
    visible = "2 | 甲组\t10\nx\u0301😀乙组"
    if numbered:
        visible = HEADER + "\n2 | 2 | 甲组\t10\n3 | x\u0301😀乙组"
    show(req, source, visible)
    read = cap.pending["first"].read.result
    assert read.basis == "window_correlated"
    assert len(read.passages) == 2
    for target, (_, quoted, start, end) in zip(source.targets, read.passages, strict=True):
        assert visible[start:end] == quoted == text.encode()[target.span.start_byte : target.span.end_byte].decode()
    assert read.passages[0][1].startswith("2 | ")


def test_suffix_does_not_restore_missing_prefix_or_surrogate_units():
    text = "\ufeff😀x\u0301\t10"
    req, cap, source = controlled(
        text, [dict(kind="text", line=1, start_column=6, end_column=8), dict(kind="text", line=1)]
    )
    req.tool_call["args"].update(start_line=1, end_line=1, start_column=6)
    show(req, source, "10")
    assert cap.pending["first"].excerpts == ((source.targets[0].id, "10"),)
    assert source.targets[0].span.start_byte == 11


@pytest.mark.parametrize(
    "args",
    [
        dict(start_column=1),
        dict(start_line=1, start_column=2),
        dict(start_line=3, end_line=5, start_column=1),
        dict(start_line=True),
        dict(start_line=7),
        dict(start_line=3, end_line=1),
        dict(end_line=-1),
    ],
)
def test_invalid_controlled_windows(args):
    req, cap, source = controlled()
    req.tool_call["args"].update(args)
    show(req, source, WEEKLY)
    assert not cap.pending and "scope_mismatch" in cap.reasons


def test_changed_header_quarantines_previous_window_even_if_original_returns():
    req, cap, source = controlled()
    show(req, source, WEEKLY)
    req.tool_call["args"].update(start_line=5, end_line=5)
    line = WEEKLY.splitlines()[4]
    show(
        req,
        source,
        line,
        marked=hashlib.sha256(WEEKLY.replace("第2周", "第3周").encode()).hexdigest(),
        message="changed",
    )
    show(req, source, line, message="restored")
    assert not cap.pending and cap.quarantined == {source.id}
    assert "revision_conflict" in cap.reasons


@pytest.mark.parametrize("case", ["other-tool", "other-call", "error", "partial_success", "unchanged", "no-mark"])
def test_out_of_range_read_requires_matching_successful_revision_evidence(case):
    req, cap, source = controlled()
    show(req, source, WEEKLY)
    req.tool_call["args"].update(start_line=7, end_line=7)
    if case == "other-tool":
        req.tool.func.__module__ = "other"
    if case == "other-call":
        req.tool_call["id"] = "other"
    mark = {"unchanged": True, "no-mark": False}.get(case, "0" * 64)
    status = case if case in ("error", "partial_success") else "success"
    show(req, source, "new", marked=mark, message="other", status=status)
    assert list(cap.pending) == ["first"] and not cap.quarantined


@pytest.mark.parametrize("case", ["failed", "path", "bounds", "transform", "oversized"])
def test_controlled_replay_conflicts_with_prior_message(case):
    req, cap, source = controlled()
    show(req, source, WEEKLY)
    show(req, source, WEEKLY, message="independent")
    if case == "path":
        req.tool_call["args"]["path"] = "/mnt/user-data/uploads/unselected.md"
    if case == "bounds":
        req.tool_call["args"].update(start_line=1, end_line=9)
    show(
        req,
        source,
        ("x" * 140000 if case == "oversized" else WEEKLY.rstrip("\n") if case == "bounds" else WEEKLY),
        status="error" if case == "failed" else "success",
        trail=[{"kind": "unknown"}] if case == "transform" else None,
    )
    assert "first" in cap.conflicts and list(cap.pending) == ["independent"]


def clipped(original, cut):
    marker = (
        f"\n\n[... {len(original) - cut} chars omitted from read_file output. "
        "Persistent storage unavailable. Consider narrowing the query or using more specific parameters.]\n\n"
    )
    trail = [
        dict(
            kind="truncated",
            by="ToolOutputBudgetMiddleware",
            version="1",
            source_sha256=hashlib.sha256(json.dumps(original).encode()).hexdigest(),
        )
    ]
    return original[:cut] + marker, trail


def test_cannot_take_one_digit_of_clipped_number_or_synthesize_from_pointer():
    original = WEEKLY.replace(" 8 |", " 80 |")
    req, cap, source = controlled(original)
    visible, trail = clipped(original, original.index("80") + 1)
    show(req, source, visible, trail=trail)
    values = [v for _, v in cap.pending["first"].excerpts]
    assert "10" in values and "8" not in values and "80" not in values
    show(
        req,
        source,
        "[Full read_file output saved to example]",
        message="ptr",
        trail=[dict(trail[0], kind="externalized")],
    )
    assert not cap.pending["ptr"].excerpts and "external_pointer" in cap.reasons
    show(req, source, "10", message="ambiguous", trail=trail)
    assert not cap.pending["ambiguous"].excerpts and "ambiguous_location" in cap.reasons


def test_markless_range_and_whole_file_are_separate():
    req, cap, source = controlled()
    req.tool_call["args"].update(start_line=5, end_line=5)
    show(req, source, WEEKLY.splitlines()[4], marked=False)
    req.tool_call["args"] = {"path": PATH}
    show(req, source, WEEKLY, message="other", marked=False)
    assert cap.pending["first"].read.result.basis == "read_revision_unproven" and not cap.pending["first"].excerpts
    assert cap.pending["other"].read.result.basis == "full_visible"


def test_context_opt_out_and_ambiguous_tables():
    req, cap, source = controlled(selections=[dict(ROW, context=False)])
    show(req, source, WEEKLY)
    assert [v for k, v in cap.pending["first"].excerpts] == ["10", "8"]
    for text in [WEEKLY.replace("第2周", "第1周"), WEEKLY.replace("甲组", r"甲\|组"), "```\n" + WEEKLY]:
        line = 6 if text.startswith("```") else 5
        _, _, source = controlled(text, [dict(ROW, line=line)])
        assert len(source.targets) == 1 and source.targets[0].missing == ("structure",)


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_table_before_first_fence_keeps_structure_but_later_table_does_not(fence):
    _, _, source = controlled(WEEKLY + fence + "\n" + WEEKLY, [ROW, dict(ROW, line=12)])
    assert len([t for t in source.targets if t.role == "value"]) == 2
    assert [t.span.line for t in source.targets if t.missing == ("structure",)] == [12]


@pytest.mark.parametrize("count", [40, 41])
def test_number_label_limit(count):
    visible = "\n".join(f"{n} | 10" for n in range(1, count + 1))
    req, cap, source = controlled(visible, [{"kind": "text", "line": count}])
    req.tool_call["args"].update(start_line=1, end_line=count)
    numbered = HEADER + "\n" + "\n".join(f"{i} | {s}" for i, s in enumerate(visible.splitlines(), 1))
    show(req, source, numbered if count == 40 else visible)
    assert cap.pending["first"].excerpts[0][1] == f"{count} | 10"


def test_plain_phrase_rejects_partial_number():
    with pytest.raises(ValueError):
        controlled("80", [dict(kind="text", line=1, start_column=1, end_column=2)])


def test_oversize_revision_conflict_withdraws_previous_selection():
    req, cap, source = controlled()
    show(req, source, WEEKLY)
    show(req, source, "x" * 150000, marked="1" * 64, message="changed")
    assert "revision_conflict" in cap.reasons and not cap.pending
