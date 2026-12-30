"""Exercise session actions, the real lead task, tool stack and private ledger."""

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from deerflow.config.app_config import get_app_config
from deerflow_extension_api import AgentRunError
from gateway import CONTEXT, OWNER, PROMPT, READER, ScriptedModel, call, login
from langchain_core.messages import AIMessage

from deerflow_extension_research_evidence import __file__ as installed
from deerflow_extension_research_evidence.selection import LINES

DB = Path("private/studies.sqlite3")
ACTIONS = "/api/plugins/research-evidence/actions/"
MODEL = "deerflow.agents.lead_agent.agent.create_chat_model"


def rows(query, *args):
    with sqlite3.connect(DB) as db:
        return db.execute(query, args).fetchall()


class Reader(ScriptedModel):
    calls: int = 0
    owner: str

    def _generate(self, messages, *args, **kwargs):
        if self.calls == 0:
            # The real admission receipt, determined independently of the observer.
            [(path,)] = rows("SELECT path FROM studies WHERE capture_status='pending' AND owner=?", self.owner)
            assert path in str(messages[-1].content)
            self.responses = [
                call("read_file", path=path, start_line=1, end_line=6),
                AIMessage(content="Done"),
            ]
        self.calls += 1
        return super()._generate(messages, *args, **kwargs)


def action(client, name, payload):
    response = client.post(ACTIONS + name, json=payload)
    assert response.is_success, (response.status_code, response.text)
    return response.json()


def wait_for(client, ref, *, interrupted=False):
    end = time.monotonic() + 20
    while time.monotonic() < end:
        view = action(client, "get_study", ref)
        if view["capture_status"] != "pending" and (not interrupted or view["run_status"] == "interrupted"):
            return view
        time.sleep(0.1)
    raise AssertionError(view)


def exercise(client, forced):
    payload = dict(
        request_id=uuid4().hex,
        opt_in=True,
        fixture_id="quarter-v1",
        question=os.environ["QUESTION_MARKER"],
        selected=["q1", "q2"],
    )
    assert client.post(ACTIONS + "start_study", json=payload).status_code in (401, 403)
    owner = login(client, OWNER, register=True)
    [plugin] = [
        p for p in client.get("/api/plugins").raise_for_status().json() if p["namespace"] == "research-evidence"
    ]
    assert plugin["model_tools"] == [] and len(plugin["backend_actions"]) == 5
    assert "start_study" in client.get(plugin["entry"]).raise_for_status().text
    assert client.get("/api/b0/head/unknown").status_code == 404
    for override in (dict(opt_in=False), dict(selected=[]), dict(owner_id=owner), dict(thread_id="bad")):
        assert client.post(ACTIONS + "start_study", json=payload | override).status_code == 422
    assert not rows("SELECT id FROM studies")
    # Force the real Gateway's lifecycle to beat the plugin acknowledgement.
    from app.gateway.extension_agent_runs import _BoundAgentRuns

    start = _BoundAgentRuns.start

    async def delayed(runs, **kwargs):
        run = await start(runs, **kwargs)
        await runs.wait(thread_id=run.thread_id, run_id=run.run_id, timeout=15)
        assert rows("SELECT task,acknowledged FROM studies") == [(run.run_id, 0)]
        assert not rows("SELECT * FROM fragments")
        return run

    model = Reader(responses=[], owner=owner)
    with patch(MODEL, return_value=model), patch.object(_BoundAgentRuns, "start", delayed if forced else start):
        accepted = action(client, "start_study", payload)
        ref = {"study_id": accepted["study_id"]}
        assert action(client, "start_study", payload)["study_id"] == ref["study_id"]
        assert client.post(ACTIONS + "start_study", json=payload | {"question": "changed"}).status_code == 409
        view = wait_for(client, ref)
    assert view["capture_status"] == ("partial" if forced else "complete"), view
    assert view["run_status"] == "success" and view["verification_status"] == "unverified"
    assert view["covered_count"] == (1 if forced else 2) and view["selected_count"] == 2
    assert ("truncated" in view["reason_codes"]) == forced
    assert model.calls == 2
    visible = json.loads(model.observed["read_file-id"])["content"]
    assert LINES[1] in visible and (LINES[3] in visible) != forced and LINES[5] in visible
    expected = [(LINES[1],)] if forced else [(LINES[1],), (LINES[3],)]
    assert rows("SELECT excerpt FROM fragments ORDER BY ordinal") == expected
    assert all(line not in json.dumps(view) for line in LINES)
    for file in DB.parent.iterdir():
        raw = file.read_bytes()
        assert LINES[5].encode() not in raw
        if forced:
            assert LINES[3].encode() not in raw
    [(message,)] = rows("SELECT message FROM observations")
    assert message and message != "read_file-id"
    [(task, incarnation)] = rows("SELECT task,incarnation FROM studies WHERE owner=?", owner)

    async def current():
        return await client.app.state.thread_store.get(view["thread_id"], user_id=owner)

    assert task and incarnation == client.portal.call(current)["incarnation"]
    if forced:
        return
    login(client, READER, register=True)
    assert not action(client, "list_studies", {})["items"]
    for name in ("get_study", "cancel_study", "delete_excerpts"):
        assert client.post(ACTIONS + name, json=ref).status_code == 404
    login(client, OWNER)
    # One ordinary short reply and one tool-using follow-up. No new studies.
    [(path,)] = rows("SELECT path FROM studies")

    class Counted(ScriptedModel):
        calls: int = 0

        def _generate(self, *args, **kwargs):
            self.calls += 1
            return super()._generate(*args, **kwargs)

    followup = call("read_file", path=path)
    followup.tool_calls[0]["id"] = "ordinary-read"
    for responses in [[AIMessage(content="Short")], [followup, AIMessage(content="Done")]]:
        plain = Counted(responses=responses)
        with patch(MODEL, return_value=plain):
            client.post(
                f"/api/threads/{view['thread_id']}/runs/stream",
                json={
                    "assistant_id": "lead_agent",
                    "input": PROMPT,
                    "context": CONTEXT,
                    "stream_mode": ["values"],
                },
            ).raise_for_status()
        assert plain.calls == len(responses)
        assert ("ordinary-read" in plain.observed) == (len(responses) > 1)
    assert rows("SELECT id FROM studies") == [(ref["study_id"],)]
    assert rows("SELECT excerpt FROM fragments ORDER BY ordinal") == expected
    Path("previous.json").write_text(json.dumps([ref, view, payload]))

    # Cancellation after a visible tool result must discard the staged text.
    started = Event()

    class WaitingReader(Reader):
        async def _agenerate(self, *args, **kwargs):
            if self.calls:
                started.set()
                await asyncio.Event().wait()
            return await super()._agenerate(*args, **kwargs)

    with patch(MODEL, return_value=WaitingReader(responses=[], owner=owner)):
        simultaneous = payload | {"request_id": uuid4().hex}
        active = action(client, "start_study", simultaneous)
        assert started.wait(15)
        other = {"study_id": active["study_id"]}
        # While the first lead is still running, a second user reuses the request ID.
        reader = login(client, READER)
        with patch(MODEL, return_value=Reader(responses=[], owner=reader)):
            second = action(client, "start_study", simultaneous | {"selected": ["q2"]})
            second_ref = {"study_id": second["study_id"]}
            assert second_ref != other and second["thread_id"] != active["thread_id"]
            assert wait_for(client, second_ref)["covered_count"] == 1
        assert rows("SELECT excerpt FROM fragments WHERE study=?", second["study_id"]) == [(LINES[3],)]
        assert [s["study_id"] for s in action(client, "list_studies", {})["items"]] == [second["study_id"]]
        assert client.post(ACTIONS + "cancel_study", json=other).status_code == 404
        assert action(client, "delete_excerpts", second_ref)["capture_status"] == "deleted"
        login(client, OWNER)
        assert action(client, "get_study", other)["run_status"] == "running"
        with patch.object(_BoundAgentRuns, "cancel", side_effect=AgentRunError(503, "unavailable")):
            cancelled = action(client, "cancel_study", other)
            assert cancelled["capture_status"] == "cancelled" and cancelled["host_cancel"] == "unconfirmed"
        assert action(client, "cancel_study", other)["host_cancel"] == "requested"
        stopped = wait_for(client, other, interrupted=True)
        assert stopped["covered_count"] == 0
    assert rows("SELECT excerpt FROM fragments ORDER BY ordinal") == expected
    with patch(
        MODEL,
        return_value=ScriptedModel(
            responses=[AIMessage(content="Partial", response_metadata={"finish_reason": "length"})]
        ),
    ):
        capped = action(client, "start_study", payload | {"request_id": uuid4().hex})
        finished = wait_for(client, {"study_id": capped["study_id"]})
        assert finished["run_status"] == "success" and finished["verification_status"] == "unverified"
        assert not finished["covered_count"] and "unclean_stop" in finished["reason_codes"]


def restart(client):
    login(client, OWNER)
    ref, view, payload = json.loads(Path("previous.json").read_text())
    assert action(client, "get_study", ref) == view
    assert action(client, "start_study", payload) == view
    thread = view["thread_id"]
    client.delete("/api/threads/" + thread).raise_for_status()
    client.post("/api/threads", json={"thread_id": thread}).raise_for_status()
    assert client.post(ACTIONS + "get_study", json=ref).status_code == 404
    assert len(rows("SELECT * FROM fragments")) == 2
    recent = action(client, "list_studies", {})["items"]
    [saved] = [item for item in recent if item["study_id"] == ref["study_id"]]
    assert set(saved) == {"study_id", "capture_status", "expires_at"}
    assert saved["capture_status"] == "complete"
    login(client, READER)
    assert client.post(ACTIONS + "delete_excerpts", json=ref).status_code == 404
    login(client, OWNER)
    deleted = action(client, "delete_excerpts", ref)
    assert deleted["capture_status"] == "deleted" and deleted["covered_count"] == 0
    assert not rows("SELECT * FROM fragments") and not rows("SELECT * FROM observations")
    assert LINES[1].encode() not in DB.read_bytes() and LINES[3].encode() not in DB.read_bytes()
    assert client.get("/api/threads/" + thread).is_success


if __name__ == "__main__":
    assert Path(installed).is_relative_to(sys.prefix)
    get_app_config().database.sqlite_dir = str(Path.cwd() / "db")
    from app.gateway.app import create_app
    from starlette.testclient import TestClient

    with TestClient(create_app()) as client:
        if sys.argv[1] == "restart":
            restart(client)
        else:
            exercise(client, sys.argv[1] == "forced")
