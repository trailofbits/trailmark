# Trailmark documentation

[Install Trailmark](installation.md) and try the [quick start](../README.md#quick-start)
to summarize a project, list entrypoints and find callers of a function.
These guides track `main`. Check the [changelog](../CHANGELOG.md) for your release.

## Analyze a project

- [Choose a language](languages.md#supported-languages) by its CLI key, check
  file extensions and see what each parser extracts.
- [Use the CLI](cli.md) to select source files, generate diagrams or
  [compare two revisions](cli.md#trailmark-diff).
- [Use the Python API](python-api.md) to query paths, inspect
  [source contracts](python-api.md#source-contracts) and save snapshots.
- [Find entrypoints](entrypoints.md) that Trailmark detects automatically
  or declare additional handlers in `.trailmark/entrypoints.toml`.

## Understand a result

| Question | Where to look |
| --- | --- |
| What does an edge mean? | Check node IDs, edge kinds and confidence in the [graph model](graph-model.md). |
| Why does a path stop at a proxy? | Use the [call resolution report](call-resolution.md) to find calls with unknown targets. |
| Which declarations might be missing? | Check [parser coverage](parser-coverage.md) for language-specific limits and workarounds. |
| Where is an error handled? | [Trace failures through callers](exceptions.md#tracing-errors-through-callers) and check for gaps in the trace. |
| Do callers satisfy a precondition? | [Describe input constraints](constraints.md) and review caller summaries under those assumptions. |

## Connect other tools

- [Attach findings and annotations](augmenting.md) from SARIF, weAudit or your own analysis.
- [Link separate components](links.md) across RPC, FFI and subprocess boundaries.
- [Map compiled code to source](binaries.md) for ELF, Mach-O and PE images.
- [Select or implement a parser plugin](plugins.md) for a language.
- [Check compatibility with agent skills](skills-compatibility.md) before relying on a query.

## Contribute to Trailmark

Start with the [contributor guide](../CONTRIBUTING.md) for setup and local checks.

- Compare [entrypoint patterns](entrypoint-patterns.md) with
  [current framework coverage](entrypoints.md#framework-coverage) before adding a detector.
  The [entrypoint study](../tests/fixtures/entrypoints/README.md) records results on real projects.
- [Run mutation tests](mutation-testing.md), interpret the score or reproduce a CI shard.
- [Check a build or prepare a release](ci-and-release.md) with the same checks as CI.
- Read the [release roadmap](roadmap.md) for earlier findings and implementation priorities.
