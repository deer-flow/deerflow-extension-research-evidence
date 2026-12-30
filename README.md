# deerflow-extension-research-evidence

An opt-in DeerFlow extension for tracing report claims to authorized passages in uploads and private knowledge sources.

**[B1 · Run-scoped evidence capture](docs/b1-capture.md)** adds a bilingual plugin page, session actions and automatic capture for one explicitly selected lead run. Capture defaults to off. Use only the public synthetic sample. A native share may include omitted tool text and its imported copy may survive link revocation.

See the [capability matrix and reproducers](docs/b0-capability-matrix.md), [B0 issue](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/2) and [Stage B plan](https://github.com/bytedance/deer-flow/issues/9752#issuecomment-8214283957).

## Reproduce B0

This recipe runs the historical B0 probes and the B1 Python tests. The B1 Gateway scenarios enable only the installed extension. Pull requests and pushes to `main` also run the [browser tests](docs/b1-capture.md#verification).

Use Python 3.12, Git, uv and a POSIX host. Run from this repository's root. The subshell removes its temporary checkout and environment on exit. The SHA check accepts only the full hexadecimal development commit used for B0. Stable tags need a separate compatibility run. No external model, knowledge service or running Gateway is required.

```bash
(
  set -eu
  extension="$PWD"
  work="$(mktemp -d)"
  trap 'rm -rf "$work"' EXIT
  host="$work/deer-flow"
  ref="$(sed -n 's/^host_ref = "\([0-9a-f]*\)"$/\1/p' .github/deerflow-compatibility.toml)"
  test "${#ref}" -eq 40 || { echo "B0 requires a full host commit SHA" >&2; exit 1; }
  git init -q "$host"
  git -C "$host" fetch --depth=1 https://github.com/bytedance/deer-flow.git "$ref"
  git -C "$host" checkout --detach FETCH_HEAD
  test "$(git -C "$host" rev-parse HEAD)" = "$ref"
  uv sync --project "$host/backend" --python 3.12 --locked --group dev
  python_bin="$host/backend/.venv/bin/python"
  "$python_bin" "$host/scripts/check_extension.py" "$extension"
  uv build "$extension" --wheel --out-dir "$work/dist"
  # The pinned host already provides the framework and the extension API.
  uv pip install --python "$python_bin" --no-deps "$work"/dist/*.whl
  DEERFLOW_BACKEND="$host/backend" "$python_bin" -B -m pytest -q -rs -p no:cacheprovider tests
)
```

The [reviewed host](.github/deerflow-compatibility.toml) is DeerFlow `2.3.0-dev` at [`9e30379a`](https://github.com/bytedance/deer-flow/commit/9e30379a5581e3fa4c3b468732de9edc9f1b3ddb) with Extension API `0.2.16`. The package remains at `0.1.0`. B1 requires `deerflow-extension-api>=0.2.16,<0.3` and declares `0.2.16` on the entry point. CI also exercises other host revisions for compatibility. A skipped baseline check on another revision does not certify B0.

The local recipe uses `--no-deps` to preserve the host lock and its exclusions. The shared CI installer resolves dependencies again and may add transitive packages such as `orjson`. Both runs check every direct extension dependency against its declared range and the host's `uv.lock` after installation. This check covers the framework and API versions, not the entire transitive environment.

For an existing isolated host environment, install the wheel there and set `DEERFLOW_BACKEND` to its absolute `backend` directory if the environment is outside `backend/.venv`. Run pytest with that environment's Python. Without host Git metadata, pytest reports the commit as unverified and skips baseline certification.

The B0 restart test uses one temporary SQLite home across two processes. Its default output budget, length cap and cancellation cases each use a fresh home. The deliberately invalid receipt produces an expected `artifact_conflict` run.

B1 shares a home across default-budget capture, concurrent users, cancellation, a length cap and restart. Forced truncation runs in a separate home. Both suites use an in-process HTTP client, local accounts and scripted models.

## Operator configuration

For the [single-worker synthetic pilot](docs/b1-capture.md#deployment), install the trusted wheel into the Gateway environment and add this entry to the operator-managed `config.yaml`. Choose a private, absolute storage directory outside all served and sandbox paths. Restart the Gateway after any installation or configuration change.

```yaml
plugins:
  - name: research-evidence
    package: deerflow-extension-research-evidence
    use: deerflow_extension_research_evidence:install
    enabled: true
    required: false
    config:
      enabled: true
      storage_dir: /var/lib/deerflow-private/research-evidence
```

Keep `tests/integration` out of the Gateway's runtime import path. Its separate `b0-probe` extension exposes synthetic test routes and records raw tool messages in memory for comparison. Only the test runner should load that configuration.
