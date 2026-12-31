"""Confirm a single, visible lead answer while its checkpoint is still current."""

import hashlib
from dataclasses import dataclass, field

MAX_REPORT = 128 * 1024
PAGE_SIZE = 2000
MAX_PAGES = 64
MAX_EVENTS = 2048


class Unconfirmed(ValueError):
    """Only fixed, non-content reasons may escape the reader."""


@dataclass(frozen=True)
class Report:
    checkpoint: str
    message: str
    seq: int
    digest: str
    text: str = field(repr=False)


def _visible(message):
    if not isinstance(message, dict):
        raise Unconfirmed("report_unconfirmed")
    kwargs = message.get("additional_kwargs", {})
    meta = message.get("response_metadata", {})
    text = message.get("content")
    if (
        message.get("type") not in (None, "ai")
        or not isinstance(text, str)
        or not text.strip()
        or not isinstance(message.get("id"), str)
        or not message["id"].strip()
        or len(message["id"]) > 256
        or message.get("tool_calls")
        or message.get("invalid_tool_calls")
        or kwargs.get("tool_calls")
        or kwargs.get("hide_from_ui")
        or "model_length_termination" in kwargs
        or meta.get("finish_reason") in ("length", "max_tokens", "content_filter")
        or meta.get("stop_reason") == "max_tokens"
    ):
        raise Unconfirmed("report_unconfirmed")
    if len(text) > MAX_REPORT or len(text.encode()) > MAX_REPORT:
        raise Unconfirmed("over_budget")
    return message["id"], text


def checkpoint(state):
    messages = state.get("values", {}).get("messages")
    if (
        state.get("next") != []
        or state.get("interrupts")
        or not state.get("checkpoint_id")
        or not messages
        or messages[-1].get("type") != "ai"
    ):
        raise Unconfirmed("report_unconfirmed")
    identity, text = _visible(messages[-1])
    return state["checkpoint_id"], identity, hashlib.sha256(text.encode()).hexdigest()


def confirm(state, message, seq):
    identity, text = _visible(message)
    cp, msg, digest = checkpoint(state)
    if (msg, digest) != (identity, hashlib.sha256(text.encode()).hexdigest()):
        raise Unconfirmed("report_changed")
    return Report(cp, identity, seq, digest, text)


async def read_report(reader, runs, thread, run, state):
    # The runtime reader has service authority. Always authorize first and use
    # only the server-bound admission identifiers. Never take a client cursor.
    if reader is None:
        raise Unconfirmed("journal_unavailable")
    scope = {"thread_id": thread, "run_id": run}
    for inspect in (runs.get, reader.get_run_status):
        status = await inspect(**scope)
        if (
            not status
            or (status.thread_id, status.run_id) != (thread, run)
            or status.status != "success"
            or status.stop_reason is not None
        ):
            raise Unconfirmed("report_unconfirmed")
    after = None
    answer = None
    remaining = MAX_EVENTS
    for _ in range(MAX_PAGES):
        limit = min(PAGE_SIZE, remaining)
        page = await reader.list_run_events(**scope, after_seq=after, limit=limit)
        remaining -= len(page.items)
        if len(page.items) > limit or (page.has_more and not remaining):
            raise Unconfirmed("over_budget")
        for event in page.items:
            if (event.thread_id, event.run_id) != (thread, run) or event.seq <= (after if after is not None else -1):
                raise Unconfirmed("journal_gap")
            after = event.seq
            if event.event_type == "llm.ai.response":
                answer = event
        if not page.has_more:
            if answer is None:
                raise Unconfirmed("report_unconfirmed")
            return confirm(state, answer.content, answer.seq)
        if not page.items or page.next_after_seq != after:
            raise Unconfirmed("journal_gap")
    raise Unconfirmed("over_budget")
