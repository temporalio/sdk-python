# Test history corpus

Workflow replay checks whether a Python SDK can reproduce the decisions in a
recorded Temporal workflow history. This guide explains how SDK tests export
those histories and how to replay them against another SDK build. Each case
contains the original history and enough information to load the workflow code
and replay configuration that produced it. A collection of these cases is a
history corpus.

Run the commands below from an SDK checkout with the dependencies and Rust
extension installed. See [local SDK development setup](../../README.md#local-sdk-development-environment).

## Opt in a test

Declare an importable, zero-argument factory returning a `Replayer`, then pass the
function directly to the marker:

```python
import pytest
from temporalio.worker import Replayer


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

Run the ordinary suite with export enabled, or select only opted-in tests:

```sh
poe test --export-histories="$PWD/build/test-histories"
poe test -m export_history --export-histories="$PWD/build/test-histories"
```

Without `-m export_history`, unmarked tests still run but do not export. You
can also set `TEMPORAL_TEST_HISTORY_DIR` instead of using `--export-histories`.
The output is local; collecting cases does not publish them.

Leave tests that require a dedicated time-skipping environment unmarked.
CI and release collect local-server cases; tests that also work on a local
server can opt in without changing how they run in the time-skipping suite.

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

A marked test can pass without exporting a history. CI checks the exported
cases directly, and source analysis runs only during publication planning.

## Deduplicate histories for publication

After replay validation, publication requires both a structural fingerprint
from Core and matching Python provenance. CI builds the `core-history` CLI
from the exact `sdk-rust` commit pinned in
[setup-core-history](../../.github/actions/setup-core-history/action.yml).
For local use, check out that commit in `sdk-rust` and run
`cargo build --release --locked -p core-history --bin core-history` there.
Use the same executable for both corpora:

```sh
uv run python -m tests.history.dedup /path/to/new-cases \
  --against /path/to/sdk-history-corpus/python \
  --core-history /path/to/sdk-rust/target/release/core-history \
  --output /path/to/new-cases/deduplication.json
```

The planner passes the original history files to Core. A per-history error or
unresolved Python source dependency is reported and keeps the case. A missing
tool or invalid tool response stops planning; there is no Python fallback.
SDK version, source commit, and test identity do not by themselves distinguish
otherwise equivalent cases.

Python compares the workflow and replay factory's source dependencies without
executing them. Module-level calls, expressions, and assertions are compared
in order, along with their dependencies, even if replay does not read their
results. A call could have changed another binding. Untracked
effects, dynamic imports, and unsupported assignments still prevent a match.
Different wrappers may also prevent a match. Replay environments and the exact
bytes of archived storage payloads must match, independently of the Core
fingerprint. Neither history files nor archived payloads are rewritten.

The release planner matches repeated recordings from the same test in a
replay-validated batch before running source analysis on each repeat. The test
ID, SDK version, source commit, replay factory, workflow type, server
environment, Core fingerprint, and archived payloads must all match. The
first case still goes through source analysis for comparison with the
existing corpus and other tests in the batch.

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
      <case-id>/
        manifest.json
        history.json
```

`history.json` is unmodified Temporal history JSON. `manifest.json` records:

- Manifest schema version.
- Producing SDK version and workflow environment.
- Parametrized pytest test ID and replay factory import path.
- Full SDK Git commit ID identifying the test sources (`source_revision`).
- Namespace, workflow type, workflow ID, concrete run ID, and whether the execution
  was closed.
- The history fingerprint used as the case ID. New exports derive it from the
  raw history, execution identity, and storage references; older cases retain
  their original IDs and `normalization_version` metadata.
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

CI checks two sets of histories on Linux with Python 3.11:

- **Existing histories.** The **Replay Python history corpus** job builds
  the SDK under test and replays histories under `python/` on `main` of
  [temporalio/sdk-history-corpus](https://github.com/temporalio/sdk-history-corpus).
  It fetches missing recorded SDK commits from the SDK checkout's `origin`
  remote. It does not run the SDK test suite.
- **Fresh histories.** The ordinary Linux/Python 3.11 local-server test run
  exports histories from opted-in tests. A subsequent step replays those
  histories against the same SDK build without rerunning the tests. The
  time-skipping run and other matrix entries do not export.

The replay checks report failures without blocking SDK merges. Capture errors
during the ordinary test run can still fail that run. The history replay job
records the exact corpus commit in its summary. To reproduce it locally, use
Python 3.11 and the same SDK revision, then run:

```sh
git clone https://github.com/temporalio/sdk-history-corpus.git ../sdk-history-corpus
git -C ../sdk-history-corpus checkout <corpus-commit-from-job-summary>
uv run python .github/scripts/history_ci.py fetch-sources ../sdk-history-corpus/python
uv run python -m tests.history.replay ../sdk-history-corpus/python --jobs 4 \
  --expected-failures tests/history/expected-failures.json
```

### Release collection

The release workflow installs the verified wheel, runs export-enabled tests
against the local server, and uses the wheel to replay both the existing corpus
and the fresh exports. It verifies the installed version and module paths so
the checkout's SDK cannot silently replace the wheel. Missing exports,
provenance mismatches, and unexpected replay failures stop the corpus update.
They do not block PyPI publication or GitHub release-draft creation.

Both CI and release require at least one fresh local history from the expected
SDK source commit and use `--require-all` so a skipped or failed replay does
not pass validation. After release replay succeeds, the workflow saves the
fresh cases and a deduplication plan as an artifact for 90 days.

After the PyPI smoke test passes, the publisher uses the plan to propose a PR
from `python-histories/<version>` in the corpus repository. It checks the
validated case bytes again. If a matching case changed or was removed from the
repository in the meantime, the fresh case is appended instead. If every
case is already represented, no PR is needed. The publisher never loads SDK
test code with its App token or commits the plan. Review and merge the corpus
PR there; the next SDK run picks it up without a pin update.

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

Replay is strict by default. The history replay job explicitly supplies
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

The same policy applies when a release wheel checks the existing corpus, but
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

This attempts every retained case, including cases from older SDK versions.
Replaying against the producing SDK can help diagnose compatibility failures.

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
unless they match an explicit exception, either produces a nonzero exit status.
No Temporal server is required.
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
