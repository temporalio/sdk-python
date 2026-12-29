# Test history corpus

This experimental test infrastructure collects replay cases into an accumulating
local directory. The directory can live outside this checkout, including in a
separate Git repository.

## Opt in a test

Declare an importable, zero-argument factory returning a `Replayer`, then pass the
function directly to the marker:

```python
def make_replayer() -> Replayer:
    return Replayer(workflows=[ParentWorkflow, ChildWorkflow])


@pytest.mark.export_history(replay_factory=make_replayer)
async def test_parent_child(client): ...
```

One factory must support every collected execution from that test, including
children and continue-as-new, retry, and cron successors. Configure converters,
interceptors, plugins, and workflow runners explicitly in the factory as needed.
Factories cannot depend on live fixtures, closures, or lambdas. Secrets needed by
a factory must come from the replay environment, never the corpus.
Factories must be defined in the SDK's committed test sources.
Factory modules must resolve from the SDK repository root. Keep their test
directories importable as packages with `__init__.py`.

Tests whose executions need incompatible replay configurations should not opt in.
Only tests that pass setup, call, and teardown contribute cases. Histories may
be staged in memory before their environment shuts down or an execution is
deleted, but are discarded when the test fails or is skipped.

## Collect

```sh
poe test --export-histories=/path/to/corpus
# Or:
TEMPORAL_TEST_HISTORY_DIR=/path/to/corpus poe test
```

Explicit opt-ins cover workflow and activity behavior, client operations,
Event Groups, update-with-start, Nexus, workflow streams, Pydantic, and
time-skipping. Replay factories live in the test module that uses them, grouping
related workflows with compatible converters, runners, and other settings.

To collect opted-in tests:

```sh
poe test -m export_history --export-histories=/path/to/corpus
```

Opt-ins exclude tests that create no executions, deliberately cause
nondeterminism or deadlocks, rely on mutable process-global workflow state,
or switch between incompatible implementations/configurations for one
workflow type. Such tests need a reproducible factory before their histories
can join the corpus. Activities themselves are not executed during replay,
so activity tests can share their workflow fixture's replay factory even when
they register different activity implementations or executors.

Commit the test markers, factories, and workflow implementations before collecting.
Collection requires `tests/`, `scripts/`, `conftest.py`, `pyproject.toml`, and
`uv.lock` to match `HEAD`, including staged changes and nonignored new files.
The SDK implementation being tested may have working-tree changes.

Collection observes successful start, signal-with-start, update-with-start, and
reset RPCs made through Python SDK service clients during function-scoped fixture
setup, the test body, and teardown. It fetches complete paginated histories and
recursively follows recorded child starts and successor run IDs.

Starts in broader-scoped fixture setup, subprocesses, or server-side schedules
are outside this collection scope. Collection does not wait for abandoned
children or background workflows to finish: an open execution contributes the
history available at collection time, marked `closed: false`. Factories must
support these prefixes too. Collection does not terminate workflows or change
time-skipping behavior.
Executions without a completed workflow task are omitted: they contain no
durable workflow commands to replay. The runner explicitly skips such prefixes
in existing corpora rather than waiting for a task that never ran.
Directly stopping a bridge server, bypassing `WorkflowEnvironment.shutdown`, is
not supported.

Use the `--export-histories=...` spelling so pytest can discover the test
configuration even when the destination already exists outside the checkout.
The CLI option takes precedence over the environment variable. Normal runs do
not collect histories or validate factories. Export failures fail the test run;
they are not silently treated as missing coverage.

Export keys each recipe by the raw history, execution identity, and replay
sidecars. Only exact repeats share a directory; normalization and structural
comparison cannot remove a recording before replay.

Each export writes `export-report.json` and prints a terminal summary. The report
reconciles enrolled test IDs with their outcomes across pytest workers. Passing
tests account for every observed execution as exported, unprocessed, or outside
the requested `--export-history-environment`. Skips are reported separately.
If a passing test intentionally never reaches a workflow start, document why
with `no_start_reason` on its `export_history` marker; otherwise no observed
starts fail the fresh gate. The report also lists
unresolved static-analysis comparisons, which never discard cases.

PR and release capture both select `-m export_history` and export local-server
histories. PR capture runs the selected tests in the parallel checkout suite
and runs the unmarked tests separately. Release capture runs the same selection
serially using the installed release wheel. Both validate the report against
the actual manifests with `history_ci.py check --fresh` and replay every
manifest using `--require-all` before any publication comparison.

### Publication

After replay validation, publication requires both a structural fingerprint
from Core and matching Python provenance. CI builds the `core-history` CLI
from the exact `sdk-rust` commit pinned in
[setup-core-history](../../.github/actions/setup-core-history/action.yml).
For local use, check out that commit in `sdk-rust` and run
`cargo build --release --locked -p core-history --bin core-history` there.
Use the same executable for both corpora:

```sh
uv run python -m tests.history.dedup /path/to/new-cases \
  --against /path/to/approved/python \
  --core-history /path/to/sdk-rust/target/release/core-history \
  --output /path/to/new-cases/deduplication.json
```

The planner passes the original history files to Core. A per-history error or
unresolved Python source dependency is reported and keeps the case. A missing
tool or invalid tool response stops planning; there is no Python fallback.
SDK version, source commit, and test identity do not by themselves distinguish
otherwise equivalent cases.

Python compares the workflow and replay factory's source dependencies without
executing them. Import-time mutation cannot be reliably attributed to the name
it appears to modify, so the planner treats such initializers as unresolved.
Different wrappers may also prevent a match. Replay environments and the exact
bytes of archived storage payloads must match, independently of the Core
fingerprint. Neither history files nor archived payloads are rewritten.

Existing published cases are never automatically removed.
Cases listed in the SDK's expected-replay-failure policy are not used as baseline
representatives for fresh cases.

To inspect possible duplicates without changing the corpus:

```sh
uv run python -m tests.history.dedup /path/to/corpus \
  --core-history /path/to/sdk-rust/target/release/core-history \
  --output /tmp/duplicates.json
```

## Corpus format

```text
corpus/
  <producing-sdk-version>/
    <recipe-id>/
      <history-fingerprint>/
        manifest.json
        history.json
```

`history.json` is unmodified Temporal history JSON. `manifest.json` records:

- Schema and normalization versions.
- Producing SDK version and workflow environment.
- Parametrized pytest test ID and replay factory import path.
- Full SDK Git commit ID identifying the test sources (`source_revision`).
- Namespace, workflow type, workflow ID, concrete run ID, and whether the execution
  was closed.
- The normalized history fingerprint.
- For in-memory external storage, an optional `in_memory_storage` index mapping
  driver names and original claim keys to payload files and SHA-256 checksums.

### In-memory external storage

Collection snapshots payloads from `InMemoryTestDriver` and its subclasses.
The replay factory must construct the corresponding drivers with their original
names and configure the test's converters, codecs, and storage thresholds.
Histories keep their original external-storage references.

Payloads are stored in `payloads/<sha256>.payload` within each case, as exact
serialized `Payload` bytes. Identical objects within a case share one file, and
Git deduplicates identical file contents across cases. The payload index contributes
to the case fingerprint, so identical history JSON backed by different payloads
does not collapse into one case.

Before each history, replay restores its archived entries under the original keys
in the factory's drivers. Reads and new writes then use those drivers normally.
Restoration replaces the previous case's entries, including writes produced during
replay, so cases may reuse claim keys within a shared factory session.
Missing objects, checksum mismatches, conflicting captured claims, and missing
factory drivers fail validation.

S3 and GCS payload capture and restoration are not supported.

Manifests use schema version 2. Test code is resolved from `source_revision` in
the SDK repository.

Repeated runs append distinct cases within the same SDK version, source commit,
test case, factory, and workflow environment. Fingerprints normalize event
timestamps, identities, server task IDs, workflow/run/namespace/request IDs, task
queue names, auto-reset-point timestamps, recorded history byte-size counters,
and the server's initial workflow-task backoff. Identifier relationships are
preserved, and SDK flag lists are sorted.
Payload contents and metadata, event ordering, event references, command
durations, failures, worker version metadata, and SDK replay flag values are
retained. Deduplication is conservative, not a proof of behavioral equivalence;
workflows can observe some normalized values. Normalization rules are versioned.

Each case is written as a complete immutable directory.
There is no shared manifest to race over: local xdist workers can contribute to
the same directory, and the first representative of a duplicate wins. Distinct
checkouts or machines should collect locally, then combine their immutable
directories in an aggregation step. Ignore `.staging-*` directories if a process
was killed during export.

This layout can be committed to a separate Git repository. Release tags there
can preserve immutable corpus snapshots while subsequent commits grow the
corpus.

## CI and releases

CI checks two independent inputs on Linux/Python 3.11:

- The `history-replay` job builds the SDK from the checkout under test and replays
  the approved corpus pinned by `tests/history/corpus-ref`. It does not run the
  test suite. Missing recorded SDK commits are fetched from the SDK's `origin`
  remote.
- The existing Linux/Python 3.11 test-matrix entry exports histories during its
  local-server run, then replays those new cases. Time-skipping V2 tests still
  run normally, without exporting histories. Other matrix entries do not export
  histories.

To propose a corpus update, open an SDK PR changing `tests/history/corpus-ref`
to the full commit SHA of the reviewed `temporalio/sdk-history-corpus` snapshot.
The Linux/Python 3.11 `Replay approved history corpus` job uses the proposed pin.
Changes to the corpus default branch do not change SDK CI inputs.

The release workflow's `history_cases` job installs a verified release wheel,
runs export-enabled tests against the local server, and replays both the pinned
corpus and its new cases using that wheel. The launcher checks the installed
version and the Python/native module paths so checkout code cannot silently
replace the wheel. Empty output, missing environments, wrong producing versions
or source commits, and replay failures fail history validation.

History generation runs in parallel with package publication. Neither PyPI
publication nor draft-release creation depends on it. Validated cases are kept
as a workflow artifact for 90 days; a failed history job can be retried without
republishing the package.

After history validation and the PyPI smoke test succeed, `publish_history_corpus`
opens or reuses a `python-histories/<version>` PR in the corpus repository.
Existing case directories keep their first representative; reruns neither rewrite
them nor create duplicate PRs. Cases are never automatically removed.
Merging the corpus PR and opening the subsequent SDK pin-update PR are manual.

After fresh replay succeeds, generation attaches an artifact-local deduplication
plan against the pinned corpus. The complete fresh cases remain in the artifact.
Publication checks that each decision still refers to the exact case bytes
validated by generation. A changed or removed baseline representative causes the
fresh case to be appended instead; publication never loads SDK test code with its
App token. If every case is already represented, no corpus PR is needed. The plan
is not committed to the corpus.

### Publisher setup

Automatic corpus PRs require a GitHub App installed on
`temporalio/sdk-history-corpus`, with **Contents: write** and
**Pull requests: write** permissions. Configure these in `sdk-python`:

- Repository variable `HISTORY_CORPUS_APP_ID`.
- Actions secret `HISTORY_CORPUS_APP_PRIVATE_KEY`.

Only the separate publication job receives this narrowly scoped token; it does
not execute SDK tests or replay factories. Ordinary PR CI uses read-only access
and needs no publisher credentials. Until the App is configured, collection and
validation still run, the workflow emits a warning, and cases remain available
in the validated-history artifact for manual publication.

### Known replay incompatibilities

Replay is strict by default. The approved-corpus CI check explicitly supplies
`--expected-failures tests/history/expected-failures.json` for reviewed, existing
compatibility limitations. Rules name immutable cases, a specific error, and a
reason. Omit `python` when the failure is independent of the Python version;
otherwise, restrict it with a PEP 440 version range:
`==3.11.*` selects a minor series, `>=3.11,<3.13` selects a bounded range, and
`>=3.11` includes later supported versions. Use `sdk` with a PEP 440 range when
the exception depends on the SDK under test, not the producing SDK in the case
manifest. When both ranges are present, both must match. There are no wildcard
case selections or automatic additions.

`expected_failures` entries match a specific `NondeterminismError` message.
Entries with an explicit `phase: "replay"` also require a qualified exception
type and match the message prefix, allowing varying stack traces after that
prefix. `expected_load_failures` groups share an exception type, exact message,
reason, and optional version ranges across an explicit list of case paths.

The runner attempts every case. Expected replay failures are reported as `XFAIL`;
expected factory-import/configuration failures are reported as `XFAIL load` and
have not been replay-validated. A different error or failure phase, a session
failure, or an unexpected pass (`XPASS`) fails the job. A load exception also
fails if the case becomes loadable. Rules outside their Python version range are
inactive; stale case references, malformed policies, and overlapping active rules
are errors.

The same policy applies when a release wheel checks the approved corpus, but
**not** when CI or release collection replays freshly generated histories.
Those must pass without exceptions on their producing SDK/runtime.

## Replay

Replay uses the SDK installed in the Python environment running the command and
loads each case's workflow and factory code from its recorded `source_revision`:

```sh
uv run python -m tests.history.replay /path/to/corpus
# Run up to four replay processes:
uv run python -m tests.history.replay /path/to/corpus --jobs 4
# To resolve commits from another local SDK repository:
uv run python -m tests.history.replay /path/to/corpus --repository /path/to/sdk-python
```

This replays **every retained case**, including cases from older producing SDK
versions. Replaying with the producing SDK can help diagnose compatibility
failures.

`--jobs N` bounds concurrent child processes and defaults to `1`. Each source
commit is extracted once, and each factory's histories stay together in one
process to avoid repeating registration preparation. Work is balanced
approximately by history and workflow-type counts; distinct commits never share
an interpreter. Choose concurrency to fit CI CPU and memory limits. Output order
is unspecified with multiple workers; any failed worker makes the overall
command fail.

The SDK repository must contain every recorded commit. The runner reads test
sources from those Git commits into temporary directories, then starts worker
interpreters for each commit. Each imports the installed SDK first, loads the
committed factories and workflow code, and replays histories independently. A parent's
replay does not replay its children.
Within each commit, cases sharing a factory use one factory invocation and one
SDK replay iterator. This amortizes worker creation and sandbox registration
across histories; workflow instances remain distinct. Factory-provided codecs,
interceptors, plugins, and runners therefore have the same shared lifetime as
when using the SDK's multi-history replay API.
Loading/configuration failures are reported separately from replay failures;
either produces a nonzero exit status. No Temporal server is required.
Nondeterminism is reported per case and does not stop the remaining histories.
If a replay stream itself fails, its unreported cases fail explicitly, and other
factory groups are still checked.

The default repository is the SDK checkout containing the runner. Git objects
are read locally; fetch any missing commits before replay. Replay reads committed
sources regardless of working-tree changes in that repository.

Only replay trusted corpora: importing factories executes committed Python code.
Dependencies required by old test modules must be available in the replay
environment. The commit's dependency files document the producing dependencies.
Source compatibility with later Python/SDK versions is not guaranteed, and load
failures may require maintenance independently of replay determinism.
