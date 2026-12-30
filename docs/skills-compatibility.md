# Agent integration and skills compatibility

Check the installed Trailmark version (`trailmark --version` or
`trailmark.__version__`) separately from the skills/plugin package version.
Feature gates should be based on tested Trailmark behavior. The
[Trailmark plugin](https://github.com/trailofbits/skills/tree/main/plugins/trailmark)
is maintained in a separate repository; these notes are the handoff for its
compatibility tests, not a claim that those external gates have been updated.

## Graph and diff consumers

For entrypoint discovery, feature-detect `entrypoint_evidence()` and
`entrypoint_candidates()` in addition to `attack_surface()`. Consume all three
when reviewing executable templates or indirect registrations. Candidates retain
source locations and unresolved facts; they are not confirmed external inputs.
The common evidence/source-selection APIs apply to every frontend, while the
automatic reference forms are listed in [Entrypoints](entrypoints.md).
Selected dependency roots and effective exclusions are exposed by
`source_policy()`. Reference edges never enter default execution traversals.

- Graph JSON includes `schema_version` and `trailmark_version`. Inspect both;
  the export schema does not promise identical parser behavior across releases.
- Graphs and summaries expose `source_file_counts`. Zero declarations can still
  mean successfully inspected files. Missing roots and zero matching files fail
  unless the caller explicitly allows empty input.
- Graph JSON and summaries also include `parse_diagnostics`. Use
  `QueryEngine.parse_diagnostics()` or strict parsing for grammar/coverage checks.
  No diagnostics does not establish feature completeness.
- Native structural diffs include `source_coverage.before` and `.after` and
  signature/type/attribute changes, plus annotation, named-subgraph, call-site,
  parse-diagnostic and entrypoint-evidence sections. Inspect `relationship_guards`
  for changes to guards on non-call relationships, even when `edges` is empty. Evidence uses portable
  source identities and occurrence ordinals; repeated identical calls remain
  distinct. Confidence changes appear as an edge removal
  and addition. Strict validators must accept the complete current output;
  dropping unfamiliar fields would hide security-relevant differences.
- Rebuild both snapshots with the same Trailmark version and language selection.
  Namespace, nested callable, overload, Erlang arity, Ruby singleton,
  Objective-C class-method, and Rego clause IDs can differ from v0.6. Position
  suffixes move when source declarations move. See [parser coverage](parser-coverage.md).
  In particular, C#, PHP and Ruby include namespace owners; Rust collision suffixes
  use `@byte_offset`, while other positioned declarations use `@line_column`.
  Anonymous `$lambda@line_column` and Objective-C `$block@line_column` IDs move
  with source lines. JavaScript/TypeScript object methods include their binding,
  such as `file:api.init`, so separate objects do not share a callable ID.
  Object-literal callable properties use the same binding qualification. Named
  function expressions assigned to variables or properties use the binding's ID
  (for example, `file:Foo.prototype.walk`); their own names bind inside their bodies.
  A namespace merged with a TypeScript function has a separate `$namespace`
  container, such as `file:fn.$namespace.extra`, distinct from the function's locals.
  C declaration wrappers without reachable macro definitions
  use `file:WRAPPER(name)`, rather than exposing the argument as a compiled name.
  Ordinary C functions with `void` or object-like parameter-list macros keep
  plain function IDs, including when leading declaration specifiers are unknown.
  Move logical module names include the address (`0x1::bank`); unsupported address
  blocks no longer synthesize a logical module node. Rebuild ID-keyed entrypoint
  overrides; unmatched explicit override keys now emit warnings.
- Python's last definition of a name keeps the plain ID and earlier definitions
  use position suffixes; `@overload` stubs are omitted.
- C calls in unresolved wrappers keep normal confidence and the
  `macro_signature_unresolved` attribute. Unexpanded macros cannot establish
  injected parameters that shadow globals; strict consumers should filter on
  this attribute. Recovered bodies still carry uncertain call edges.
- Test all three confidence values and query depth semantics against the installed
  version. An uncertain proxy is a retained site, not a proven target. Empty
  self-path lists must not classify a directly callable entrypoint as unreachable;
  include the entrypoint itself in the reachability set. Nested callable bodies
  have uncertain owner-to-body call edges with `deferred: true`. Reachability
  includes these possible callback paths. Path queries have no confidence
  filter and do not expose the `deferred` flag in path results. `callers_of` lists
  the owner as a caller and `summary()["call_edges"]` counts deferred edges. Consumers
  needing to exclude them must inspect raw graph edges before traversal.
- Feature-detect [`call_structure()`](python-api.md#call-structure) for
  complexity, direct caller and callee counts, recursive groups and module
  cycles. It excludes uncertain edges, including deferred owner-to-body calls.
  Compare reports built with the same version, roots and parser selection.
- Check `hasattr(engine, "error_trace")` before
  [tracing failures](exceptions.md#tracing-errors-through-callers).
  Inspect `gaps` and `truncated` before interpreting an empty path list.
  A plugin or an older snapshot can lack failure evidence even when the
  installed engine supports the query.

## Constraint annotations (v0.10.0)

Feature-detect all five methods before enabling this workflow: `call_sites()`,
`annotate_constraint()`, `constraints_of()`, `constraint_summary()`, and
`constraint_support()`. The typed models use constraint grammar version 1; full
analysis persistence uses snapshot format 2. Reparse older snapshots rather than
inventing the missing operands or parameter bindings.

Follow the [constraint workflow](constraints.md#agent-workflow), inspect frontend
capabilities, and preserve every assumption and gap in a summary. Claims remain
agent assertions or review attestations. An active claim matches its saved local
dependencies and cited source evidence; it does not establish semantic truth or
current filesystem contents. Inspect `stale_reasons` before reusing a claim.
External-entry candidates produce `entrypoint_evidence_unreviewed` in summaries
without invalidating unrelated call-site claims.
Feature-detect `export_claims()` and `import_claims()` before saving portable
sidecars. Keep the artifact's root names and relative layout when relocating it.
Review stale records and orphan candidates; import never activates a candidate
or adopts saved assumptions. Imported review attestations become `asserted`
claims with preserved producer provenance.
Inspect each summary's `sites` and review its proposed `unblock` assumptions;
the engine never adopts those assumptions automatically.
Binding capability is partial for nine frontends. Inspect each source profile;
unmodeled formals, unresolved method targets and value conversions retain gaps.
Do not derive argument mappings merely from a call's argument count or receiver.
Feature-detect `constraint_entails()`, `annotate_precondition()`, and
`check_preconditions()` before using typed policies. Preserve `summary_status`,
`gaps`, assumptions and per-site decisions beside every `yes` or `no` result.
Check for `stale` policies after signature changes. Policy assumptions are never
accepted automatically, and unsupported implications remain `unknown`.
For wrapper propagation, feature-detect `ParameterForward` and the `max_depth`
keyword on `constraint_summary`. Review a separate `complete_callers:NODE_ID`
assumption for every upstream wrapper. Inspect flat `forwarded` receipts and
retain cycle, depth, semantics and predicate-size gaps beside any result.
Automatic constraint inference is not supported in this milestone.
Use `trailmark constraints list`, `summary`, `import`, and `export` for stateless
sidecar workflows. Preserve the typed predicate beside `rendered` display text.
Supply each `--assume` explicitly; imported claims never grant assumptions.
Feature-detect `caller_inventory()` before using caller evidence. Preserve
incoming confidence, reference edges and heuristic candidates separately.
Inventories never set `complete_callers`; declared PHP visibility describes a
method modifier and does not establish external reachability or dispatch safety.

## Finding and state workflows

Bind Solidity storage declarations as `state_variable` nodes and inspect
`state_read_by`, `state_written_by`, `readers_of`, and `writers_of` alongside
call paths. Storage nodes are not function call targets. Query relationships
retain occurrence locations; do not turn repeated edges into independent claims.

SARIF imports resolve indexed artifacts and chained URI bases before matching
source files. Undefined base IDs use analysis-root-relative paths; defined bases
are bounded directory URIs. Keep relocation rules explicit and inspect unmatched
results. SARIF description-only bases fall back to the analysis root;
percent-encoded paths decode consistently. Chain limits do not depend on finding
order or cached results.
Repeated finding imports and JSON-only CLI output have regression coverage;
verify those behaviors before enabling the corresponding workflow gate.

## Suggested compatibility checks in the skills repository

Run the shipped scripts and pending workflow changes against installed v0.6 and
v0.7 artifacts. Exercise signature-only diffs, confidence changes, storage types,
state readers/writers, an entrypoint querying itself, missing/empty roots,
non-default languages, malformed syntax, and same-basename SARIF artifacts.
Validate JSON stdout with a JSON parser and repeat a finding import to verify
its documented idempotence. Include the new callable identities and unsupported
syntax controls in strict schema tests. Record version-specific expectations;
update gates only after those tests pass.

## Release preflight

The publishing workflow runs `tests/release_preflight.py` before building and
again against the built wheel and sdist. The release tag, pyproject version,
runtime version, dated changelog heading, wheel metadata and root sdist `PKG-INFO`
must agree. An `## Unreleased` section can coexist with dated entries.
Only a dated entry for the intended version satisfies preflight.
See [Preparing a release](../CONTRIBUTING.md#preparing-a-release) for the
maintainer's build and validation steps.
