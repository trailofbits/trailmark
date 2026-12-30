# Contributing to Trailmark

Start with a small example that shows the behavior you want to change.
Include the input and the expected graph or command output in your PR.

## Setup

You need Python >= 3.12, [uv](https://docs.astral.sh/uv/), Node.js with npm,
a C compiler (`cc`) and Python development headers. CI tests Python 3.12 through 3.15.

```bash
npm ci
uv sync --locked --all-groups
```

If npm disables install scripts, run `npm rebuild tree-sitter-cli --ignore-scripts=false`
before syncing. See [building from a checkout](docs/installation.md#from-a-git-checkout)
for the grammar requirements.

## Running checks

Run the relevant test file while working, then check the whole change before
submitting it.

```bash
uv run --locked ruff check hatch_build.py install_grammar_generator.py src/ tests/
uv run --locked ruff format --check hatch_build.py install_grammar_generator.py src/ tests/
uv run --locked ty check
uv run --locked pytest -q tests/
```

For native images, install GNU and LLVM tools. Run the native tests with the
binary extra and require both toolchains so missing tools fail the check.

```bash
TRAILMARK_REQUIRE_BINARY_TOOLS=1 uv run --locked --extra binary pytest -q tests/test_native_binary.py tests/test_binary_models.py
```

See the [native fixtures](tests/fixtures/binary/README.md) for tool paths,
regeneration and comparisons against a reference image.

## Mutation testing

To run the same source scope as a pull request, use the repository runner
and check the results.

```bash
uv run python -m tests.run_mutations --reviewed --workers=4
uv run python -m tests.mutation_gate
```

The [mutation guide](docs/mutation-testing.md) explains how to target one file,
read the campaign score, reproduce a CI shard and compare test pools. Keep
snapshot updates disabled during CI and mutation runs.

## Performance comparisons

```bash
uv run --locked python -m tests.benchmark_analysis /path/to/corpus --language python --repeat 7
```

Use the same corpus, path, Python version and dependencies in both checkouts.
Stop other test and mutation workers first. Compare the median times and the
`graph_sha256` fingerprints of the complete graph output. Explain any output
differences before drawing conclusions about speed.

## Architecture

The [parse API](docs/python-api.md#parsing-only) builds a mutable `CodeGraph`.
`GraphStore` indexes the graph and validates changes. `QueryEngine` resolves
names and returns JSON-compatible results. Test the layers your change affects.

## Adding a new language parser

1. Implement `LanguageParser` from `src/trailmark/parsers/base.py` in
   `src/trailmark/parsers/<lang>/parser.py`. To replace an existing frontend
   outside this repository, use the [plugin API](docs/plugins.md).
2. Register the parser and its extensions in `_PARSER_MAP` and
   `_LANGUAGE_EXTENSIONS` in `src/trailmark/parse.py`.
3. Add focused tests and a [known-answer fixture](tests/fixtures/kat).
   Check who owns each call and what stays unresolved. Include a case where
   a similar name must resolve differently.
4. Add the selector and extensions to the [language table](docs/languages.md#supported-languages).
   For entrypoints, add a detector in `src/trailmark/analysis/entrypoints.py`
   and document its [rules and limits](docs/entrypoints.md).

## Documentation

Use the [guide index](docs/README.md) to find the topic. When behavior
changes, update the guide and its check in `tests/test_docs.py`. For user-visible
changes, add a brief note under `## Unreleased` in [CHANGELOG.md](CHANGELOG.md).
Describe what users can do or what they may need to change.

Keep the README short. Use absolute GitHub URLs there so links work on PyPI.
Use relative links between guides. When adding a guide, link it from the
index and list it in `pyproject.toml` and `tests/sdist_smoke.py`. Check the
source distribution before submitting.

```bash
uv run --no-project --with hatchling python tests/sdist_smoke.py
```

## Audit artifacts

Commit minimized regression tests and the fixes they justify. Keep raw reports,
probe output and source copies outside the checkout or in the ignored
`docs/audits/`, `pr-audits/` and `coverage/gremlins/` directories.

## Preparing a release

Follow the [CI and release guide](docs/ci-and-release.md#preparing-a-release)
to reconcile the changelog, check the version and test both distributions
before publishing.
