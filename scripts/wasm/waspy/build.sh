#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 ]]; then
    echo "usage: $0 /path/to/waspy /path/to/output" >&2
    exit 2
fi
compiler=$(realpath "$1")
output=$(realpath -m "$2")
target_dir=$(realpath -m "${CARGO_TARGET_DIR:-$output/target}")
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
mkdir -p "$output"

"$compiler" build "$here/workflow_logic.py" --no-optimize -o "$output/workflow.core.wasm"
cargo build --locked --manifest-path "$here/Cargo.toml" --target-dir "$target_dir" \
    --release --target wasm32-unknown-unknown --lib
cargo run --locked --manifest-path "$here/Cargo.toml" --target-dir "$target_dir" \
    --release --bin componentize -- \
    "$target_dir/wasm32-unknown-unknown/release/temporal_waspy_spike.wasm" \
    "$output/workflow.core.wasm" "$output/waspy.wasm"
