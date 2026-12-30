"""Control acknowledgement, lifecycle order and fault injection deterministically."""

import asyncio
import sqlite3
from dataclasses import replace
from threading import Event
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
from test_observer import INFO, PATH, request_for, result

from deerflow_extension_research_evidence.actions import Actions
from deerflow_extension_research_evidence.observer import MAX_SCAN, Capture, VisibleObserver
from deerflow_extension_research_evidence.selection import LINES, SOURCE, SOURCE_DIGEST
from deerflow_extension_research_evidence.service import ResearchService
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
