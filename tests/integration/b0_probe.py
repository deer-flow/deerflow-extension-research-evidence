"""Gateway contributions for synthetic B0 runs only. Excluded from the wheel."""

import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from uuid import uuid4

from deerflow.knowledge.contract import (
    KnowledgeCapabilities,
    KnowledgeSource,
    RetrievalHit,
    RetrievalResult,
)
from deerflow_extension_api import (
    AgentRunError,
    AgentRuns,
    AgentScope,
    MiddlewarePlacement,
    Placement,
    TaskInfo,
    extension,
    require_agent_runs,
    require_run_evidence_reader,
    resolve_principal,
    task_store_from_runtime,
)
from fastapi import APIRouter, HTTPException, Request
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.types import Command

router = APIRouter(prefix="/api/b0")
PROMPT = {"messages": [{"role": "user", "content": "Summarize the synthetic data."}]}
CONTEXT = {"thinking_enabled": False, "is_plan_mode": False, "subagent_enabled": False}


@dataclass
class Admission:
    user: str
    runs: AgentRuns
    key: str = field(default_factory=lambda: uuid4().hex)


@dataclass
class Observation:
    user: str
    info: TaskInfo
    incarnation: str | None = None
    raw: dict[str, ToolMessage] = field(default_factory=dict)
    visible: dict[str, ToolMessage] = field(default_factory=dict)
    stopped: TaskInfo | None = None
    events: list[str] = field(default_factory=lambda: ["start"])


class ToolObserver(AgentMiddleware):
    def __init__(self, placement):
        self.placement = placement

    @property
    def name(self):
        return f"B0_{self.placement.value}"

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        store = task_store_from_runtime(request.runtime)
        seen = store.get(Observation) if store else None
        if seen is None or seen.stopped is not None:
            return result
        context = request.runtime.context
        incarnation = context.get("thread_incarnation")
        if (
            not isinstance(incarnation, str)
            or not incarnation.strip()
            or seen.incarnation not in (None, incarnation)
            or store.get(TaskInfo) != seen.info
            or context.get("run_id") != seen.info.run_id
            or context.get("thread_id") != seen.info.thread_id
        ):
            return result
        # Lazy sandbox acquisition can wrap the first read in a Command.
        messages = result
        if isinstance(result, Command):
            messages = result.update.get("messages", []) if isinstance(result.update, dict) else []
        if isinstance(messages, ToolMessage):
            messages = [messages]
        if not isinstance(messages, (tuple, list)):
            return result
        for message in messages:
            if (
                isinstance(message, ToolMessage)
                and message.tool_call_id == request.tool_call["id"]
                and message.status == "success"
            ):
                seen.incarnation = incarnation
                target = seen.visible if self.placement == Placement.TOOL_VISIBLE else seen.raw
                target[message.tool_call_id] = message.model_copy(deep=True)
                seen.events.append(self.placement.value)
        return result


class Probe:
    """Single-worker test ledger. Thread ID only selects a candidate admission."""

    def __init__(self):
        self.pending: dict[str, Admission] = {}
        self.observed: dict[str, Observation] = {}
        self.skipped: dict[str, tuple[int, str]] = {}
        self.stops: dict[str, TaskInfo] = {}
        self.stop_events = defaultdict(asyncio.Event)

    async def wait_for_stop(self, run_id):
        # A terminal run status can become visible before the lifecycle observer runs.
        async with asyncio.timeout(10):
            await self.stop_events[run_id].wait()
        return self.stops[run_id]

    def contribute_middlewares(self, app_store, ctx):
        return [
            MiddlewarePlacement(ToolObserver(p), p, scope=AgentScope.LEAD)
            for p in (Placement.TOOL_RAW, Placement.TOOL_VISIBLE)
        ]

    async def on_task_start(self, app_store, task_store, info):
        admission = self.pending.get(info.thread_id)
        if admission is None or info.kind != "lead" or task_store.get(TaskInfo) != info:
            return
        # Ask the host to verify the executing run's user, plugin origin and
        # durable key before trusting a run ID supplied by a later acknowledgement.
        try:
            await admission.runs.validate_artifact_source(
                thread_id=info.thread_id, run_id=info.run_id, idempotency_key=admission.key
            )
        except AgentRunError as error:
            # This also checks sandbox capture support. Keep diagnostics local to the synthetic probe.
            self.skipped[info.run_id] = (error.status_code, str(error))
            return
        seen = Observation(admission.user, info)
        task_store.set(seen)
        self.observed[info.run_id] = seen

    async def on_task_stop(self, app_store, task_store, info, outcome):
        if info.kind != "lead":
            return
        self.stops[info.run_id] = info
        seen = task_store.get(Observation)
        if seen is not None:
            seen.stopped = info
            seen.events.append("stop")
        self.stop_events[info.run_id].set()


class SyntheticProvider:
    """A single document with an explicit, revocable provider-side ACL."""

    capabilities = KnowledgeCapabilities(operations={"search", "sources"})

    def __init__(self):
        self.allowed = set()
        self.source = KnowledgeSource(provider="synthetic", title="Quarter", excerpt="KB-" + uuid4().hex)
        self.document = uuid4().hex

    def read(self, user, document):
        if document != self.document or user not in self.allowed:
            raise PermissionError
        return self.source

    async def search(self, query):
        raise PermissionError

    async def search_scoped(self, query, *, context):
        source = self.read(context.user_id, self.document)
        return RetrievalResult(hits=[RetrievalHit(content=source.excerpt, source=source)])


provider = SyntheticProvider()
probe = Probe()


def principal_id(request):
    principal = resolve_principal(request)
    if not principal or principal.is_internal:
        raise HTTPException(403)
    return principal.user_id


@router.get("/documents/{document}")
async def view_document(document: str, request: Request):
    try:
        return provider.read(principal_id(request), document).excerpt
    except PermissionError:
        raise HTTPException(404) from None


@router.post("/upload/{thread}")
async def upload(thread: str, request: Request):
    principal_id(request)
    runs = require_agent_runs(request).for_plugin("research-evidence")
    try:
        return await runs.import_artifact(thread_id=thread, filename="source.md", content=await request.body())
    except AgentRunError as error:
        raise HTTPException(error.status_code) from None


@router.post("/research/{thread}")
async def research(thread: str, request: Request, receipt: dict, mismatched_key: bool = False):
    admission = Admission(principal_id(request), require_agent_runs(request).for_plugin("research-evidence"))
    if thread in probe.pending:
        raise HTTPException(409)
    probe.pending[thread] = admission
    try:
        run = await admission.runs.start(
            thread_id=thread,
            input=PROMPT,
            context=CONTEXT,
            idempotency_key=uuid4().hex if mismatched_key else admission.key,
            artifact_imports=[receipt],
        )
        # Delay acknowledgement until the lead stop callback. A bad receipt
        # is rejected before the host starts a lead task.
        end = await admission.runs.wait(thread_id=thread, run_id=run.run_id, timeout=30)
        if end.status in ("success", "interrupted"):
            await probe.wait_for_stop(run.run_id)
        if run.run_id in probe.observed:
            probe.observed[run.run_id].events.append("ack")
        return asdict(end)
    except AgentRunError as error:
        raise HTTPException(error.status_code) from None
    finally:
        probe.pending.pop(thread)


@router.get("/head/{thread}")
async def head(thread: str, request: Request):
    return await require_agent_runs(request).get_state(thread_id=thread)


@router.get("/journal/{thread}/{run}")
async def journal(thread: str, run: str, request: Request):
    reader = require_run_evidence_reader(request)
    scope = {"thread_id": thread, "run_id": run}
    status = await reader.get_run_status(**scope)
    if status is None:
        raise HTTPException(404)
    events = []
    after = None
    while True:
        page = await reader.list_run_events(**scope, after_seq=after, limit=3)
        events.extend(asdict(item) for item in page.items)
        if not page.has_more:
            return {"status": asdict(status), "events": events}
        if page.next_after_seq is None or (after is not None and page.next_after_seq <= after):
            raise RuntimeError("Run evidence cursor failed to advance")
        after = page.next_after_seq


@extension(api="0.2.16", name="b0-probe")
def install(registry, config):
    registry.task_lifecycle(probe)
    registry.middlewares(probe)
    registry.routers((router,))
    registry.knowledge_provider("synthetic", provider)
