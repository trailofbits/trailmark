# Contributing to Trailmark

## Setup

Requires Python >= 3.12, [uv](https://docs.astral.sh/uv/), Node.js/npm,
a C compiler (`cc`), and Python development headers. CI tests Python 3.12 through 3.15.

```bash
npm ci
uv sync --locked --all-groups
```

`npm ci` installs the pinned Tree-sitter CLI used to generate the bundled Circom,
Move, Rust, and Verus grammars. Its install script must be enabled; if your npm
configuration disables scripts, run
`npm rebuild tree-sitter-cli --ignore-scripts=false` before syncing.
See [docs/installation.md](docs/installation.md#from-a-git-checkout) for how
generated grammar sources are handled.

CI installs the locked npm package with scripts disabled, then downloads the
pinned generator through the authenticated GitHub release API. The shared
`setup-tree-sitter` action retries failed downloads at most three times and
verifies the executable version before installing it. This avoids stale public
download redirects while retaining the same generator pin.
The action also downloads the language-pack version in `uv.lock`, verifies its
parser bundle's size and SHA-256 against its manifest, and supplies a local
manifest URL. Parser loading during tests uses these verified local assets.
Package smokes resolve dependencies independently and stage assets for their
installed language-pack version before loading parsers.

Test and type-check jobs reuse generated C sources, headers and stamps from
an exact cache key tied to the platform, generator, build scripts and grammar
inputs. Only the first mutation baseline on a push to main writes this cache.
In every campaign, the first baseline shares a fresh bundle with the shards.
Each consumer verifies the stamps and
file hashes and regenerates missing or stale grammars with the pinned CLI.
Package and release builds generate their own sources. The bundle excludes
compiled bindings, Python environments, test results and mutation evidence.

## Running Checks

Run these checks before submitting changes:

```bash
# Lint and check formatting
uv run ruff check hatch_build.py install_grammar_generator.py src/ tests/
uv run ruff format --check hatch_build.py install_grammar_generator.py src/ tests/

# Type check
uv run --locked ty check

# Tests
uv run pytest -q tests/

# Check source-distribution guide selection and local-note exclusions
uv run --no-project --with hatchling python tests/sdist_smoke.py
```

Native-image tests require the `binary` extra and both GNU and LLVM tools.
Set `TRAILMARK_REQUIRE_BINARY_TOOLS=1` to fail on missing dependencies instead
of skipping those tests; `TRAILMARK_LLVM_OBJDUMP`, `TRAILMARK_LLVM_SYMBOLIZER`,
`TRAILMARK_GNU_OBJDUMP`, and `TRAILMARK_GNU_SYMBOLIZER` select explicit tools.
The fixture manifest and regeneration commands live in
[`tests/fixtures/binary/README.md`](tests/fixtures/binary/README.md).

`python -m tests.smoke_binary_projects --help` describes the optional pinned
arm64 library checks. Supply local builds and checkouts; the harness neither
downloads nor executes them. It compares executable coverage against
`llvm-readobj`, symbol boundaries against `llvm-nm`, and direct calls against
raw AArch64 instruction encodings. For a stripped image, `--reference-image`
supplies unstripped symbols only after every executable byte matches.
`--compare-graph` checks a graph exported by a separate process. Whole-tree
source-function counts include inactive code and are regression floors,
not build-specific source recall.

## Performance Comparisons

Benchmark full directory analysis, including entrypoint discovery, with:

```bash
uv run --locked python -m tests.benchmark_analysis /path/to/corpus --language python --repeat 7
```

Use the same unchanged corpus, path, Python version, and dependencies in both
checkouts, without concurrent tests or mutation workers. The runner warms up
grammar loading, reports every timing and the median, and fingerprints the
complete graph output with `graph_sha256`. Compare the fingerprints as well as
the timings; a speedup should preserve or explicitly account for graph changes.

## Mutation Testing

Trailmark uses a pinned pytest-gremlins runner to verify test suite quality.
Always use the repository runner rather than invoking the plugin directly.

```bash
# Mutate the files under review and gate the results
uv run python -m tests.run_mutations --reviewed --workers=4
uv run python -m tests.mutation_gate

# Full repository campaign
uv run python -m tests.run_mutations --workers=4
uv run python -m tests.mutation_gate
```

`--workers=4` already enables parallel execution. Reports are written to
`coverage/gremlins/`.
Each mutant and neutral verification subprocess gets a private pytest
temporary directory. Concurrent workers can use `tmp_path` without racing
to replace the same `pytest-current` link.
Confirmed execution outcomes are streamed to `coverage/gremlins/progress.jsonl`
for investigation during long campaigns. This journal can be incomplete; only
the completed reports and `run.json` establish results for the gate.

New pushes supersede earlier mutation runs on the same PR or on main.
Manual runs, reruns of older main commits, scheduled audits and release audits
run independently. CI synchronizes the locked environment once per job and
uses `uv run --no-sync` for later commands. Shard reports include their own
coverage plan. Download shared baseline receipts from the baseline artifact.

CI runs 32 mutation shards concurrently, each with four workers. Mutation
jobs install the `binary` extra and GNU and LLVM tools, and set
`TRAILMARK_REQUIRE_BINARY_TOOLS=1` so missing native-image dependencies fail
instead of silently skipping their tests. One preparation job runs the selected suite once
with neutral instrumentation and per-test coverage. The normal CI test jobs run
the clean suite.
Mutation jobs reuse its baseline receipt and coverage plan only when repository
inputs, Python packages, native tool binaries, relevant environment settings,
test collection, and runner configuration match. Missing, stale, or incomplete receipts fail the run.
The outer pytest session collects tests and dispatches mutations without replaying
the clean suite in each shard.
Each shard validates its assigned inventory, logs timeouts and new survivors in
reviewed functions, and uploads the full reports and a compact `campaign.json`.
The final `Mutation Testing` check requires the baseline job and all 32 mutation shards to pass
validation. It scores the combined outcomes once. A small shard has no separate
score threshold.

The coverage baseline assigns full-pool fallbacks individually, then groups
mutants with identical ordered test lists so they can share a neutral check.
Groups contain at most four mutants for reviewed files or eight for the
repository. Their total selected test count cannot exceed the pool size.
The planner assigns larger groups first, balancing selected test counts and
spreading split groups across shards. The baseline digest covers the queues.
Each shard and its gate check the assignments against the source inventory.
This changes where mutants run. Every mutant still runs in a fresh process.

To reproduce a CI partition, prepare a matching coverage plan with
`--plan-shards=32`. Pass the same one-based `--shard=INDEX/TOTAL` to the runner
and gate. Omit `--reviewed` on both runner commands for a repository campaign.

```bash
uv run python -m tests.run_mutations --reviewed --baseline-shard=1/1 \
    --plan-shards=32 --report-dir=coverage/gremlins/baselines
uv run python -m tests.run_mutations --reviewed --workers=4 --shard=1/32 \
    --baselines=coverage/gremlins/baselines
uv run python -m tests.mutation_gate --shard=1/32
```

Without a planned baseline the runner deals each file's mutants round-robin.
This remains the default for local runs and full-selection references.
Omitting `--shard` runs and gates a complete local campaign. To score a sharded
run, put each shard's `campaign.json` in its own subdirectory under
`coverage/outcomes` and run the following command. Use `--scope=repository`
for the entire repository.

```bash
uv run python -m tests.mutation_campaign coverage/outcomes --shards=32 --scope=reviewed
```

Local campaigns prepare their own coverage and baselines by default. For shared
preparation, run `--baseline-shard=1/1` with the same targets, tests, and test-order
setting. Copy `coverage/gremlins/baseline-1-of-1.json` and
`coverage/gremlins/coverage-plan.json` together into a directory and pass
`--baselines=PATH` to mutation runs. Preparation executes no mutants and creates
no gate report; evidence is written only after successful validation. Keep these
files within the same trusted campaign.

**Scope and gate.** Pull requests mutate the reviewed files named in
`tests/mutation_baseline.json`. Full repository campaigns run on pushes to main
and through the mutation workflow's manual trigger. The campaign score divides
confirmed kills by all assigned mutants. Survivors and timeouts earn no credit.
The upstream pytest-gremlins percentage includes timeouts, so use the final
job summary to read Trailmark's score.

The gate allows a drop of at most one percentage point from a fixed successful
run of the same scope. At most 0.1% of all mutants may time out. The checks
use exact counts before rounding for display.

| Scope | Reference run | Confirmed kills | Minimum score (approx.) |
| --- | --- | ---: | ---: |
| Reviewed files | [PR #388](https://github.com/trailofbits/trailmark/actions/runs/52501052250) | 4,105 / 4,314 | 94.155% |
| Repository | [Main at 2286e7a](https://github.com/trailofbits/trailmark/actions/runs/52397588728) | 17,406 / 21,086 | 81.548% |

Errors, pardons, missing tests, skipped files, mismatched inputs, and incomplete
or duplicate inventories invalidate the campaign, including outside the reviewed scope.
Review records identify known survivors in the logs. They do not change the
score. An exception requires a reason and a fingerprint of the function and
mutation. Changing that function requires reviewing its exceptions again.
Source hashes and mutation fingerprints use a canonical AST representation so
reviews remain valid across supported Python versions.
Runner and dependency changes do not expand pull-request mutation scope. Every PR
uses the fast pool with coverage-driven selection over the reviewed source files.
Scheduled, release-tag, and manual audits compare the full and fast pools across
the entire repository.

**How the runner works.** The runner pins pytest-gremlins 1.14.3 and uses its
pytest subprocesses and import handling, including fixtures, parametrized tests,
package metadata, and instrumentation in spawned child processes. Coverage-driven
test selection runs only tests observed to execute the mutated line, with shared
fixture setup and teardown attributed to every consumer. Tests that run unknown
child processes or replace Python tracing are retained for every mutant. Known
native GNU/LLVM tools, C compilers, and the fixed `git -C ROOT rev-parse HEAD`
provenance query are recognized through fingerprints of their executable contents.
Standard native tool names are discovered on `PATH` as well as through the
configured tool paths, so a skipped optional-tool probe does not retain the
entire test pool. Script wrappers remain opaque under those same names.
Other Git commands and Python or script wrappers remain opaque. Import-time and
unmapped locations use the entire selected test pool. Definition-time expressions,
including dataclass fields and function defaults, also use the entire pool when
a test imports a module lazily. Their effects can reach later tests without
executing the definition again.

Deterministic work counters use Python's monitoring API alongside coverage, so
they retain their work limits without replacing the coverage tracer or forcing
every mutant to run every work-counting test.

CI sets `TRAILMARK_MUTATION_PRECOMPILE=1` for coverage-driven runs. To opt in
locally, set it for both the shared baseline and the workers. Each job compiles
its own freshly instrumented modules once. Each subprocess still loads its
own modules and reads the active mutation at import time. The loader checks
the interpreter, compiler options, source origin and digests of both the
instrumented tree and compiled code. Pytest assertion rewriting, compile
warnings, mismatches and full-selection references use the original loader.
The job discards compiled code with its private temporary directory.

The campaign summary reports total, median and slowest mutation command times,
full-pool selections, test executions and neutral checks. The startup share
measures time before the first test across successful neutral checks, including
collection. Process times overlap on parallel workers. These measurements
do not affect scoring.

After mutant execution, ordinary test failures receive a neutral failure-prefix
check. The control collects the same selected tests, executes only through the
test that failed, and includes fixture teardown. Matching complete-pool orders reuse
the passing baseline. For each remaining selected collection, one successful
longest prefix also validates its shorter failure prefixes. These controls use
the same worker budget after the mutant pool closes. A failing neutral prefix
or missing execution evidence invalidates the campaign. If a control times out,
each dependent mutant counts as a timeout. Independent controls still run.
Survivors require no extra
test executions. The gate verifies each reported test selection against the saved plan.
The runner preserves exact parameter IDs and rejects skipped instrumentation.
Tests use deterministic work bounds rather
than wall-clock thresholds. The test suite has no elapsed-time assertions,
pytest timeout markers, or test subprocess deadlines. Hypothesis deadlines and
its generation-speed health check are disabled. Mutation campaigns also use
deterministic Hypothesis examples with its example database disabled, so coverage
collection and mutant execution use the same generated inputs. Test product timeout behavior
with a simulated clock and process; keep optional wall-clock measurements in
`tests/benchmark_analysis.py` or `tests/smoke_binary_projects.py`.
The adapter uses private plugin APIs; its control tests must pass before upgrading
the plugin.

Collection-time `SystemExit` counts as a kill only when its traceback includes
an instrumented application source and the unmutated test selection loads
successfully. Harness failures and unrelated internal errors remain errors.

Each mutant subprocess may run for 600 seconds so the complete fallback pool can
finish with four workers competing for CI resources. Both the plugin's neutral
timeout checks and the runner's failure-prefix controls have half that budget.

**Test ordering.** Within a coverage-selected subset, component unit tests run first,
stopping at the first failure. Shared-helper mutants retain tests from every
language that covers the mutation. Complete-pool fallbacks keep collection order so
they can reuse the shared neutral baseline. Tests stay in
their existing files; `tests/mutation_order.py` defines the ordering, and
unknown components keep collection order. Use `--test-order=collection` to
keep pytest's original order within each subset. Use `--test-selection=full` to
run every selected test against every mutant as a reference. Full mode validates
its distinct complete orders. Use `--baseline-shard=INDEX/TOTAL` to split those checks.
Full component audits use eight baseline partitions. Each order has half the mutant
timeout (300 seconds). A failed or expired order invalidates its partition and
prevents the mutation jobs from starting. Coverage selection and collection-order
references each need only one baseline partition.

Private helpers use their component test names without the leading underscore;
Python decorator helpers start with `test_python_decorator_bindings.py`.
Snapshot and binary model mutants start with `test_snapshots.py` and
`test_binary_models.py`, respectively, when those files are selected, followed by
any selected general model tests.
Snapshot mutants also prioritize binary and proxy round trips. Callable-reference
mutants prioritize binding-boundary and PHP callable tests; shared parser mutants
prioritize directory-linking regressions after their utility tests.

**Focusing a campaign.** Pass `--targets` with comma-separated source paths,
followed by the relevant test files. Use `--test-group=full` when those tests have
no `mutation_fast` marker.

Snapshot updates (`TRAILMARK_UPDATE_SNAPSHOTS=1`) are disabled during CI and
mutation runs; do not enable them there.

### Mutation test pools

Mutation campaigns use the fast pool by default. It marks existing tests with
`pytest.mark.mutation_fast`; tests stay in their original modules and ordinary CI
continues to run every test. Select it explicitly with `--test-group=fast`, or use
`--test-group=full` to run mutations against the full pool.

```bash
uv run pytest -q -m mutation_fast tests/
uv run python -m tests.run_mutations --workers=4 --report-dir=coverage/fast
uv run python -m tests.mutation_gate --report-dir=coverage/fast

# Full-pool comparison using the same coverage selection as routine mutation runs.
uv run python -m tests.run_mutations --test-group=full --workers=4 --report-dir=coverage/full
uv run python -m tests.compare_mutations coverage/full coverage/fast --allow-coverage-reference

# Unfiltered reference: test pool and coverage selection are independent controls.
uv run python -m tests.run_mutations --test-group=full --test-selection=full --test-order=component --report-dir=coverage/reference
uv run python -m tests.compare_mutations coverage/reference coverage/fast

# Optional controlled benchmark: three serialized repetitions per configuration.
# Configure the native tool paths listed above before starting this long benchmark.
uv run python -m tests.benchmark_mutations --workers=4 --repeat=3 --output-dir=coverage/pool-benchmark
```

Report directories must be distinct for independent campaigns; put them under
ignored `coverage/` or outside the checkout. Comparisons require the exact source
checkout that produced the reports. They reconstruct the complete mutation inventory,
validate disjoint shard coverage and matching inputs, and report each outcome
difference. A candidate timeout on a reference kill counts as a lost kill.
The benchmark includes clean baselines, instrumented coverage preparation,
collection, mutation execution, confirmations, and report validation. It includes
plain unsharded pytest-gremlins only as a measurement reference; normal mutation
work must use the repository runner. Result caching is disabled in these comparisons.

The seed pool comes from the v0.9.1 campaign's recorded failing-test witnesses.
These witnesses are candidates, not evidence that each test kills independently.
Keep integration tests and collection import witnesses that provide unique kills.
When an audit loses a kill, restore the relevant existing test to the marked pool
or add a small behavioral regression, then rerun the comparison. The default
comparison accepts lost kills up to 1% of the full reference's kills, including
exactly 1%. Extra candidate kills do not offset lost kills. Every difference
remains in the report, along with the loss percentage and pass/fail result.
Use `--max-lost-kill-percent=0` to require exact parity, or set another percentage
between 0 and 100 explicitly. Invalid or inconclusive evidence still fails
regardless of the loss budget. Do not expand
equivalent-mutant exceptions or narrow the mutated application to repair parity.
Timing measurements belong in the benchmark, never in correctness assertions.

Pull requests run one mutation campaign, using the fast pool.
`mutation-audit.yml` runs weekly on Monday at 06:00 UTC, on `v*` release tags,
and on its manual trigger.
Each audit runs the fast pool first, then the unfiltered full-pool reference,
so the pools share a ceiling of 32 runners. Run that
manual audit against each release candidate as well. Each pool uses 32 mutation
shards and its own matching baseline. The full reference runs component tests
first, retaining every test as fallback and validating each complete neutral
order. This lets bounded unit tests reject nonterminating mutants before a broader
parser example can hang. Audits allow at most 1% lost reference kills and apply
the 0.1% timeout limit to each pool. Investigate losses even within these limits.
Coverage-selected references require the explicit
`--allow-coverage-reference` comparison flag; the default comparison requires an
unfiltered full-pool reference.

## Audit artifacts

Keep implementations, minimized behavioral regressions, and concise decisions in
Git. Keep raw investigation reports, probe output, coverage inventories, mutation
reports, and copied source snapshots outside the checkout (for example,
`../trailmark-artifacts/`) or in the ignored `docs/audits/`, `pr-audits/`, and
`coverage/gremlins/` directories. Do not stage those directories with `git add -f`.
The [roadmap](docs/roadmap.md) summarizes the release-readiness audit; preserve
full evidence separately and turn individual findings into focused fixes and tests.

## Architecture

Trailmark has a parse layer followed by a three-layer analysis stack:

0. **Parse API** (`src/trailmark/parse.py`) -- public entry point for
   parsing files or directories into a raw `CodeGraph`. Lazily imports
   the appropriate language parser. Used directly for parse-only
   workflows and internally by `QueryEngine`.
1. **CodeGraph** (`src/trailmark/models/graph.py`) -- mutable data
   container holding nodes, edges, annotations, and entrypoints.
2. **GraphStore** (`src/trailmark/storage/graph_store.py`) -- wraps
   CodeGraph in a rustworkx `PyDiGraph` with bidirectional ID/index
   mappings. Validates node existence before mutations.
3. **QueryEngine** (`src/trailmark/query/api.py`) -- high-level facade
   that resolves names, delegates to GraphStore, and returns plain dicts.

Formal and Lean adapters share declaration indexes, import-visibility traversal,
and tiered unique lookup. Each adapter keeps its language's binding, visibility,
and execution rules. Pending references use private typed parse state on
`CodeGraph`; directory merges preserve that state until the frontend finalizes
its edges. The state is excluded from graph JSON. Frontends that resolve types
record their source files there so later merges cannot rebind raw type names.

Bundled grammars use one native C binding and discover their scanner/header
inputs through `bundled_grammar()`. Keep language provenance in each grammar's
notice or wrapper, and include every compiled input in the cache identity.

### Conventions

- **Missing-node queries return empty values** where practical. Factories and
  invalid-input paths may raise `ValueError` or exit via the CLI.
- **QueryEngine returns dicts**, GraphStore returns model objects.
- **Helper functions** like `_unit_to_dict()`, `_edge_to_dict()`,
  `_annotation_to_dict()` live at module level alongside their class.
- **Frozen dataclasses** for immutable data (`CodeUnit`, `CodeEdge`,
  `Annotation`). `CodeGraph` is mutable (not frozen).
- **No relative imports.** Use absolute imports from `trailmark.*`.

## Adding a New Language Parser

For optional replacements of an existing language frontend, use the
[parser plugin API](docs/plugins.md). Compiler dependencies and extraction stay
in separate packages; built-in parsers remain the default.

1. Create `src/trailmark/parsers/<lang>/parser.py` implementing the
   `LanguageParser` protocol from `src/trailmark/parsers/base.py`.
2. Register the parser in `_PARSER_MAP` and its file extensions in
   `_LANGUAGE_EXTENSIONS`, both in `src/trailmark/parse.py`.
3. Add tests in `tests/test_<lang>_parser.py`.
4. Add a row to the supported-language table in `docs/languages.md`, including the
   `--language` key.
5. If the language has entrypoint conventions, add a detector in
   `src/trailmark/analysis/entrypoints.py` and a row to the framework table in
   `docs/entrypoints.md`. Note behavior that needs explanation in
   `docs/languages.md`.

## Documentation

`README.md` is the landing page and the PyPI description. Reference material
lives in `docs/`:

| File | Covers |
| --- | --- |
| `docs/cli.md` | Subcommands, flags, output formats |
| `docs/python-api.md` | `QueryEngine` and `trailmark.parse` |
| `docs/constraints.md` | Constraint grammar, source evidence, agent workflow, conditional summaries |
| `docs/graph-model.md` | Node/edge kinds, IDs, proxies, directory parsing, linking |
| `docs/entrypoints.md` | Detection layers and `.trailmark/entrypoints.toml` |
| [Entrypoint study](tests/fixtures/entrypoints/README.md) | Pinned framework examples, scoring and offline reproduction |
| `docs/links.md` | `.trailmark/links.toml` |
| `docs/augmenting.md` | SARIF, weAudit, binary imports, annotations, preanalysis |
| `docs/binaries.md` | Native linked images, address ranges, disassembly, debug identities |
| `docs/call-resolution.md` | Resolution diagnostics and limits |
| `docs/languages.md` | Per-language behavior |
| `docs/parser-coverage.md` | Callable ownership, identity changes, grammar limits |
| `docs/plugins.md` | Optional parser backends, entry points, versioned plugin contract |
| `docs/exceptions.md` | Exception evidence, frontend capability matrix, security audit limits |
| `docs/roadmap.md` | Release-readiness priorities and archived audit provenance |
| `docs/skills-compatibility.md` | Skills integration gates and release preflight |
| `docs/installation.md` | Grammars, offline installs, Nix, checkouts |
| `docs/entrypoint-patterns.md` | Patterns for writing new entrypoint detectors |

`tests/test_docs.py` keeps these files in sync with the code. It checks that
every CLI subcommand, public `QueryEngine` method, language, and enum value is
documented, runs the guide examples, verifies relative links and anchors, and
pins specific statements of behavior to the guide that documents them. When
behavior changes, update the guide and the matching test in the same change.

Links in `README.md` use absolute `https://github.com/trailofbits/trailmark/blob/main/...`
URLs so they work on PyPI; links between files in `docs/` are relative.

## Preparing a release

Prepare changes on a `release/vX.Y.Z` branch. Keep the version in
`pyproject.toml` and `src/trailmark/__init__.py` consistent, and consolidate the
changelog into user-facing additions, behavior changes, fixes, and upgrade notes.
Date the release heading as `## X.Y.Z (YYYY-MM-DD)` before publishing.

Run the checks above, then build into a fresh directory and validate the artifacts
(replace `vX.Y.Z` with the intended tag):

```bash
uv build --out-dir dist/release
uv run python tests/release_preflight.py --tag vX.Y.Z --dist dist/release
```

The directory must contain exactly one wheel and one sdist. Preflight compares
the intended tag, package and runtime versions, dated changelog heading, wheel
metadata, and root sdist `PKG-INFO`. It does not create a tag or publish a release.

Install each artifact in its own environment and run the frontend smoke checks:

```bash
uv venv --python 3.15 /tmp/trailmark-release-wheel
uv pip install --python /tmp/trailmark-release-wheel dist/release/*.whl
/tmp/trailmark-release-wheel/bin/python tests/package_smoke.py tests/fixtures/kat
uv venv --python 3.15 /tmp/trailmark-release-sdist
uv pip install --python /tmp/trailmark-release-sdist dist/release/*.tar.gz
/tmp/trailmark-release-sdist/bin/python tests/package_smoke.py tests/fixtures/kat
```

Check that PyPI metadata lists the tested Python versions and documentation URL,
and that both artifacts contain the bundled grammar sources and license notices.
CI repeats package checks on Linux and macOS using Python 3.13 and 3.15.
For each installed artifact, CI stages verified parser assets matching that
environment's `tree-sitter-language-pack` version before the smoke check. The
publication workflow uses the same staging action; an unlocked artifact install
may resolve a newer dependency than the development lockfile.

After the release branch is reviewed and merged, a maintainer creates the tag and
publishes the GitHub release. That publication triggers
[the PyPI workflow](https://github.com/trailofbits/trailmark/actions/workflows/publish.yml),
which repeats preflight and installed-wheel checks before publishing the artifacts.
