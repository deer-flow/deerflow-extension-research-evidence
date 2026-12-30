"""Run each phase in a fresh interpreter with the same temporary SQLite home."""

import asyncio
import hashlib
import json
import os
import sys
from importlib.metadata import distribution
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from b0_probe import CONTEXT, PROMPT, probe, provider
from deerflow.config.app_config import get_app_config
from deerflow.knowledge.sources import sources_from_messages
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from starlette.testclient import TestClient

OWNER = "owner@example.org"
READER = "reader@example.org"
PASSWORD = "b0-offline-only-example-123"
OUTPUT = "/mnt/user-data/outputs/summary.md"
VISIBLE, HIDDEN, OUTSIDE, ATTACHED, REPORT = (uuid4().hex for _ in range(5))
SOURCE = f"{OUTSIDE}\n{VISIBLE}\n{'a' * 1600}{HIDDEN}{'b' * 1600}\nend\n".encode()
MARKDOWN = "# Report\n" + REPORT


class ScriptedModel(FakeMessagesListChatModel):
    """Keep real lead tool dispatch and inspect messages at the model boundary."""

    observed: dict[str, str] = {}

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        for msg in messages:
            if isinstance(msg, ToolMessage):
                self.observed[msg.tool_call_id] = msg.content
        return super()._generate(messages, *args, **kwargs)


def call(name, **args):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": name + "-id"}])


def logout(client):
    client.cookies.clear()
    client.headers.pop("X-CSRF-Token", None)


def login(client, email, *, register=False):
    logout(client)
    if register:
        response = client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD})
    else:
        response = client.post("/api/v1/auth/login/local", data={"username": email, "password": PASSWORD})
    assert response.is_success, response.text
    client.headers["X-CSRF-Token"] = client.cookies["csrf_token"]
    return client.get("/api/v1/auth/me").raise_for_status().json()["id"]


def journal(client, thread, run):
    data = client.get(f"/api/b0/journal/{thread}/{run}").raise_for_status().json()
    assert data["status"]["thread_id"] == thread and data["status"]["run_id"] == run
    events = data["events"]
    assert events and all(e["run_id"] == run and e["thread_id"] == thread for e in events)
    seq = [e["seq"] for e in events]
    assert seq == sorted(set(seq))
    return data


def candidate(data):
    """Only the plain Markdown, single-final-answer path in this fixture."""
    if data["status"]["status"] != "success":
        return None
    replies = [e for e in data["events"] if e["event_type"] == "llm.ai.response"]
    if not replies:
        return None
    last = replies[-1]
    message = last["content"]
    if message.get("tool_calls") or message.get("additional_kwargs", {}).get("hide_from_ui"):
        return None
    text = message["content"]
    if not isinstance(text, str) or not text.strip():
        return None
    return {
        "run": last["run_id"],
        "seq": last["seq"],
        "message": message["id"],
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


def confirm(data, state):
    """Require the matching current checkpoint before recording a revision."""
    ref = candidate(data)
    if not ref or state["next"] or not state["checkpoint_id"]:
        return None
    last = state["values"]["messages"][-1]
    if last["type"] != "ai" or last["id"] != ref["message"]:
        return None
    if hashlib.sha256(last["content"].encode()).hexdigest() != ref["sha256"]:
        return None
    return {"checkpoint": state["checkpoint_id"], "revision": ref}


def head(client, thread):
    return client.get("/api/b0/head/" + thread).raise_for_status().json()


def research(client, model, user, thread):
    provider.allowed.add(user)
    receipt = client.post("/api/b0/upload/" + thread, content=SOURCE).raise_for_status().json()
    assert receipt["sha256"] == hashlib.sha256(SOURCE).hexdigest()
    assert receipt["size"] == len(SOURCE)
    model.responses = [
        call("read_file", path=receipt["path"], start_line=2, end_line=4),
        call("knowledge_search", query="quarter"),
        call("write_file", path=OUTPUT, content=ATTACHED),
        call("present_files", filepaths=[OUTPUT]),
        AIMessage(content=MARKDOWN),
    ]
    endpoint = "/api/b0/research/" + thread
    bad = client.post(endpoint, json={**receipt, "sha256": "0" * 64})
    rejected = bad.raise_for_status().json()
    assert rejected["status"] == "error" and rejected["run_id"] not in probe.observed
    assert not model.observed and not probe.observed and model.i == 0
    assert not probe.pending
    run = client.post(endpoint, json=receipt).raise_for_status().json()
    assert run["status"] == "success", run
    seen = probe.observed[run["run_id"]]

    # Test oracle only. Extension callbacks do not have this host store API.
    async def current_thread():
        return await client.app.state.thread_store.get(thread, user_id=user)

    assert seen.user == user and seen.incarnation
    assert client.portal.call(current_thread)["incarnation"] == seen.incarnation
    assert seen.info.task_id == seen.info.run_id == run["run_id"]
    assert seen.info.thread_id == thread and seen.info.kind == "lead"
    assert seen.stopped == seen.info and seen.stopped.stop is not None
    assert seen.stopped.stop.persisted and seen.stopped.stop.status == "success"
    assert seen.events[0] == "start" and seen.events[-2:] == ["stop", "ack"]
    assert not probe.pending
    assert "tool_visible" in seen.events
    raw = seen.raw["read_file-id"].content
    visible = seen.visible["read_file-id"].content
    assert OUTSIDE not in raw and HIDDEN in raw and VISIBLE in raw
    assert len(visible) < len(raw)
    assert HIDDEN not in visible and VISIBLE in visible and OUTSIDE not in visible
    assert visible == json.loads(model.observed["read_file-id"])["content"]
    message = seen.visible["knowledge_search-id"]
    assert sources_from_messages([message]) == [provider.source]
    assert provider.document not in json.dumps(message.artifact)
    assert not sources_from_messages([message.model_copy(update={"content": "omitted"})])
    assert provider.source.excerpt in model.observed["knowledge_search-id"]
    assert "present_files-id" in seen.visible
    return run["run_id"], seen.incarnation, receipt


def check_document(client, user):
    url = "/api/b0/documents/" + provider.document
    assert client.get(url).raise_for_status().json() == provider.source.excerpt
    assert client.get("/api/b0/documents/" + provider.source.id).status_code == 404
    provider.allowed.remove(user)
    assert client.get(url).status_code == 404


def normal_turn(client, model, thread, responses, **options):
    model.responses = responses
    model.i = 0
    body = {"assistant_id": "lead_agent", "input": PROMPT, "context": CONTEXT, "stream_mode": ["values"]}
    response = client.post(f"/api/threads/{thread}/runs/stream", json={**body, **options}).raise_for_status()
    run = response.headers["content-location"].rstrip("/").split("/")[-1]
    assert run in probe.stops and run not in probe.observed
    return run


def check_share(client, thread, run, share, upload_name):
    public = "/api/shares/" + share["token"]
    logout(client)
    assert client.get(f"/api/b0/journal/{thread}/{run}").status_code in (401, 403)
    snapshot = client.get(public).raise_for_status()
    tools = {m["name"]: m["content"] for m in snapshot.json()["messages"] if m["type"] == "tool"}
    # Characterize the pinned host. These markers block a private pilot.
    assert HIDDEN in tools["read_file"] and VISIBLE in tools["read_file"], (
        "The pinned host currently shares pre-budget file content. Re-evaluate B5 if this changes."
    )
    assert provider.source.excerpt in tools["knowledge_search"]
    assert OUTSIDE not in snapshot.text and "knowledge_sources_version" not in snapshot.text
    assert client.get(public + "/artifacts/summary.md").raise_for_status().text == ATTACHED
    assert [item["path"] for item in snapshot.json()["artifacts"]] == ["summary.md"]

    assert client.get(f"{public}/artifacts/{upload_name}").status_code == 404
    login(client, READER, register=True)
    assert client.get("/api/b0/documents/" + provider.document).status_code == 404
    assert client.get(f"/api/threads/{thread}/state").status_code in (403, 404)
    assert client.get(f"/api/b0/journal/{thread}/{run}").status_code in (403, 404)
    fork = client.post(public + "/fork", json={"request_id": str(uuid4())}).raise_for_status().json()["thread_id"]
    copied = client.get(f"/api/threads/{fork}/state").raise_for_status().json()["values"]
    text = [m["content"] for m in copied["messages"] if m["type"] == "ai"]
    assert any(HIDDEN in s and VISIBLE in s for s in text)
    assert any(provider.source.excerpt in s for s in text)
    assert MARKDOWN in text and all(OUTSIDE not in s for s in text)
    assert OUTPUT in copied["artifacts"]
    login(client, OWNER)
    client.delete(f"/api/threads/{thread}/shares/{share['share_id']}").raise_for_status()
    login(client, READER)
    assert client.get(public).status_code == 404
    assert client.get(public + "/artifacts/summary.md").status_code == 404
    retained = client.get(f"/api/threads/{fork}/state").raise_for_status().text
    assert HIDDEN in retained and provider.source.excerpt in retained
    copied_file = client.get(f"/api/threads/{fork}/artifacts{OUTPUT}")
    assert copied_file.raise_for_status().text == ATTACHED


def check_interrupt(client):
    # Cancel only after the model starts. No timing assumptions or live model.
    started = Event()

    class WaitingModel(ScriptedModel):
        async def _agenerate(self, *args, **kwargs):
            started.set()
            await asyncio.Event().wait()

    thread = str(uuid4())
    client.post("/api/threads", json={"thread_id": thread}).raise_for_status()
    path = f"/api/threads/{thread}/runs"
    with patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=WaitingModel(responses=[])):
        run = client.post(path, json={"input": PROMPT, "context": CONTEXT}).raise_for_status().json()["run_id"]
        assert started.wait(15)
        client.post(f"{path}/{run}/cancel?wait=true&action=interrupt").raise_for_status()
    data = journal(client, thread, run)
    assert data["status"]["status"] == "interrupted"
    assert probe.stops[run].stop.status == "interrupted"
    assert candidate(data) is None


def exercise(client, model):
    thread = str(uuid4())
    assert client.post("/api/b0/research/" + thread, json={}).status_code in (401, 403)
    user = login(client, OWNER, register=True)
    client.post("/api/threads", json={"thread_id": thread}).raise_for_status()
    run, incarnation, receipt = research(client, model, user, thread)
    data = journal(client, thread, run)
    state = head(client, thread)
    assert state["values"]["messages"][-1]["content"] == MARKDOWN
    confirmed = confirm(data, state)
    assert confirmed
    # The journal can contain the pre-budget bytes, unlike TOOL_VISIBLE.
    tools = [e["content"] for e in data["events"] if e["event_type"] == "llm.tool.result"]
    assert any(m.get("name") == "read_file" and HIDDEN in m["content"] for m in tools)
    check_document(client, user)
    share = client.post(f"/api/threads/{thread}/shares", json={}).raise_for_status().json()

    # A pending admission alone cannot authorize a different keyed run.
    model.responses = [AIMessage(content="Unrelated")]
    mismatch = client.post(f"/api/b0/research/{thread}?mismatched_key=true", json=receipt).raise_for_status().json()
    assert mismatch["status"] == "success"
    assert mismatch["run_id"] in probe.stops and mismatch["run_id"] not in probe.observed
    later = normal_turn(
        client, model, thread, [call("read_file", path=receipt["path"]), AIMessage(content="Later answer")]
    )
    current = head(client, thread)
    assert current["values"]["messages"][-1]["content"] == "Later answer"
    assert confirm(journal(client, thread, later), current)
    assert confirm(data, current) is None
    assert candidate(journal(client, thread, run)) == confirmed["revision"]

    # A static graph breakpoint can persist success even with work pending.
    paused = normal_turn(client, model, thread, [AIMessage(content="Unfinished draft")], interrupt_after=["model"])
    draft = journal(client, thread, paused)
    partial = head(client, thread)
    assert partial["next"] and partial["values"]["messages"][-1]["content"] == "Unfinished draft"
    assert candidate(draft) and probe.stops[paused].stop.status == "success"
    assert probe.stops[paused].stop.persisted
    assert confirm(draft, partial) is None
    check_interrupt(client)
    assert set(probe.observed) == {run}
    check_share(client, thread, run, share, receipt["filename"])
    return dict(thread=thread, run=run, incarnation=incarnation, confirmed=confirmed, paused=paused)


def restart(client, model, previous):
    user = login(client, OWNER)
    thread, run = previous["thread"], previous["run"]
    assert not probe.observed
    assert candidate(journal(client, thread, run)) == previous["confirmed"]["revision"]
    state = head(client, thread)
    assert state["next"] and state["checkpoint_id"] != previous["confirmed"]["checkpoint"]
    assert confirm(journal(client, thread, previous["paused"]), state) is None
    client.delete("/api/threads/" + thread).raise_for_status()
    client.post("/api/threads", json={"thread_id": thread}).raise_for_status()
    assert client.get(f"/api/b0/journal/{thread}/{run}").status_code == 404
    fresh, incarnation, _ = research(client, model, user, thread)
    assert fresh != run and incarnation != previous["incarnation"]
    assert set(probe.observed) == {fresh}
    assert confirm(journal(client, thread, fresh), head(client, thread))


def main():
    home = Path(os.environ["DEER_FLOW_HOME"])
    assert home == Path.cwd()
    dist = distribution("deerflow-extension-research-evidence")
    (entry,) = dist.entry_points.select(group="deerflow.extensions", name="research-evidence")
    installer = entry.load()
    assert Path(sys.modules[installer.__module__].__file__).is_relative_to(sys.prefix)
    assert all("b0_probe" not in str(f) and not str(f).startswith("tests/") for f in dist.files)
    assert Path(__file__).resolve().parents[2] not in map(Path, sys.path)
    get_app_config().database.sqlite_dir = str(home / "db")
    from app.gateway.app import create_app

    model = ScriptedModel(responses=[])
    state = home / "previous.json"
    with (
        patch("deerflow.agents.lead_agent.agent.create_chat_model", return_value=model),
        TestClient(create_app()) as client,
    ):
        if sys.argv[1] == "restart":
            restart(client, model, json.loads(state.read_text()))
        else:
            assert sys.argv[1] == "capture" and not state.exists()
            state.write_text(json.dumps(exercise(client, model)))


if __name__ == "__main__":
    main()
