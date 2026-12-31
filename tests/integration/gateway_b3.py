"""Real logged-in Gateway, with only the model scripted. Never load B0 probes here."""

import asyncio
import json
import os
import time
from unittest.mock import patch

from gateway import CONTEXT, ScriptedModel
from gateway_b1 import MODEL, action, rows
from langchain_core.messages import AIMessage


def check_short_answer(client):
    class ShortAnswer(ScriptedModel):
        calls: int = 0

        def _generate(self, *args, **kwargs):
            self.calls += 1
            return super()._generate(*args, **kwargs)

    thread = client.post("/api/threads", json={}).raise_for_status().json()["thread_id"]
    model = ShortAnswer(responses=[AIMessage(content="4")])
    with patch(MODEL, return_value=model):
        client.post(
            f"/api/threads/{thread}/runs/stream",
            json={
                "assistant_id": "lead_agent",
                "input": {"messages": [{"role": "user", "content": "What is 2 + 2?"}]},
                "context": CONTEXT,
                "stream_mode": ["values"],
            },
        ).raise_for_status()
    assert model.calls == 1 and not model.observed
    assert not rows("SELECT id FROM studies") and not rows("SELECT * FROM check_jobs")


def check_claims(client, owner, plugin, reader, transfer, weekly, row):
    assert plugin["settings"]["claim_checks"]
    check_short_answer(client)

    class ForegroundReader(reader):
        async def _agenerate(self, *args, **kwargs):
            if self.reads == 1:
                # Finish the scripted answer only after the real action has subscribed.
                [(_, service)] = client.app.state.extensions.services
                async with asyncio.timeout(5):
                    while not any(entry.listener for entry in service.active.values()):
                        await asyncio.sleep(0.01)
            return await super()._agenerate(*args, **kwargs)

    for current, rate, expected in [
        (6, 40, {"current_miscopied", "source_disagrees"}),
        (8, 40, {"calculation_error", "source_disagrees"}),
        (8, 20, set()),
    ]:
        sentence = f"甲组平均响应时间由第1周的10分钟降至第2周的{current}分钟，下降{rate}%。"
        report = f"""## 摘要

{sentence}

## 报告

{sentence}

| Claim ID and text | Type | Scope | Source, locator and exact passage | Relation | Calculation | Excerpt check and evidence gap |
| --- | --- | --- | --- | --- | --- | --- |
| C1 · {sentence} | calculation | 甲组，平均响应时间，第1周至第2周，分钟 | S1 第5行 | supports | 基准=10分钟，本期={current}分钟，百分比变化=−{rate}% | 未审 |
"""
        if current == 6:
            wrong = report
        payload = transfer(client, [(weekly.encode(), [row, dict(row, line=6)])]) | {"claim_checks": True}
        model_type = ForegroundReader if current == 6 else reader
        model = model_type(responses=[], owner=owner, mode="default", answer=report)
        with patch(MODEL, return_value=model):
            first = action(client, "start_study", payload)
            ref = {"study_id": first["study_id"]}
            if current == 6:
                body = ref | {"request_id": payload["request_id"]}
                reply = action(client, "wait_for_checks", body)
                a, b = reply["live_checks"]
                assert a["occurrence"] != b["occurrence"]
                for item in (a, b):
                    assert (item["inputs"], item["draft"], item["source"]) == (["10", "8"], "-40", "-20")
                assert "live_checks" not in action(client, "wait_for_checks", body)
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                result = action(client, "get_study", ref)
                if result["check_status"] != "pending":
                    break
                time.sleep(0.05)
            assert result["check_status"] == "completed", result
            assert "live_checks" not in result
            assert result["check_count"] == 2 and result["verification_status"] == "unverified"
            assert set(result["findings"]) == expected, result
            assert result["checks"]["semantic_review"] == {"unreviewed": 2}
            assert "甲组" not in json.dumps(result, ensure_ascii=False)
            assert model.reads == 2 and len(model.observed) == 1
            assert action(client, "start_study", payload) == result
        found = rows("SELECT start,end,details FROM claim_checks WHERE study=? ORDER BY start", first["study_id"])
        assert len(found) == 2
        for start, end, details in found:
            assert report[start:end] == sentence
            assert json.loads(details)["bindings"][0]["current"]["bytes"] == [101, 102]
        action(client, "delete_excerpts", ref)
        assert not rows("SELECT * FROM claim_checks WHERE study=?", first["study_id"])
        print("B3", current, rate, sorted(expected))

    if os.getenv("B2_BROWSER"):
        from browser_b2 import browser_check

        with patch(MODEL, return_value=reader(responses=[], owner=owner, mode="browser", answer=wrong)):
            browser_check(client, plugin, weekly)
