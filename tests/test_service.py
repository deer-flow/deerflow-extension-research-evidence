"""Control acknowledgement, lifecycle order and fault injection deterministically."""

import asyncio
import base64
import hashlib
import json
import sqlite3
import time
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from deerflow_extension_api import (
    ActionContext,
    AgentRun,
    AgentRunError,
    ExtensionData,
    ExtensionPrincipal,
    TaskStopDetail,
)
from test_observer import INFO, PATH, ROW, WEEKLY, clipped, request_for, result, show

from deerflow_extension_research_evidence import checks
from deerflow_extension_research_evidence.actions import Actions
from deerflow_extension_research_evidence.observer import (
    MAX_SCAN,
    Capture,
    VisibleObserver,
)
from deerflow_extension_research_evidence.selection import LINES, SOURCE, SOURCE_DIGEST
from deerflow_extension_research_evidence.service import ResearchService
from deerflow_extension_research_evidence.sources import CHUNK, MAX_FILE, Uploads
from deerflow_extension_research_evidence.store import Store

PAYLOAD = {
    "opt_in": True,
    "request_id": "request",
    "fixture_id": "quarter-v1",
    "question": "DO NOT STORE ME",
    "selected": ["q1"],
}
RUN = AgentRun("thread", "run", "running")


class Host:
    def __init__(self, directory):
        self.service = ResearchService(directory)
        self.actions = Actions(self.service)
        self.runs = AsyncMock()
        self.runs.create_thread.return_value = "thread"
        self.runs.import_artifact.return_value = {
            "path": PATH,
            "size": len(SOURCE),
            "sha256": SOURCE_DIGEST,
            "filename": "sample.md",
        }
        self.runs.start.return_value = RUN
        self.runs.get.return_value = RUN
        self.runs.get_state.return_value = {"next": [], "checkpoint_id": "checkpoint"}
        self.ctx = ActionContext(
            ExtensionPrincipal("alice"), {"enabled": True}, agent_runs=self.runs, interaction="session"
        )
        self.task = ExtensionData(INFO.task_id)
        self.task.set(INFO)

    async def start(self):
        return await self.actions.start_study(PAYLOAD, self.ctx)

    async def bind(self):
        await self.service.on_task_start(None, self.task, INFO)
        return self.task.get(Capture)

    async def stop(self, status="success", persisted=True):
        self.runs.get.return_value = replace(RUN, status=status)
        info = replace(INFO, stop=TaskStopDetail(status=status, persisted=persisted))
        await self.service.on_task_stop(None, self.task, info, None)
        await self.service.on_task_stop(None, self.task, info, None)

    async def finished(self, view):
        ref = {"study_id": view["study_id"]}
        async with asyncio.timeout(3):
            while True:
                out = await self.actions.get_study(ref, self.ctx)
                if out["capture_status"] != "pending":
                    return out
                await asyncio.sleep(0.01)

    def rows(self, query):
        with sqlite3.connect(self.service.store.directory / "studies.sqlite3") as db:
            return db.execute(query).fetchall()


@pytest_asyncio.fixture
async def host(tmp_path):
    h = Host(tmp_path / "private")
    await h.service.start(None)
    try:
        yield h
    finally:
        await h.service.stop()


pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    "settings",
    [
        dict(interaction="other"),
        dict(principal=ExtensionPrincipal("internal", is_internal=True)),
        dict(agent_runs=None),
        dict(settings={"enabled": False}),
    ],
)
async def test_require_session_and_scope(host, settings):
    with pytest.raises(AgentRunError) as exc:
        await host.actions.start_study(PAYLOAD, replace(host.ctx, **settings))
    assert exc.value.status_code == 403
    host.runs.start.assert_not_awaited()
    assert not host.rows("SELECT id FROM studies")


async def test_concurrent_duplicates_and_changed_question(host):
    views = await asyncio.gather(*(host.start() for _ in range(6)))
    assert len({view["study_id"] for view in views}) == 1
    host.runs.start.assert_awaited_once()
    host.runs.create_thread.assert_awaited_once()
    with pytest.raises(AgentRunError) as exc:
        await host.actions.start_study(PAYLOAD | {"question": "different"}, host.ctx)
    assert exc.value.status_code == 409
    assert "DO NOT STORE ME" not in repr(host.rows("SELECT * FROM studies"))


@pytest.mark.parametrize("delayed", [False, True])
async def test_both_ack_orders_and_duplicate_stop(host, delayed):
    async def callbacks():
        cap = await host.bind()
        assert cap
        req = request_for(host.task)
        for msg in [result(), result(), result("second")]:
            VisibleObserver.observe(req, msg)
        await host.stop()
        VisibleObserver.observe(req, result("late"))

    if delayed:

        async def start(**kwargs):
            await callbacks()
            assert not host.rows("SELECT * FROM fragments")
            return RUN

        host.runs.start.side_effect = start
    view = await host.start()
    if not delayed:
        await callbacks()
    final = await host.finished(view)
    assert final["covered_count"] == 1 and final["capture_status"] == "complete"
    assert final["verification_status"] == "unverified"
    assert host.rows("SELECT message FROM fragments ORDER BY message") == [("first",), ("second",)]
    assert host.rows("SELECT task,run,incarnation FROM studies") == [("task", "run", "incarnation-1")]
    key = host.runs.start.await_args.kwargs["idempotency_key"]
    host.runs.validate_artifact_source.assert_awaited_once_with(thread_id="thread", run_id="run", idempotency_key=key)


async def test_terminal_polls_wait_for_persisted_stop(host):
    view = await host.start()
    cap = await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    entry = host.service.active["thread"]
    host.runs.get.return_value = replace(RUN, status="success")
    # Force successive poll intervals without waiting for the wall clock.
    for _ in range(3):
        entry.next_check = 0
        await host.service.reconcile(entry)
        assert host.service.active.get("thread") is entry and cap.pending
        assert host.rows("SELECT capture_status FROM studies") == [("pending",)]
        assert not host.rows("SELECT * FROM fragments")
    host.runs.get_state.assert_not_awaited()
    await host.stop()
    final = await host.finished(view)
    assert final["capture_status"] == "complete" and final["covered_count"] == 1
    assert host.rows("SELECT selector FROM fragments") == [("q1",)]


async def test_lead_finishes_during_status_read(host):
    view = await host.start()

    async def status(**kwargs):
        host.runs.get.side_effect = None
        await host.bind()
        VisibleObserver.observe(request_for(host.task), result())
        await host.stop()
        return host.runs.get.return_value

    host.runs.get.side_effect = status
    entry = host.service.active["thread"]
    entry.next_check = 0
    await host.service.reconcile(entry)
    final = await host.finished(view)
    assert final["capture_status"] == "complete" and final["covered_count"] == 1


async def test_no_capture_on_unrelated_callbacks(host):
    await host.start()
    for info in [
        replace(INFO, kind="subagent"),
        replace(INFO, parent_task_id="p"),
        replace(INFO, thread_id="else"),
        replace(INFO, run_id="else"),
        replace(INFO, resumed=True),
    ]:
        store = ExtensionData("task")
        store.set(info)
        await host.service.on_task_start(None, store, info)
        assert store.get(Capture) is None
    host.runs.validate_artifact_source.assert_not_awaited()


async def test_late_receipt_after_validation_rejection(host):
    host.runs.validate_artifact_source.side_effect = AgentRunError(422, "no raw error")

    async def start(**kwargs):
        assert await host.bind() is None
        return RUN

    host.runs.start.side_effect = start
    view = await host.start()
    host.runs.get.return_value = replace(RUN, status="success")
    entry = host.service.active["thread"]
    entry.terminal_seen = True
    entry.next_check = 0
    host.service.wake.set()
    final = await host.finished(view)
    assert final["reason_codes"] == ["validation_422"]
    assert not host.rows("SELECT * FROM fragments")


async def test_mismatched_ack_discards_early_candidates(host):
    async def start(**kwargs):
        await host.bind()
        VisibleObserver.observe(request_for(host.task), result())
        await host.stop()
        return replace(RUN, run_id="other")

    host.runs.start.side_effect = start
    view = await host.start()
    assert view["capture_status"] == "conflict"
    assert not host.task.get(Capture).pending
    assert not host.rows("SELECT * FROM fragments")


async def test_ambiguous_start_never_reissues(host):
    host.runs.start.side_effect = TimeoutError
    view = await host.start()
    assert view["reason_codes"] == ["admission_unknown"]
    assert await host.start() == view
    host.runs.start.assert_awaited_once()


@pytest.mark.parametrize("extra", ["unselected", "tool-error", "truncated", "partial-result", "unknown-status"])
async def test_incidental_reads_do_not_downgrade_full_coverage(host, extra):
    view = await host.actions.start_study(PAYLOAD | {"selected": ["q1", "q2"]}, host.ctx)
    await host.bind()
    req = request_for(host.task)
    for start in (1, 3, 5):
        req.tool_call["args"].update(start_line=start, end_line=start + 1)
        msg = result(str(start), text="\n".join(LINES[start - 1 : start + 1]))
        if start == 3 and extra == "truncated":
            msg.content = LINES[3]
            msg.additional_kwargs["deerflow_tool_transforms"] = [{"kind": "truncated"}]
        if start == 5:
            if extra == "truncated":
                break
            if extra == "tool-error":
                msg.status = "error"
            elif extra == "partial-result":
                msg.additional_kwargs["deerflow_tool_meta"]["status"] = "partial_success"
            elif extra == "unknown-status":
                msg.additional_kwargs.clear()
        VisibleObserver.observe(req, msg)
    await host.stop()
    final = await host.finished(view)
    assert final["capture_status"] == "complete" and final["reason_codes"] == []
    assert final["covered_count"] == final["selected_count"] == 2
    assert host.rows("SELECT selector FROM fragments ORDER BY ordinal") == [("q1",), ("q2",)]
    if extra == "unselected":
        assert host.rows("SELECT status FROM observations WHERE message='5'") == [("no_match",)]
    if extra == "truncated":
        assert host.rows("SELECT status FROM observations WHERE message='3'") == [("truncated",)]


async def test_conflicting_replay_quarantines_only_the_conflict(host):
    view = await host.start()
    await host.bind()
    for item in [result(), result(text="changed"), result("valid")]:
        VisibleObserver.observe(request_for(host.task), item)
    await host.stop()
    final = await host.finished(view)
    assert final["capture_status"] == "partial" and final["reason_codes"] == ["identity_conflict"]
    assert host.rows("SELECT message FROM fragments") == [("valid",)]
    assert host.rows("SELECT message FROM observations WHERE status='conflict'") == [("first",)]


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"content": "x" * (MAX_SCAN + 1)}, "over_budget"),
        ({"content": [{"type": "image"}]}, "parse_error"),
        ({"deerflow_tool_transforms": [{"kind": "truncated", "version": 2}]}, "parse_error"),
        ({"deerflow_tool_meta": None}, "parse_error"),
        ({"status": "error"}, "tool_error"),
    ],
    ids=["oversized", "unsupported-content", "bad-transform", "bad-status", "error"],
)
async def test_unreadable_replay_cannot_contribute_coverage(host, change, reason):
    view = await host.actions.start_study(PAYLOAD | {"selected": ["q1", "q2"]}, host.ctx)
    await host.bind()
    req = request_for(host.task)
    replay = result()
    if "content" in change or "status" in change:
        replay = replay.model_copy(update=change)
    else:
        replay.additional_kwargs.update(change)
    for message in (result(), replay, result()):
        VisibleObserver.observe(req, message)
    req.tool_call["args"].update(start_line=4, end_line=4)
    VisibleObserver.observe(req, result("second", text=LINES[3]))
    await host.stop()
    final = await host.finished(view)
    assert final["covered_count"] == 1 and final["capture_status"] == "partial"
    assert set(final["reason_codes"]) == {"identity_conflict", "missing_selection", reason}
    assert host.rows("SELECT message, selector FROM fragments") == [("second", "q2")]
    assert host.rows("SELECT message FROM observations WHERE status='conflict'") == [("first",)]


@pytest.mark.parametrize(
    "status,persisted",
    [
        ("success", False),
        ("waiting_for_input", True),
        ("interrupted", True),
        ("error", True),
        ("timeout", True),
    ],
)
async def test_no_commit_on_unconfirmed_or_unclean_stop(host, status, persisted):
    view = await host.start()
    cap = await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    await host.stop(status, persisted)
    final = await host.finished(view)
    assert not final["covered_count"] and not cap.pending
    assert final["capture_status"] != "complete" and final["verification_status"] == "unverified"


async def test_zero_tool_run_has_identity_gap(host):
    view = await host.start()
    await host.bind()
    await host.stop()
    final = await host.finished(view)
    assert final["reason_codes"] == ["identity_gap"] and not final["covered_count"]


async def test_cancel_before_ack(host):
    started = asyncio.Event()
    proceed = asyncio.Event()

    async def start(**kwargs):
        started.set()
        await proceed.wait()
        return RUN

    host.runs.start.side_effect = start
    pending = asyncio.create_task(host.start())
    await asyncio.wait_for(started.wait(), 2)
    view = await host.start()
    ref = {"study_id": view["study_id"]}
    assert (await host.actions.cancel_study(ref, host.ctx))["capture_status"] == "cancelled"
    proceed.set()
    assert (await pending)["capture_status"] == "cancelled"
    host.runs.cancel.assert_awaited_once_with(thread_id="thread", run_id="run")
    assert not host.rows("SELECT * FROM fragments")


async def test_cancel_and_commit_both_orders(host):
    view = await host.start()
    await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    await host.stop()
    assert (await host.finished(view))["covered_count"] == 1
    ref = {"study_id": view["study_id"]}
    for _ in range(2):
        assert (await host.actions.cancel_study(ref, host.ctx))["covered_count"] == 0
    # A late writer attempting to commit again cannot revive the study.
    store = host.service.store
    await store.call(store.finish, view["study_id"], "success", "complete", set(), host.task.get(Capture))
    assert not host.rows("SELECT * FROM fragments")
    assert (await host.actions.get_study(ref, host.ctx))["capture_status"] == "cancelled"


async def test_revalidate_authority_at_commit(host):
    view = await host.start()
    cap = await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    host.runs.get.side_effect = AgentRunError(403, "denied")
    await host.stop()
    async with asyncio.timeout(3):
        while host.service.active:
            await asyncio.sleep(0.01)
    assert not cap.pending and not host.rows("SELECT * FROM fragments")
    assert host.rows("SELECT reason FROM gaps") == [("authority_lost",)]
    with pytest.raises(AgentRunError) as exc:
        await host.actions.get_study({"study_id": view["study_id"]}, host.ctx)
    assert exc.value.status_code == 404


async def test_sql_failure_rolls_back_excerpts_and_preserves_tool(host):
    view = await host.start()
    await host.bind()
    with sqlite3.connect(host.service.store.directory / "studies.sqlite3") as db:
        db.execute("""CREATE TRIGGER break_write BEFORE INSERT ON fragments
            BEGIN SELECT RAISE(ABORT,'test failure'); END""")
    response = result()
    assert VisibleObserver().wrap_tool_call(request_for(host.task), lambda req: response) is response
    await host.stop()
    final = await host.finished(view)
    assert final["capture_status"] == "failed" and final["reason_codes"] == ["store_error"]
    assert not host.rows("SELECT * FROM observations")


async def test_worker_exclusion_restart_and_expiry(host):
    view = await host.start()
    await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    other = Store(host.service.store.directory)
    with pytest.raises(BlockingIOError):
        await other.call(other.open)
    assert not host.rows("SELECT * FROM gaps")
    await host.service.stop()
    restarted = Host(host.service.store.directory)
    await restarted.service.start(None)
    try:
        retry = await restarted.start()
        assert retry["study_id"] == view["study_id"] and retry["reason_codes"] == ["restart_gap"]
        restarted.runs.start.assert_not_awaited()
        with sqlite3.connect(restarted.service.store.directory / "studies.sqlite3") as db:
            db.execute("UPDATE studies SET expires=0")
        with pytest.raises(AgentRunError):
            await restarted.actions.get_study({"study_id": view["study_id"]}, restarted.ctx)
        store = restarted.service.store
        await store.call(store.expire)
        for table in ("studies", "observations", "fragments", "gaps"):
            assert not restarted.rows("SELECT * FROM " + table)
    finally:
        await restarted.service.stop()
        other.writer.shutdown()


@pytest.mark.parametrize(
    "checkpoint,expected",
    [
        ({"checkpoint_id": "x", "next": ["model"]}, "paused"),
        ({"checkpoint_id": "x", "next": [], "interrupts": [{"value": "pause"}]}, "paused"),
        ({"next": []}, "incomplete"),
    ],
)
async def test_success_with_unfinished_checkpoint(host, checkpoint, expected):
    view = await host.start()
    await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    host.runs.get_state.return_value = checkpoint
    await host.stop()
    final = await host.finished(view)
    assert final["capture_status"] == expected and not final["covered_count"]
    assert final["verification_status"] == "unverified"


async def test_cancel_after_early_callback_and_before_ack(host):
    async def start(**kwargs):
        cap = await host.bind()
        VisibleObserver.observe(request_for(host.task), result())
        view = await host.start()
        cancelled = await host.actions.cancel_study({"study_id": view["study_id"]}, host.ctx)
        assert cancelled["capture_status"] == "cancelled" and not cap.pending
        return RUN

    host.runs.start.side_effect = start
    await host.start()
    host.runs.cancel.assert_awaited_once()
    assert not host.rows("SELECT * FROM fragments")


async def test_capacity_applies_before_creating_another_thread(host, monkeypatch):
    monkeypatch.setattr("deerflow_extension_research_evidence.store.MAX_ACTIVE", 1)
    first = await host.start()
    assert (await host.start())["study_id"] == first["study_id"]
    with pytest.raises(AgentRunError) as exc:
        await host.actions.start_study(PAYLOAD | {"request_id": "new-request"}, host.ctx)
    assert exc.value.status_code == 429
    host.runs.create_thread.assert_awaited_once()


async def test_no_unselected_passage_or_error_text_in_private_store(host):
    view = await host.start()
    await host.bind()
    req = request_for(host.task)
    req.tool_call["args"].update(start_line=4, end_line=4)
    VisibleObserver.observe(req, result(text="In Q2 the demo team handled 8 requests."))
    await host.stop()
    final = await host.finished(view)
    assert final["capture_status"] == "no_match"
    assert not host.rows("SELECT * FROM fragments")
    assert b"handled 8" not in (host.service.store.directory / "studies.sqlite3").read_bytes()


async def test_expired_active_queue_does_not_reopen_on_stop(host):
    view = await host.start()
    cap = await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    entry = host.service.active["thread"]
    host.runs.get.return_value = replace(RUN, status="success")
    entry.next_check = 0
    await host.service.reconcile(entry)
    assert cap.pending and entry.terminal_seen
    entry.deadline = 0
    host.service.wake.set()
    final = await host.finished(view)
    assert final["capture_status"] == "over_budget" and not cap.pending
    await host.stop()
    assert not host.rows("SELECT * FROM fragments")


async def test_local_deletion_is_owner_scoped_and_replay_safe(host):
    view = await host.start()
    ref = {"study_id": view["study_id"]}
    with pytest.raises(AgentRunError, match="No completed"):
        await host.actions.delete_excerpts(ref, host.ctx)
    await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    await host.stop()
    assert (await host.finished(view))["covered_count"] == 1
    other = replace(host.ctx, principal=ExtensionPrincipal("bob"))
    assert (await host.actions.list_studies({}, other))["items"] == []
    for action in (host.actions.delete_excerpts, host.actions.cancel_study):
        with pytest.raises(AgentRunError) as exc:
            await action(ref, other)
        assert exc.value.status_code == 404
    assert host.rows("SELECT COUNT(*) FROM fragments") == [(1,)]
    local = replace(host.ctx, agent_runs=None)
    host.runs.get.reset_mock()
    for _ in range(2):
        erased = await host.actions.delete_excerpts(ref, local)
        assert erased["capture_status"] == "deleted" and erased["covered_count"] == 0
        assert erased["thread_id"] is None and erased["run_id"] is None
    host.runs.get.assert_not_awaited()
    host.runs.cancel.assert_not_awaited()
    assert not host.rows("SELECT * FROM observations") and not host.rows("SELECT * FROM fragments")
    assert (await host.start())["capture_status"] == "deleted"
    host.runs.start.assert_awaited_once()


async def test_recent_studies_are_paged_and_exclude_expired_rows(host, monkeypatch):
    monkeypatch.setattr("deerflow_extension_research_evidence.store.PAGE_SIZE", 1)
    host.runs.create_thread.side_effect = TimeoutError
    first = await host.start()
    second = await host.actions.start_study(PAYLOAD | {"request_id": "second"}, host.ctx)
    page = await host.actions.list_studies({}, host.ctx)
    assert page["has_more"] and page["items"] == [{k: second[k] for k in ("study_id", "capture_status", "expires_at")}]
    older = await host.actions.list_studies({"before": second["study_id"]}, host.ctx)
    assert not older["has_more"] and older["items"][0]["study_id"] == first["study_id"]
    with sqlite3.connect(host.service.store.directory / "studies.sqlite3") as db:
        db.execute("UPDATE studies SET expires=0")
    assert not (await host.actions.list_studies({}, host.ctx))["items"]
    with pytest.raises(AgentRunError):
        await host.actions.cancel_study({"study_id": first["study_id"]}, host.ctx)


@pytest.mark.parametrize("failure", ["get", "cancel"])
async def test_cancel_retries_only_while_host_is_active(host, failure):
    view = await host.start()
    ref = {"study_id": view["study_id"]}
    cap = await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    getattr(host.runs, failure).side_effect = AgentRunError(503, "temporarily unavailable")
    failed = await host.actions.cancel_study(ref, host.ctx)
    assert failed["host_cancel"] == "unconfirmed" and failed["capture_status"] == "cancelled"
    assert not cap.pending and not host.rows("SELECT * FROM fragments")
    getattr(host.runs, failure).side_effect = None
    assert (await host.actions.get_study(ref, host.ctx))["host_cancel"] == "unconfirmed"
    assert (await host.actions.cancel_study(ref, host.ctx))["host_cancel"] == "requested"
    host.runs.get.return_value = replace(RUN, status="interrupted")
    assert (await host.actions.cancel_study(ref, host.ctx))["host_cancel"] == "stopped"
    assert host.runs.cancel.await_count == (2 if failure == "cancel" else 1)


@pytest.mark.parametrize("phase", ["reserve", "prepare"])
async def test_caller_cancelled_during_executor_write_releases_capacity(host, monkeypatch, phase):
    store = host.service.store
    monkeypatch.setattr("deerflow_extension_research_evidence.store.MAX_ACTIVE", 1)
    original = getattr(store, phase)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), Event()

    def blocked(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(store, phase, blocked)
    pending = asyncio.create_task(host.start())
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert host.rows("SELECT capture_status FROM studies") == [("incomplete",)]
    assert not host.service.active
    host.runs.start.assert_not_awaited()
    await host.actions.start_study(PAYLOAD | {"request_id": "another"}, host.ctx)
    host.runs.start.assert_awaited_once()


async def test_reap_recovers_failed_cleanup_and_preserves_active_study(host, monkeypatch):
    store = host.service.store
    live = await host.start()
    host.runs.create_thread.side_effect = TimeoutError
    with monkeypatch.context() as m:

        def failed_write(*args):
            raise sqlite3.OperationalError

        m.setattr(store, "finish", failed_write)
        orphan = await host.actions.start_study(PAYLOAD | {"request_id": "lost"}, host.ctx)
    assert orphan["capture_status"] == "pending"
    with sqlite3.connect(store.directory / "studies.sqlite3") as db:
        db.execute("UPDATE studies SET expires=expires-600")
    await store.call(store.reap, {live["study_id"]}, 300)
    assert host.rows("SELECT id FROM studies WHERE capture_status='pending'") == [(live["study_id"],)]
    assert host.rows("SELECT study,reason FROM gaps") == [(orphan["study_id"], "admission_unknown")]


@pytest.mark.parametrize("phase", ["prepare", "start"])
async def test_persisted_cancel_seen_before_dispatch_and_after_ack(host, monkeypatch, phase):
    store = host.service.store
    prepare = store.prepare

    def cancel_before_dispatch(study, *args):
        prepared = prepare(study, *args)
        store.cancel("alice", study)
        return prepared

    async def cancel_before_ack(**kwargs):
        [(study,)] = host.rows("SELECT id FROM studies")
        await store.call(store.cancel, "alice", study)
        return RUN

    if phase == "prepare":
        monkeypatch.setattr(store, "prepare", cancel_before_dispatch)
    else:
        host.runs.start.side_effect = cancel_before_ack
    assert (await host.start())["capture_status"] == "cancelled"
    assert not host.service.active
    if phase == "prepare":
        host.runs.start.assert_not_awaited()
    else:
        host.runs.cancel.assert_awaited_once_with(thread_id="thread", run_id="run")


@pytest.mark.parametrize("read", ["get", "get_state"])
@pytest.mark.parametrize("error", [TimeoutError(), AgentRunError(503, "unavailable")])
async def test_transient_host_reads_recover_without_early_write(host, read, error):
    view = await host.start()
    cap = await host.bind()
    VisibleObserver.observe(request_for(host.task), result())
    failed = asyncio.Event()
    method = getattr(host.runs, read)

    async def transient(**kwargs):
        method.side_effect = None
        failed.set()
        raise error

    method.side_effect = transient
    await host.stop()
    await asyncio.wait_for(failed.wait(), 2)
    assert cap.pending and not host.rows("SELECT * FROM fragments")
    host.service.active["thread"].next_check = 0
    host.service.wake.set()
    assert (await host.finished(view))["capture_status"] == "complete"
    assert not host.rows("SELECT * FROM gaps")


async def test_stop_propagates_caller_cancellation_and_releases_store(host):
    closing = asyncio.Event()
    worker = host.service.worker
    worker.cancel()
    await asyncio.gather(worker, return_exceptions=True)

    async def slow_worker():
        try:
            await asyncio.Event().wait()
        finally:
            closing.set()
            await asyncio.Event().wait()

    host.service.worker = asyncio.create_task(slow_worker())
    shutdown = asyncio.create_task(host.service.stop())
    await asyncio.wait_for(closing.wait(), 2)
    shutdown.cancel()
    with pytest.raises(asyncio.CancelledError):
        await shutdown
    assert host.service.store.lock.closed


async def test_owner_cancel_during_import_prevents_dispatch(host):
    started, proceed = asyncio.Event(), asyncio.Event()

    async def importing(**kwargs):
        started.set()
        await proceed.wait()
        return host.runs.import_artifact.return_value

    host.runs.import_artifact.side_effect = importing
    pending = asyncio.create_task(host.start())
    await asyncio.wait_for(started.wait(), 2)
    [item] = (await host.actions.list_studies({}, host.ctx))["items"]
    ref = {"study_id": item["study_id"]}
    cancelled = await host.actions.cancel_study(ref, host.ctx)
    assert cancelled["capture_status"] == "cancelled" and cancelled["host_cancel"] == "stopped"
    proceed.set()
    assert (await pending)["capture_status"] == "cancelled"
    host.runs.start.assert_not_awaited()
    host.runs.cancel.assert_not_awaited()
    assert not host.service.active


async def test_cancelled_retry_does_not_abandon_original_reservation(host, monkeypatch):
    view = await host.start()
    store = host.service.store
    reserve = store.reserve
    loop = asyncio.get_running_loop()
    entered, proceed = asyncio.Event(), Event()

    def duplicate(*args):
        reserved = reserve(*args)
        loop.call_soon_threadsafe(entered.set)
        assert proceed.wait(5)
        return reserved

    monkeypatch.setattr(store, "reserve", duplicate)
    pending = asyncio.create_task(host.start())
    await asyncio.wait_for(entered.wait(), 2)
    pending.cancel()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert host.rows("SELECT id, capture_status FROM studies") == [(view["study_id"], "pending")]
    host.runs.start.assert_awaited_once()


@pytest_asyncio.fixture
async def uploaded(host):
    host.service.uploads = Uploads()
    host.ctx = replace(host.ctx, settings={"enabled": True, "controlled_uploads": True})

    def receipt(*, thread_id, filename, content):
        name = f"artifact-{'a' * 32}-{filename}"
        return dict(
            filename=name,
            path="/mnt/user-data/uploads/" + name,
            sha256=hashlib.sha256(content).hexdigest(),
            size=len(content),
        )

    host.runs.import_artifact.side_effect = receipt
    return host


def spec(raw, selections=None):
    return {"type": "md", "size": len(raw), "selections": selections or [ROW]}


async def sealed(h, files=None):
    files = files or [(WEEKLY.encode(), [ROW])]
    data = {"request_id": "upload-1", "opt_in": True, "files": [spec(raw, sel) for raw, sel in files]}
    result = await h.actions.begin_upload(data, h.ctx)
    assert result["batch_id"] == (await h.actions.begin_upload(data, h.ctx))["batch_id"]
    batch = {"batch_id": result["batch_id"]}
    for sid, (raw, _) in zip(result["source_ids"], files, strict=True):
        for offset in range(0, len(raw), CHUNK):
            msg = batch | dict(
                index=offset // CHUNK, source_id=sid, data=base64.b64encode(raw[offset : offset + CHUNK]).decode()
            )
            first = await h.actions.append_upload_chunk(msg, h.ctx)
            assert first == await h.actions.append_upload_chunk(msg, h.ctx)
    complete = await h.actions.seal_upload(batch, h.ctx)
    assert complete == await h.actions.seal_upload(batch, h.ctx)
    return batch | dict(request_id="research-1", question="QUESTION NOT STORED", opt_in=True)


async def admitted(h, files=None):
    payload = await sealed(h, files)
    view = await h.actions.start_study(payload, h.ctx)
    cap = await h.bind()
    assert cap
    source = cap.selection.sources[0]
    req = request_for(h.task)
    req.tool_call["args"] = {"path": source.path}
    return payload, view, cap, req, source


@pytest.mark.parametrize(
    "changes",
    [
        {"opt_in": False},
        {"path": "arbitrary"},
        {"owner": "other"},
        {"files": []},
        {"files": [spec(b"a")] * 5},
        {"files": [spec(b"")]},
        {"files": [dict(spec(b"x"), size=MAX_FILE + 1)]},
        {"files": [dict(spec(b"x"), type="pdf")]},
        {"files": [dict(spec(b"x"), selections=[])]},
        {"files": [spec(b"x", [dict(kind="text", line=True)])]},
    ],
)
async def test_invalid_upload_admission(uploaded, changes):
    h = uploaded
    with pytest.raises(ValueError):
        await h.actions.begin_upload(dict(opt_in=True, request_id="r", files=[spec(b"a")]) | changes, h.ctx)
    assert not h.service.uploads.batches
    h.runs.create_thread.assert_not_called()


async def test_uploads_disabled_by_default_even_with_browser_setting(host):
    ctx = replace(host.ctx, settings={"enabled": True, "controlled_uploads": True})
    for name in ["begin_upload", "append_upload_chunk", "seal_upload", "discard_upload"]:
        with pytest.raises(AgentRunError) as err:
            await getattr(host.actions, name)({}, ctx)
        assert err.value.status_code == 403
    with pytest.raises(AgentRunError):
        await host.actions.start_study(dict(opt_in=True, question="x", batch_id="x", request_id="r"), ctx)


async def test_chunk_order_access_and_expiry(uploaded):
    h = uploaded
    data = dict(opt_in=True, request_id="r", files=[spec(b"ab")])
    reply = await h.actions.begin_upload(data, h.ctx)
    ref = {"batch_id": reply["batch_id"]}
    chunk = ref | dict(source_id=reply["source_ids"][0], index=0, data="YWI=")
    other = replace(h.ctx, principal=ExtensionPrincipal("bob"))
    for name, payload in [("append_upload_chunk", chunk), ("discard_upload", ref), ("seal_upload", ref)]:
        with pytest.raises(AgentRunError) as exc:
            await getattr(h.actions, name)(payload, other)
        assert exc.value.status_code == 404
    for invalid in [dict(index=1), dict(data="bad"), dict(index=-1), dict(data="YQ==")]:
        with pytest.raises(ValueError):
            await h.actions.append_upload_chunk(chunk | invalid, h.ctx)
    await h.actions.append_upload_chunk(chunk, h.ctx)
    with pytest.raises(AgentRunError):
        await h.actions.append_upload_chunk(chunk | dict(data="YWM="), h.ctx)
    batch = h.service.uploads.batches[reply["batch_id"]]
    batch.deadline = 0
    with pytest.raises(AgentRunError):
        await h.actions.seal_upload(ref, h.ctx)
    assert not batch.sources[0].raw and not h.service.uploads.batches


@pytest.mark.parametrize("raw", [b"\x80", b"a\rb", b" \n", b"a\x00b"])
async def test_reject_bad_text_and_release(uploaded, raw):
    with pytest.raises(ValueError):
        await sealed(uploaded, [(raw, [dict(kind="text", line=1)])])
    assert not uploaded.service.uploads.batches


async def test_split_utf8_chunk_and_discard(uploaded):
    raw = b"a" * (CHUNK - 1) + "甲\ntext".encode()
    payload = await sealed(uploaded, [(raw, [dict(kind="text", line=2)])])
    batch = uploaded.service.uploads.batches[payload["batch_id"]]
    assert batch.sources[0].digest == hashlib.sha256(raw).hexdigest()
    assert batch.sources[0].targets[0].span.start_byte == CHUNK + 3
    await uploaded.actions.discard_upload({"batch_id": batch.id}, uploaded.ctx)
    assert not batch.sources[0].raw and batch.sources[0].index is None
    with pytest.raises(AgentRunError):
        await uploaded.actions.start_study(payload, uploaded.ctx)


@pytest.mark.parametrize("cancel_original", [False, True])
async def test_cancel_during_upload_reservation_only_releases_own_batch(uploaded, monkeypatch, cancel_original):
    h = uploaded
    payload = await sealed(h)
    batch = h.service.uploads.batches[payload["batch_id"]]
    store = h.service.store
    reserve = store.reserve
    entered, proceed = Event(), Event()

    def blocked(*args):
        entered.set()
        assert proceed.wait(5)
        return reserve(*args)

    monkeypatch.setattr(store, "reserve", blocked)
    original = asyncio.create_task(h.actions.start_study(payload, h.ctx))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        cancelled = original
        if not cancel_original:
            cancelled = asyncio.create_task(h.actions.start_study(payload, h.ctx))
            await asyncio.sleep(0)
        cancelled.cancel()
        await asyncio.sleep(0)
    finally:
        proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    if cancel_original:
        assert not batch.sources[0].raw and not h.service.uploads.batches
        assert h.rows("SELECT capture_status FROM studies") == [("incomplete",)]
        h.runs.start.assert_not_awaited()
    else:
        view = await original
        assert view["capture_status"] == "pending" and batch.state == "active"
        assert (await h.actions.start_study(payload, h.ctx))["study_id"] == view["study_id"]
        h.runs.import_artifact.assert_awaited_once()
        assert h.runs.import_artifact.await_args.kwargs["content"] == WEEKLY.encode()
        h.runs.start.assert_awaited_once()


async def test_capacity_rejection_releases_upload_before_next_begin(uploaded, monkeypatch):
    h = uploaded
    payload = await sealed(h)
    monkeypatch.setattr("deerflow_extension_research_evidence.store.MAX_ACTIVE", 0)
    with pytest.raises(AgentRunError) as err:
        await h.actions.start_study(payload, h.ctx)
    assert err.value.status_code == 429 and not h.service.uploads.batches
    await h.actions.begin_upload(dict(request_id="edited", opt_in=True, files=[spec(WEEKLY.encode())]), h.ctx)


async def test_batch_is_bound_once_and_deletion_never_restores_excerpts(uploaded):
    h = uploaded
    payload = await sealed(h)
    with pytest.raises(AgentRunError):
        await h.actions.start_study(payload, replace(h.ctx, principal=ExtensionPrincipal("bob")))
    views = await asyncio.gather(*(h.actions.start_study(payload, h.ctx) for _ in range(5)))
    assert len({v["study_id"] for v in views}) == 1
    with pytest.raises(AgentRunError):
        await h.actions.start_study(payload | dict(request_id="r2"), h.ctx)
    cap = await h.bind()
    source = cap.selection.sources[0]
    req = request_for(h.task)
    req.tool_call["args"] = {"path": source.path}
    show(req, source, WEEKLY)
    show(req, source, WEEKLY, message="second")
    await h.stop()
    final = await h.finished(views[0])
    assert final["context_count"] == final["revision_count"] == final["covered_count"] == 2
    assert not source.raw and not source.index and not h.service.uploads.batches
    assert len(h.rows("SELECT * FROM source_fragments")) == 8
    assert len(h.rows("SELECT * FROM visible_spans")) == 16
    assert await h.actions.start_study(payload, h.ctx) == final
    with pytest.raises(AgentRunError):
        await h.actions.start_study(payload | dict(question="new"), h.ctx)
    assert (
        "甲组" not in repr(final)
        and "乙组".encode() not in (h.service.store.directory / "studies.sqlite3").read_bytes()
    )
    ref = {"study_id": final["study_id"]}
    deleted = await h.actions.delete_excerpts(ref, h.ctx)
    assert deleted == await h.actions.delete_excerpts(ref, h.ctx)
    assert deleted["selected_count"] == 2 and deleted["covered_count"] == 0
    assert h.rows("SELECT selected FROM studies") == [("[]",)]
    assert (await h.actions.start_study(payload, h.ctx))["capture_status"] == "deleted"
    for name in (
        "study_sources",
        "study_targets",
        "observations",
        "source_reads",
        "source_fragments",
        "visible_spans",
        "coverage",
        "target_gaps",
    ):
        assert not h.rows("SELECT * FROM " + name)
    h.runs.start.assert_awaited_once()


@pytest.mark.parametrize("failure", ["first", "second", "timeout", "cancel", "cancel-last", "cancel-task"])
async def test_partial_import_failure_starts_no_run(uploaded, failure):
    h = uploaded
    data = (WEEKLY.encode(), [ROW])
    payload = await sealed(h, [data, data])
    original = h.runs.import_artifact.side_effect

    async def bad(**args):
        receipt = original(**args)
        if failure == "timeout":
            raise TimeoutError
        if failure == "cancel-task":
            raise asyncio.CancelledError
        if failure == "cancel" or (failure == "cancel-last" and h.runs.import_artifact.call_count == 2):
            [(study,)] = h.rows("SELECT id FROM studies")
            await h.actions.cancel_study({"study_id": study}, h.ctx)
        elif failure in ("first", "second") and h.runs.import_artifact.call_count == (2 if failure == "second" else 1):
            receipt["sha256"] = "0" * 64
        return receipt

    h.runs.import_artifact.side_effect = bad
    if failure == "cancel-task":
        with pytest.raises(asyncio.CancelledError):
            await h.actions.start_study(payload, h.ctx)
        view = await h.actions.start_study(payload, h.ctx)
    else:
        view = await h.actions.start_study(payload, h.ctx)
    reason = "cancelled" if failure in ("cancel", "cancel-last") else "admission_failed"
    assert set(view["reason_codes"]) == {reason, "host_copy_may_remain"}
    assert view["selected_count"] == 4 and not view["covered_count"]
    assert h.runs.import_artifact.await_count == (2 if failure in ("second", "cancel-last") else 1)
    assert not h.service.uploads.batches and not h.rows("SELECT * FROM study_sources")
    h.runs.start.assert_not_called()


async def test_cancel_before_first_import_does_not_warn_about_host_copy(uploaded):
    h = uploaded
    payload = await sealed(h)

    async def create():
        [(study,)] = h.rows("SELECT id FROM studies")
        await h.actions.cancel_study({"study_id": study}, h.ctx)
        return "thread"

    h.runs.create_thread.side_effect = create
    view = await h.actions.start_study(payload, h.ctx)
    assert view["reason_codes"] == ["cancelled"] and view["selected_count"] == 2
    h.runs.import_artifact.assert_not_awaited()
    assert not h.service.uploads.batches


async def test_partial_visibility_one_operand_and_missing_header(uploaded):
    h = uploaded
    _, view, cap, req, source = await admitted(h)
    visible, trail = clipped(WEEKLY, WEEKLY.index("| 8 |"))
    show(req, source, visible, trail=trail)
    await h.stop()
    final = await h.finished(view)
    assert final["covered_count"] == final["context_count"] == 1
    assert not final["revision_count"]
    assert {"truncated", "missing_operand"} <= set(final["reason_codes"])
    assert h.rows("SELECT quote FROM source_fragments WHERE quote IN ('8','10')") == [("10",)]


async def test_combine_three_independent_ranges_preserves_weakest_basis(uploaded):
    h = uploaded
    _, view, _, req, source = await admitted(h)
    for start, end in [(1, 1), (3, 4), (5, 5)]:
        req.tool_call["args"].update(start_line=start, end_line=end)
        show(req, source, "\n".join(WEEKLY.splitlines()[start - 1 : end]), message=str(start))
    await h.stop()
    final = await h.finished(view)
    assert final["covered_count"] == final["context_count"] == 2 and final["revision_count"] == 0
    assert final["verification_status"] == "unverified"
    assert len(h.rows("SELECT * FROM source_reads")) == 3


@pytest.mark.parametrize("mode", ["cancel", "authority", "outline", "rollback", "mixed", "appended"])
async def test_upload_stop_cleanup_and_isolation(uploaded, mode):
    h = uploaded
    data = (WEEKLY.encode(), [ROW])
    _, view, cap, req, source = await admitted(h, [data, data])
    if mode != "outline":
        show(req, source, WEEKLY)
    if mode == "cancel":
        await h.actions.cancel_study({"study_id": view["study_id"]}, h.ctx)
    if mode == "authority":
        h.runs.get_state.side_effect = AgentRunError(403, "revoked")
    if mode in ("mixed", "appended"):
        if mode == "appended":
            req.tool_call["args"].update(start_line=7, end_line=7)
        show(req, source, WEEKLY, marked="0" * 64, message="changed")
        other = cap.selection.sources[1]
        req.tool_call["args"] = {"path": other.path}
        show(req, other, WEEKLY, message="other")
    if mode == "rollback":
        with sqlite3.connect(h.service.store.directory / "studies.sqlite3") as db:
            db.execute("""CREATE TRIGGER fail_before_insert BEFORE INSERT ON visible_spans
                BEGIN SELECT RAISE(ABORT,'rolled back'); END""")
    await h.stop()
    final = await h.finished(view)
    assert not source.raw and not source.index
    if mode in ("mixed", "appended"):
        assert final["covered_count"] == 2 and final["selected_count"] == 4
        assert "revision_conflict" in final["reason_codes"]
        assert h.rows("SELECT DISTINCT source_id FROM source_reads") == [(other.id,)]
    else:
        assert not h.rows("SELECT * FROM source_fragments") and not h.rows("SELECT * FROM study_sources")
        assert {
            "cancel": "cancelled",
            "authority": "authority_lost",
            "outline": "no_eligible_read",
            "rollback": "store_error",
        }[mode] in final["reason_codes"]


@pytest.mark.parametrize("broken", [False, True])
async def test_legacy_migration_preserves_owner_receipts_and_pending_gap(tmp_path, broken):
    root = tmp_path / "ledger"
    root.mkdir(mode=0o700)
    with sqlite3.connect(root / "studies.sqlite3") as db:
        db.executescript("""
        CREATE TABLE studies (
            id TEXT PRIMARY KEY, owner TEXT NOT NULL, request TEXT NOT NULL, fingerprint TEXT NOT NULL,
            execution_key TEXT NOT NULL UNIQUE, fixture TEXT NOT NULL, source_digest TEXT NOT NULL,
            selected TEXT NOT NULL, expires INTEGER NOT NULL, thread TEXT, path TEXT, incarnation TEXT,
            run TEXT, task TEXT,
            acknowledged INTEGER NOT NULL DEFAULT 0, cancelled INTEGER NOT NULL DEFAULT 0,
            run_status TEXT NOT NULL DEFAULT 'pending', capture_status TEXT NOT NULL DEFAULT 'pending',
            UNIQUE(owner, request), UNIQUE(thread, incarnation, run, task)
        );
        CREATE TABLE observations(study TEXT REFERENCES studies(id) ON DELETE CASCADE, message TEXT NOT NULL,
            digest TEXT, transforms TEXT NOT NULL, status TEXT NOT NULL, PRIMARY KEY(study,message));
        CREATE TABLE fragments(study TEXT, message TEXT, ordinal INTEGER, selector TEXT, excerpt TEXT, digest TEXT,
            PRIMARY KEY(study,message,ordinal),
            FOREIGN KEY(study,message) REFERENCES observations(study,message) ON DELETE CASCADE);
        """)
        for name in ("pending", "deleted", "complete"):
            db.execute(
                """INSERT INTO studies
                (id,owner,request,fingerprint,execution_key,fixture,source_digest,selected,expires,capture_status)
                VALUES (?,'alice',?,'fp',?,'quarter-v1','digest','["q1"]',?,?)""",
                (name, name, name, int(time.time() + 600), name),
            )
        db.execute("""INSERT INTO observations VALUES ('complete','m','digest','[]','complete')""")
        db.execute("INSERT INTO fragments VALUES ('complete','m',1,'q1','kept','digest')")
        if broken:
            db.execute("INSERT INTO fragments VALUES ('orphan','m',1,'q1','orphan','digest')")
    if broken:
        with pytest.raises(ValueError, match="Invalid ledger migration"):
            await ResearchService(root).start(None)
        with sqlite3.connect(root / "studies.sqlite3") as db:
            assert db.execute("PRAGMA user_version").fetchone() == (0,)
            assert "batch" not in {col[1] for col in db.execute("PRAGMA table_info(studies)")}
            assert db.execute("SELECT count(*) FROM fragments").fetchone() == (2,)
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('studies_v2','study_sources')").fetchall()
            db.execute("DELETE FROM fragments WHERE study='orphan'")
    service = ResearchService(root, controlled_uploads=True)
    await service.start(None)
    store = service.store
    try:
        for status in ["complete", "deleted", "pending"]:
            row = await store.call(store.read, "alice", status)
            if status == "pending":
                assert row["reason_codes"] == ["restart_gap"]
            else:
                assert row["capture_status"] == status
            assert "revision_count" not in row
        with sqlite3.connect(root / "studies.sqlite3") as db:
            assert db.execute("PRAGMA user_version").fetchone() == (3,)
            assert db.execute("SELECT study FROM observations").fetchall() == [("complete",)]
            assert db.execute("SELECT excerpt FROM fragments").fetchall() == [("kept",)]
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        await store.call(store.delete_excerpts, "alice", "complete")
        with sqlite3.connect(root / "studies.sqlite3") as db:
            assert not db.execute("SELECT * FROM fragments").fetchall()
    finally:
        await service.stop()


async def test_temporary_b3_handoff_is_scoped_and_has_context(uploaded, monkeypatch):
    h = uploaded
    results = []
    original = h.service.store.finish

    def record(*args):
        results.append(original(*args))
        return results[-1]

    monkeypatch.setattr(h.service.store, "finish", record)
    _, view, _, req, source = await admitted(h)
    show(req, source, WEEKLY)
    assert not results
    await h.stop()
    await h.finished(view)
    [evidence] = results
    item = next(f for f in evidence.fragments if f.quote == "8")
    args = dict(access_ref=item.access_ref, revision_id=source.digest, target=item.fragment_id)
    value, context = evidence.resolve(**args)
    assert value.source_span["start_byte"] == 101 and not value.missing_roles and value.read_basis == "full_visible"
    assert {c.quote for c in context} == {"甲组", "", "平均响应时间", "分钟", "第2周"}
    assert evidence.resolve(**(args | dict(revision_id="other"))) is None
    assert evidence.resolve(**(args | dict(access_ref=("bob",) + item.access_ref[1:]))) is None


async def test_conversion_and_incidental_reads_keep_authorized_coordinates_only(uploaded):
    h = uploaded
    raw = b"heading\r\nconverted text\r\n"
    meta = spec(raw, [{"kind": "text", "line": 2}]) | dict(derived=True)
    reply = await h.actions.begin_upload(dict(opt_in=True, request_id="r", files=[meta]), h.ctx)
    ref = {"batch_id": reply["batch_id"]}
    await h.actions.append_upload_chunk(
        ref | dict(source_id=reply["source_ids"][0], index=0, data=base64.b64encode(raw).decode()), h.ctx
    )
    manifest = await h.actions.seal_upload(ref, h.ctx)
    assert manifest["sources"][0]["kind"] == "derived_text"
    view = await h.actions.start_study(ref | dict(opt_in=True, request_id="run", question="test"), h.ctx)
    cap = await h.bind()
    source = cap.selection.sources[0]
    req = request_for(h.task)
    req.tool_call["args"] = {"path": source.path}
    show(req, source, raw.decode())
    req.tool_call["args"].update(start_line=1, end_line=1)
    show(req, source, "heading", message="unrelated")
    await h.stop()
    assert (await h.finished(view))["capture_status"] == "complete"
    assert h.rows("SELECT kind,quote FROM study_sources JOIN source_fragments USING(study)") == [
        ("derived_text", "converted text")
    ]
    with sqlite3.connect(h.service.store.directory / "studies.sqlite3") as db:
        db.execute("UPDATE studies SET expires=0")
    await h.service.store.call(h.service.store.expire)
    assert not h.rows("SELECT * FROM source_fragments")
    assert not h.rows("PRAGMA foreign_key_check")


async def test_abandon_while_indexing_releases_only_after_worker_exits(uploaded, monkeypatch):
    h = uploaded
    raw = WEEKLY.encode()
    res = await h.actions.begin_upload(dict(request_id="request", opt_in=True, files=[spec(raw)]), h.ctx)
    batch = h.service.uploads.batches[res["batch_id"]]
    ref = {"batch_id": batch.id}
    await h.actions.append_upload_chunk(
        ref | dict(source_id=batch.sources[0].id, index=0, data=base64.b64encode(raw).decode()), h.ctx
    )
    entered, proceed = Event(), Event()
    original = batch.seal

    def delayed():
        entered.set()
        assert proceed.wait(5)
        original()

    monkeypatch.setattr(batch, "seal", delayed)
    task = asyncio.create_task(h.actions.seal_upload(ref, h.ctx))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        await h.actions.discard_upload(ref, h.ctx)
        assert batch.sources[0].raw
    finally:
        proceed.set()
    with pytest.raises(ValueError):
        await task
    assert not h.service.uploads.batches and not batch.sources[0].raw and batch.sources[0].index is None


async def test_capacity_rejected_before_allocation(uploaded, monkeypatch):
    from deerflow_extension_research_evidence import sources

    monkeypatch.setattr(sources, "CAPACITY", MAX_FILE)
    with pytest.raises(AgentRunError) as exc:
        await uploaded.actions.begin_upload(
            dict(request_id="reserve", opt_in=True, files=[dict(spec(b"x"), size=MAX_FILE)]), uploaded.ctx
        )
    assert exc.value.status_code == 429 and not uploaded.service.uploads.batches


async def test_batches_discarded_after_restart(uploaded):
    h = uploaded
    _, view, cap, req, source = await admitted(h)
    show(req, source, WEEKLY)
    await h.service.stop()
    assert not source.raw and not cap.pending and not h.service.uploads.batches
    service = ResearchService(h.service.store.directory, controlled_uploads=True)
    await service.start(None)
    try:
        result = await service.store.call(service.store.read, "alice", view["study_id"])
        assert result["reason_codes"] == ["restart_gap"]
        assert not h.rows("SELECT * FROM study_sources")
    finally:
        await service.stop()


async def test_header_only_does_not_persist_orphan_context(uploaded):
    h = uploaded
    _, view, _, req, source = await admitted(h)
    req.tool_call["args"].update(start_line=1, end_line=4)
    show(req, source, "\n".join(WEEKLY.splitlines()[:4]))
    await h.stop()
    final = await h.finished(view)
    assert final["covered_count"] == 0 and "missing_operand" in final["reason_codes"]
    assert not h.rows("SELECT * FROM source_fragments")


async def test_ordinary_upload_cannot_be_claimed_by_path(uploaded):
    with pytest.raises(AgentRunError) as exc:
        await uploaded.actions.start_study(
            dict(opt_in=True, request_id="r", question="q", upload_path=PATH), uploaded.ctx
        )
    assert exc.value.status_code == 422 and "unverifiable_upload" in str(exc.value)
    uploaded.runs.import_artifact.assert_not_called()


def check_session(h):
    h.service.claim_checks = True
    h.ctx = replace(h.ctx, settings={**h.ctx.settings, "claim_checks": True})


async def checking(h):
    check_session(h)
    payload = await sealed(h) | {"claim_checks": True}
    view = await h.actions.start_study(payload, h.ctx)
    cap = await h.bind()
    source = cap.selection.sources[0]
    req = request_for(h.task)
    req.tool_call["args"] = {"path": source.path}
    show(req, source, WEEKLY)
    sentence = "甲组平均响应时间由第1周的10分钟降至第2周的6分钟，下降40%。"
    answer = f"""{sentence}
| 论点 | 类型 | 范围 | 来源 | 关系 | 计算 | 缺口 |
| --- | --- | --- | --- | --- | --- | --- |
| C1 · {sentence} | 计算 | 甲组，平均响应时间，第1周至第2周，分钟 | S1 第5行 | 支持 | 基准=10分钟，本期=6分钟，百分比变化=−40% | 未审 |
"""
    msg = {"id": "answer", "type": "ai", "content": answer}
    state = {"values": {"messages": [msg]}, "checkpoint_id": "cp", "next": []}
    h.runs.get_state.return_value = state
    event = SimpleNamespace(thread_id="thread", run_id="run", seq=7, event_type="llm.ai.response", content=msg)
    reader = h.service.reader = AsyncMock()
    reader.get_run_status.return_value = replace(RUN, status="success")
    reader.list_run_events.return_value = SimpleNamespace(items=[event], has_more=False)
    return payload, view, state


async def checked(h, view):
    async with asyncio.timeout(4):
        while True:
            now = await h.actions.get_study({"study_id": view["study_id"]}, h.ctx)
            if now.get("check_status") != "pending":
                return now
            await asyncio.sleep(0.01)


async def test_checks_require_both_switches_and_do_not_change_retry_consent(uploaded):
    h = uploaded
    ref = await sealed(h)
    with pytest.raises(AgentRunError):
        await h.actions.start_study(ref | {"claim_checks": True}, h.ctx)
    check_session(h)
    await h.actions.start_study(ref, h.ctx)
    with pytest.raises(AgentRunError) as conflict:
        await h.actions.start_study(ref | {"claim_checks": True}, h.ctx)
    assert conflict.value.status_code == 409
    assert not h.rows("SELECT * FROM check_jobs")


@pytest.mark.parametrize("mode", ["clean", "changed", "no_reader", "failed", "over_budget", "write_failure"])
async def test_ledger_check_is_independent_of_capture(uploaded, monkeypatch, mode):
    h = uploaded
    payload, view, state = await checking(h)
    if mode == "changed":
        h.runs.get_state.side_effect = [state, state | {"checkpoint_id": "other"}]
    elif mode == "no_reader":
        h.service.reader = None
    elif mode in ("failed", "over_budget"):

        def fail(*args):
            if mode == "failed":
                raise ValueError("private")
            raise OverflowError

        monkeypatch.setattr(checks, "evaluate", fail)
    elif mode == "write_failure":
        await h.service.store.call(
            h.service.store.db.execute,
            "CREATE TRIGGER fail_check BEFORE INSERT ON claim_checks BEGIN SELECT RAISE(ABORT,'private'); END",
        )
    await h.stop()
    result = await checked(h, view)
    assert result["capture_status"] == "complete"
    assert result["replay_status"] == "access_unverifiable" and result["verification_status"] == "unverified"
    assert "private" not in json.dumps(result)
    if mode == "clean":
        assert result["check_status"] == "completed"
        assert result["findings"] == {"current_miscopied": 1, "source_disagrees": 1}
        assert result["checks"]["source_arithmetic"] == {"mismatch": 1}
        assert result == await h.actions.start_study(payload, h.ctx)
        assert "甲组" not in json.dumps(result, ensure_ascii=False)
        [(details,)] = h.rows("SELECT details FROM claim_checks")
        assert "甲组" not in str(json.loads(details))
        assert json.loads(details)["bindings"][0]["current"]["columns"] == [13, 14]
        monkeypatch.setattr(checks, "RULES", "other")
        stale = await checked(h, view)
        assert stale["check_status"] == "stale" and "findings" not in stale
    else:
        assert result["check_status"] in ("failed", "blocked")
        assert not h.rows("SELECT * FROM claim_checks")
    await h.actions.delete_excerpts({"study_id": view["study_id"]}, h.ctx)
    assert not h.rows("SELECT * FROM check_jobs") and not h.rows("SELECT * FROM claim_checks")


@pytest.mark.parametrize("mode", ["cancel", "delete", "expire"])
async def test_no_late_check_can_restore_a_study(uploaded, monkeypatch, mode):
    h = uploaded
    _, view, _ = await checking(h)
    arrived, proceed = Event(), Event()
    evaluate = checks.evaluate

    def delayed(*args):
        arrived.set()
        assert proceed.wait(6)
        return evaluate(*args)

    monkeypatch.setattr(checks, "evaluate", delayed)
    await h.stop()
    ref = {"study_id": view["study_id"]}
    try:
        assert await asyncio.to_thread(arrived.wait, 3)
        if mode == "cancel":
            await h.actions.cancel_study(ref, h.ctx)
        elif mode == "delete":
            await h.actions.delete_excerpts(ref, h.ctx)
        else:
            store = h.service.store
            await store.call(store.db.execute, "UPDATE studies SET expires=0")
            await store.call(store.expire)
    finally:
        proceed.set()
    async with asyncio.timeout(3):
        while h.service.active:
            await asyncio.sleep(0.01)
    assert not h.rows("SELECT * FROM claim_checks") and not h.rows("SELECT * FROM check_jobs")


async def test_review_is_grant_bound_audited_and_separate_from_uploads(uploaded):
    h = uploaded
    check_session(h)
    api = h.actions
    before = await api.begin_practice({"example": "weekly-v1"}, h.ctx)
    ref = {"review_id": before["review_id"]}
    assert {v["source"] for v in before["candidates"].values()} == {"-20", "-10"}
    assert not h.rows("SELECT * FROM studies")
    other = replace(h.ctx, principal=ExtensionPrincipal("other"))
    with pytest.raises(AgentRunError):
        await api.get_check_candidates(ref, other)
    first = ref | dict(request_id="r1", version=0, candidate="weekly-a", reason="source_confirmed")
    with pytest.raises(ValueError):
        await api.resolve_operand(first | {"value": "99"}, h.ctx)
    chosen = await api.resolve_operand(first, h.ctx)
    assert chosen == await api.resolve_operand(first, h.ctx)
    change = first | dict(request_id="r2", candidate="weekly-b", reason="correct_selection")
    with pytest.raises(AgentRunError) as conflict:
        await api.resolve_operand(change, h.ctx)
    assert conflict.value.status_code == 409
    chosen = await api.resolve_operand(change | dict(version=1), h.ctx)
    assert chosen["selected"] == "weekly-b" and chosen["history"][1]["previous"] == "weekly-a"
    assert chosen == await api.get_check_candidates(ref, h.ctx)
    await api.revoke_practice(ref, h.ctx)
    for action, payload in ((api.resolve_operand, first), (api.get_check_candidates, ref)):
        with pytest.raises(AgentRunError):
            await action(payload, h.ctx)
    assert not h.rows("SELECT * FROM resolutions")


async def test_authorized_foreground_receives_once_and_a_moved_head_invalidates(uploaded):
    h = uploaded
    payload, view, state = await checking(h)
    ref = {"study_id": view["study_id"]}
    body = ref | {"request_id": payload["request_id"]}
    assert "live_checks" not in await h.actions.wait_for_checks(ref | {"request_id": "wrong"}, h.ctx)
    with pytest.raises(AgentRunError):
        await h.actions.wait_for_checks(body, replace(h.ctx, principal=ExtensionPrincipal("bob")))
    wait = asyncio.create_task(h.actions.wait_for_checks(body, h.ctx))
    async with asyncio.timeout(3):
        while not h.service.active["thread"].listener:
            await asyncio.sleep(0.01)
    await h.stop()
    result = await wait
    [live] = result["live_checks"]
    assert (live["inputs"], live["draft"], live["source"]) == (["10", "8"], "-40", "-20")
    assert "live_checks" not in await h.actions.wait_for_checks(body, h.ctx)
    assert "live_checks" not in await h.actions.get_study(ref, h.ctx)
    h.runs.get_state.return_value = state | {"checkpoint_id": "changed"}
    stale = await h.actions.get_study(ref, h.ctx)
    assert stale["check_status"] == "stale" and "findings" not in stale


@pytest.mark.parametrize("mode", ["reconnect", "cancel", "delete", "expiry", "stale", "late"])
async def test_live_delivery_across_polling_gap(uploaded, monkeypatch, mode):
    h = uploaded
    payload, view, state = await checking(h)
    ref = {"study_id": view["study_id"]}
    body = ref | {"request_id": payload["request_id"]}
    if mode == "expiry":
        monkeypatch.setattr("deerflow_extension_research_evidence.service.LIVE_GRACE", 0)
    if mode != "late":
        with monkeypatch.context() as m:
            m.setattr("deerflow_extension_research_evidence.actions.WAIT_SECONDS", 0)
            assert (await h.actions.wait_for_checks(body, h.ctx))["check_status"] == "pending"
    await h.stop()
    summary = await checked(h, view)
    assert "live_checks" not in summary
    assert not h.service.active
    if mode == "reconnect":
        assert "live_checks" not in await h.actions.wait_for_checks(body | {"request_id": "other"}, h.ctx)
        with pytest.raises(AgentRunError):
            await h.actions.wait_for_checks(body, replace(h.ctx, principal=ExtensionPrincipal("bob")))
        replies = await asyncio.gather(*(h.actions.wait_for_checks(body, h.ctx) for _ in range(2)))
        [live] = [item for reply in replies for item in reply.get("live_checks", [])]
        assert live["source"] == "-20"
    elif mode == "cancel":
        await h.actions.cancel_study(ref, h.ctx)
    elif mode == "delete":
        await h.actions.delete_excerpts(ref, h.ctx)
    elif mode == "stale":
        h.runs.get_state.return_value = state | {"checkpoint_id": "moved"}
    assert "live_checks" not in await h.actions.wait_for_checks(body, h.ctx)
    assert not h.service.deliveries


async def test_reconnect_after_stop_while_reader_busy(uploaded, monkeypatch):
    h = uploaded
    payload, view, _ = await checking(h)
    body = {"study_id": view["study_id"], "request_id": payload["request_id"]}
    started, release = asyncio.Event(), asyncio.Event()
    read = h.service.reader.list_run_events

    async def delayed(**kwargs):
        started.set()
        await release.wait()
        return read.return_value

    read.side_effect = delayed
    wait = asyncio.create_task(h.actions.wait_for_checks(body, h.ctx))
    async with asyncio.timeout(3):
        while not h.service.active["thread"].listener:
            await asyncio.sleep(0)
        await h.stop()
        await started.wait()
        wait.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wait
        with monkeypatch.context() as m:
            m.setattr("deerflow_extension_research_evidence.actions.WAIT_SECONDS", 0)
            assert (await h.actions.wait_for_checks(body, h.ctx))["capture_status"] == "complete"
        store = h.service.store
        await store.call(store.reap, {view["study_id"]}, 300)
        assert h.rows("SELECT status FROM check_jobs") == [("pending",)]

        # A separate study admitted during this check still gets polled.
        other = Host(store.directory)
        other.runs.create_thread.return_value = "other"
        other.runs.start.return_value = replace(RUN, thread_id="other")
        polled = asyncio.Event()

        async def status(**kwargs):
            polled.set()
            return other.runs.start.return_value

        other.runs.get.side_effect = status
        await h.actions.start_study(PAYLOAD, other.ctx)
        await polled.wait()
        assert read.await_count == 1
        release.set()
        assert (await h.actions.wait_for_checks(body, h.ctx))["live_checks"][0]["source"] == "-20"


async def test_reap_recovers_orphaned_pending_check(uploaded, monkeypatch):
    h = uploaded
    _, view, _ = await checking(h)
    store = h.service.store

    def fail(*args):
        raise sqlite3.OperationalError

    with monkeypatch.context() as m:
        m.setattr(store, "save_check", fail)
        m.setattr(store, "block_check", fail)
        await h.stop()
        async with asyncio.timeout(3):
            while h.service.active:
                await asyncio.sleep(0.01)
    assert h.rows("SELECT status FROM check_jobs") == [("pending",)]
    await store.call(store.reap, set(), 300)
    result = await checked(h, view)
    assert result["capture_status"] == "complete" and result["check_status"] == "failed"
    assert result["check_reasons"] == ["check_failed"]


@pytest.mark.parametrize("status", ["conflict", "truncated", "incomplete"])
async def test_delete_retained_checks_for_finished_capture(uploaded, status):
    h = uploaded
    _, view, _ = await checking(h)
    await h.stop()
    assert (await checked(h, view))["check_status"] == "completed"
    store = h.service.store
    await store.call(store.db.execute, "UPDATE studies SET capture_status=?", (status,))
    ref = {"study_id": view["study_id"]}
    with pytest.raises(AgentRunError):
        await h.actions.delete_excerpts(ref, replace(h.ctx, principal=ExtensionPrincipal("bob")))
    assert (await h.actions.delete_excerpts(ref, h.ctx))["capture_status"] == "deleted"
    assert not h.rows("SELECT * FROM claim_checks") and not h.rows("SELECT * FROM check_jobs")


async def test_migrate_completed_b2_without_manufacturing_checks(uploaded):
    h = uploaded
    _, view, _, req, source = await admitted(h)
    show(req, source, WEEKLY)
    await h.stop()
    before = await h.finished(view)
    assert before["covered_count"] and "check_status" not in before
    await h.service.stop()
    root = h.service.store.directory
    # Re-create the v2 schema around a real complete B2 study.
    with sqlite3.connect(root / "studies.sqlite3") as db:
        db.executescript("""
            DROP TABLE resolutions;
            DROP TABLE review_grants;
            DROP TABLE claim_checks;
            DROP TABLE check_jobs;
            PRAGMA user_version=2;
        """)
    service = ResearchService(root, controlled_uploads=True, claim_checks=True)
    await service.start(None)
    try:
        assert h.rows("PRAGMA user_version") == [(3,)]
        assert not h.rows("PRAGMA foreign_key_check")
        assert not h.rows("SELECT * FROM check_jobs")
        assert before == await service.store.call(service.store.read, "alice", view["study_id"])
    finally:
        await service.stop()


async def test_restart_blocks_unfinished_claim_checks(uploaded):
    h = uploaded
    _, view, _ = await checking(h)
    await h.service.stop()
    service = ResearchService(h.service.store.directory, controlled_uploads=True, claim_checks=True)
    await service.start(None)
    try:
        data = await service.store.call(service.store.read, "alice", view["study_id"])
        assert data["check_status"] == "blocked" and data["check_reasons"] == ["restart_gap"]
        assert not h.rows("SELECT * FROM claim_checks")
    finally:
        await service.stop()
