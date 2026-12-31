"""Session-only actions. The model has no registration or authorization tools."""

import asyncio
from contextlib import suppress
from uuid import uuid4

from deerflow_extension_api import AgentRunError

from . import reports
from .checks import INSTRUCTION
from .selection import FIXTURE, PASSAGES, SOURCE, SOURCE_DIGEST, Selection
from .service import TERMINAL, Admission
from .sources import identifier, require
from .store import unavailable

WAIT_SECONDS = 8


class Actions:
    def __init__(self, service):
        self.service = service
        self.store = service.store

    def session(self, ctx, *, local=False):
        if (
            ctx.interaction != "session"
            or not ctx.principal.user_id
            or ctx.principal.is_internal
            or ctx.settings.get("enabled") is not True
            or (not local and ctx.agent_runs is None)
        ):
            raise AgentRunError(403, "An authenticated session is required")
        if not self.service.ready:
            raise AgentRunError(503, "Study service unavailable")
        return ctx.principal.user_id, ctx.agent_runs

    @staticmethod
    def _study(payload):
        if set(payload) != {"study_id"}:
            raise ValueError("Expected study_id")
        return identifier(payload["study_id"])

    async def list_studies(self, payload, ctx):
        owner, _ = self.session(ctx, local=True)
        if set(payload) - {"before"}:
            raise ValueError("Unexpected list parameter")
        before = identifier(payload["before"]) if "before" in payload else None
        return await self.store.call(self.store.recent, owner, before)

    async def delete_excerpts(self, payload, ctx):
        owner, _ = self.session(ctx, local=True)
        view = await self.store.call(self.store.delete_excerpts, owner, self._study(payload))
        self.service.forget_live(view["study_id"])
        return self._local_view(view)

    @staticmethod
    def _local_view(view):
        return dict(view, thread_id=None, run_id=None, run_status="unknown")

    @staticmethod
    async def _status(runs, view):
        async with asyncio.timeout(2):
            run = await runs.get(thread_id=view["thread_id"], run_id=view["run_id"])
        if (run.run_id, run.thread_id) != (view["run_id"], view["thread_id"]):
            raise unavailable()
        return run.status

    async def get_study(self, payload, ctx):
        owner, runs = self.session(ctx)
        view = await self.store.call(self.store.read, owner, self._study(payload))
        if view["run_id"]:
            try:
                view["run_status"] = await self._status(runs, view)
                if view.get("check_status") in ("completed", "partial"):
                    head = None
                    try:
                        async with asyncio.timeout(2):
                            state = await runs.get_state(thread_id=view["thread_id"])
                        if view["run_status"] == "success":
                            head = reports.checkpoint(state)
                    except reports.Unconfirmed:
                        pass
                    view = await self.store.call(self.store.checked_view, owner, view["study_id"], head)
                    if view.get("check_status") == "stale":
                        self.service.forget_live(view["study_id"])
            except AgentRunError as error:
                if error.status_code in (408, 429) or error.status_code >= 500:
                    raise
                raise unavailable() from None
            except TimeoutError:
                raise AgentRunError(503, "Study status unavailable") from None
        if view["capture_status"] == "cancelled":
            if not view["run_id"]:
                view["host_cancel"] = "pending" if view["thread_id"] in self.service.active else "stopped"
            else:
                view["host_cancel"] = "stopped" if view["run_status"] in TERMINAL else "unconfirmed"
        return view

    async def cancel_study(self, payload, ctx):
        owner, runs = self.session(ctx, local=True)
        # The writer checks ownership, seals capture and returns the latest binding atomically.
        view = await self.store.call(self.store.cancel, owner, self._study(payload))
        self.service.forget_live(view["study_id"])
        entry = self.service.active.get(view["thread_id"])
        if entry and entry.study != view["study_id"]:
            entry = None
        if entry:
            entry.cancelled = True
            entry.discard()
            self.service.release_upload(entry)
        return await self._cancel_run(runs, view, entry)

    async def _cancel_run(self, runs, view, entry):
        if view["run_status"] in TERMINAL:
            return self._local_view(view) | {"host_cancel": "stopped"}
        if not view["run_id"]:
            return self._local_view(view) | {"host_cancel": "pending" if entry else "stopped"}
        if runs is None:
            return self._local_view(view) | {"host_cancel": "unconfirmed"}
        try:
            view["run_status"] = await self._status(runs, view)
            if view["run_status"] in TERMINAL:
                return view | {"host_cancel": "stopped"}
            if view["run_status"] not in ("pending", "running"):
                return view | {"host_cancel": "unconfirmed"}
            if entry and entry.cancelling:
                return view | {"host_cancel": "pending"}
            if entry:
                entry.cancelling = True
            try:
                async with asyncio.timeout(2):
                    await runs.cancel(thread_id=view["thread_id"], run_id=view["run_id"])
                if entry:
                    entry.cancel_sent = True
                return view | {"host_cancel": "requested"}
            finally:
                if entry:
                    entry.cancelling = False
        except Exception:
            return self._local_view(view) | {"host_cancel": "unconfirmed"}

    def _uploads(self, ctx):
        owner, _ = self.session(ctx)
        if self.service.uploads is None or ctx.settings.get("controlled_uploads") is not True:
            raise AgentRunError(403, "Controlled uploads disabled")
        return self.service.uploads, owner

    async def wait_for_checks(self, payload, ctx):
        """Only a pre-stop subscription can collect a result across polling timeouts."""
        _, owner = self._uploads(ctx)
        require(set(payload) == {"study_id", "request_id"})
        study = identifier(payload["study_id"])
        original = identifier(payload["request_id"])
        ref = {"study_id": study}
        view = await self.get_study(ref, ctx)
        if not self.service.claim_checks or ctx.settings.get("claim_checks") is not True:
            return view
        entry = self.service.active.get(view["thread_id"])
        if entry and entry.study == study:
            if not entry.check or not entry.ack or entry.cancelled:
                return view
            if entry.selection.owner != owner or entry.request_id != original:
                return view
            if entry.listener is None:
                if entry.stopped:
                    return view
                entry.listener = asyncio.Event()
            try:
                async with asyncio.timeout(WAIT_SECONDS):
                    await entry.listener.wait()
            except TimeoutError:
                return view
            view = await self.get_study(ref, ctx)
        if view.get("check_status") in ("completed", "partial"):
            live = self.service.take_live(study, owner, original)
            if live:
                view["live_checks"] = live
        return view

    async def _review(self, action, payload, ctx):
        _, owner = self._uploads(ctx)
        if not self.service.claim_checks or ctx.settings.get("claim_checks") is not True:
            raise AgentRunError(403, "Claim checks disabled")
        return await self.store.call(self.store.review, owner, action, payload)

    async def begin_practice(self, payload, ctx):
        return await self._review("begin", payload, ctx)

    async def get_check_candidates(self, payload, ctx):
        return await self._review("read", payload, ctx)

    async def resolve_operand(self, payload, ctx):
        return await self._review("resolve", payload, ctx)

    async def revoke_practice(self, payload, ctx):
        return await self._review("revoke", payload, ctx)

    async def begin_upload(self, payload, ctx):
        uploads, owner = self._uploads(ctx)
        return uploads.begin(owner, payload)

    async def append_upload_chunk(self, payload, ctx):
        uploads, owner = self._uploads(ctx)
        return uploads.append(owner, payload)

    async def seal_upload(self, payload, ctx):
        uploads, owner = self._uploads(ctx)
        return await uploads.seal(owner, payload)

    async def discard_upload(self, payload, ctx):
        uploads, owner = self._uploads(ctx)
        return uploads.discard(owner, payload)

    async def start_study(self, payload, ctx):
        owner, runs = self.session(ctx)
        if "upload_id" in payload or "upload_path" in payload:
            raise AgentRunError(422, "unverifiable_upload")
        question = payload.get("question")
        require(
            payload.get("opt_in") is True and isinstance(question, str) and question.strip() and len(question) <= 4000
        )
        check = False
        batch = batch_id = None
        if "batch_id" in payload:
            check = payload.get("claim_checks", False)
            require(
                type(check) is bool
                and set(payload) - {"claim_checks"} == {"request_id", "opt_in", "question", "batch_id"}
            )
            if check and (not self.service.claim_checks or ctx.settings.get("claim_checks") is not True):
                raise AgentRunError(403, "Claim checks disabled")
            uploads, _ = self._uploads(ctx)
            batch_id = identifier(payload["batch_id"])
            uploads.expire()
            batch = uploads.batches.get(batch_id)
            if batch and (batch.owner != owner or batch.state != "sealed"):
                batch = None
            # A completed retry can outlive the volatile batch.
            selected = batch.selected if batch else ()
        else:
            require(
                set(payload) == {"request_id", "opt_in", "question", "fixture_id", "selected"}
                and payload["fixture_id"] == FIXTURE
            )
            selected = payload["selected"]
            require(
                isinstance(selected, list)
                and 1 <= len(selected) <= len(PASSAGES)
                and all(isinstance(v, str) and v in PASSAGES for v in selected)
                and len(set(selected)) == len(selected)
            )
            selected = tuple(k for k in PASSAGES if k in selected)
        # Know our own ID even if cancellation races the executor's COMMIT.
        # A duplicate request belongs to the original action and must never be abandoned here.
        proposed = uuid4().hex
        request = identifier(payload["request_id"])
        if batch:
            # Claim the buffers before yielding to the single writer. Concurrent
            # retries can look up the study but cannot own or discard this batch.
            batch.state = "reserving"
        try:
            study, key = await self.store.call(
                self.store.reserve,
                proposed,
                owner,
                request,
                question,
                selected,
                batch_id,
                batch.digest if batch else None,
                check,
            )
        except (Exception, asyncio.CancelledError) as error:
            if batch:
                uploads.release(batch)
            if isinstance(error, asyncio.CancelledError):
                with suppress(Exception):
                    await self.store.call(self.store.finish, proposed, "unknown", "incomplete", {"admission_failed"})
            raise
        if key is None:
            return await self.get_study({"study_id": study}, ctx)

        entry = None
        receipts = []
        try:
            if batch:
                require(uploads.lookup(owner, batch_id) is batch and batch.state == "reserving")
                batch.state = "active"
            thread = await runs.create_thread()
            if batch:
                for source in batch.sources:
                    # An import can write bytes even if no usable receipt comes back.
                    if not await self.store.call(self.store.begin_import, study):
                        uploads.release(batch)
                        return await self.store.call(self.store.read, owner, study)
                    receipt = await runs.import_artifact(
                        thread_id=thread, filename=source.alias, content=bytes(source.raw)
                    )
                    source.bind(receipt)
                    receipts.append(receipt)
                require(len({s.path for s in batch.sources}) == len(receipts))
                selection = batch
                path = None
                hint = batch.prompt()
            else:
                receipt = await runs.import_artifact(thread_id=thread, filename="quarter.md", content=SOURCE)
                if (
                    receipt["sha256"] != SOURCE_DIGEST
                    or receipt["size"] != len(SOURCE)
                    or not receipt["path"]
                    or not isinstance(receipt["path"], str)
                ):
                    raise ValueError("Invalid import")
                path = receipt["path"]
                receipts = [receipt]
                selection = Selection(path, selected)
                hint = f"Synthetic quarterly sample: {path}\nSelected passages: {', '.join(selected)}."
            if not await self.store.call(self.store.prepare, study, thread, path, batch):
                if batch:
                    uploads.release(batch)
                    await self.store.call(self.store.finish, study, "unknown", "incomplete", {"admission_failed"})
                return await self.store.call(self.store.read, owner, study)
            if thread in self.service.active:
                raise AgentRunError(429, "Study capacity reached")
            entry = Admission(study, thread, key, runs, selection, check=check, request_id=request if check else None)
            self.service.active[thread] = entry
            current = await self.store.call(self.store.read, owner, study)
            if entry.cancelled or current["capture_status"] != "pending":
                self.service.remove(entry)
                return current
            prompt = f"{question}\n\n{hint}"
            if check:
                prompt += "\n\n" + INSTRUCTION
            run = await runs.start(
                thread_id=thread,
                input={"messages": [{"role": "user", "content": prompt}]},
                context={"subagent_enabled": False, "is_plan_mode": False},
                idempotency_key=key,
                artifact_imports=receipts,
            )
            if (
                run.thread_id != thread
                or not run.run_id
                or not await self.store.call(self.store.bind, study, thread, run.run_id)
            ):
                self.service.remove(entry)
                await self.store.call(self.store.finish, study, "unknown", "conflict", {"identity_conflict"})
            else:
                entry.ack = run.run_id
                self.service.wake.set()
        except (Exception, asyncio.CancelledError) as error:
            if entry:
                self.service.remove(entry)
            elif batch:
                uploads.release(batch)
            reason = "admission_unknown" if entry else "admission_failed"
            if isinstance(error, AgentRunError):
                reason = "over_budget" if error.status_code == 429 else "admission_failed"
            with suppress(Exception):
                await self.store.call(self.store.finish, study, "unknown", "incomplete", {reason})
            if isinstance(error, asyncio.CancelledError):
                raise
        view = await self.store.call(self.store.read, owner, study)
        if view.get("check_status") in ("completed", "partial"):
            return await self.get_study({"study_id": study}, ctx)
        if entry and entry.ack and (entry.cancelled or view["capture_status"] == "cancelled"):
            self.service.remove(entry)
            if not entry.cancel_sent:
                return await self._cancel_run(runs, view, entry)
        return view
