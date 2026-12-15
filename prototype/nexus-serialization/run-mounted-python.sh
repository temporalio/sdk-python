#!/usr/bin/env bash
set -euo pipefail

suite="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$suite/../.." && pwd)"
baseline="$(cd "${NEXUS_BASELINE:?Set NEXUS_BASELINE to the pinned Go prototype workspace}" && pwd)"
run_dir="$(mktemp -d)"
trap 'rm -rf "$run_dir"' EXIT
config="$run_dir/overlay.json"

python3 - "$baseline" "$suite" "$config" <<'PY'
from pathlib import Path
import json
import sys

baseline, suite, config = map(Path, sys.argv[1:])
target = baseline / "temporal-proxy/e2e/nexus_python_mount_integration_test.go"
overlay = {"Replace": {str(target): str(suite / "proxy_mount_overlay_test.go")}}
config.write_text(json.dumps(overlay) + "\n")
PY

go -C "$baseline/temporal-proxy" test -c -tags integration \
  -overlay "$config" -o "$run_dir/proxy-e2e" ./e2e

NEXUS_BASELINE="$baseline" \
NEXUS_RUN_DIR="$run_dir" \
NEXUS_PYTHON_BIN="${NEXUS_PYTHON_BIN:-$root/.venv/bin/python}" \
NEXUS_PYTHON_CALLBACK="$suite/python_callback.py" \
NEXUS_CONTEXT_CALLBACKS=1 \
NEXUS_PYTHON_WORKER="$suite/python_worker.py" \
NEXUS_CONTEXT_TEST_BIN="$run_dir/proxy-e2e" \
NEXUS_CONTEXT_SERVER_BIN="${NEXUS_CONTEXT_SERVER_BIN:-$baseline/bin/temporal-server-v1644}" \
NEXUS_CONTEXT_SERVER_LOG="$run_dir/server.log" \
NEXUS_CONTEXT_TEST_PATTERN='^TestPythonNexusHTTPMountAcrossNamespaces$' \
  "$suite/run-local-server.sh"
