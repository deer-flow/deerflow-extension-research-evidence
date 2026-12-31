"""One process owns admissions. Only validated lifecycle callbacks attach a Capture."""

import asyncio
import time
from contextlib import suppress
from dataclasses import dataclass, field

from deerflow_extension_api import (
    AgentRunError,
    AgentRuns,
    AgentScope,
    MiddlewarePlacement,
    Placement,
    TaskInfo,
)

from . import checks, reports
from .observer import Capture, VisibleObserver
from .selection import Selection
from .sources import Batch, Uploads
from .store import Store

LIFETIME = 300
LIVE_GRACE = 5
TERMINAL = {"success", "error", "interrupted", "timeout", "waiting_for_input"}


@dataclass
class Delivery:
    owner: str
    request_id: str
    comparisons: list
    expiry: asyncio.TimerHandle


@dataclass
class Admission:
    study: str
    thread: str
    key: str
    runs: AgentRuns
    selection: Selection | Batch
    deadline: float = field(default_factory=lambda: time.monotonic() + LIFETIME)
    check: bool = False
    request_id: str | None = None
    listener: asyncio.Event | None = None
    ack: str | None = None
    capture: Capture | None = None
    stopped: TaskInfo | None = None
    cancelled: bool = False
    cancelling: bool = False
    cancel_sent: bool = False
    rejected: dict[str, str] = field(default_factory=dict)
    next_check: float = 0
    terminal_seen: bool = False

    def discard(self):
        if self.listener:
            self.listener.set()
        self.listener = None
        if self.capture:
            self.capture.seal(discard=True)


class ResearchService:
    def __init__(self, directory, *, controlled_uploads=False, claim_checks=False):
        self.claim_checks = controlled_uploads and claim_checks
        self.reader = None
        self.uploads = Uploads() if controlled_uploads else None
        self.store = Store(directory)
        self.active: dict[str, Admission] = {}
        self.deliveries: dict[str, Delivery] = {}
        self.ready = False
        self.wake = asyncio.Event()

    async def start(self, deps):
        try:
            await self.store.call(self.store.open)
        except Exception:
            self.store.writer.shutdown(wait=False)
            raise
        if self.claim_checks:
            self.reader = getattr(deps, "run_evidence_reader", None)
        self.ready = True
        self.worker = asyncio.create_task(self._drain(), name="research-evidence")

    async def stop(self):
        if not self.ready:
            return
        self.ready = False
        self.worker.cancel()
        try:
            # Collect the worker's cancellation without swallowing the caller's.
            (outcome,) = await asyncio.gather(self.worker, return_exceptions=True)
            if isinstance(outcome, Exception):
                raise outcome
        finally:
            for entry in self.active.values():
                entry.discard()
            self.active.clear()
            for study in tuple(self.deliveries):
                self.forget_live(study)
            if self.uploads:
                for batch in tuple(self.uploads.batches.values()):
                    self.uploads.release(batch)
                await asyncio.gather(*self.uploads.indexing, return_exceptions=True)
            try:
                await self.store.call(self.store.close)
            finally:
                self.store.writer.shutdown(wait=False)

    def contribute_middlewares(self, app_store, ctx):
        return [MiddlewarePlacement(VisibleObserver(), Placement.TOOL_VISIBLE, scope=AgentScope.LEAD)]

    async def on_task_start(self, app_store, task_store, info):
        entry = self.active.get(info.thread_id)
        if (
            not entry
            or entry.cancelled
            or entry.capture
            or info.kind != "lead"
            or info.parent_task_id is not None
            or info.resumed
            or not info.run_id
            or not info.task_id
            or task_store.scope_id != info.task_id
            or task_store.get(TaskInfo) != info
            or entry.ack not in (None, info.run_id)
        ):
            return
        try:
            async with asyncio.timeout(1.5):
                await entry.runs.validate_artifact_source(
                    thread_id=entry.thread, run_id=info.run_id, idempotency_key=entry.key
                )
        except Exception as error:
            # Keep only a bounded, provisional error until a matching acknowledgement.
            if len(entry.rejected) < 4:
                code = error.status_code if isinstance(error, AgentRunError) else "unavailable"
                entry.rejected[info.run_id] = f"validation_{code}"
            return
        if self.active.get(entry.thread) is not entry or entry.cancelled or entry.capture:
            return
        bound = await self.store.call(self.store.bind, entry.study, entry.thread, info.run_id, info.task_id)
        if not bound or entry.ack not in (None, info.run_id):
            entry.rejected[info.run_id] = "identity_conflict"
            return
        if entry.cancelled or self.active.get(entry.thread) is not entry or entry.capture:
            return
        entry.capture = Capture(info, entry.selection, entry.deadline)
        task_store.set(entry.capture)

    async def on_task_stop(self, app_store, task_store, info, outcome):
        entry = self.active.get(info.thread_id)
        if not entry or not entry.capture or entry.stopped:
            return
        if info != entry.capture.info or task_store.get(Capture) is not entry.capture:
            return
        entry.capture.seal()
        self.release_upload(entry)
        entry.stopped = info
        entry.next_check = 0
        self.wake.set()

    async def _finish(self, entry, run_status, status, reasons, capture=None, state=None):
        evidence = await self.store.call(self.store.finish, entry.study, run_status, status, reasons, capture)
        try:
            if entry.check and evidence is not None:
                await self._check_report(entry, state, evidence)
        finally:
            self.remove(entry)

    async def _check_report(self, entry, state, evidence):
        # The upload is already committed. Never turn a reporting failure into
        # a B2 rollback and never re-open stored excerpts for a retry.
        try:
            batch = entry.selection
            cap = entry.capture
            scope = (batch.owner, entry.study, entry.thread, cap.incarnation, entry.ack, cap.info.task_id)
            sources = {s.id: s.digest for s in batch.sources}
            async with asyncio.timeout(8):
                report = await reports.read_report(self.reader, entry.runs, entry.thread, entry.ack, state)
                live = [] if entry.listener else None
                result = await asyncio.to_thread(
                    checks.evaluate, report, evidence, scope, sources, self.store.secret, live
                )
                if entry.cancelled:
                    return
                run = await entry.runs.get(thread_id=entry.thread, run_id=entry.ack)
                latest = await entry.runs.get_state(thread_id=entry.thread)
                if (
                    (run.thread_id, run.run_id) != (entry.thread, entry.ack)
                    or run.status != "success"
                    or run.stop_reason is not None
                    or (report.checkpoint, report.message, report.digest) != reports.checkpoint(latest)
                ):
                    raise reports.Unconfirmed("report_changed")
            saved = await self.store.call(self.store.save_check, scope, sources, entry.deadline, report, result)
            if saved and live and entry.listener and not entry.cancelled:
                # Keep only the projection. The admission and capture are discarded immediately.
                expiry = asyncio.get_running_loop().call_later(LIVE_GRACE, self.forget_live, entry.study)
                self.deliveries[entry.study] = Delivery(batch.owner, entry.request_id, live, expiry)
            return
        except reports.Unconfirmed as exc:
            reason = str(exc)
        except AgentRunError:
            reason = "authority_lost"
        except (OverflowError, TimeoutError):
            reason = "over_budget"
        except Exception:
            reason = "check_failed"
        await self.store.call(self.store.block_check, entry.study, reason, reason == "check_failed")

    def forget_live(self, study):
        delivery = self.deliveries.pop(study, None)
        if delivery:
            delivery.expiry.cancel()

    def take_live(self, study, owner, request_id):
        delivery = self.deliveries.get(study)
        if delivery and (delivery.owner, delivery.request_id) == (owner, request_id):
            self.forget_live(study)
            if asyncio.get_running_loop().time() < delivery.expiry.when():
                return delivery.comparisons

    def release_upload(self, entry):
        if self.uploads and isinstance(entry.selection, Batch):
            self.uploads.release(entry.selection)

    def remove(self, entry):
        entry.discard()
        self.release_upload(entry)
        if self.active.get(entry.thread) is entry:
            self.active.pop(entry.thread)

    @staticmethod
    async def _read_host(entry, read, **scope):
        # Only read failures are retryable. Never retry a write of candidate text.
        try:
            async with asyncio.timeout(2):
                return await read(**scope)
        except AgentRunError as error:
            if error.status_code not in (408, 429) and error.status_code < 500:
                raise
        except TimeoutError:
            pass
        entry.next_check = time.monotonic() + 2
        return None

    async def reconcile(self, entry):
        now = time.monotonic()
        if now >= entry.deadline:
            reason = "over_budget" if entry.ack else "admission_unknown"
            entry.discard()
            await self._finish(entry, "unknown", "over_budget" if entry.ack else "incomplete", {reason})
            return
        if not entry.ack:
            return
        if entry.cancelled:
            self.remove(entry)
            return
        if entry.capture and entry.capture.info.run_id != entry.ack:
            await self._finish(entry, "unknown", "conflict", {"identity_conflict"})
            return
        if now < entry.next_check:
            return
        entry.next_check = now + 2
        run = await self._read_host(entry, entry.runs.get, thread_id=entry.thread, run_id=entry.ack)
        if run is None:
            return
        if run.run_id != entry.ack or run.thread_id != entry.thread:
            await self._finish(entry, "unknown", "conflict", {"identity_conflict"})
            return
        if run.status not in TERMINAL:
            return
        # Both lifecycle callbacks can run while the status read is in flight.
        cap = entry.capture
        clean_run = run.status == "success" and not run.stop_reason
        if not entry.stopped and (not entry.terminal_seen or (cap is not None and clean_run)):
            # Finalization can span many polls. A bound capture waits for on_task_stop
            # until the admission deadline, even after the run reports success.
            entry.terminal_seen = True
            return
        detail = entry.stopped.stop if entry.stopped else None
        reasons = set(cap.reasons) if cap and entry.stopped else set()
        if cap and detail and not cap.incarnation:
            if isinstance(entry.selection, Batch) and not reasons:
                reasons.add("no_eligible_read")
            else:
                reasons.add("identity_gap")
        if not clean_run:
            reasons.add("unclean_stop")
            status = {"waiting_for_input": "paused", "interrupted": "interrupted"}.get(run.status, "failed")
            await self._finish(entry, run.status, status, reasons)
        elif not cap or not detail or not detail.persisted or detail.status != run.status:
            reasons.add(entry.rejected.get(entry.ack, "unconfirmed_stop" if cap else "missing_lifecycle"))
            await self._finish(entry, run.status, "incomplete", reasons)
        elif "identity_gap" in reasons or not cap.incarnation:
            failed = reasons & {"tool_error", "collector_error", "parse_error"}
            await self._finish(entry, run.status, "failed" if failed else "incomplete", reasons)
        else:
            # A successful stop can still have pending nodes. A mutable thread
            # checkpoint can veto retention, never prove report finality.
            state = await self._read_host(entry, entry.runs.get_state, thread_id=entry.thread)
            if state is None:
                return
            if state.get("next") or state.get("interrupts"):
                await self._finish(entry, run.status, "paused", reasons | {"pending_checkpoint"})
            elif state.get("next") != [] or not state.get("checkpoint_id"):
                await self._finish(entry, run.status, "incomplete", reasons | {"unconfirmed_checkpoint"})
            else:
                return await self._finish(entry, run.status, "complete", reasons, cap, state)

    async def _process(self, entry):
        try:
            await self.reconcile(entry)
            return
        except AgentRunError:
            reason = "authority_lost"
        except Exception:
            reason = "store_error"
        # Do not retry writes containing excerpts after an uncertain failure.
        self.remove(entry)
        with suppress(Exception):
            await self.store.call(self.store.finish, entry.study, "unknown", "failed", {reason})

    async def _drain(self):
        async with asyncio.TaskGroup() as group:
            await self._poll(group)

    async def _poll(self, group):
        pending = {}
        next_cleanup = time.monotonic() + 60
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), 1)
            self.wake.clear()
            if self.uploads:
                self.uploads.expire()
            # One reconciliation per study at a time. A slow reader cannot stall other admissions.
            for entry in tuple(self.active.values()):
                if entry.study not in pending:
                    task = group.create_task(self._process(entry))
                    pending[entry.study] = task
                    task.add_done_callback(lambda _, study=entry.study: pending.pop(study))
            if time.monotonic() >= next_cleanup:
                with suppress(Exception):
                    await self.store.call(self.store.expire)
                    live = {entry.study for entry in self.active.values()}
                    await self.store.call(self.store.reap, live, LIFETIME)
                next_cleanup = time.monotonic() + 60
