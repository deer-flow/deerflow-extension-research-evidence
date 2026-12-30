"""Session-only actions. The model has no registration or authorization tools."""

import asyncio
import re
from contextlib import suppress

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

    def session(self, ctx):
        if (
            ctx.interaction != "session"
            or not ctx.principal.user_id
            or ctx.principal.is_internal
            or ctx.settings.get("enabled") is not True
            or ctx.agent_runs is None
        ):
            raise AgentRunError(403, "An authenticated session is required")
        if not self.service.ready:
            raise AgentRunError(503, "Study service unavailable")
        return ctx.principal.user_id, ctx.agent_runs

    async def _lookup(self, payload, ctx):
        owner, runs = self.session(ctx)
        if set(payload) != {"study_id"}:
            raise ValueError("Expected study_id")
        study = identifier(payload["study_id"])
        view = await self.store.call(self.store.read, owner, study)
        if view["run_id"]:
            try:
                run = await runs.get(thread_id=view["thread_id"], run_id=view["run_id"])
            except AgentRunError:
                raise unavailable() from None
            if (run.run_id, run.thread_id) != (view["run_id"], view["thread_id"]):
                raise unavailable()
            view["run_status"] = run.status
        return owner, runs, view

    async def get_study(self, payload, ctx):
        return (await self._lookup(payload, ctx))[2]

    async def cancel_study(self, payload, ctx):
        owner, runs, view = await self._lookup(payload, ctx)
        entry = self.service.active.get(view["thread_id"])
        if entry and entry.study != view["study_id"]:
            entry = None
        if entry:
            entry.cancelled = True
            entry.discard()
        await self.store.call(self.store.cancel, owner, view["study_id"])
        if view["run_id"] and view["run_status"] not in TERMINAL and view["capture_status"] != "cancelled":
            await self._cancel_run(runs, view, entry)
        else:
            view["host_cancel"] = "stopped" if view["run_status"] in TERMINAL else "pending"
        view.update(capture_status="cancelled", covered_count=0, reason_codes=["cancelled"])
        return view

    @staticmethod
    async def _cancel_run(runs, view, entry):
        if entry:
            if entry.cancel_sent:
                view["host_cancel"] = "pending"
                return
            entry.cancel_sent = True
        try:
            await runs.cancel(thread_id=view["thread_id"], run_id=view["run_id"])
            view["host_cancel"] = "requested"
        except Exception:
            view["host_cancel"] = "unconfirmed"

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
        study, key = await self.store.call(
            self.store.reserve, owner, identifier(payload["request_id"]), question, selected
        )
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
        if entry and entry.ack and entry.cancelled:
            await self._cancel_run(runs, view, entry)
        return view
