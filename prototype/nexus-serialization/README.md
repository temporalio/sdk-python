# Nexus serialization integration prototype

Run `NEXUS_BASELINE=/path/to/pinned-go-workspace ./prototype/nexus-serialization/run-mounted-python.sh` from an installed Python SDK checkout. The Go workspace needs the pinned API-Go, Go SDK, Proxy, and connector checkouts in its `go.work`, plus the pinned Server checkout as `temporal`. Set `NEXUS_CONTEXT_SERVER_BIN` to the matching Server executable and `NEXUS_PYTHON_BIN` if the Python executable is outside the checkout’s `.venv`. See the [pinned Go Proxy](https://github.com/temporalio/temporal-proxy/commit/ba75f06290ab04ead54e3e9005cd895b7a5844f9) and [pinned Server](https://github.com/temporalio/temporal/commit/de5594eb4aa0f0d77190c01f82eaa832a00c5117).

The test runs against loopback listeners with test keys. It checks mounted HTTP outcomes and worker callbacks across two Namespaces and two endpoint keys.
