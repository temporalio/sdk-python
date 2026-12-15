#!/usr/bin/env bash
set -euo pipefail
cd "$NEXUS_BASELINE"
root="$PWD"
test_bin="${NEXUS_CONTEXT_TEST_BIN:-$root/bin/proxy-e2e}"
test_pattern="${NEXUS_CONTEXT_TEST_PATTERN:-^TestNexusContextAcrossNamespaces$}"
server_log="${NEXUS_CONTEXT_SERVER_LOG:-$root/logs/server-run.log}"
run_config="$NEXUS_RUN_DIR"
python3 - "$run_config" <<'PY'
from pathlib import Path
import os
import socket
import sys
dest = Path(sys.argv[1])
ports = ["7233", "7235", "7234", "7239", "7243", "6933", "6935", "6934", "6939", "7936", "8000"]
sockets = []
changes = {}
for port in ports:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sockets.append(sock)
    changes[port] = str(sock.getsockname()[1])
import re
src = Path("temporal/config/development-sqlite.yaml").read_text()
src = re.sub(r"\b(" + "|".join(ports) + r")\b", lambda m: changes[m[1]], src)
src = src.replace('config/dynamicconfig/development-sql.yaml', str(dest / "dynamic.yaml"))
src = src.replace('level: info', 'level: warn')
if os.environ.get("NEXUS_CONTEXT_TEST_ROLLBACK") == "1":
    src = src.replace('pollInterval: "10s"', 'pollInterval: "5s"')
dyn = Path("temporal/config/dynamicconfig/development-sql.yaml").read_text().replace("localhost:7243", "127.0.0.1:" + changes["7243"])
# Restrict the local callback address to the test's frontend.
dyn = dyn.replace('Pattern: "*"', 'Pattern: "127.0.0.1:' + changes["7243"] + '"')
dyn += """
activity.enableCallbacks:
  - value: true
history.enableUpdateCallbacks:
  - value: true
system.forceNexusEndpointRefreshOnRead:
  - value: true
"""
if os.environ.get("NEXUS_CONTEXT_CALLBACKS") == "1":
    dyn += """
nexusoperation.enabledCallbackKinds:
  - value: ["nexus", "nexusHandler"]
"""
if os.environ.get("NEXUS_CONTEXT_CHASM") == "1":
    dyn += """
nexusoperation.enableChasmWorkflowOperations:
  - value: true
nexusoperation.chasmWorkflowOperationsRolloutPercent:
  - value: 100
"""
(dest / "server.yaml").write_text(src)
(dest / "dynamic.yaml").write_text(dyn)
(dest / "frontend").write_text("127.0.0.1:" + changes["7233"])
(dest / "frontend-http").write_text("127.0.0.1:" + changes["7243"])
PY
frontend="$(cat "$run_config/frontend")"
frontend_http="$(cat "$run_config/frontend-http")"
"${NEXUS_CONTEXT_SERVER_BIN:-$root/bin/temporal-server}" --config-file "$run_config/server.yaml" --allow-no-auth start > "$server_log" 2>&1 &
server_pid=$!
trap 'kill "$server_pid" 2>/dev/null || true; wait "$server_pid" 2>/dev/null || true' EXIT
for i in $(seq 1 100); do
    if ! kill -0 "$server_pid" 2>/dev/null; then
        cat "$server_log"
        exit 1
    fi
    if "$test_bin" -test.list "$test_pattern" >/dev/null &&
        nc -z 127.0.0.1 "${frontend##*:}" 2>/dev/null; then
        NEXUS_CONTEXT_SERVER="$frontend" NEXUS_CONTEXT_SERVER_HTTP="$frontend_http" NEXUS_CONTEXT_DYNAMIC_CONFIG="$run_config/dynamic.yaml" \
            "$test_bin" -test.v -test.timeout 3m -test.run "$test_pattern" "$@"
        exit
    fi
    sleep .2
done
cat "$server_log"
exit 1
