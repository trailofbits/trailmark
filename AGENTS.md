# Agents

Trailmark parses source into directed graphs of declarations, calls and
semantic evidence. Use the [README](README.md) for the public feature list,
the [language table](docs/languages.md#supported-languages) for frontend keys
and the [contributor guide](CONTRIBUTING.md) for setup and checks.

## Agent Skills

The [Trailmark plugin](https://github.com/trailofbits/skills/tree/main/plugins/trailmark)
in `trailofbits/skills` provides agent workflows for using Trailmark. When a
task calls for graph analysis, select the skills that match it:

| Task | Skills |
| --- | --- |
| Build and query code graphs | [trailmark](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/trailmark/SKILL.md) |
| Gather bounded source context | [slicing-code-context](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/slicing-code-context/SKILL.md) |
| Review structural changes | [graph-evolution](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/graph-evolution/SKILL.md), [trailmark-review-gate](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/trailmark-review-gate/SKILL.md) |
| Triage findings and related variants | [trailmark-finding-triage](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/trailmark-finding-triage/SKILL.md), [trailmark-variant-neighborhood](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/trailmark-variant-neighborhood/SKILL.md) |
| Generate diagrams | [diagramming-code](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/diagramming-code/SKILL.md) |
| Triage mutation survivors | [genotoxic](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/genotoxic/SKILL.md) |

The plugin README covers installation and compatibility. Check the installed
Trailmark version and follow the selected skill's feature gates.

When analyzing C-family source with macros or conditional compilation, follow the
[preprocessing limitations and agent workarounds](docs/parser-coverage.md#c-family-preprocessing-limitations).
Check diagnostics and expected source declarations before trusting graph coverage.
Config overrides cannot restore a function that the parser omitted.

## Follow the data through the graph

Start at the layer that owns the behavior. Add tests for each layer you change.
Paths below are relative to `src/trailmark/`.

1. **Parse.** `parse.py` registers frontends and exposes file and directory
   parsing. A parser implements `LanguageParser` in `parsers/base.py`. Shared
   traversal and linking live in `parsers/_common.py`.
2. **Record.** `models/graph.py` owns mutable `CodeGraph` data. Use frozen
   dataclasses for units, edges and annotations. Analysis passes in `analysis/`
   usually store derived results as annotations or named subgraphs.
   Preserve [annotation sources](docs/augmenting.md), including `llm`,
   `docstring`, `manual`, `preanalysis`, `sarif:<tool>` and `weaudit:<author>`.
3. **Index.** `storage/graph_store.py` wraps the graph in a rustworkx
   `PyDiGraph`. Validate node IDs before mutations. Return model objects
   and node IDs here.
4. **Query.** `query/api.py` resolves names and returns JSON-compatible
   results. Use `models/lookup.py` for ranking shared with diagrams.
   Return empty collections or `False` for missing nodes where practical.
   Factories and invalid inputs may raise `ValueError` or exit through the CLI.

Use absolute imports from `trailmark.*`. Keep conversion helpers such as
`_unit_to_dict()` at module level. Cover changes to public results in the
relevant model, storage, query and CLI tests.

## Change a frontend

- Follow the [new parser checklist](CONTRIBUTING.md#adding-a-new-language-parser).
  Keep compiler-backed replacements in separate [plugins](docs/plugins.md).
- Check the exact caller, target, location and confidence of each changed edge.
  Use `certain`, `inferred` or `uncertain` consistently with the
  [graph model](docs/graph-model.md). An empty diagnostic list alone cannot
  establish that a declaration or call survived parsing.
- Preserve [node identity](docs/graph-model.md#node-ids) through directory
  merges. Test collisions with a second declaration and assert which calls
  belong to each. A test that counts declarations alone can miss swapped owners.
- Keep pending references and resolved type files in the private parse state
  until the frontend finishes linking. Preserve it through merges and keep it
  out of graph JSON. Formal and Lean adapters share declaration indexes,
  import traversal and tiered lookup. Apply each language's own scope rules.
- For a [bundled grammar](docs/installation.md#bundled-grammars), record the
  upstream revision and local changes in its notice or wrapper. Include
  every compiled input in the cache identity in `tree_sitter_custom/_native.py`.
  Check scanner and header dependencies when changing `bundled_grammar()`.

## Verify a change

- Start with a minimal regression that fails on the original behavior.
  Include a negative control. For a binding change, try a shadowed name or
  a declaration in a second file. For diffs, compare two different inputs
  and check both the changed evidence and what must stay the same.
- Use deterministic work bounds for loops. Use a simulated clock and process
  for timeout behavior. Keep wall-clock measurements in benchmarks.
- Run the [contributor checks](CONTRIBUTING.md#running-checks). For native
  images, require the toolchains so skipped tests cannot hide a missing tool.
- Use the [repository mutation runner](CONTRIBUTING.md#mutation-testing).
  Its `--workers` option already runs tests in parallel. Keep
  `TRAILMARK_UPDATE_SNAPSHOTS` disabled in CI and mutation campaigns.
  When reproducing a shard, use its matching baseline and coverage plan.
  See [reproduction and scoring](docs/mutation-testing.md) for exact commands.
- Keep raw reports, probes and source copies [out of Git](CONTRIBUTING.md#audit-artifacts).
  Commit the smallest regression and the fix. Never force-add audit directories.

## Update documentation

Use the [guide index](docs/README.md) to find the topic.
Update its matching check in `tests/test_docs.py` with the behavior. Preserve
the distinction between source evidence, inferred relationships and unknowns.
For user-visible changes, add a short note to the Unreleased section of
[CHANGELOG.md](CHANGELOG.md). Keep the README quick start runnable on the
published package. Link to detailed guides instead of copying them into the
landing page.
