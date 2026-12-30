#!/usr/bin/env bash
# Run the extension against a clean, locked host without resolving its dependencies again.
set -eu

cd "$(dirname "$0")/.."
work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT
host="$work/deer-flow"
ref="$(sed -n 's/^host_ref = "\([0-9a-f]*\)"$/\1/p' .github/deerflow-compatibility.toml)"
test "${#ref}" -eq 40 || { echo "B0 requires a full host commit SHA" >&2; exit 1; }
git init -q "$host"
git -C "$host" fetch --depth=1 https://github.com/bytedance/deer-flow.git "$ref"
git -C "$host" checkout --detach FETCH_HEAD
test "$(git -C "$host" rev-parse HEAD)" = "$ref"

uv sync --project "$host/backend" --python 3.12 --locked --group dev
python_bin="$host/backend/.venv/bin/python"
uv pip freeze --python "$python_bin" > "$work/before"
"$python_bin" "$host/scripts/check_extension.py" "$PWD"
uv build --wheel --out-dir "$work/dist"
uv pip install --python "$python_bin" --no-deps "$work"/dist/*.whl
uv pip freeze --python "$python_bin" --exclude deerflow-extension-research-evidence > "$work/after"
diff -u "$work/before" "$work/after"

DEERFLOW_BACKEND="$host/backend" "$python_bin" -B -m pytest -q -rs -p no:cacheprovider tests
