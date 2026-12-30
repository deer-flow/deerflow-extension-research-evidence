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
from b0_probe import Observation, ToolObserver
from deerflow_extension_api import (
    API_VERSION,
    EXTENSION_TASK_STORE_KEY,
    ExtensionData,
    Placement,
    TaskInfo,
)
from langchain_core.messages import ToolMessage
from packaging.version import Version

HERE = Path(__file__).resolve().parent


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
async def test_unbound_result_is_not_recorded(override):
    info = TaskInfo(task_id="run", run_id="run", thread_id="thread", kind="lead")
    seen = Observation("alice", info, incarnation="original")
    store = ExtensionData(info.task_id)
    store.set(info)
    store.set(seen)
    context = {
        EXTENSION_TASK_STORE_KEY: store,
        "thread_id": info.thread_id,
        "run_id": info.run_id,
        "thread_incarnation": "original",
        **override,
    }
    request = SimpleNamespace(runtime=SimpleNamespace(context=context), tool_call={"id": "call"})
    result = ToolMessage(content="synthetic", tool_call_id="call")
    handler = AsyncMock(return_value=result)
    observer = ToolObserver(Placement.TOOL_VISIBLE)
    assert await observer.awrap_tool_call(request, handler) is result
    handler.assert_awaited_once_with(request)
    assert not seen.visible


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
    if (backend.parent / ".git").exists():
        actual = subprocess.check_output(["git", "-C", str(backend.parent), "rev-parse", "HEAD"], text=True).strip()
        if actual != pinned:
            pytest.skip(f"Compatibility run on {actual}. B0 certification requires {pinned}.")
    assert Version(version("deerflow-harness")) == Version("2.3.0-dev")
    assert API_VERSION == version("deerflow-extension-api") == "0.2.16"


def test_installed_wheel_across_gateway_restart(tmp_path, backend):
    # No user config, editable source path or process-global Gateway state is
    # carried over. Only the temporary home and SQLite databases survive.
    extensions = tmp_path / "extensions_config.json"
    extensions.write_text('{"mcpServers": {}, "skills": {}}')
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(backend),
        "DEER_FLOW_HOME": str(tmp_path),
        "DEER_FLOW_CONFIG_PATH": str(HERE / "config.yaml"),
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH": str(extensions),
    }
    for phase in ("capture", "restart"):
        subprocess.run(
            [sys.executable, "-s", "-B", str(HERE / "gateway.py"), phase],
            cwd=tmp_path,
            env=env,
            check=True,
            timeout=150,
        )
