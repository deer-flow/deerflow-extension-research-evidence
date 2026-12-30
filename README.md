# deerflow-extension-research-evidence

An opt-in DeerFlow extension for tracing report claims to authorized passages in uploads and private knowledge sources.

**Stage B0** validates host capabilities with synthetic material. The installed package currently registers no capture hooks, services or routes. B1 will implement capture. Keep real private material out of this pilot. A share can include text omitted from the model's tool result, and an imported copy can survive link revocation.

See the [capability matrix and reproducers](docs/b0-capability-matrix.md), [B0 issue](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/2) and [Stage B plan](https://github.com/bytedance/deer-flow/issues/9752#issuecomment-8214283957).

## Reproduce B0

Use Python 3.12, Git, uv and a POSIX host. Run from this repository's root. The commands create a disposable DeerFlow checkout, install its locked dependencies, check the package, install a wheel and run the tests. No external model, knowledge service or running Gateway is required.

```bash
extension="$PWD"
work="$(mktemp -d)"
host="$work/deer-flow"
ref="$(sed -n 's/^host_ref = "\([0-9a-f]*\)"$/\1/p' .github/deerflow-compatibility.toml)"
git init -q "$host"
git -C "$host" fetch --depth=1 https://github.com/bytedance/deer-flow.git "$ref"
git -C "$host" checkout --detach FETCH_HEAD
test "$(git -C "$host" rev-parse HEAD)" = "$ref"
uv sync --project "$host/backend" --python 3.12 --locked --group dev
python_bin="$host/backend/.venv/bin/python"
"$python_bin" "$host/scripts/check_extension.py" "$extension"
uv build "$extension" --wheel --out-dir "$work/dist"
uv pip install --python "$python_bin" "$work"/dist/*.whl
"$python_bin" -m pytest -q -rs tests
```

The [reviewed host](.github/deerflow-compatibility.toml) is DeerFlow `2.3.0-dev` at [`9e30379a`](https://github.com/bytedance/deer-flow/commit/9e30379a5581e3fa4c3b468732de9edc9f1b3ddb) with Extension API `0.2.16`. The package remains at `0.1.0` with the starter's API range `>=0.2,<0.3`. The B0 probe separately requires `0.2.16`. CI also exercises other host revisions for compatibility. A skipped baseline check on another revision does not certify B0.

For an existing isolated host environment, install the wheel there and set `DEERFLOW_BACKEND` to its absolute `backend` directory if the environment is outside `backend/.venv`. Run pytest with that environment's Python. The integration test starts two Gateway processes in sequence with the same temporary SQLite home. Each uses an in-process HTTP client, real local accounts, a scripted model and a synthetic provider. The deliberately invalid upload receipt produces an expected failed run.

## Operator configuration

To check package loading separately, install the trusted wheel into the Gateway environment and add the following entry to `plugins` in the operator-managed `config.yaml`. Restart the Gateway after any installation or configuration change.

```yaml
plugins:
  - name: research-evidence
    package: deerflow-extension-research-evidence
    use: deerflow_extension_research_evidence:install
    enabled: true
    required: false
    config: {}
```

Keep `tests/integration` out of the Gateway's runtime import path. Its separate `b0-probe` extension exposes synthetic test routes and records raw tool messages in memory for comparison. Only the test runner should load that configuration.
