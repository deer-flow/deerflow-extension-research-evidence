"""Bounded, per-lead staging. No persistence or tool retries on this path."""

import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from threading import Lock

from deerflow_extension_api import TaskInfo, task_store_from_runtime
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import RemoveMessage, ToolMessage, convert_to_messages
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from .positions import MAX_EXCERPT, MAX_SCAN, MAX_TARGETS, Match, Window, match_read
from .selection import Selection
from .sources import Batch

MAX_FRAGMENTS = MAX_TARGETS
MAX_FRAGMENT_BYTES = MAX_EXCERPT
MAX_BYTES = 64 * 1024
MAX_OBSERVATIONS = 64


def tool_messages(result):
    """Reduce local ordered writes without assigning IDs or mutating the graph."""
    if isinstance(result, ToolMessage):
        return [result]
    if not isinstance(result, Command) or result.update is None:
        return []
    updates = result.update
    if isinstance(updates, Mapping):
        updates = updates.items()
    elif not isinstance(updates, tuple):
        raise ValueError("Unsupported update")
    if len(updates) > MAX_OBSERVATIONS:
        raise OverflowError
    messages = {}
    count = 0
    for channel, value in updates:
        if channel != "messages":
            continue
        values = value if isinstance(value, (tuple, list)) else [value]
        count += len(values)
        if count > MAX_OBSERVATIONS:
            raise OverflowError
        for item in values:
            if isinstance(item, dict):
                item = convert_to_messages([dict(item)])[0]
            if isinstance(item, RemoveMessage):
                if item.id == REMOVE_ALL_MESSAGES:
                    messages.clear()
                else:
                    messages.pop(item.id, None)
            else:
                # A later non-tool write can replace an earlier tool message.
                messages[item.id or object()] = item
    return [msg for msg in messages.values() if isinstance(msg, ToolMessage)]


@dataclass(frozen=True)
class Read:
    source_id: str
    call: str
    window: Window
    marked: bool
    result: Match


@dataclass(frozen=True)
class Observation:
    digest: str
    excerpts: tuple[tuple[str, str], ...]
    transforms: tuple[str, ...]
    transform_digest: str
    read: Read | None = None


def visible_result(msg, selection, window):
    parts = msg.content if isinstance(msg.content, list) else [msg.content]
    if len(parts) > MAX_OBSERVATIONS:
        raise OverflowError
    blocks = []
    size = 0
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "text":
            part = part.get("text")
        if not isinstance(part, str):
            raise ValueError("Unsupported content")
        if len(part) > MAX_SCAN:
            raise OverflowError
        size += len(part.encode())
        if size > MAX_SCAN:
            raise OverflowError
        blocks.append(part)
    trail = msg.additional_kwargs.get("deerflow_tool_transforms", [])
    if not isinstance(trail, list) or len(trail) > MAX_OBSERVATIONS:
        raise ValueError("Unsupported transforms")
    # Bound metadata work too. Preserve the full ordered trail only as a replay fingerprint.
    for transform in trail:
        if not isinstance(transform, dict) or len(transform) > 16:
            raise ValueError("Unsupported transform")
        for key, value in transform.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("Unsupported transform field")
            size += len(key) + len(value)
            if size > MAX_SCAN:
                raise OverflowError
    transforms = tuple(t["kind"] for t in trail if t["kind"] in ("truncated", "externalized"))
    digest = hashlib.sha256(json.dumps(blocks, ensure_ascii=False).encode()).hexdigest()
    transform_digest = hashlib.sha256(json.dumps(trail, sort_keys=True).encode()).hexdigest()
    if isinstance(selection, Batch):
        source, bounds = window
        mark = msg.additional_kwargs.get("deerflow_read_mark")
        result = match_read(source, bounds, blocks, trail, mark)
        read = Read(source.id, msg.tool_call_id, bounds, mark is not None, result)
        return Observation(
            digest, tuple((key, text) for key, text, _, _ in result.passages), transforms, transform_digest, read
        )
    return Observation(digest, selection.excerpts(blocks, window, bool(transforms)), transforms, transform_digest)


@dataclass
class Capture:
    """One task's bounded, keyed queue. Seal before passing it to the writer."""

    info: TaskInfo
    selection: Selection | Batch
    deadline: float
    incarnation: str | None = None
    pending: dict[str, Observation] = field(default_factory=dict)
    conflicts: set[str] = field(default_factory=set)
    quarantined: set[str] = field(default_factory=set)
    reasons: set[str] = field(default_factory=set)
    closed: bool = False
    lock: Lock = field(default_factory=Lock, repr=False)

    def seal(self, *, discard=False):
        with self.lock:
            self.closed = True
            if discard:
                self.pending = {}

    def observe(self, request, result, store):
        with self.lock:
            if self.closed:
                return
            try:
                self._observe(request, result, store)
            except OverflowError:
                self.reasons.add("over_budget")
            except Exception:
                self.reasons.add("parse_error")

    def _observe(self, request, result, store):
        if time.monotonic() >= self.deadline:
            self.pending.clear()
            self.reasons.add("over_budget")
            self.closed = True
            return
        context = request.runtime.context
        incarnation = context.get("thread_incarnation")
        if (
            store.scope_id != self.info.task_id
            or store.get(TaskInfo) != self.info
            or context.get("thread_id") != self.info.thread_id
            or context.get("run_id") != self.info.run_id
            or not isinstance(incarnation, str)
            or not incarnation.strip()
            or self.incarnation not in (None, incarnation)
        ):
            self.reasons.add("identity_gap")
            self.pending.clear()
            self.closed = True
            return
        if request.tool_call.get("name") != "read_file":
            return
        args = request.tool_call.get("args")
        path = args.get("path") if isinstance(args, dict) else None
        batch = isinstance(self.selection, Batch)
        selected = self.selection.find(path) if batch else path == self.selection.path
        window = self.selection.window(request) if selected else None
        call_id = request.tool_call.get("id")
        if not window or not isinstance(call_id, str) or not call_id or len(call_id) > 256:
            if selected or not isinstance(path, str):
                self.reasons.add("scope_mismatch")
            if batch:
                for msg in tool_messages(result):
                    if msg.id in self.pending:
                        self._reject(msg.id, "scope_mismatch")
            return
        for msg in tool_messages(result):
            if msg.tool_call_id != call_id or msg.name not in (None, "read_file"):
                if batch and msg.id in self.pending:
                    self._reject(msg.id, "scope_mismatch")
                continue
            try:
                self._observe_message(msg, incarnation, window)
            except OverflowError:
                self._reject(msg.id, "over_budget")
            except Exception:
                self._reject(msg.id, "parse_error")

    def _observe_message(self, msg, incarnation, window):
        status = msg.additional_kwargs.get("deerflow_tool_meta", {}).get("status")
        if msg.status != "success" or status == "error":
            self._reject(msg.id, "tool_error")
            return
        if isinstance(self.selection, Batch):
            source, bounds = window
            if bounds is None and status != "success":
                self._reject(msg.id, "scope_mismatch")
                return
            mark = msg.additional_kwargs.get("deerflow_read_mark")
            # Even an unreadably large result can supply evidence of a revision conflict.
            if isinstance(mark, dict) and (
                "path" in mark and mark["path"] != source.path or "hash" in mark and mark["hash"] != source.digest
            ):
                self.incarnation = incarnation
                self._quarantine(source.id, msg.id)
                return
            if bounds is None:
                self._reject(msg.id, "scope_mismatch")
                return
        if status != "success":
            self._reject(msg.id, "partial_result" if status == "partial_success" else "unknown_status")
            return
        self.incarnation = incarnation
        if not msg.id or not msg.id.strip() or len(msg.id) > 256:
            self.reasons.add("missing_result_identity")
            return
        self.enqueue(msg.id, visible_result(msg, self.selection, window))

    def _reject(self, identity, reason):
        # An unreadable replay cannot establish that the earlier observation still applies.
        self.reasons.add(reason)
        if isinstance(identity, str) and self.pending.pop(identity, None) is not None:
            self.conflicts.add(identity)
            self.reasons.add("identity_conflict")

    def _quarantine(self, source_id, identity):
        self.quarantined.add(source_id)
        self.reasons.add("revision_conflict")
        for key, item in tuple(self.pending.items()):
            if item.read.source_id == source_id:
                self.pending.pop(key)
                self.conflicts.add(key)
        if identity in self.pending:
            self._reject(identity, "identity_conflict")

    def enqueue(self, identity, observed):
        if observed.read:
            read = observed.read
            if read.result.reason == "revision_conflict":
                self._quarantine(read.source_id, identity)
                return
            if read.source_id in self.quarantined:
                if identity in self.pending:
                    self._reject(identity, "identity_conflict")
                return
        if identity in self.conflicts:
            return
        old = self.pending.get(identity)
        if old is not None:
            if old != observed:
                self._reject(identity, "identity_conflict")
            return
        if len(self.pending) + len(self.conflicts) >= MAX_OBSERVATIONS:
            raise OverflowError
        if observed.transforms:
            self.reasons.add("truncated")
        if not observed.excerpts:
            self.reasons.add("no_match")
        if observed.read:
            if observed.read.result.reason:
                self.reasons.add(observed.read.result.reason)
            # Multiple observations can support a single retained quote.
            unique = {k: t for item in self.pending.values() for k, t in item.excerpts}
            for k, text in observed.excerpts:
                if unique.setdefault(k, text) != text:
                    raise ValueError("Conflicting visible target")
            passages = tuple((k, unique[k], start, end) for k, _, start, end in read.result.passages)
            observed = replace(
                observed,
                excerpts=tuple((k, unique[k]) for k, _ in observed.excerpts),
                read=replace(read, result=replace(read.result, passages=passages)),
            )
            sizes = [len(t.encode()) for t in unique.values()]
        else:
            sizes = [len(t.encode()) for _, t in observed.excerpts]
            sizes.extend(len(t.encode()) for item in self.pending.values() for _, t in item.excerpts)
        if len(sizes) > MAX_FRAGMENTS or sum(sizes) > MAX_BYTES or max(sizes, default=0) > MAX_FRAGMENT_BYTES:
            raise OverflowError
        self.pending[identity] = observed


class VisibleObserver(AgentMiddleware):
    @property
    def name(self):
        return "ResearchEvidenceVisible"

    @staticmethod
    def observe(request, result):
        capture = None
        try:
            store = task_store_from_runtime(request.runtime)
            capture = store.get(Capture) if store is not None else None
            if capture is not None:
                capture.observe(request, result, store)
        except Exception:
            # A broken runtime bridge must never cause a second invocation.
            if isinstance(capture, Capture):
                with capture.lock:
                    capture.reasons.add("collector_error")

    def wrap_tool_call(self, request, handler):
        result = handler(request)
        self.observe(request, result)
        return result

    async def awrap_tool_call(self, request, handler):
        result = await handler(request)
        self.observe(request, result)
        return result
