# Waspy workflow spike

Waspy compiles `workflow_logic.py` to a core Wasm module. A Rust adapter
translates Temporal activation protobufs into scalar calls and translates
the state machine's decisions back into workflow commands. The component
exports the existing Core activation interface. Core creates a component
store for each run, so the Python globals have per-run isolation. The
fixture handles integer signals, durable timers, successful remote
activities, and completion.

`baseline/workflows.py` expresses the same behavior using the Python
workflow API and runs on the native SDK or the CPython-in-Wasm prototype.
The adapter has a fixed workflow name and command and payload vocabulary.
Accepting ordinary SDK workflow source would require a compiler integration
that lowers workflow declarations and generates an activation-driven
scheduler and command bindings.

## Results

| Measurement | Native Python | Waspy | Stock CPython in Wasm |
|---|---:|---:|---:|
| Workflow component | — | 834 KiB | 40.5 MiB |
| Additional resident memory per warmed run, 16 to 64 runs | — | 45.4 KiB | 8.51 MiB |
| Signal activation through the bridge | — | 7.0 µs | 1.06 ms |
| Replay worker setup | 0.003 s | 0.318 s | 4.054 s |
| Replay of the same 9,980 events | 2.46 s | 1.79 s | 4.47 s |
| Live workflow, 300 rounds | 15.19 s | 15.17 s | 15.18 s |

The Waspy workflow logic itself was 15.4 KiB. The component includes the
activation adapter and protobuf code. Waspy scaled at about 50 KiB per
additional run through 512 resident stores.

The benchmark used x86-64 Linux, the release Python bridge with LTO
disabled, Wasmtime 48.0.9 with Core's `OptLevel::None`, and the Waspy
compiler without Binaryen. Direct and replay figures are medians of three
trials. Each live figure is one run, with 300 signals, 300 successful
activities, and three timers on the same dev server version. All three
returned 90,300. The replay history was captured from the native SDK and
contained 1,400 signals, 1,400 activities, and 11 timers. The Waspy worker
also replayed its own 2,171-event live history.

## Compiler compatibility

- Waspy rejected the baseline workflow at the `temporalio.workflow` import.
  The compiler would need to recognize Temporal's decorators and runtime APIs.
- The standalone coroutine probe printed `22` after running two coroutines
  through `asyncio.gather`. It imported WASI `clock_time_get` and
  `poll_oneoff` for its timer. Temporal would need to drive task readiness and
  timers from activations. The workflow state machine in this spike yields by
  returning a command to Core.
- The Pydantic probe parsed a JSON string into an integer field and printed
  `42`. Waspy implements that subset in its compiler. The validator probe
  was rejected. The guest adapter uses integer JSON payloads.
- The raw ABI uses signed 32-bit Python integers. This affects Python programs
  that depend on CPython's arbitrary-precision integer semantics.

## Reproduce

Use the Waspy upstream revision
[`e09d3d8`](https://github.com/anistark/waspy/tree/e09d3d8c7b2bd29ed7880c6e766229d5659737fd).
Build the release compiler from that checkout with
`cargo build --release --locked --no-default-features --bin waspy`.
Initialize `temporalio/bridge/sdk-core` in this checkout and build the
Python bridge in release mode with `wasm-workflows` enabled. The guest
build requires Rust's `wasm32-unknown-unknown` target and a protoc that can
build the SDK Core protos.

From the SDK checkout:

```sh
root=scripts/wasm/waspy
out=/absolute/path/to/output
"$root/build.sh" /path/to/waspy "$out"
python "$root/bench.py" direct "$out/waspy.wasm" --counts 16 64 256 512
python "$root/bench.py" live --bundle "$out/waspy.wasm" \
    --server /path/to/temporal --history "$out/waspy-history.json"
python "$root/bench.py" replay --bundle "$out/waspy.wasm" \
    --history "$out/waspy-history.json"
```

Omit `--bundle` to use the native SDK. To build the CPython component,
install `componentize-py==0.25.1` in a build environment and stage the
pure-Python dependencies as described in the SDK WASM documentation.
Use that environment to run:

```sh
python scripts/build_workflow_wasm.py --source "$root/baseline" \
    --dependency-path /path/to/guest-dependencies \
    --workflow workflows:WaspyRoundTrip --output "$out/cpython.wasm"
```

The direct benchmark drives the bridge with serialized activation
protobufs. It times the bridge call, including Wasmtime and protobuf
handling, and samples Linux process PSS while all stores remain resident
after ten rounds of commands per run. The reported marginal memory is the
change in PSS divided by the change in run count. On glibc, the benchmark
releases free allocator pages before sampling. Measure each component
in a fresh process. Live timings include the client, server, worker,
durable timers, and activities. Replay timings exclude worker setup and
Wasm compilation and can use the same history across all three modes.
Use `--counts 16 64 128` for the CPython direct benchmark.

The compatibility probes can be run with Waspy and a WASI Preview 1
runtime. Compile the files in `probes/` with `waspy build --no-optimize`.
Use `waspy check` on the SDK baseline file to test the ordinary workflow
entry point.
