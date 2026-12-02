# Trailmark

[![CI](https://github.com/trailofbits/trailmark/actions/workflows/ci.yml/badge.svg)](https://github.com/trailofbits/trailmark/actions/workflows/ci.yml)
[![Mutation Testing](https://github.com/trailofbits/trailmark/actions/workflows/mutation.yml/badge.svg)](https://github.com/trailofbits/trailmark/actions/workflows/mutation.yml)

Trailmark parses source code into a graph of functions, types, calls, and
other relationships, then lets you ask structural questions about it:

- Which entrypoints can reach this function, and along which call paths?
- What changed in the attack surface between two commits?
- Which functions write this Solidity storage variable?
- Where did call resolution stop, so that reachability results are incomplete?

It parses the [supported languages](https://github.com/trailofbits/trailmark#supported-languages) through
[tree-sitter](https://tree-sitter.github.io/),
stores the graph in [rustworkx](https://www.rustworkx.org/), and exposes it
through a command-line tool and a Python API. Trailmark was built for security
review: every edge records whether it came straight from syntax or from a
heuristic, and calls it could not resolve stay in the graph.

Trailmark's long-term vision is to provide a stronger foundation for agentic
skills. Its graph and APIs give those skills reusable structural evidence for
security analysis, code review, and test generation.
[Genotoxic](https://github.com/trailofbits/skills/blob/main/plugins/trailmark/skills/genotoxic/SKILL.md)
uses this foundation to triage mutation testing results and prioritize fuzzing.

## Features

- **Code graphs.** Functions, methods, classes, structs, traits, contracts, and
  modules, connected by calls, inheritance, containment, and type use.
  `--language auto` merges every supported language in a tree into one graph.
- **Attack surface.** Framework-aware entrypoint detection (Flask, FastAPI,
  Spring, ASP.NET Core, actix-web, NestJS, Elysia HTTP registrations, Solidity visibility, and more), each
  tagged with a trust level and asset value. Override or extend detection with
  `.trailmark/entrypoints.toml`.
- **Entrypoint evidence.** Inspect callable and declarative references, executable
  file bodies, and unresolved candidates with source provenance. References stay
  separate from execution. Select additional source roots with explicit exclusions.
  Python import bindings can link calls across explicitly selected roots.
- **Reachability.** Direct callers and callees, transitive slices, and bounded
  call paths from entrypoints to a target.
- **Reusable analysis.** Save and reload complete, versioned analysis snapshots
  with annotations, call locations, entrypoint evidence, and source fingerprints.
  Export them from the CLI with `analyze --snapshot`; add `--preanalysis` to
  retain blast-radius, privilege-boundary and taint annotations and subgraphs.
- **Structural diffs.** Compare saved snapshots, directories or git refs and report added or
  removed declarations, signature and type changes, call-edge confidence changes,
  and entrypoints. Evidence diffs also track annotations, named subgraphs, call
  occurrences, parse diagnostics and entrypoint evidence across checkout paths.
- **Diagrams.** Mermaid call graphs, class hierarchies, module dependencies,
  containment views, complexity maps, and entrypoint-to-target flows.
- **Findings on the graph.** Import SARIF and weAudit results, attach your own
  annotations, and run preanalysis passes (blast radius, privilege boundaries,
  coarse taint) that store their results as annotations and named subgraphs.
- **Visible gaps.** Calls that cannot be resolved become proxy nodes instead of
  disappearing, and `trailmark analyze --resolution` counts them.
- **Constraint annotations (unreleased).** Retain source-located call arguments,
  save typed input claims, and query conditional callee summaries with explicit
  assumptions. Preserve claims across unrelated file edits and inspect specific
  stale reasons for changed source, bindings or signatures. Summaries retain
  each incoming route's predicate, assumptions and gaps, with proposed assumptions
  for review. Compare explicit policies with bounded entailment, including
  substring exclusion, and retain typed preconditions with signature freshness.
  Export portable claim files with named-root evidence and import them with explicit
  stale and orphan reports.
  Review sidecars and summaries with `trailmark constraints`.
  Propagate explicitly recorded caller parameters through wrappers with bounded
  traversal and separate completeness assumptions for each upstream wrapper.
  Inspect caller inventories with incoming confidence, unresolved candidates and
  declared visibility before choosing completeness assumptions.
  Use conservative signature profiles for nine languages, with separate arity,
  receiver, dispatch and value-conversion checks.
  See [constraint annotations](https://github.com/trailofbits/trailmark/blob/main/docs/constraints.md).
- **Exception evidence.** Inspect source-located throws, rethrows, handlers and
  cleanup syntax with `exception_events()`; unknown thrown operands remain
  visible. See the [graph model](https://github.com/trailofbits/trailmark/blob/main/docs/graph-model.md#exception-evidence) for
  frontend coverage and the limits of this syntax evidence.
- **Links Trailmark cannot see.** Declare RPC, FFI, and subprocess edges in
  `.trailmark/links.toml`, or import a call graph produced by a binary-analysis
  tool.
- **Compiled binary evidence.** Explicitly inspect linked ELF,
  Mach-O, and PE images, connect source functions and lines to compiled ranges,
  recover binary calls and inferred tail transfers, and query bounded disassembly
  across 15 architecture/mode cases. Includes stripped-code mappings, universal
  slices, verified local debug companions, folded aliases, and named import
  entries. See [binary evidence](https://github.com/trailofbits/trailmark/blob/main/docs/binaries.md)
  for the optional `trailmark[binary]` extra and host-tool requirements.
- **Solidity storage access.** `reads` and `writes` edges between functions and
  the contract state variables they touch.

## Install

```bash
uv tool install trailmark        # the CLI
uv add trailmark                 # the library, in a uv-managed project
```

Requires Python &ge; 3.12. CI tests Python 3.12 through 3.15.
With Nix, `nix run github:trailofbits/trailmark` runs the CLI directly.

This README and the guides track the `main` branch. The
[changelog](https://github.com/trailofbits/trailmark/blob/main/CHANGELOG.md)
lists what each published release includes, and the CLI and Python API guides
note the version that added each newer feature.

Most grammars are downloaded and cached on first use. Bundled grammars are
compiled on first use, which needs a C compiler. See [Installation](https://github.com/trailofbits/trailmark/blob/main/docs/installation.md)
for offline machines, TLS-inspecting proxies, and building from a checkout.

Skills integrators: see [v0.7 compatibility](https://github.com/trailofbits/trailmark/blob/main/docs/skills-compatibility.md)
for schema, identity, state, and reachability checks.

## Quick start

```bash
# Node and edge counts for a Python project (Python is the default language)
trailmark analyze --summary path/to/project

# The same summary as JSON, including source-file counts per language (v0.7+)
trailmark analyze --summary --json --language auto path/to/project

# Full JSON graph of every supported language in the tree
trailmark analyze --language auto path/to/project > graph.json

# Detected entrypoints with trust level and asset value
trailmark entrypoints --language auto path/to/project

# How the attack surface changed between two git refs
trailmark diff --repo . main HEAD

# Mermaid call graph around one function
trailmark diagram -t path/to/project -T call-graph -f handle_request

# How many call sites could not be resolved, grouped by callee name
trailmark analyze --language rust --resolution path/to/project
```

Directory analysis rejects missing roots and zero matching source files. The
summary includes selected languages and inspected file counts; use
`--allow-empty` for an intentional empty input.
Graph JSON includes the exporting Trailmark version and an export schema version
(v0.7+); compare snapshots built with the same Trailmark version and languages.

`analyze` shows progress on terminal stderr, including the current phase, file
counts, filename, and elapsed time. Use `--no-progress` to hide it; redirected
stderr stays quiet. See the [CLI reference](https://github.com/trailofbits/trailmark/blob/main/docs/cli.md#trailmark-analyze).

The same questions from Python:

```python
from trailmark.query.api import QueryEngine

engine = QueryEngine.from_directory("path/to/project", language="auto")

engine.attack_surface()                    # entrypoints and their trust levels
engine.callers_of("verify_signature")      # direct callers
engine.ancestors_of("verify_signature")    # everything that can reach it
engine.entrypoint_paths_to("verify_signature")
engine.complexity_hotspots(10)             # cyclomatic complexity >= 10
```

Names can be bare (`verify_signature`), qualified (`Auth.verify`), or full node
IDs (`auth:Auth.verify`). Query results are plain dicts and lists that serialize
directly to JSON.

## How it works

```mermaid
flowchart LR
    A["Source files"] --> B["tree-sitter parsers"]
    B --> C["CodeGraph"]
    C --> D["GraphStore (rustworkx)"]
    D --> E["QueryEngine"]
    E --> F["CLI / Python API"]

    classDef src fill:#007bff26,stroke:#007bff,color:#007bff
    classDef parse fill:#28a74526,stroke:#28a745,color:#28a745
    classDef data fill:#6f42c126,stroke:#6f42c1,color:#6f42c1
    classDef query fill:#ffc10726,stroke:#e6a817,color:#e6a817

    class A src
    class B parse
    class C,D data
    class E,F query
```

1. **Parse.** A parser for each language walks the directory and extracts nodes
   (functions, types, modules), edges (calls, inheritance, containment, and so on),
   and metadata (parameters, return types, branches, cyclomatic complexity,
   docstrings, raised exceptions). A linking pass then resolves calls across
   files, links types to their declarations, and applies `.trailmark/links.toml`.
2. **Index.** `GraphStore` loads the graph into a rustworkx directed graph for
   fast traversal. `QueryEngine.from_directory()` also runs entrypoint detection.
3. **Query.** `QueryEngine` resolves names to node IDs, runs traversals, and
   returns JSON-serializable results.

### Example

Given `app.py`:

```python
class Auth:
    def verify(self, token):
        return self._check_sig(token)

    def _check_sig(self, token): ...


def handle_request(req):
    auth = Auth()
    if auth.verify(req.token):
        return process(req)
    return deny()


def process(req): ...
def deny(): ...
```

Trailmark produces this graph (module containment edges omitted):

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

`self._check_sig(...)` resolves because `self` names the enclosing class.
`auth.verify(...)` does not, because Trailmark does not infer that the local
variable `auth` holds an `Auth`. The call is kept as a proxy node rather than
dropped. As a result, `engine.ancestors_of("Auth._check_sig")` returns only
`app:Auth.verify`, and `engine.unresolved_calls("handle_request")` shows the
exact call site where the path was lost. See
[Graph model](https://github.com/trailofbits/trailmark/blob/main/docs/graph-model.md)
for every node kind, edge kind, and ID rule, and
[Call resolution](https://github.com/trailofbits/trailmark/blob/main/docs/call-resolution.md)
for working with proxies.

## Supported languages

| Language | Extensions | `--language` | Extracts |
| --- | --- | --- | --- |
| Python | `.py` | `python` | functions, classes, methods |
| R | `.r` | `r` | named/anonymous functions, closures, defaults, branches, calls, package/source dependencies |
| JavaScript | `.js`, `.jsx`, `.mjs`, `.cjs` | `javascript` | functions, classes, arrow functions |
| TypeScript | `.ts`, `.tsx` | `typescript` | functions, classes, interfaces, enums |
| PHP | `.php`, `.phtml` | `php` | functions, classes, interfaces, traits, script/template bodies, pipe calls and partial callable references |
| Perl | `.pl`, `.pm` | `perl` | packages, subroutines, signatures/prototypes, anonymous subs, script calls, imports |
| Ruby | `.rb` | `ruby` | methods, classes, modules |
| Lua | `.lua` | `lua` | local/global functions, table methods, anonymous functions, chunks, imports, direct calls |
| C | `.c`, `.h` | `c` | functions, structs, enums |
| Bash | `.sh`, `.bash` | `bash` | functions, script execution, branches, commands, literal source dependencies |
| C++ | `.cpp`, `.cc`, `.cxx`, `.hpp`, `.hh`, `.hxx` | `cpp` | functions, classes, structs, namespaces |
| C# | `.cs` | `c_sharp` | methods, classes, interfaces, structs, enums, namespaces |
| PowerShell | `.ps1`, `.psm1` | `powershell` | functions, filters, classes, methods, script blocks, parameters, command calls, imports |
| Java | `.java` | `java` | methods, classes, interfaces, enums |
| VB.NET | `.vb` | `vb` | namespaces, modules, types, methods, constructors/accessors, lambdas, overloads, direct calls |
| Go | `.go` | `go` | functions, methods, structs, interfaces |
| Rust | `.rs` | `rust` | functions, structs, traits, enums, impl blocks, `verus!` blocks |
| Solidity | `.sol` | `solidity` | contracts, interfaces, libraries, functions, modifiers, structs, enums, state variables |
| Aiken | `.ak` | `aiken` | validators, handlers, helper functions, custom types, imports, direct and pipeline calls |
| Cairo | `.cairo` | `cairo` | functions, traits, structs, enums, impl blocks, StarkNet contracts |
| Circom | `.circom` | `circom` | templates, functions, signals, components |
| Haskell | `.hs` | `haskell` | functions, data types, type classes, instances |
| Lean 4 | `.lean` | `lean` | definitions, theorems, namespaces, structures, classes, inductive types, imports, term applications, explicit symbol and typed field references |
| Dafny | `.dfy` | `dafny` | modules, classes, datatypes, functions, methods, lemmas, contracts and explicit references |
| F* | `.fst`, `.fsti` | `fstar` | declarations, interfaces, refinements, module imports, explicit references and computational applications |
| Rocq/Coq | `.v` | `rocq` | Gallina declarations, modules, assumptions, theorem statements and explicit references; select `rocq` explicitly |
| WhyML | `.mlw`, `.why` | `whyml` | modules and implicit file modules, programs, arrays, ghost code, contracts and explicit references (partial syntax coverage) |
| TLA+ | `.tla` | `tlaplus` | modules, state variables, operators, assumptions, theorems and specification references |
| Tamarin | `.spthy` | `tamarin` | rules, function and fact symbols, macros, predicates, includes, conditionals and specification references |
| ProVerif | `.pv`, `.pvl` | `proverif` | typed pi-calculus functions, events, processes, queries and symbolic references |
| Julia | `.jl` | `julia` | modules, types, long/short functions, closures, signatures, branches, imports, conservative local calls |
| Erlang | `.erl` | `erlang` | functions, records, behaviours, modules |
| Miden Assembly | `.masm` | `masm` | procedures, entrypoints, constants, invocations |
| Swift | `.swift` | `swift` | functions, classes, structs, enums, protocols, extensions |
| Objective-C | `.m`, `.mm`, `.h` | `objc` | C functions, classes, methods (selector-based naming) |
| Kotlin | `.kt`, `.kts` | `kotlin` | functions, classes, interfaces, data classes, objects, methods |
| Dart | `.dart` | `dart` | functions, classes, abstract classes, methods, constructors |
| Move | `.move` | `move` | modules, functions, imports, direct calls |
| Tact | `.tact` | `tact` | contracts, structs, receivers, functions |
| Func | `.fc`, `.func` | `func` | functions, includes, direct calls |
| Sway | `.sw` | `sway` | ABI interfaces, structs, impl methods, functions |
| Zig | `.zig` | `zig` | Functions, named structs/enums/unions, container methods, imports, direct calls |
| Rego | `.rego` | `rego` | packages, imports, policy rules, rule calls |
| Proto | `.proto` | `proto` | services, RPCs, messages, fields, enums |
| Thrift | `.thrift` | `thrift` | services, functions, structs, fields, enums |
| GraphQL | `.graphql`, `.gql`, `.graphqls` | `graphql` | object types, root operations, fields, enums |
| SQL | `.sql` | `sql` | schemas, tables, views, functions, procedures |

Pass `--language auto` to detect languages, or a comma-separated list such as
`--language python,rust`. [Language notes](https://github.com/trailofbits/trailmark/blob/main/docs/languages.md)
covers Rust and Verus scoping, Solidity storage access, header handling, and
other per-language behavior.

C, C++, and Objective-C directory node IDs always retain escaped filename
extensions, and C++ qualified declaration IDs use `.`; see the
[ID migration notes](https://github.com/trailofbits/trailmark/blob/main/docs/graph-model.md#node-ids).
For macro-heavy C/C++ code, follow the
[preprocessing workarounds](https://github.com/trailofbits/trailmark/blob/main/docs/parser-coverage.md#c-family-preprocessing-limitations)
before treating a graph as complete.

## Documentation

| Guide | What it covers |
| --- | --- |
| [CLI reference](https://github.com/trailofbits/trailmark/blob/main/docs/cli.md) | Every subcommand, flag, and output format |
| [Python API](https://github.com/trailofbits/trailmark/blob/main/docs/python-api.md) | `QueryEngine` methods, name lookup, path queries, the parse-only API |
| [Graph model](https://github.com/trailofbits/trailmark/blob/main/docs/graph-model.md) | Node and edge kinds, confidence, node IDs, proxies, directory walking |
| [Entrypoints](https://github.com/trailofbits/trailmark/blob/main/docs/entrypoints.md) | Detection layers, framework coverage, `.trailmark/entrypoints.toml` |
| [Cross-language links](https://github.com/trailofbits/trailmark/blob/main/docs/links.md) | `.trailmark/links.toml` for RPC, FFI, and external edges |
| [Findings and preanalysis](https://github.com/trailofbits/trailmark/blob/main/docs/augmenting.md) | SARIF, weAudit, binary call graphs, annotations, preanalysis passes |
| [Call resolution](https://github.com/trailofbits/trailmark/blob/main/docs/call-resolution.md) | Measuring unresolved calls and what they mean for reachability |
| [Language notes](https://github.com/trailofbits/trailmark/blob/main/docs/languages.md) | Rust and Verus, Solidity state, TypeScript, SQL, C-family headers |
| [Parser coverage](https://github.com/trailofbits/trailmark/blob/main/docs/parser-coverage.md) | Callable ownership, declaration identity and grammar limits |
| [Installation](https://github.com/trailofbits/trailmark/blob/main/docs/installation.md) | Grammar caches, offline installs, bundled grammars, Nix, checkouts |
| [Changelog](https://github.com/trailofbits/trailmark/blob/main/CHANGELOG.md) | What changed in each release |

## Agent skills

The [Trailmark plugin](https://github.com/trailofbits/skills/tree/main/plugins/trailmark)
packages Trailmark workflows as agent skills, including call-graph
summaries, diagram generation, finding triage, and differential review.

## Limitations

Trailmark builds its graph from syntax and naming. It does not compile code, so:

- Paths are call-graph reachability, not attacker-controlled data flow.
  Preanalysis taint is a coarse, separate signal.
- Dynamic dispatch, overloads that need argument types, and calls through
  receivers whose type would have to be inferred stay unresolved.
- Macro handling is partial: bounded C declaration wrappers can be expanded,
  while arbitrary preprocessing and implicit calls such as destructors are not
  modeled.
- A missing edge is not proof that a call or storage access cannot happen.

Each guide lists the limits specific to its feature.

## Contributing

See [CONTRIBUTING.md](https://github.com/trailofbits/trailmark/blob/main/CONTRIBUTING.md)
for setup, checks, mutation testing, and how to add a language parser.

## License

Apache-2.0
