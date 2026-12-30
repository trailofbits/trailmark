# Trailmark

[![CI](https://github.com/trailofbits/trailmark/actions/workflows/ci.yml/badge.svg)](https://github.com/trailofbits/trailmark/actions/workflows/ci.yml)
[![Mutation Testing](https://github.com/trailofbits/trailmark/actions/workflows/mutation.yml/badge.svg)](https://github.com/trailofbits/trailmark/actions/workflows/mutation.yml)

Trailmark turns source code into graphs of functions, types, calls, and other
relationships. It provides a foundation for agentic skills that review code,
analyze security, and generate tests.

Use the CLI or Python API to find entrypoints, trace call paths, and compare
revisions. Edges retain their confidence, and unresolved calls stay visible.

Built-in tree-sitter parsers remain the default. Optional
[parser plugins](https://github.com/trailofbits/trailmark/blob/main/docs/plugins.md)
can supply language-specific backends, such as Clang for C/C++, while retaining
the same graph and query APIs.

## How it works

```mermaid
flowchart LR
    A["Source files"] --> B["tree-sitter parsers"]
    A --> P["Optional parser plugins"]
    B --> C["CodeGraph"]
    P --> C
    C --> D["GraphStore (rustworkx)"]
    D --> E["QueryEngine"]
    E --> F["CLI / Python API"]

    classDef src fill:#007bff26,stroke:#007bff,color:#007bff
    classDef parse fill:#28a74526,stroke:#28a745,color:#28a745
    classDef data fill:#6f42c126,stroke:#6f42c1,color:#6f42c1
    classDef query fill:#ffc10726,stroke:#e6a817,color:#e6a817

    class A src
    class B,P parse
    class C,D data
    class E,F query
```

## Install

```bash
uv tool install trailmark   # CLI
uv add trailmark            # Python library
```

Requires Python &ge; 3.12. Trailmark downloads and caches most grammars on first use;
bundled grammars need a C compiler. See
[Installation](https://github.com/trailofbits/trailmark/blob/main/docs/installation.md)
for offline use, Nix, and building from a checkout.

These docs track `main`. Check the
[changelog](https://github.com/trailofbits/trailmark/blob/main/CHANGELOG.md)
for features available in your release.

## Quick start

```bash
# Summarize a project as JSON
trailmark analyze --summary --json --language auto path/to/project

# Find its entrypoints
trailmark entrypoints --language auto --json path/to/project
```

From Python:

```python
from trailmark.query.api import QueryEngine

engine = QueryEngine.from_directory("path/to/project", language="auto")
print(engine.callers_of("verify_signature"))
print(engine.entrypoint_paths_to("verify_signature"))
```

## Features

- [**Explore code**](https://github.com/trailofbits/trailmark/blob/main/docs/python-api.md).
  Query callers, callees, reachability, inheritance, type use,
  and Solidity storage access. Inspect the preprocessor conditions around
  C, C++, and Objective-C calls. Generate Mermaid diagrams.
- [**Find tangled calls**](https://github.com/trailofbits/trailmark/blob/main/docs/python-api.md#call-structure).
  Run `trailmark analyze --call-structure src` to find mutually recursive
  functions, see which calls create module cycles, and compare cyclomatic
  complexity with caller and callee counts.
- [**Review attack surface**](https://github.com/trailofbits/trailmark/blob/main/docs/entrypoints.md).
  Find registered handlers, script entrypoints, and public APIs. Inspect
  their trust levels, source evidence, and unresolved candidates.
- [**Save and compare analysis**](https://github.com/trailofbits/trailmark/blob/main/docs/cli.md#trailmark-diff).
  Reload complete snapshots or diff snapshots, directories, and git revisions.
  Compare calls, signatures, parameter bindings, findings, and entrypoints.
- [**Attach findings**](https://github.com/trailofbits/trailmark/blob/main/docs/augmenting.md).
  Import SARIF or weAudit results, add annotations, and run
  preanalysis for blast radius, privilege boundaries, and coarse taint.
- [**Read source contracts**](https://github.com/trailofbits/trailmark/blob/main/docs/python-api.md#source-contracts).
  Inspect explicit preconditions and postconditions with source spans,
  frames, termination measures, exceptional behavior, invariants, assertions,
  and assumptions. Coverage includes Dafny, F*, WhyML, Verus, Move, Kani,
  Hax, Prusti, Creusot, Anodized, and Rust and Python hacspec. Verus
  specifications without bodies have distinct, non-callable owners.
  Rust and Verus closures own their verification clauses.
  Query unresolved contract candidates separately.
- [**Review input constraints**](https://github.com/trailofbits/trailmark/blob/main/docs/constraints.md).
  Save portable claims and typed preconditions;
  summarize callers and wrappers under explicit assumptions.
- [**Inspect exceptions**](https://github.com/trailofbits/trailmark/blob/main/docs/exceptions.md).
  Query throws, handlers, and cleanup with source locations.
  Trace exceptions, error returns, diagnostics and termination through callers
  with `error_trace(name)` or `trailmark analyze --error-trace NAME PATH`.
  Compare failure evidence with `trailmark diff` to see which calls moved
  into or out of a handler's protected region.
  All built-in frontends report the evidence they can establish. Schema contracts
  and proof obligations have separate outcomes.
- [**Connect external evidence**](https://github.com/trailofbits/trailmark/blob/main/docs/links.md).
  Declare RPC, FFI, and subprocess links or import
  an external call graph.
- [**Inspect compiled code**](https://github.com/trailofbits/trailmark/blob/main/docs/binaries.md).
  Map linked ELF, Mach-O, and PE code to source and query
  bounded disassembly with the optional `trailmark[binary]` extra.

## Example graph

```mermaid
graph TD
    HR["app:handle_request"] -->|calls| A["app:Auth"]
    HR -->|calls| PV["proxy.unresolved:auth.verify"]
    HR -->|calls| P["app:process"]
    HR -->|calls| D["app:deny"]
    AV["app:Auth.verify"] -->|calls| CS["app:Auth._check_sig"]
    A -->|contains| AV
    A -->|contains| CS

    classDef fn fill:#007bff26,stroke:#007bff,color:#007bff
    classDef cls fill:#6f42c126,stroke:#6f42c1,color:#6f42c1
    classDef proxy fill:#dc354526,stroke:#dc3545,color:#dc3545

    class HR,P,D fn
    class A,AV,CS cls
    class PV proxy
```

Unresolved calls remain visible as proxy nodes. See the
[worked example](https://github.com/trailofbits/trailmark/blob/main/docs/graph-model.md#example)
for the source and queries behind this graph.

## Supported languages

Trailmark supports application, smart contract, and formal verification languages,
including Python, JavaScript/TypeScript, C/C++, Go, Rust, Solidity, and Lean.
Use `--language auto` for projects with multiple languages. The
[language guide](https://github.com/trailofbits/trailmark/blob/main/docs/languages.md#supported-languages)
lists every frontend, file extension, and language selector.

## Limitations

Source analysis uses syntax and conservative name resolution. Dynamic calls,
macros, and missing dependencies can leave gaps. Check
[parser coverage](https://github.com/trailofbits/trailmark/blob/main/docs/parser-coverage.md)
and [call resolution](https://github.com/trailofbits/trailmark/blob/main/docs/call-resolution.md)
before relying on a missing path.

## Documentation

[CLI reference](https://github.com/trailofbits/trailmark/blob/main/docs/cli.md)
· [Python API](https://github.com/trailofbits/trailmark/blob/main/docs/python-api.md)
· [Graph model](https://github.com/trailofbits/trailmark/blob/main/docs/graph-model.md)
· [All guides](https://github.com/trailofbits/trailmark/blob/main/docs/README.md)

## Agent skills

The [Trailmark plugin](https://github.com/trailofbits/skills/tree/main/plugins/trailmark)
provides workflows for context selection, code review, diagrams, and finding triage.
See [skills compatibility](https://github.com/trailofbits/trailmark/blob/main/docs/skills-compatibility.md)
when integrating Trailmark into a skill.

[Contributing](https://github.com/trailofbits/trailmark/blob/main/CONTRIBUTING.md)
· [Apache-2.0 license](https://github.com/trailofbits/trailmark/blob/main/LICENSE)
