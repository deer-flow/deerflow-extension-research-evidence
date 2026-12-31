# deerflow-extension-research-evidence

An opt-in DeerFlow extension for tracing report claims to authorized passages in uploads and private knowledge sources.

**[B3 · Check report claims against visible source operands](docs/b3-claim-checks.md)** compares the numbers in a final Markdown answer with the selected material. It distinguishes a transcription error from a calculation error. Enable it separately for a public synthetic study.

**[B2 · Controlled synthetic uploads and source mapping](docs/b2-source-mapping.md)** adds an optional UTF-8 text and Markdown picker. Read the [upload and sharing limits](docs/b2-source-mapping.md#operating-limits) before enabling it. The public fixture stays available.

**[B1 · Run-scoped evidence capture](docs/b1-capture.md)** adds a bilingual plugin page, session actions and automatic capture for one explicitly selected lead run. Capture defaults to off. Use only public synthetic material. A native share may include omitted tool text and its imported copy may survive link revocation.

See the [capability matrix and reproducers](docs/b0-capability-matrix.md), [B0 issue](https://github.com/deer-flow/deerflow-extension-research-evidence/issues/2) and [Stage B plan](https://github.com/bytedance/deer-flow/issues/9752#issuecomment-8214283957).

## Reproduce B0

Run the [same script as the `locked-host` CI job](scripts/test-locked-host.sh) from the repository root. It runs the historical B0 probes and the B1 through B3 Python tests. The B1 Gateway scenarios enable only the installed extension. Use Python 3.12, Git, Bash and uv on a POSIX host. The script checks out the pinned DeerFlow commit in a temporary directory and removes it on exit. No external model, knowledge service or running Gateway is required.

```bash
bash scripts/test-locked-host.sh
```

The [reviewed host](.github/deerflow-compatibility.toml) is DeerFlow `2.3.0-dev` at [`9e30379a`](https://github.com/bytedance/deer-flow/commit/9e30379a5581e3fa4c3b468732de9edc9f1b3ddb) with Extension API `0.2.16`. The package remains at `0.1.0`. B1 requires `deerflow-extension-api>=0.2.16,<0.3` and declares `0.2.16` on the entry point. CI also exercises other host revisions for compatibility. A skipped baseline check on another revision does not certify B0.

The script installs the wheel with `--no-deps` and compares the installed packages before and after. Only the extension may be added. Pull requests and pushes to `main` also run the [browser tests](docs/b1-capture.md#verification) and a separate shared compatibility job. That job resolves dependencies during installation and can add transitive packages such as `orjson`. Both Python suites check direct dependency versions against the extension's requirements and the host's `uv.lock`.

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
