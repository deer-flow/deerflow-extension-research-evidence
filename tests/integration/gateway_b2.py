"""Probe real transport and compare the model's own input with retained coordinates."""

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from deerflow.config.app_config import get_app_config
from deerflow.config.paths import get_paths
from gateway import OWNER, READER, ScriptedModel, call, login
from gateway_b1 import ACTIONS, DB, MODEL, action, rows, wait_for
from langchain_core.messages import AIMessage

from deerflow_extension_research_evidence import __file__ as installed

WEEKLY = """# 平均响应时间（分钟）

| 组别 | 第1周 | 第2周 |
| --- | --- | --- |
| 甲组 | 10 | 8 |
| 乙组 | 10 | 11 |
"""
CHUNK = 128 * 1024
ROW = {"kind": "table", "line": 5}


def transfer(client, files):
    begin = action(
        client,
        "begin_upload",
        dict(
            request_id=uuid4().hex,
            opt_in=True,
            files=[{"type": "md", "size": len(data), "selections": selected} for data, selected in files],
        ),
    )
    batch = {"batch_id": begin["batch_id"]}
    for source, (data, _) in zip(begin["source_ids"], files, strict=True):
        for offset in range(0, len(data), CHUNK):
            part = base64.b64encode(data[offset : offset + CHUNK]).decode()
            chunk = dict(source_id=source, index=offset // CHUNK, data=part)
            assert action(client, "append_upload_chunk", batch | chunk)["next_index"] == chunk["index"] + 1
    sealed = action(client, "seal_upload", batch)
    assert [s["sha256"] for s in sealed["sources"]] == [hashlib.sha256(f).hexdigest() for f, _ in files]
    return batch | dict(opt_in=True, request_id=uuid4().hex, question="Compare the synthetic weekly figures.")


class Reader(ScriptedModel):
    reads: int = 0
    mode: str
    owner: str
    paths: list[str] = []
    answer: str = "Draft says 10 to 6, down 40%."

    def _generate(self, messages, *args, **kwargs):
        if self.mode == "browser" and self.reads == 2:
            self.reads = 0
        if not self.reads:
            paths = rows("""SELECT s.thread,f.path FROM studies s JOIN study_sources f ON s.id=f.study
                        WHERE capture_status='pending' ORDER BY f.rowid""")
            self.paths = [p for _, p in paths]
            assert len(set(self.paths)) == len(paths) and all(p in str(messages[-1].content) for p in self.paths)
            if self.mode == "replaced":
                target = get_paths().sandbox_uploads_dir(paths[0][0], user_id=self.owner) / Path(self.paths[0]).name
                assert target.read_bytes() == WEEKLY.encode()
                target.write_bytes(WEEKLY.replace("第2周", "第3周").encode())
            reads = []
            for i, path in enumerate(self.paths):
                bounds = {}
                if self.mode in {"disabled-mark", "row", "replaced", "maximum"}:
                    bounds = {"start_line": 5, "end_line": 5}
                if self.mode in {"forced", "external"}:
                    bounds = {"start_line": 1, "end_line": 6}
                msg = call("read_file", path=path, **bounds)
                msg.tool_calls[0]["id"] = f"source-{i}"
                reads.append(msg)
            if self.mode == "appended":
                extra = call("read_file", path=self.paths[0], start_line=7, end_line=7)
                extra.tool_calls[0]["id"] = "appended"
                reads.append(extra)
            self.responses = reads + [AIMessage(content=self.answer)]
        elif self.mode == "appended" and self.reads == 1:
            [(thread,)] = rows("SELECT thread FROM studies WHERE capture_status='pending'")
            target = get_paths().sandbox_uploads_dir(thread, user_id=self.owner) / Path(self.paths[0]).name
            assert target.read_bytes() == WEEKLY.encode()
            target.write_bytes((WEEKLY + "Appended line\n").encode())
        self.reads += 1
        return super()._generate(messages, *args, **kwargs)


def run(client, owner, mode, files):
    payload = transfer(client, files)
    model = Reader(responses=[], owner=owner, mode=mode)
    with patch(MODEL, return_value=model):
        accepted = action(client, "start_study", payload)
        ref = {"study_id": accepted["study_id"]}
        view = wait_for(client, ref)
        assert view["run_status"] == "success", view
        assert action(client, "start_study", payload) == view
    reads = len(files) + int(mode == "appended")
    assert model.reads == reads + 1 and len(model.observed) == reads
    assert view["replay_status"] == "access_unverifiable" and view["verification_status"] == "unverified"
    print(
        mode,
        view["capture_status"],
        view["covered_count"],
        view["context_count"],
        view["revision_count"],
        view["reason_codes"],
    )
    return view, model


def normal_upload(client):
    thread = client.post("/api/threads", json={}).raise_for_status().json()["thread_id"]
    url = f"/api/threads/{thread}/uploads"
    for content in (WEEKLY, WEEKLY.replace("第2周", "第3周")):
        info = (
            client.post(url, files={"files": ("weekly.md", content.encode(), "text/markdown")})
            .raise_for_status()
            .json()
        )
        assert info["files"] and "sha256" not in info["files"][0]
    listed = client.get(url + "/list").raise_for_status().json()["files"]
    assert listed and all("sha256" not in item for item in listed)
    for item in listed:
        client.delete(url + "/" + item["filename"]).raise_for_status()
    assert not client.get(url + "/list").raise_for_status().json()["files"]
    assert not rows("SELECT id FROM studies")


def exercise(client, mode):
    owner = login(client, OWNER, register=True)
    [plugin] = [p for p in client.get("/api/plugins").json() if p["namespace"] == "research-evidence"]
    if mode == "claims":
        from gateway_b3 import check_claims

        check_claims(client, owner, plugin, Reader, transfer, WEEKLY, ROW)
        return
    assert plugin["settings"]["controlled_uploads"] and len(plugin["backend_actions"]) == 9
    assert not plugin["model_tools"]
    raw = WEEKLY.encode()
    if mode in {"forced", "external"}:
        hidden = "HIDDEN-" + uuid4().hex
        data = ("first chosen\n" + "a" * 1800 + "\n" + hidden + "\n" + "b" * 1800 + "\nlast unselected\n").encode()
        view, model = run(client, owner, mode, [(data, [{"kind": "text", "line": 1}, {"kind": "text", "line": 3}])])
        visible = json.loads(model.observed["source-0"])["content"]
        assert "first chosen" in visible and hidden not in visible
        assert view["covered_count"] == 1 and not view["revision_count"] and "truncated" in view["reason_codes"], view
        assert rows("SELECT quote FROM source_fragments") == [("first chosen",)]
        assert hidden.encode() not in DB.read_bytes() and b"last unselected" not in DB.read_bytes()
        return
    if mode == "disabled-mark":
        view, _ = run(client, owner, mode, [(raw, [ROW])])
        assert not view["covered_count"] and "read_revision_unproven" in view["reason_codes"]
        assert not rows("SELECT * FROM source_fragments")
        return
    normal_upload(client)
    assert client.post(ACTIONS + "begin_upload", json={"too_big": "x" * 262144}).status_code == 413
    view, model = run(client, owner, mode, [(raw, [ROW]), (raw, [dict(ROW, line=6)])])
    assert view["covered_count"] == view["revision_count"] == view["context_count"] == 4
    assert len(set(model.paths)) == 2
    coords = rows("""SELECT f.path,quote,span,t.context_refs,v.start,v.end
                   FROM study_targets t JOIN study_sources f USING(study,source_id)
                   JOIN source_fragments q USING(study,target) JOIN visible_spans v USING(study,target)
                   WHERE t.role='value' ORDER BY f.rowid,t.column_id""")
    assert [r[1] for r in coords] == ["10", "8", "10", "11"]
    for path, quote, span, refs, start, end in coords:
        span = json.loads(span)
        visible = json.loads(model.observed[f"source-{model.paths.index(path)}"])["content"]
        assert visible[start:end] == quote == raw[span["start_byte"] : span["end_byte"]].decode()
        assert len(json.loads(refs)) == 5
    assert "甲组" not in json.dumps(view, ensure_ascii=False)
    ref = {"study_id": view["study_id"]}
    url = f"/api/threads/{view['thread_id']}/uploads/"
    client.delete(url + Path(model.paths[0]).name).raise_for_status()
    assert action(client, "get_study", ref)["replay_status"] == "access_unverifiable"
    login(client, READER, register=True)
    for name in ["get_study", "delete_excerpts"]:
        assert client.post(ACTIONS + name, json=ref).status_code == 404
    login(client, OWNER)
    assert action(client, "delete_excerpts", ref)["capture_status"] == "deleted"
    assert not rows("SELECT * FROM study_sources")
    view, _ = run(client, owner, "row", [(raw, [ROW])])
    assert view["covered_count"] == 2 and view["context_count"] == view["revision_count"] == 0
    assert "missing_header" in view["reason_codes"]
    view, _ = run(client, owner, "replaced", [(raw, [ROW])])
    assert view["capture_status"] == "conflict" and not view["covered_count"]
    view, model = run(client, owner, "appended", [(raw, [ROW])])
    assert "甲组" in json.loads(model.observed["source-0"])["content"]
    assert "Appended line" in json.loads(model.observed["appended"])["content"]
    assert view["capture_status"] == "conflict" and "revision_conflict" in view["reason_codes"]
    assert not rows("SELECT * FROM source_fragments WHERE study=?", view["study_id"])
    data = raw + b" " * (2 * 1024 * 1024 - len(raw))
    view, _ = run(client, owner, "maximum", [(data, [ROW])] * 4)
    assert view["covered_count"] == 8
    if os.environ.get("B2_BROWSER"):
        from browser_b2 import browser_check

        with patch(MODEL, return_value=Reader(responses=[], owner=owner, mode="browser")):
            browser_check(client, plugin, WEEKLY)


if __name__ == "__main__":
    assert Path(installed).is_relative_to(sys.prefix)
    get_app_config().database.sqlite_dir = str(Path.cwd() / "db")
    from app.gateway.app import create_app
    from starlette.testclient import TestClient

    with TestClient(create_app()) as client:
        exercise(client, sys.argv[1])
