"""Optional real browser to authenticated ASGI actions, without a network listener."""

import json
import subprocess
from pathlib import Path


def browser_check(client, plugin, weekly):
    # Route requests into the same TestClient that performed login and CSRF setup.
    script = Path(__file__).with_suffix(".cjs")
    chunks = 0
    with subprocess.Popen(["node", str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        try:

            def send(value):
                proc.stdin.write(json.dumps(value) + "\n")
                proc.stdin.flush()

            send({"entry": plugin["entry"], "settings": plugin["settings"], "text": weekly})
            for line in proc.stdout:
                request = json.loads(line)
                path = request["path"]
                assert path.startswith("/api/plugins/research-evidence/")
                if request["method"] == "POST":
                    assert len(request["body"].encode()) <= 256 * 1024
                    chunks += int(path.endswith("/append_upload_chunk"))
                    response = client.post(path, json=json.loads(request["body"]))
                else:
                    response = client.get(path)
                response.raise_for_status()
                send(dict(id=request["id"], body=response.text, contentType=response.headers["content-type"]))
            assert proc.wait(timeout=10) == 0 and chunks == (1 if plugin["settings"].get("claim_checks") else 3)
        finally:
            if proc.poll() is None:
                proc.kill()
    print(
        "Browser to signed-in Gateway",
        "claim checks and revocable resolution"
        if plugin["settings"].get("claim_checks")
        else "full control and two-chunk partial result",
    )
