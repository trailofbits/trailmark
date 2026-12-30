# Changelog

## Unreleased

### Added

- [Trace failures through callers](docs/exceptions.md#tracing-errors-through-callers)
  with `trailmark analyze --error-trace NAME PATH` or `engine.error_trace(name)`.
  All 47 built-in frontends report the evidence they can establish. Check
  `gaps` and `truncated` when a trace ends early. Binary traces can show
  calls to named routines such as `abort` but cannot recover stack unwinding.
- [Find recursive groups and module cycles](docs/python-api.md#call-structure)
  with `trailmark analyze --call-structure PATH`. Inspect complexity alongside
  caller and callee counts. Each resolved caller–callee pair counts once.
- Inspect [source contracts](docs/python-api.md#source-contracts) with their
  original text, location and, where available, scope and guards. Query
  unresolved contract candidates separately. To check a predicate against
  callers, add a typed policy explicitly.
- Inspect the [preprocessor conditions](docs/parser-coverage.md#c-family-preprocessing-limitations)
  around C, C++ and Objective-C declarations, calls, references and type
  relationships. Trailmark keeps competing declarations and links to types
  visible in each branch without evaluating the build configuration.

### Changed

- [Call resolution](docs/parser-coverage.md#callable-ownership-and-binding)
  now follows more cross-file imports, including relative default imports in
  JavaScript and TypeScript and `use function` aliases in PHP. Ambiguous calls
  can still point to proxies.
- [Graph diffs](docs/cli.md#trailmark-diff) show changes in parameter bindings
  and failure handling. For example, a diff can show that a call moved outside
  a handler even when its target stayed the same.
- Graph diffs report changes to build conditions on relationships such as
  class inheritance, even when the endpoints stay the same. They ignore
  changes to line numbers alone.
- [Entrypoint detection](docs/entrypoints.md) recognizes more framework and
  startup conventions, including inherited ASP.NET Core actions and aliased
  Symfony routes. Imports, visibility and shadowing can change which handlers
  qualify.
- [Constraint summaries](docs/constraints.md) require stronger evidence when
  Python decorators can reorder arguments or Go declarations shadow built-in
  types.

### Fixed

- Keep [Rust module calls and contract aliases](docs/call-resolution.md#rust-limits)
  bound to inspected declarations when moving an inline module to its own file.
  Preserve guarded Kani clauses and follow block imports, chained aliases
  and raw identifiers without selecting unrelated functions.
- Parse Swift extensions in separate files without losing call sites or
  crashing when overloads share a source position.
- Keep calls with the correct Go initializer, resolve Rust types in their
  nearest scope and exclude calls in unevaluated C++ operands from call graphs
  and failure traces.
- Parse Java records with a zero-argument `equals()` accessor and recognize
  direct C# exception bases in `System` when matching handlers.
- Track comma-separated table sources in quoted PostgreSQL routines and
  respect common table expressions that shadow table names.

### Upgrade notes

- Allow the new `relationship_guards` section in strict diff validators.
  It reports preprocessor tests on non-call relationships. Call guards
  remain under `call_sites`.
- Rebuild both sides of a comparison with the same Trailmark build. Check
  stored [node IDs](docs/graph-model.md#node-ids) when declarations share a name.
  Repeated Go `init` functions in one file now have distinct source positions
  in their IDs.
- Trailmark supports `tree-sitter-language-pack>=1.25.2,<2.3`. For
  [offline installs](docs/installation.md#grammars), copy a cache that matches
  the installed version. Trailmark uses `tree-sitter-rust` if it cannot load
  the bundled Rust grammar.

## 0.10.0 (2026-12-07)

### Added

- Record source-bound argument claims and summarize callee parameters under
  explicit assumptions with `constraint_summary()`. Inspect per-call contributions,
  evidence gaps, and proposed assumptions; follow explicit parameter transfers
  through bounded wrappers. See [constraint annotations](docs/constraints.md).
- Compare summaries with `constraint_entails()`, returning `yes`, `no`, or
  `unknown`. Save typed parameter policies with `annotate_precondition()` and
  inspect per-call results with `check_preconditions()` through the Python API.
- Import, list, summarize, and export portable claim files with the stateless
  `trailmark constraints` commands. Import reports duplicates, stale claims, and
  inactive orphan candidates while retaining producer attribution.
- Inspect operand syntax and target bindings with `call_sites()`. Review incoming
  calls, callable references, heuristic candidates, and declared PHP method
  visibility with `caller_inventory()`, without assuming caller completeness.
- Query frontend evidence capabilities with `constraint_support()`. Conservative
  signature binding covers Python, PHP, C, Go, Rust, Java, Solidity, JavaScript,
  and TypeScript; unsupported forms retain explicit gaps.
- Select optional parser backends per language with `--parser` or the Python API.
  Pass backend-specific options with `--parser-options`. The versioned plugin
  interface replaces existing frontends; installed plugins remain inactive until
  selected. See [parser plugins](docs/plugins.md).
- Save full snapshots with `analyze --snapshot`, optionally including derived
  evidence with `--preanalysis`. Diff snapshots, source directories, or Git
  revisions, applying source filters independently to each source input.
- Compare annotations and typed policies, call operands and bindings, diagnostics,
  entrypoint evidence, and named subgraphs in diffs. Preserve repeated call
  occurrences and imported claim provenance. See [evidence diffs](docs/python-api.md#diff-and-export).
- See analysis progress in the terminal; use `--no-progress` to silence it.

### Changed

- Track claim freshness with source-local dependency digests. Unrelated source
  edits preserve matching claims; changed calls, bindings, signatures, or cited
  evidence require review.
- Allow tree-sitter 0.27.
- Use the focused test pool by default for mutation campaigns, with full-pool
  comparison audits on the weekly schedule, `v*` release tags, and manual runs.
  PRs keep the fast pool and reviewed source scope even when mutation infrastructure
  or dependencies change. See [mutation testing](CONTRIBUTING.md#mutation-testing).

### Fixed

- Preserve named source roots through merged graphs and snapshot reloads when
  importing or exporting portable claims. Validate orphaned records before
  attaching claims, and include current call-site IDs in orphan candidates.
- Keep shared proxy identities stable in evidence diffs when an earlier caller
  is added, while retaining module, root, and proxy-category distinctions.
- Validate binary evidence consistently during snapshot reloads and imports,
  including artifact hashes, range ownership and bounds, and source mappings.
- Stage matching parser assets for the dependencies installed by the publication
  smoke test, using the same step as wheel and sdist CI.
- Run bounded component tests first in full-pool mutation audits and allow more
  time for concurrent neutral controls, retaining the full test pool and rejecting
  inconclusive outcomes.
- Recover C-family functions hidden by annotation macros, object-like signatures,
  and split conditional braces. Recovered calls retain uncertainty and diagnostics.
- Correct C++ call ownership through forward declarations and anonymous namespaces,
  and retain struct inheritance.
- Repair Nix builds and load bundled grammars from their installed library paths.
- Keep constraint guide examples runnable in reading order and clarify parser
  plugin evidence limits and source-verified snapshot requirements.

### Performance

- Index source ownership once per evidence diff or claim import/export operation
  instead of repeatedly scanning the source manifest.
- Reduce repeated C++ parsing and body traversal, narrow callable and entrypoint
  lookups, and speed up proxy construction, graph records, and graph indexing.
- Set `TRAILMARK_JOBS` to a worker count or `auto` to enable parallel C++ parsing;
  serial parsing remains the default. See [parallel parsing](docs/python-api.md#parallel-parsing).

### Upgrade notes

- Rebuild C-family graphs and refresh IDs in configs, queries, and annotations:
  directory module IDs now include escaped filename extensions, and C++ qualified
  declaration IDs replace `::` with `.`. Old IDs are not aliases for the new IDs.
  Refresh native-binary source mappings as well. See [node IDs](docs/graph-model.md#node-ids).
- Rebuild older full snapshots with 0.10.0. Snapshot format 2 requires an exact
  Trailmark version match.
- Update strict diff-JSON validators to accept `annotations`, `call_sites`,
  `parse_diagnostics`, `entrypoint_evidence`, and `subgraphs`.
- Imported claim sidecars retain attribution but load as `asserted`. Review their
  assumptions, stale records, and inactive orphan candidates before using summaries;
  importing does not accept the saved assumptions automatically.
- Python scripts using parallel C++ parsing with `spawn` need an
  `if __name__ == "__main__":` guard; see the parallel-parsing guide above.

## 0.9.1 (2026-11-24)

This release adds reloadable analysis snapshots, extends Python import resolution
across selected source roots, and strengthens mutation testing.

### Added

- Save and reload complete analysis with `to_snapshot()` and `from_snapshot()`
  on `CodeGraph`, `GraphStore`, and `QueryEngine`. Snapshots preserve source
  policy, annotations, entrypoint evidence, diagnostics, subgraphs, and binary
  evidence. Validate the format and graph references on load, and optionally
  verify inspected source files against their parse-time SHA-256 digests.
- Detect Python functions and methods decorated with `pyramid.view.view_config`
  as external API entrypoints, including through resolved import aliases.
- Emit Python `imports` edges from module and callable scopes to inspected
  modules during directory parsing, including parent packages initialized by
  dotted imports. Retain conditional imports as static import sites.

### Changed

- Resolve Python imports and calls across explicitly selected application and
  dependency roots, retaining source-policy boundaries and conservative evidence
  for dynamic, ambiguous, or uninspected targets.
- Use coverage-driven mutation selection and share validated baseline data across
  CI shards. Reject inconclusive outcomes throughout each campaign and replace
  wall-clock timing assertions with deterministic work bounds.

### Fixed

- Resolve Python calls through definite lexical import bindings, including
  aliases and relative imports, while respecting shadowed names. Bind imported
  paths only when one inspected declaration matches, and prevent fallback to
  unrelated functions.
- Assign Python call scopes without walking long receiver chains. Keep calls
  through dynamically produced receivers out of import resolution.
- Record Python calls in top-level statements and explicit top-level decorator
  calls on module nodes. Preserve callable ownership for function and method
  body calls.
- Distinguish parenthesized C typedef casts from indirect calls when input has
  no unresolved preprocessing directives, including files that retain GCC
  diagnostic pragmas. Preserve calls inside cast operands and callback calls
  through parameters or local variables that shadow typedef names.

### Upgrade notes

- Rebuild source graphs to pick up corrected Python imports and call ownership.
  Graph JSON schema version 1 and Python 3.12 or newer remain supported.
- Reloadable snapshots require matching Trailmark package versions. Rebuild and
  re-export snapshots after upgrading; lightweight `to_json()` exports remain a
  separate format.

## 0.9.0 (2026-11-21)

This release adds eight language frontends for verification and specification
analysis, extends reference traversal, and improves call binding and source ownership
across existing frontends.

### Added

- **Lean 4:** declarations, namespaces, structures, classes, inductive types,
  inspected imports, conservative calls, and located references in signatures,
  bodies, typed projections, and immutable record updates.
- **Dafny:** modules, classes, datatypes, functions, methods, lemmas, contracts,
  scoped computational calls, ghost/proof references, and callback invocation sites.
- **F*:** declarations, interface/implementation correspondence, refinements,
  scoped imports and exports, computation effects, and conservative applications.
- **Rocq/Coq:** Gallina declarations, modules, sections, assumptions, theorem
  statements, project load paths, and explicit source references.
- **WhyML:** programs and modules, arrays, records, ghost code, contracts,
  inspected imports, and explicit references, with diagnostics for syntax gaps.
- **TLA+:** modules, state variables, operators, lexical LET definitions,
  EXTENDS/INSTANCE dependencies, and proof-step source references.
- **Tamarin:** rules, function/fact symbols, roles, persistence, macros,
  predicates, includes, conditionals, and specification references.
- **ProVerif:** typed pi-calculus declarations, processes, events, queries,
  destructor equations, macros, tables, and inspected library dependencies.
- Opt-in `edge_kinds` filters for `reachable_from`, `ancestors_of`, and
  `paths_between`. Graph JSON can include locations for `references` edges
  within schema version 1; traversal defaults remain calls only.

### Changed

- Separate computational applications from proof, type, ghost, and erased uses
  in verification-language graphs. Preserve lexical binders, declaration order,
  visibility, source locations, and uncertain application evidence where supported.
  These graphs describe source syntax rather than verifier results or runtime dispatch.
- Resolve literal JavaScript/TypeScript named imports only through selected source
  exports, and bind imported constructions to inspected constructor bodies. Retain
  every construction site, including uncertain proxies for unresolved constructors;
  these sites can change resolution counts and graph diffs.
  Reuse export discovery and constructor indexes during directory analysis to
  avoid repeated parsing and whole-graph scans. Share formal import lookup indexes.
- Retain Rust `macro_rules!` arms as template nodes with non-call references for
  source navigation, without treating templates as runtime execution.
- Include `.h` files in C++ directory analysis. In mixed C/C++ trees, C++ owns
  shared headers unless Objective-C is selected; headers are inspected once.

### Fixed

- Preserve Python assignment-expression bindings and nested generator ownership;
  retain Swift defer/self calls, dominated Bash helpers, Lua local-table methods,
  Ruby inline visibility and literal aliases, and Julia inbounds-wrapped calls.
- Preserve C++ class, namespace, constructor, and out-of-line method ownership
  through supported export markers, templates, casts, and block macros. Bound
  template-marker recovery to avoid exponential backtracking.
- Retain Objective-C declarations inside conditional implementations, nullability
  regions, and standard enum typedefs; link messages through inspected ivar types.
- Resolve inspected Java anonymous-class helpers and retain enclosing-method
  fallback with conservative confidence. Preserve C# construction sites and
  cross-file static calls; keep attributed overloads conservative and handle
  equivalent optional defaults.
- Bind supported Kotlin fixed-arity overloads and Dart named/factory constructors,
  explicit `this` methods, and final locals with declared factory return types.
- Preserve Cairo generic impls and supported qualified/self calls, VB.NET
  inheritance declarations, Rego compound indices and clause dependencies,
  Solidity member/modifier calls, Zig typed-local calls, and SQL routine recovery.
- Retain Thrift service inheritance, GraphQL interface implementations, and Tact
  trait relationships. Preserve complete Dafny generic type identifiers and
  source offsets during bounded formal syntax recovery.
- Name the grammar, original error, and build requirements when a missing compiler
  or read-only installation prevents native grammar compilation.

### Upgrade notes

- Auto mode now detects `.lean`, `.dfy`, `.fst`/`.fsti`, `.mlw`/`.why`, `.tla`,
  `.spthy`, and `.pv`/`.pvl` files that v0.8.0 ignored. To preserve an existing
  language selection, pass an explicit list such as `--language python,javascript`.
- Cairo, VB.NET, and Rego now use bundled grammars, as do the new Dafny, F*,
  Rocq, WhyML, Tamarin, and ProVerif frontends. First use requires a C compiler
  (`cc`), Python development headers, and write access to the installed grammar
  directories. A required grammar failure stops the analysis, including auto mode.
  Precompile bindings before making an installation read-only. See
  [installation requirements](docs/installation.md#bundled-grammars).
- Require `tree-sitter-language-pack` 1.25.2 or newer. Support tree-sitter 0.25.2
  or newer below 0.27, excluding 0.26.0 because of its native Point lifetime
  regression. Require `tree-sitter-sql` 0.3.13 or newer below 0.4.
  Python 3.12 remains the minimum; CI tests Python 3.12 through 3.15.
- Select `--language rocq` explicitly for `.v` files. For F* paths that cross an
  interface into its implementation, use `edge_kinds=("calls", "corresponds_to")`.
  Proof/specification dependencies require the appropriate reference edge filters;
  default call-only traversal does not establish proof dependencies.
- Rebuild source graphs to pick up corrected bindings and ownership. Graph schema
  version 1 and the existing call-only query defaults remain supported. Per-language
  syntax and inference limits are documented in [language notes](docs/languages.md).

## 0.8.0 (2026-11-11)

- Track PHP 8.5 pipe invocations through first-class callables, inline closures,
  and PHP 8.6 partial applications. Partial creation retains reference evidence
  without inventing execution, while fixed argument expressions keep their eager
  calls. Dynamic pipe targets remain unresolved; graph schema stays at version 1.
- Reject unknown subgraph members and ignore stale IDs during queries, JSON
  export and preanalysis. Keep distinct graph nodes separate in all six Mermaid
  diagram types.
- Bound XML numeric reference conversion while accepting legal leading zeroes.
  Keep future and conditional Python bindings out of definite decorator provenance.
- Preserve Unicode code points in Rust and Verus block-comment scanners. Bundle
  the pinned Rust grammar with the correction. Ordinary Rust compiles it on first
  use like the other bundled grammars and falls back to the language-pack grammar,
  with a warning, when that build is unavailable.
- Retain source-located exception events, including unknown throws, handlers,
  cleanup, rethrows, propagation syntax and declarations. Expose
  `exception_events()` and per-frontend `exception_support()` through the Python
  API and graph JSON, with an audit corpus covering all 39 registered frontends.
  Recover missing Kotlin, Swift and Dart throws and qualified PHP constructor
  names; keep handler and declared types separate from direct throw hints.
  Infer Python bare raises from unshadowed builtins and in-file class definitions;
  associate C++ exception declarations with the callable's own function type.
  Runtime dispatch, implicit execution and binary unwinding remain unsupported.
- Detect Elysia HTTP handlers through ES imports, local const aliases, and
  known builder chains. Retain per-registration evidence and unresolved handler
  candidates; document the bounded receiver and handler resolution.
- Recover C definitions inside matching guarded C++ namespace wrappers,
  preserving source positions and original syntax diagnostics.
- Add optional native ELF, Mach-O, and PE ingestion with `trailmark[binary]`,
  GNU/LLVM adapters, all 15 architecture/mode cases, exact universal slices,
  and identity-checked local ELF debug files, dSYM, and PDB companions.
- Connect source functions, lines, and inline frames to half-open compiled
  ranges; retain unresolved call evidence and unknown-boundary binary regions.
  Preserve folded-function aliases, distinct import entries and dynamic binding
  evidence, and inferred tail transfers between established function entries.
  Expose artifact coverage, address lookup, and bounded disassembly through
  `QueryEngine`, `trailmark binary`, and repeatable `augment --binary`.
- Support SHA-256-bound explicit stripped-code mappings, source-path remapping,
  resource limits, atomic strict imports, and artifact revalidation. Existing
  JSON `augment_binary()` imports and call-only traversal defaults are preserved.

## 0.7.1 (2026-10-26)

This release adds source-backed entrypoint evidence and explicit source selection,
improves Python analysis performance, and expands PHP and GraphQL coverage.

### Added

- **Entrypoint evidence and candidates:** `EntrypointEvidence` records source
  occurrences, target bindings, discovery rules, and unresolved facts. Inspect
  them with `entrypoint_evidence()`, `entrypoint_candidates()`, and
  `trailmark entrypoints --evidence` or `--candidates`. Add observations through
  `add_entrypoint_evidence()` without promoting a candidate to an entrypoint.
- **Explicit source selection:** `SourceRoot`, `SourcePolicy`, and `parse_roots()`
  select named application or dependency roots with include/exclude globs and
  canonical file deduplication across every supported frontend. `analyze` and
  `entrypoints` accept repeatable `--source-root`, `--include`, and `--exclude`
  options. `source_policy()` and graph JSON retain the effective selection and
  inspected, skipped, and unparsed file decisions.
- **Indirect reference discovery:** Python and PHP callable values and supported
  qualified symbol/file references in GraphQL, JSON, YAML, XML, and TOML retain
  source provenance and ambiguous or unresolved targets. New `references` edges
  remain separate from execution paths; a reference does not establish external
  invocation, authentication, or registrar behavior.
- **Executable PHP bodies:** `.phtml` templates and top-level `.php` statements
  have synthetic `<template>` and `<script>` functions that own their direct
  calls. Anchored `include`/`require` paths can link to inspected executable
  bodies; dynamic and include-search-path-dependent targets stay unresolved.
  GraphQL source discovery also accepts `.graphqls` files.

### Changed

- Resolve Python decorator bindings through imports, aliases, enclosing scopes,
  and literal path constants. Exclude unrelated key-based decorators and proven
  local identity decorators while retaining uncertainty for conditional bindings
  and unknown arguments.
- Require exported module-level callables for ECMAScript file-route conventions.
  Preserve export aliases, default and CommonJS source occurrences, and wrapper
  uncertainty without assigning a framework solely from the export name.

### Performance

- Select decorated Python functions before building lexical scopes and scan for
  possible replacement writes only when an identity-decorator proof needs it.
  A fixed 143-file Python corpus analyzed about 13% faster than the initial
  entrypoint-evidence implementation in a local alternating benchmark, with
  identical complete graph output. Results depend on the corpus; this is not a
  comparison against 0.7.0.

### Fixed

- Recover valid PHP `TRUE`/`FALSE` class constant names without moving source
  coordinates or hiding unrelated syntax diagnostics.
- Recover valid GraphQL string escapes rejected by the packaged grammar while
  preserving source offsets and decoding original literal values.
- Preserve entrypoint detection and local override behavior under named source
  roots, and keep callable ownership and binding uncertainty in discovery
  evidence rather than inferring execution from references.

### Packaging and development

- Run mutation CI across eight shards with four workers each, validating clean
  and instrumented baselines and requiring every shard to pass. Keep the complete
  selected fallback suite for each mutant and prioritize private-helper tests.
- Add a repeatable full-analysis benchmark with timing and complete-graph
  fingerprints, plus binding and reference regressions that kill 21 mutants
  surviving the preceding full CI campaign.

### Upgrading from 0.7.0

- Accept `EdgeKind.REFERENCES` and the additional `source_policy` and
  `entrypoint_evidence` export fields. Export schema version remains `1`.
  Rebuild saved graphs to obtain discovery evidence and executable PHP bodies;
  matched data references can also add synthetic provenance modules and change
  node counts. Compare code changes using graphs built with the same version.
- Multiple selected roots prefix IDs with `root_name::`. Ordinary call linking
  stays within each root unless explicit linking evidence connects them.
  Directory parses deduplicate canonical files and exclude file symlinks that
  escape their root, which can change inspected file counts.

## 0.7.0 (2026-10-23)

This release adds nine language frontends, Solidity storage-access graphs, and
source-coverage and call-resolution diagnostics. It also corrects declaration
identities, lexical binding, call extraction, and analysis performance across
the 39 supported languages.

### Added

- **Nine language frontends:** Aiken, Bash, Julia, Lua, Perl 5, PowerShell, R,
  VB.NET, and Zig. These include Aiken validator handlers, script and chunk
  execution, anonymous functions, signatures, imports, and conservative call
  graphs where supported. See [language notes](docs/languages.md) for each
  frontend's scope and limitations.
- **Solidity persistent state:** `state_variable` nodes and occurrence-level
  `reads` and `writes` edges for functions, constructors, and modifiers. Query
  them with `state_read_by()`, `state_written_by()`, `readers_of()`, and
  `writers_of()`.
- **Call-resolution diagnostics:** `trailmark analyze --resolution`,
  `QueryEngine.call_resolution()`, and `unresolved_calls(name=None)` report
  unresolved call sites and their targets.
- **Source-file coverage:** graphs, summaries, and structural diffs report
  inspected file counts per language, including files with no declarations.
  Missing/non-directory roots and zero matching files now fail; use Python's
  `allow_empty=True` or the CLI's `--allow-empty` for intentional empty inputs.
- **Structured parse diagnostics:** inspect grammar errors, recovered syntax,
  unsupported constructs, and excessive nesting separately from source counts.
  Python `strict=True` and CLI `--strict` reject these diagnostics. Empty and
  comment-only source files remain valid; a clean parse does not prove coverage.
- **Export provenance and JSON summaries:** graph exports include
  `trailmark_version` and `schema_version` (initially `1`).
  `trailmark analyze --summary --json` prints the same summary as the Python API.

### Changed

- Structural diffs detect parameter types/defaults, return and exception types,
  generic parameters, declaration attributes, and node kind/origin/name changes.
  Edge comparisons include confidence; confidence changes appear as removals
  and additions. Diffs include `source_coverage.before` and `.after`.
- Cross-file linking binds unique free functions with `inferred` confidence.
  Ambiguous overloads and unresolved receivers retain `uncertain` proxies.
  Solidity calls can follow resolved inheritance; C, C++, and Objective-C calls
  can link across frontends in polyglot parses. Python candidates include all
  module-level functions and classes. Type edges target type declarations.
- Nested callable bodies retain their own owners and possible callback paths
  through uncertain `deferred` call edges. Calls through returned values or
  computed callees retain distinct indirect sites instead of inventing targets.
- Repeated declarations and overloads retain separate nodes. Python's final
  definition keeps the plain ID, earlier definitions gain position suffixes,
  and `@overload` stubs are omitted. Name lookup prefers exact IDs and source
  declarations before proxies, consistently across queries and diagrams.
- Literal quoted C headers are cached within each parse and read only inside
  the analysis root. `.h` files are parsed once, using Objective-C when both C
  and Objective-C are selected.

### Fixed

- Recover C function bodies independently through brace-neutral preprocessor
  conditionals and bounded block-macro recovery. Preserve valid call confidence
  despite unrelated syntax errors, link included static definitions, and keep
  same-file calls past swallowed prototypes. Ordinary `void`/parameter-macro
  declarations keep plain IDs; genuine declaration wrappers retain their
  verified expansions or symbolic identities and diagnostics.
- Correct lexical shadowing, declaration order, captured parameters, local
  classes, namespaces, overload descendants, and object-method ownership across
  frontends. This includes Python lambdas and repeated bodies, JS/TS named
  function expressions and IIFEs, TypeScript parameter decorators and merged
  namespaces, PHP namespace calls, Ruby block parameters, and C# delegate bodies.
- Preserve Go closures, Haskell do-bind calls, Dart constructor initializers,
  Java constructor links, Swift nested-type extensions, and Move `Self::` and
  qualified calls. The bundled Move grammar supports explicit generics and
  common Aptos syntax. Unsupported or skipped syntax remains diagnosed.
- Bound recursive extraction and macro expansion. Index declarations, receivers,
  header directives, and linker metadata instead of rescanning for every call;
  deduplicate parse diagnostics in linear time. These changes remove the
  quadratic and exponential slowdowns found in parser regression cases.
- Match SARIF indexed artifacts and bounded URI-base chains, including undefined
  bases used by Semgrep. Decode paths once, preserve path characters, and reject
  traversal above defined bases. Finding importers validate inputs before
  mutation and accept `replace_existing=True`. Repeated CLI import flags retain
  every file; `augment --json` sends import summaries to stderr.
- Count path depths in edges consistently. `paths_between()` accepts keyword-only
  `max_depth=20`; non-positive depths fail, self-paths return `[]`, and parallel
  call sites do not duplicate paths. Reachability lists are sorted by ID.
- Correct entrypoint decorator/export ownership, Solidity state access, and
  entrypoint override matching. Unmatched explicit override keys warn. Preserve
  distinct unresolved proxies and reject conflicting binary-import metadata
  without changing the graph. Diagrams honor depth, direction, thresholds, and
  actual edge confidence.

### Packaging and development

- Test Python 3.12–3.15 in CI, with installed wheel and sdist checks on Python
  3.13 and 3.15 on Linux and macOS. Python 3.12 remains the minimum version.
- Generate bundled Circom, Move, and Verus parsers during builds rather than
  tracking generated sources in Git. Wheels and sdists include the generated
  sources and grammar notices; installing them does not require Node.js.
- Validate the release tag, package/runtime versions, dated changelog entry,
  wheel metadata, and root sdist `PKG-INFO` before publishing. Keep the
  `tree-sitter` dependency below 0.26 to avoid native crashes; update the pinned
  pytest-gremlins runner to 1.11.4 and reject skipped instrumentation.
- Reorganize the reference guides under `docs/`, including
  [parser coverage](docs/parser-coverage.md) and
  [skills compatibility](docs/skills-compatibility.md).

### Upgrading from 0.6

- **Rebuild saved graphs and ID-keyed configuration.** IDs change for overloads,
  colliding same-stem modules, nested and anonymous callables, namespaced types,
  C declaration wrappers, and several language-specific declarations. Position
  suffixes move with the source. See [node IDs](docs/graph-model.md#node-ids) and
  [parser coverage](docs/parser-coverage.md). A diff across parser versions can
  report these as removals and additions; rebuild both snapshots with the same
  Trailmark version and language selection for code-change comparisons.
- **Update strict JSON validators.** Accept export provenance, parse diagnostics,
  source coverage, and the expanded structural-diff fields. Export schema
  version `1` does not promise identical parser behavior across releases.
- **Review reachability assumptions.** Some formerly certain cross-file edges
  are now inferred, ambiguous targets remain proxies, and deferred callback
  edges add possible paths. An empty self-path does not make an entrypoint
  unreachable. Solidity state edges cover direct access to storage declared in
  the same contract; missing edges do not establish dead code or safe data flow.
- **Handle explicit input failures.** Empty selections require `allow_empty`;
  unresolved node-ID collisions between languages raise `ValueError`.
- Import `git_worktree` from `trailmark.analysis.diff`; its old
  `trailmark.cli` re-export is removed. See the
  [skills compatibility guide](docs/skills-compatibility.md) before widening
  external workflow version gates.

## 0.6.0

- Extract ordinary, `spec`, and `proof` functions and calls from brace-delimited
  `verus!` blocks, including qualified invocations, with source locations and
  diagnostics for unsupported or invalid blocks (#76).
- Preserve Rust function-local functions, types, impls, traits, and inline
  modules as separate graph nodes. Resolve calls and relative imports within
  each file using lexical and block scope, including duplicate local names (#76).
- Generate the vendored Verus grammar during builds and include generated
  sources in wheels and source distributions. Share content-addressed, atomic
  native grammar loading across Verus, Circom, and Miden Assembly (#76).
- Escape double quotes in Mermaid node labels so names and branch conditions
  containing quotes produce valid diagrams (#78).
- Build Nix packages from `uv.lock`, add a development shell and package checks,
  and precompile bundled grammars for use in the read-only Nix store (#80).
- Require `tree-sitter-language-pack` 1.22.1 or newer and use its supported
  root-owned grammar cache in Nix (#79, #81).
- Refresh Python dependencies, Tree-sitter CLI, Nix inputs, and GitHub Actions;
  lock the type checker and enable Dependabot updates for uv and npm. Keep the
  Python `tree-sitter` bindings on 0.25.2 to avoid native crashes in 0.26.0 (#81).
- Replace mutmut with a pinned pytest-gremlins runner, validated baselines,
  reviewed mutation gates for Rust/Verus changes, and full campaigns on main.

Rust scope resolution changes also apply outside Verus blocks. Repeated local
names use byte-offset suffixes in their node IDs; edits before those declarations
can therefore appear as removals and additions in graph diffs. Arbitrary macro
expansion, bodyless signatures, calls in Verus contract clauses, implicit
destructor calls, and receiver type inference remain out of scope.

## 0.5.0

- Pin `tree-sitter` to the compatible 0.25 series, with large-file native-crash
  regressions for Go, Rust, Solidity, and TypeScript (#61, #62).
- Detect Solidity entrypoints from parser metadata, exclude interfaces, retain
  overridden base implementations with `solidity_overridden_by`, and expose
  visibility/mutability (#57).
- Resolve straightforward constructed TypeScript interface receivers and
  document call-reachability versus taint limitations (#30).
- Add PostgreSQL-oriented SQL schema, table, view, function, procedure, and
  dependency extraction (#59).
- Add stable `.trailmark/links.toml` configuration for cross-language, FFI, RPC,
  and external/binary graph links with per-endpoint external flags (#58).
- Materialize repository links, unresolved-call proxies, and `TYPE_USES` edges
  for single-language directory parses as well as polyglot parses.
- Support C# file-scoped namespaces (#63).
- Document grammar caching and TLS-inspection/offline installation (#39).
- Add wheel/sdist installed-package smoke tests across all supported languages.
- Add a Nix flake package (#56).

New `NodeKind` members are additive. `.trailmark/links.toml` is a new stable
configuration interface. Dynamic dispatch, full SQL query semantics, and true
interprocedural taint analysis remain out of scope for this release.

## 0.4.0

- Add Move, Tact, FunC, Sway, Rego, Protocol Buffers, Thrift, and GraphQL
  parsers, each with entrypoint detection: Move `public`/`entry` functions,
  Tact receivers and initializers, FunC `recv_internal`/`recv_external`/`get_*`,
  Sway `pub fn` and ABI methods, Rego `allow`/`deny`/`violation` rules, and
  service RPCs, service functions, and root operation fields (#53).
- Add the `trailmark diagram` subcommand for Mermaid call graphs, class
  hierarchies, module dependencies, containment, complexity, and data-flow
  diagrams. `python -m trailmark.diagram` still works (#52).
- Represent unresolved call targets as `proxy.unresolved:<raw-symbol>` nodes
  instead of dropping those edges, and add `type_uses` edges from functions to
  the types named in their signatures (#49).
- Add `NodeOrigin` (`source`, `proxy`, `binary`, `synthetic`), key/value
  `attributes` on nodes and edges, and generic type parameters for C++, C#,
  Dart, Go, Java, Kotlin, Python, Rust, Swift, and TypeScript (#49).
- Add `augment_binary()` to import an externally produced binary call graph as
  a `binary:<artifact>` subgraph, with `corresponds_to` edges to matching source
  nodes (#49).
- Add `connect_subgraphs()`, `subgraph_edges()`, `generic_parameters()`,
  `type_references()`, and `GraphStore.rebuild_index()`. Report a `proxies`
  count in `summary()` and `trailmark analyze --summary` (#49).
- Require `tree-sitter-language-pack>=1.8,<2.0` (#47).
- Add known-answer snapshot tests for every parser, diagram type, and CLI
  output (#48).

New `NodeKind` (`proxy`) and `EdgeKind` (`type_uses`, `corresponds_to`,
`resolves_to`, `specializes`) members are additive; no built-in pass emits
`resolves_to` or `specializes`. Graph JSON may include `origin`, `attributes`,
and `type_parameters`, omitted at their defaults. Proxy nodes now appear in
traversal results and node counts. Trailmark does not disassemble binaries,
and binary import has no CLI flag.

## 0.3.1

- Cap `tree-sitter-language-pack` below 1.7 after the 1.8 series broke
  parsing (#41).
- Keep Erlang remote calls module-qualified (`module:function`) and extract
  calls nested in call arguments (#41).

## 0.3.0

- Add the public `trailmark.parse` module with `parse_file()`,
  `parse_directory()`, `detect_languages()`, and `supported_languages()`, also
  exported from `trailmark`. `trailmark.query.api.detect_languages` remains as
  a deprecated alias (#23).
- Make language auto-detection follow the parser's directory-skipping rules
  (#23).
- Restrict `reachable_from()`, `ancestors_of()`, `paths_between()`,
  `entrypoint_paths_to()`, and blast-radius preanalysis to `calls` edges;
  containment, inheritance, and import edges no longer count as reachability
  (#32).
- Link bare cross-file calls after directory parsing instead of dropping them
  (#34).
- Recover C and C++ functions inside preprocessor conditional blocks and
  tree-sitter error nodes (#35).
- Walk directories in sorted order for deterministic output (#38).
- Exclude `tree-sitter-language-pack` 1.6.3, which lacks a CPython 3.12 macOS
  arm64 wheel (#33).

Reachability and path results can shrink for graphs that previously reached
nodes through containment or import edges, and directory parses gain
cross-module call edges.
