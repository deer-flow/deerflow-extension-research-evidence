"""Installed wheel with real login, imports and the built-in reader."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent


@pytest.mark.parametrize("mode", ["default", "disabled-mark", "forced", "external", "claims"])
def test_controlled_uploads(tmp_path, mode):
    backend = Path(os.environ.get("DEERFLOW_BACKEND", Path(sys.prefix).parent)).resolve()
    cfg = yaml.safe_load((HERE / "config.yaml").read_text())
    cfg["plugins"] = cfg["plugins"][:1]
    cfg["plugins"][0]["config"] = {
        "enabled": True,
        "controlled_uploads": True,
        "storage_dir": str(tmp_path / "private"),
    }
    if mode == "claims":
        cfg["plugins"][0]["config"]["claim_checks"] = True
    cfg["tools"] = cfg["tools"][:2]
    cfg["tool_groups"] = cfg["tool_groups"][:1]
    del cfg["knowledge_base"]
    if mode == "external":
        cfg["tool_output"].update(externalize_min_chars=1200, preview_head_chars=320, preview_tail_chars=160)
    elif mode != "forced":
        del cfg["tool_output"]
    if mode == "disabled-mark":
        cfg["read_before_write"] = {"enabled": False}
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(cfg))
    settings = tmp_path / "extensions_config.json"
    settings.write_text('{"mcpServers": {}, "skills": {}}')
    env = dict(
        PATH=os.environ["PATH"],
        HOME=str(tmp_path),
        PYTHONPATH=str(backend),
        DEER_FLOW_HOME=str(tmp_path),
        DEER_FLOW_CONFIG_PATH=str(config),
        DEER_FLOW_EXTENSIONS_CONFIG_PATH=str(settings),
    )
    if mode in ("claims", "default") and os.environ.get("B2_BROWSER"):
        env.update(B2_BROWSER="1", NODE_PATH=os.environ["NODE_PATH"])
    proc = subprocess.run(
        [sys.executable, "-s", "-B", str(HERE / "gateway_b2.py"), mode],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=160,
    )
    assert proc.returncode == 0, (proc.stdout + proc.stderr)[-3600:]
    print(proc.stdout[-750:])
