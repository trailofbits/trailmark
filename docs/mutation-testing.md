# Mutation testing

A mutation changes one expression in Trailmark. A test kills the mutant if
it fails on that change and the same test passes without it. Start with the
[reviewed campaign](../CONTRIBUTING.md#mutation-testing) to check the files
that pull requests exercise.

## Run a campaign

Use the [repository runner](../tests/run_mutations.py). It pins pytest-gremlins
1.14.3 and adapts private APIs. Run the adapter's control tests before upgrading.
`--workers=4` already enables parallel execution. Keep
`TRAILMARK_UPDATE_SNAPSHOTS` unset.

To focus on a file, pass one or more comma-separated source paths to
`--targets`, then list the test files. Add `--test-group=full` if those tests
lack the `mutation_fast` marker.

```bash
uv run python -m tests.run_mutations --targets=src/trailmark/models/source_paths.py \
    --report-dir=coverage/focus tests/test_source_paths.py
```

Inspect `coverage/focus/gremlins.json` for individual results. The gate scores
only reviewed and repository campaigns. To cover the entire repository,
omit the source and test filters.

```bash
uv run python -m tests.run_mutations --workers=4
uv run python -m tests.mutation_gate
```

Pull requests run one mutation campaign, using the fast pool and coverage
selection on the files in [the reviewed scope](../tests/mutation_baseline.json).
Runner and dependency changes do not expand pull-request mutation scope.
Both pushes to main and the workflow's manual trigger cover the whole repository.
New pushes supersede earlier mutation runs on the same PR or main. Manual
runs, reruns of older main commits and audits run independently.

## Interpret the result

Watch `coverage/gremlins/progress.jsonl` for confirmed outcomes during a run.
The journal may be incomplete. The gate uses the completed reports and
`run.json`. In CI, the final **Mutation Testing** check requires the baseline
and all 32 mutation shards to pass validation. It scores the campaign once.

The [campaign score](../tests/mutation_campaign.py) divides confirmed kills
by all assigned mutants. Survivors and timeouts earn no credit. Use the job
summary because the plugin's percentage includes timeouts. The gate allows
a drop of at most one percentage point from the reference for that scope.
At most 0.1% of all mutants may time out. Both limits use exact counts.

| Scope | Reference run | Confirmed kills | Minimum score (approx.) |
| --- | --- | ---: | ---: |
| Reviewed files | [PR #388](https://github.com/trailofbits/trailmark/actions/runs/52501052250) | 4,105 / 4,314 | 94.155% |
| Repository | [Main at 2286e7a](https://github.com/trailofbits/trailmark/actions/runs/52397588728) | 17,406 / 21,086 | 81.548% |

Errors, pardons, skipped files or instrumentation, missing tests, mismatched
inputs and incomplete or duplicate inventories invalidate a run, including
outside the reviewed scope. Review records identify known survivors without
changing their score. Record a reason and fingerprints of the function and
mutation. Review the exception again when the function changes.

### How a failure becomes a kill

Each mutant runs in a fresh process with a 600-second limit. Each mutant
and neutral verification subprocess gets a private pytest temporary directory.
After the mutants finish, a [neutral failure-prefix check](../tests/mutation_confirmation.py)
collects the same selected tests, runs through the failing test without the
mutation and includes fixture teardown. A matching complete order can reuse
the passing baseline. Otherwise, a successful longest prefix also validates
its shorter failure prefixes for that collection.

Both failure-prefix checks and the plugin's neutral timeout checks have
300 seconds. If a prefix check expires, each dependent mutant counts as a
timeout. Independent checks continue. A failed check or missing execution
evidence invalidates the campaign. A collection-time `SystemExit` counts
only if its traceback includes instrumented application code and the neutral
selection loads successfully. Harness failures and unrelated internal errors
remain errors.

## Reproduce a CI shard

CI runs 32 mutation shards concurrently with four workers each. Install the
`binary` extra and [native tools](../tests/fixtures/binary/README.md#running-native-checks).
CI sets `TRAILMARK_REQUIRE_BINARY_TOOLS=1` so missing native-image dependencies
fail the job. It syncs the locked environment once, then uses `uv run --no-sync`.

For coverage selection, one job runs the pool with neutral instrumentation
and per-test coverage. Shards reuse that baseline without replaying the clean
suite. Ordinary CI jobs run the clean tests. Local runs prepare their own
baselines by default.

To reproduce the first reviewed shard, prepare a 32-way plan, then use the
same one-based `--shard=INDEX/TOTAL` for the runner and gate. For a repository
run, omit `--reviewed` from both runner commands.

```bash
uv run python -m tests.run_mutations --reviewed --baseline-shard=1/1 \
    --plan-shards=32 --report-dir=coverage/gremlins/baselines
uv run python -m tests.run_mutations --reviewed --workers=4 --shard=1/32 \
    --baselines=coverage/gremlins/baselines
uv run python -m tests.mutation_gate --shard=1/32
```

Download shared baseline receipts from the baseline artifact. Copy
`baseline-1-of-1.json` and `coverage-plan.json` together and supply their
directory with `--baselines=PATH`. Use evidence from the same trusted run.
Source, packages, tool binaries, environment, test collection and runner
options must match. Missing, stale or incomplete receipts fail the run.

The [planner](../tests/mutation_shards.py) assigns full-pool fallbacks
individually and groups mutants with identical ordered test lists so they
can share a neutral check. It balances selected test counts across shards.
Without a planned baseline the runner deals each file's mutants round-robin.
The gate verifies each reported test selection against the saved plan.

To score all shards, put each `campaign.json` in a separate directory under
`coverage/outcomes`. Use `--scope=repository` for a repository campaign.

```bash
uv run python -m tests.mutation_campaign coverage/outcomes --shards=32 --scope=reviewed
```

## Understand test selection

Mutation campaigns use the fast pool by default (`--test-group=fast`). Run
`uv run pytest -q -m mutation_fast tests/` to check these tests on their own.
Ordinary CI runs every test. The pool determines which tests are eligible.
[Coverage selection](../tests/mutation_coverage.py) chooses among them for
each mutation.

- The runner selects tests that executed the line and attributes shared
  fixture setup and teardown to every consumer. Shared-helper mutants retain
  tests from every language that covers the line.
- Tests that replace tracing or run unknown child processes run for every
  mutant. The runner fingerprints native tools on `PATH` and at configured
  paths, including GNU and LLVM tools, C compilers and the Git executable
  for `git -C ROOT rev-parse HEAD`. Script wrappers and other Git commands
  remain opaque.
- Import-time and unmapped mutations use the entire pool. So do definition-time
  expressions, including dataclass fields and function defaults, even on lazy
  imports. Later tests can depend on a definition without executing it again.
- Within a subset, [component unit tests run first](../tests/mutation_order.py).
  Snapshot and binary model mutants start with `test_snapshots.py` and
  `test_binary_models.py` respectively when selected. Complete-pool fallbacks
  keep collection order. Use `--test-order=collection` to preserve that order
  in subsets too.

Use deterministic work bounds. The work counters use Python's monitoring API
alongside coverage. Avoid elapsed-time assertions, pytest timeout markers
and test subprocess deadlines. Simulate the clock for timeout tests. The suite
disables Hypothesis deadlines and generation-speed checks. Mutation runs use
deterministic examples without the example database.

CI sets `TRAILMARK_MUTATION_PRECOMPILE=1` for coverage runs. Set it for both
baseline and workers to reproduce this locally. Each job compiles instrumented
modules once. Each process loads its own active mutation. The [loader](../tests/mutation_precompile.py)
checks the interpreter, flags, origin and digests. Mismatches, compile warnings,
assertion rewriting and full selection use the original loader. The job
discards compiled code with its private temporary directory.

The summary shows command times, full-pool selections, test executions and
neutral checks. Startup measures time before the first test across successful
neutral checks, including collection. Parallel workers' times overlap.

## Compare test pools

`mutation-audit.yml` runs weekly on Monday at 06:00 UTC, on `v*` release tags
and on manual dispatch. Run it on each release candidate. It runs the fast
pool first, then the unfiltered reference so the pools share a ceiling of
32 runners. Each pool has its own baseline and 0.1% timeout limit.

Use separate report directories under `coverage/` or outside the checkout.
Compare reports on the exact checkout that produced them.

```bash
uv run python -m tests.run_mutations --workers=4 --report-dir=coverage/fast
uv run python -m tests.mutation_gate --report-dir=coverage/fast

# Compare pools with the same coverage selection.
uv run python -m tests.run_mutations --test-group=full --report-dir=coverage/full
uv run python -m tests.compare_mutations coverage/full coverage/fast --allow-coverage-reference

# Compare against every test for every mutant.
uv run python -m tests.run_mutations --test-group=full --test-selection=full --test-order=component --report-dir=coverage/reference
uv run python -m tests.compare_mutations coverage/reference coverage/fast
```

The unfiltered reference runs component tests first, retaining every test
as fallback and validating each complete neutral order. Full component audits
use eight baseline partitions (`--baseline-shard=INDEX/TOTAL`). Coverage and
collection-order references need one. A failed or expired order blocks that
partition and prevents mutant execution.

The comparison allows losses of up to 1% of the full reference's kills.
A candidate timeout on a reference kill counts as a lost kill. Extra candidate
kills do not offset lost kills. Use `--max-lost-kill-percent=0` to require
every reference kill. Invalid or inconclusive evidence always fails.
Investigate each loss. Restore the relevant test to the fast pool or add a
focused regression, then rerun the comparison.

To measure cost, configure the native tools and run three serial repetitions
per configuration, including baselines, confirmations and validation.

```bash
uv run python -m tests.benchmark_mutations --workers=4 --repeat=3 --output-dir=coverage/pool-benchmark
```
