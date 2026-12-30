"""Run the installed B1 wheel without the B0 probe or any test routes."""

import os
import subprocess
import sys
import tomllib
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from packaging.requirements import Requirement

HERE = Path(__file__).resolve().parent


def test_wheel_dependencies_match_locked_host():
    # The shared CI workflow resolves dependencies at install time. Check the
    # actual environment after that step, including the versions used by hooks.
    backend = Path(os.environ.get("DEERFLOW_BACKEND", Path(sys.prefix).parent)).resolve()
    lock = tomllib.loads((backend / "uv.lock").read_text())
    package = tomllib.loads((HERE.parents[1] / "pyproject.toml").read_text())
    for requirement in map(Requirement, package["project"]["dependencies"]):
        installed = version(requirement.name)
        assert installed in requirement.specifier
        assert installed in {p["version"] for p in lock["package"] if p["name"] == requirement.name}


@pytest.mark.parametrize("forced", [False, True], ids=["default-budget", "forced-truncation"])
def test_b1_real_gateway(tmp_path, forced):
    backend = Path(os.environ.get("DEERFLOW_BACKEND", Path(sys.prefix).parent)).resolve()
    cfg = yaml.safe_load((HERE / "config.yaml").read_text())
    cfg["plugins"] = cfg["plugins"][:1]
    cfg["plugins"][0]["config"] = {"enabled": True, "storage_dir": str(tmp_path / "private")}
    cfg["tools"] = cfg["tools"][:2]
    cfg["tool_groups"] = cfg["tool_groups"][:1]
    del cfg["knowledge_base"]
    if not forced:
        del cfg["tool_output"]
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(cfg))
    settings = tmp_path / "extensions_config.json"
    settings.write_text('{"mcpServers": {}, "skills": {}}')
    marker = "QUESTION-" + uuid4().hex
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(tmp_path),
        PYTHONPATH=str(backend),
        DEER_FLOW_HOME=str(tmp_path),
        DEER_FLOW_CONFIG_PATH=str(config),
        DEER_FLOW_EXTENSIONS_CONFIG_PATH=str(settings),
        QUESTION_MARKER=marker,
    )
    for phase in ["forced"] if forced else ["default", "restart"]:
        proc = subprocess.run(
            [sys.executable, "-s", "-B", str(HERE / "gateway_b1.py"), phase],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4500:]
        assert marker not in proc.stdout + proc.stderr
        assert all(marker.encode() not in item.read_bytes() for item in (tmp_path / "private").iterdir())
