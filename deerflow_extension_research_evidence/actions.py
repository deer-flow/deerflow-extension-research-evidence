"""Session-only actions. The model has no registration or authorization tools."""

import asyncio
import re
from contextlib import suppress
from uuid import uuid4

from deerflow_extension_api import AgentRunError

from .selection import FIXTURE, PASSAGES, SOURCE, SOURCE_DIGEST, Selection
from .service import TERMINAL, Admission
from .store import unavailable


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", value):
        raise ValueError("Invalid identifier")
    return value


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
        entry = self.service.active.get(view["thread_id"])
        if entry and entry.study != view["study_id"]:
            entry = None
        if entry:
            entry.cancelled = True
            entry.discard()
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

    async def start_study(self, payload, ctx):
        owner, runs = self.session(ctx)
        if (
            set(payload) != {"request_id", "opt_in", "question", "fixture_id", "selected"}
            or payload["opt_in"] is not True
            or payload["fixture_id"] != FIXTURE
        ):
            raise ValueError("Select the B1 fixture and opt in")
        question = payload["question"]
        selected = payload["selected"]
        if (
            not isinstance(question, str)
            or not question.strip()
            or len(question) > 4000
            or not isinstance(selected, list)
            or not 1 <= len(selected) <= len(PASSAGES)
            or any(not isinstance(s, str) or s not in PASSAGES for s in selected)
            or len(set(selected)) != len(selected)
        ):
            raise ValueError("Invalid study")
        selected = tuple(k for k in PASSAGES if k in selected)
        # Know our own ID even if cancellation races the executor's COMMIT.
        # A duplicate request belongs to the original action and must never be abandoned here.
        proposed = uuid4().hex
        try:
            study, key = await self.store.call(
                self.store.reserve, proposed, owner, identifier(payload["request_id"]), question, selected
            )
        except asyncio.CancelledError:
            with suppress(Exception):
                await self.store.call(self.store.finish, proposed, "unknown", "incomplete", {"admission_failed"})
            raise
        if key is None:
            return await self.get_study({"study_id": study}, ctx)

        entry = None
        try:
            thread = await runs.create_thread()
            receipt = await runs.import_artifact(thread_id=thread, filename="quarter.md", content=SOURCE)
            if (
                receipt["sha256"] != SOURCE_DIGEST
                or receipt["size"] != len(SOURCE)
                or not receipt["path"]
                or not isinstance(receipt["path"], str)
            ):
                raise ValueError("Invalid import")
            path = receipt["path"]
            if not await self.store.call(self.store.prepare, study, thread, path):
                return await self.store.call(self.store.read, owner, study)
            if thread in self.service.active:
                raise AgentRunError(429, "Study capacity reached")
            entry = Admission(study, thread, key, runs, Selection(path, selected))
            self.service.active[thread] = entry
            current = await self.store.call(self.store.read, owner, study)
            if entry.cancelled or current["capture_status"] != "pending":
                self.service.remove(entry)
                return current
            prompt = f"{question}\n\nSynthetic quarterly sample: {path}\nSelected passages: {', '.join(selected)}."
            run = await runs.start(
                thread_id=thread,
                input={"messages": [{"role": "user", "content": prompt}]},
                context={"subagent_enabled": False, "is_plan_mode": False},
                idempotency_key=key,
                artifact_imports=[receipt],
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
            reason = "admission_unknown" if entry else "admission_failed"
            if isinstance(error, AgentRunError):
                reason = "over_budget" if error.status_code == 429 else "admission_failed"
            with suppress(Exception):
                await self.store.call(self.store.finish, study, "unknown", "incomplete", {reason})
            if isinstance(error, asyncio.CancelledError):
                raise
        view = await self.store.call(self.store.read, owner, study)
        if entry and entry.ack and (entry.cancelled or view["capture_status"] == "cancelled"):
            self.service.remove(entry)
            if not entry.cancel_sent:
                return await self._cancel_run(runs, view, entry)
        return view
