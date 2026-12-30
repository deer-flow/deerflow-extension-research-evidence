"""Run as part of the shared extension CI job after installing the wheel."""

import os
import subprocess
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from b0_probe import Observation, ToolObserver
from deerflow_extension_api import (
    API_VERSION,
    EXTENSION_TASK_STORE_KEY,
    ExtensionData,
    Placement,
    TaskInfo,
)
from gateway import candidate, confirm
from langchain_core.messages import ToolMessage
from langgraph.types import Command
from packaging.version import Version

HERE = Path(__file__).resolve().parent


@pytest.fixture
def tool_request():
    info = TaskInfo(task_id="run", run_id="run", thread_id="thread", kind="lead")
    seen = Observation("alice", info)
    store = ExtensionData(info.task_id)
    store.set(info)
    store.set(seen)
    context = {
        EXTENSION_TASK_STORE_KEY: store,
        "thread_id": info.thread_id,
        "run_id": info.run_id,
        "thread_incarnation": "original",
    }
    request = SimpleNamespace(runtime=SimpleNamespace(context=context), tool_call={"id": "call"})
    return request, seen


@pytest.mark.parametrize(
    "override",
    [
        {"run_id": "another-run"},
        {"thread_id": "another-thread"},
        {"thread_incarnation": None},
        {"thread_incarnation": 123},
        {"thread_incarnation": "recreated"},
        {EXTENSION_TASK_STORE_KEY: None},
    ],
)
@pytest.mark.asyncio
async def test_unbound_result_is_not_recorded(tool_request, override):
    request, seen = tool_request
    seen.incarnation = "original"
    request.runtime.context.update(override)
    result = ToolMessage(content="synthetic", tool_call_id="call")
    handler = AsyncMock(return_value=result)
    observer = ToolObserver(Placement.TOOL_VISIBLE)
    assert await observer.awrap_tool_call(request, handler) is result
    handler.assert_awaited_once_with(request)
    assert not seen.visible


@pytest.mark.parametrize("placement", [Placement.TOOL_RAW, Placement.TOOL_VISIBLE])
@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "command"])
@pytest.mark.asyncio
async def test_tool_error_is_passed_through_without_capture(tool_request, placement, wrapped):
    request, seen = tool_request
    error = ToolMessage(content="failed", tool_call_id="call", status="error")
    result = Command(update={"messages": [error]}) if wrapped else error
    handler = AsyncMock(return_value=result)
    assert await ToolObserver(placement).awrap_tool_call(request, handler) is result
    handler.assert_awaited_once_with(request)
    assert not seen.raw and not seen.visible and seen.incarnation is None
    assert seen.events == ["start"]


@pytest.fixture
def complete_report():
    message = {"type": "ai", "id": "answer", "content": "# Report"}
    event = {"event_type": "llm.ai.response", "run_id": "run", "seq": 1, "content": message}
    data = {"status": {"status": "success", "stop_reason": None}, "events": [event]}
    state = {"checkpoint_id": "head", "next": [], "values": {"messages": [message.copy()]}}
    assert confirm(data, state)
    return data, state


@pytest.mark.parametrize("reason", ["model_length_capped", "token_capped", "loop_capped", "unknown"])
def test_success_with_stop_reason_is_not_final(complete_report, reason):
    data, state = complete_report
    data["status"]["stop_reason"] = reason
    assert candidate(data) is None
    assert confirm(data, state) is None


@pytest.mark.parametrize(
    "signal",
    [
        {"additional_kwargs": {"model_length_termination": {"reason_value": "length"}}},
        {"response_metadata": {"finish_reason": "length"}},
    ],
    ids=["host-marker", "provider-finish-reason"],
)
def test_length_signal_alone_disqualifies_candidate(complete_report, signal):
    data, state = complete_report
    data["events"][0]["content"].update(signal)
    assert candidate(data) is None
    assert confirm(data, state) is None


@pytest.mark.parametrize(
    "change",
    [
        {"id": "other"},
        {"content": "# Edited"},
        {"additional_kwargs": {"model_length_termination": {"reason_value": "length"}}},
    ],
    ids=["message-id", "digest", "length-marker"],
)
def test_checkpoint_must_confirm_the_same_complete_message(complete_report, change):
    data, state = complete_report
    state["values"]["messages"][-1].update(change)
    assert candidate(data)
    assert confirm(data, state) is None


@pytest.fixture
def backend():
    path = Path(os.environ.get("DEERFLOW_BACKEND", Path(sys.prefix).parent)).resolve()
    assert (path / "app/gateway/app.py").is_file(), "Set DEERFLOW_BACKEND to the DeerFlow backend directory"
    return path


def test_reviewed_baseline(backend):
    # The shared workflow also exercises moving main and other candidates.
    # Only the baseline job certifies the exact versions. Run the probes on all.
    policy = HERE.parents[1] / ".github/deerflow-compatibility.toml"
    pinned = tomllib.loads(policy.read_text())["host_ref"]
    if not (backend.parent / ".git").exists():
        pytest.skip(f"No host Git metadata. Commit unverified, B0 certification requires {pinned}.")
    actual = subprocess.check_output(["git", "-C", str(backend.parent), "rev-parse", "HEAD"], text=True).strip()
    if actual != pinned:
        pytest.skip(f"Compatibility run on {actual}. B0 certification requires {pinned}.")
    assert Version(version("deerflow-harness")) == Version("2.3.0-dev")
    assert API_VERSION == version("deerflow-extension-api") == "0.2.16"


def run_gateway(tmp_path, backend, *phases):
    # No user config, editable source path or process-global Gateway state is
    # carried over. Only the temporary home and SQLite databases survive.
    extensions = tmp_path / "extensions_config.json"
    extensions.write_text('{"mcpServers": {}, "skills": {}}')
    config = HERE / "config.yaml"
    if "defaults" in phases:
        settings = yaml.safe_load(config.read_text())
        del settings["tool_output"]
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump(settings))
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(backend),
        "DEER_FLOW_HOME": str(tmp_path),
        "DEER_FLOW_CONFIG_PATH": str(config),
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH": str(extensions),
    }
    for phase in phases:
        subprocess.run(
            [sys.executable, "-s", "-B", str(HERE / "gateway.py"), phase],
            cwd=tmp_path,
            env=env,
            check=True,
            timeout=150,
        )


def test_installed_wheel_across_gateway_restart(tmp_path, backend):
    run_gateway(tmp_path, backend, "capture", "restart")


@pytest.mark.parametrize("scenario", ["defaults", "length", "interrupt"])
def test_gateway_scenario(tmp_path, backend, scenario):
    run_gateway(tmp_path, backend, scenario)
