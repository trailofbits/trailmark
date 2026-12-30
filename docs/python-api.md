# Python API

Trailmark has two entry points:

- `trailmark.parse` returns a raw `CodeGraph` and nothing else.
- `trailmark.query.api.QueryEngine` parses, indexes, detects entrypoints, and
  answers queries. Most users want this one.

## Parsing only

`parse_file()`, `parse_directory()`, `parse_roots()`, and
`QueryEngine.from_directory()` accept `parsers={"cpp": "clang"}` to select
an optional backend explicitly. A `ParserConfig` from `trailmark.plugins` also
accepts backend-specific options. Built-in parsers remain the default; see
[parser plugins](plugins.md) for the versioned extension interface.

```python
from trailmark.parse import parse_directory, parse_file

graph = parse_file("path/to/file.py")                      # language from the extension
graph = parse_file("path/to/header.h", language="objc")    # or explicit
graph = parse_directory("path/to/project", language="auto")
```

The same functions are exported from the top-level `trailmark` package, along
with:

- `detect_languages(path)` returns the languages that have at least one file
  under `path`, using the same directory-skipping rules as parsing.
- `supported_languages()` returns every accepted `language` key.

`parse_directory()` applies cross-file call linking, type linking, and
`.trailmark/links.toml`, but not entrypoint detection. To get entrypoints, build
a `QueryEngine`.

`parse_directory()` and `QueryEngine.from_directory()` reject missing roots and
paths that are not directories with `ValueError`. They also reject a directory
where no source files were inspected for the selected languages. The default
language is Python; use `language="auto"` or an explicit language list for other
projects. Pass the keyword-only `allow_empty=True` to permit an existing directory
with zero matching files, including an empty `auto` parse. A source file with no
declarations still counts as inspected and does not require this option.

`CodeGraph.source_file_counts` records inspected files per selected language,
including zero counts in explicit language lists. A shared header belongs to
one parser and counts once. `GraphStore.source_file_counts()` returns a copy.
`QueryEngine.summary()` and the exported JSON summary include `languages`,
`source_files` (the total), and `source_file_counts`. Manually assembled graphs
have no coverage metadata unless the caller supplies it. These counts describe
the selected files, not parser completeness or coverage of unselected languages.

### Selecting source roots

`SourcePolicy` applies the same selection contract to every supported language.
Select dependency or plugin directories explicitly when their code belongs in
the analysis:

```python
from trailmark import SourcePolicy, SourceRoot, parse_roots

policy = SourcePolicy(
    roots=(
        SourceRoot("project", "application"),
        SourceRoot("project/vendor/selected", "dependency", "dependency"),
    ),
    exclude=("generated/**", "var/cache/**"),
    include=("generated/reviewed.py",),
)
graph = parse_roots(policy, language="auto")
```

Roots are ordered: a canonical file belongs to the first root that selects it.
An explicitly selected root bypasses its parents' exclusions. Multiple roots
prefix node IDs with `root_name::` to preserve source identity. Include and
exclude globs are relative to each root; explicit includes override exclusions.
`*` and `?` match within a path segment; each `**` can span zero or more
directories, including consecutive globstar segments. Wildcards also match
newline characters in POSIX filenames. A matched
directory excludes its descendants, including when a specific include keeps
traversal open. Both `build` and `build/` exclude that directory.
Directory symlinks are not followed, file symlinks cannot escape a root, and
canonical files are parsed once. These rules also apply to the default directory
parse. The supplied root's absolute lexical path is preserved in source locations;
canonicalization is used only for containment and deduplication.
Source selection does not prove deployment or
external reachability.
Ordinary calls are linked within each selected root. With multiple explicit
roots, Python also links absolute imports and calls with existing lexical import
bindings to uniquely matching Python definitions in other selected roots. Supply
the directory that contains the importable modules or packages, such as a
dependency checkout's `src/` directory. Existing within-root links retain
precedence. Relative imports stay within their root, and ambiguous matches
remain unresolved. The analysis uses the selected files as source evidence and
leaves runtime import precedence and package re-exports unresolved.

Qualified declarative references and anchored PHP includes can also span
selected roots.

`parse_directory(..., source_policy=policy)` and
`QueryEngine.from_directory(..., source_policy=policy)` use the policy's roots
instead of the path argument. `CodeGraph.source_policy` retains the effective
policy and file decisions. `GraphStore.source_policy()` and
`QueryEngine.source_policy()` return detached copies; JSON exports include the
same manifest. Unsupported extensions are recorded as `unparsed`. Default
dependency and cache directory exclusions are unchanged; additional generated
directories require explicit exclude globs. Excluded directories are pruned and
recorded once unless an include could select a file beneath them.
When already-parsed graphs merge, each original policy is retained under
`components`; the merge does not rerun source selection.

### Parallel parsing

Set `TRAILMARK_JOBS` to a number of worker processes, or to `auto` for every
CPU available to the process, to parse C++ files in parallel. Unset, empty or
invalid values parse in the calling process, as before. Workers plan module
identities from the same directory selection, and per-file graphs are merged
in the original file order, so the resulting graph is identical to a serial
parse; cross-file linking and later analyses still run in the calling process.
On Linux, workers start with `fork` when the calling process has one thread.
On macOS, Windows and in threaded callers, they use `spawn`. Scripts using
`spawn` must put the parsing call under an `if __name__ == "__main__":`
guard. Other languages parse serially.

## Building a `QueryEngine`

```python
from trailmark.query.api import QueryEngine

engine = QueryEngine.from_directory("path/to/project")                    # Python
engine = QueryEngine.from_directory("path/to/project", language="auto")
engine = QueryEngine.from_directory("path/to/project", language="python,rust")

engine = QueryEngine.from_graph(graph)   # wrap a CodeGraph you already have
```

`QueryEngine.from_graph(graph)` retains the supplied mutable graph and
normalizes its proxy nodes in place. Make any direct node and edge edits before
constructing the engine, then use the engine's methods for later changes.
`from_graph()` does not run entrypoint detection. If you manage a `GraphStore`
yourself, call `rebuild_index()` after direct structural edits.

## Referring to nodes

Every method that takes a `name` accepts a full node ID (`auth:Auth.verify`), a
qualified name (`Auth.verify`), or a bare name (`verify`). Lookup tries an exact
node ID first. It then searches concrete declarations by exact name, `:name`
suffix, then `.name` suffix, before applying those tiers to proxy nodes.

When several nodes match at the same tier, the first one parsed wins; there is
no ambiguity error. Use a full node ID when a name is common, or to query a
proxy node directly. Diagrams use the same ranking.

A name that matches nothing returns `[]` (or `False` for the annotation
mutators) rather than raising.

## Method reference

Results are plain dicts and lists that serialize to JSON. Node results include
the node's `id`, `name`, `kind`, `location`, and parser metadata. Transitive
and state-access queries return nodes ordered by ID. Collections in results,
such as `summary()` dependencies and subgraph members, are copies; changing
them does not change the graph.

### Calls and reachability

| Method | Returns |
| --- | --- |
| `callers_of(name)` | Nodes with a direct call edge to `name` |
| `callees_of(name)` | Nodes `name` calls directly |
| `ancestors_of(name, *, edge_kinds=("calls",))` | Nodes that transitively reach `name` through selected edges (upward slice) |
| `reachable_from(name, *, edge_kinds=("calls",))` | Nodes transitively reachable from `name` through selected edges |
| `paths_between(src, dst, *, max_depth=20, edge_kinds=("calls",))` | Paths from `src` to `dst`, as lists of node IDs |
| `entrypoint_paths_to(name, max_depth=20)` | Call paths from any detected entrypoint to `name` |

Transitive queries follow `calls` edges by default. The `edge_kinds` tuple on
`reachable_from`, `ancestors_of`, and `paths_between` accepts strings or `EdgeKind`
members. For example, `engine.reachable_from("claim", edge_kinds=("references",))`
follows symbol references, while `edge_kinds=("calls", "references")` combines
both relationships. An empty tuple traverses no edges; invalid kinds raise
`ValueError`, including for missing names. Valid queries for missing names return
`[]`. Callers, callees, entrypoint paths, and preanalysis remain calls only.

Path queries return distinct node-ID sequences. `max_depth` is the maximum edge
count (default 20) and must be positive; zero or a negative value raises
`ValueError`. A path from a node to itself returns `[]`.

### Call structure

| Method | Returns |
| --- | --- |
| `call_metrics()` | Source functions and methods ordered by decreasing cyclomatic complexity, then node ID. Missing scores come last |
| `recursive_groups()` | Groups of two or more functions or methods that can reach each other through calls |
| `module_cycles()` | Groups of two or more modules that can reach each other through cross-module calls |
| `call_structure()` | The three results under `functions`, `recursive_groups`, and `module_cycles`, plus `resolved_call_pairs` |

These queries use only `certain` or `inferred` calls between source functions
and methods. They count each directed pair once, even if the caller invokes
the same target at several sites. `resolved_call_pairs` includes direct
self-calls. Each function row gives `node_id`, `module_id`, `location`,
`cyclomatic_complexity`, `caller_count`, `callee_count`, and `self_recursive`.
The two counts exclude the function itself. A function can call itself and
also belong to a mutually recursive group.

Each group represents one maximal strongly connected component. Its `members`
are sorted IDs. Its `calls` are distinct `source` and `target` function ID pairs,
sorted by source and then target. Only calls between different members appear.
Larger groups come first, with ties ordered by member IDs. A module cycle can
exist even when different functions make the calls in each direction and no
function can reach itself. Import edges play no part in these groups.

For example, save this Python module as `src/parity.py`.

```python
def even(n):
    return n == 0 or odd(n - 1)

def odd(n):
    return n != 0 and even(n - 1)
```

Inspect the group and the calls that connect it.

```python
from trailmark.query import QueryEngine

engine = QueryEngine.from_directory("src")
report = engine.call_structure()
assert report["resolved_call_pairs"] == 2
assert report["recursive_groups"][0]["members"] == ["parity:even", "parity:odd"]
assert report["module_cycles"] == []
```

The counts describe the static graph. Dynamic dispatch, unresolved calls and
parse diagnostics can hide dependencies. Check `call_resolution()` and
`parse_diagnostics()` alongside the report. For a given edge, use `call_sites()`
to inspect available source occurrences and their bindings.

### Attack surface and complexity

| Method | Returns |
| --- | --- |
| `attack_surface()` | Each entrypoint's node ID, kind, trust level, asset value, description, and parser attributes such as Solidity visibility |
| `complexity_hotspots(threshold=10)` | Functions with cyclomatic complexity &ge; `threshold` |
| `functions_that_raise(exception_name)` | Functions whose parser-detected exception types include `exception_name` |
| `exception_events(name)` | Source-located throws, rethrows, handlers, cleanup and throwing declarations owned by a node |
| `exception_support()` | Capability limits for the inspected frontend languages, including propagation and implicit execution |
| `error_trace(name, *, max_depth=8, max_paths=100)` | [Trace failures through callers](exceptions.md#tracing-errors-through-callers) for any built-in frontend. Inspect `origins`, `paths`, `candidates`, `gaps` and `truncated`. Binary steps include an `address` when available. Missing nodes return `{}`. |
| `summary()` | Total nodes; function, class, and proxy counts; call-edge count; dependencies; entrypoint count; selected languages and inspected source-file counts |
| `parse_diagnostics()` | Grammar errors and explicitly unsupported constructs, with language, grammar, source span, kind and message |
| `unresolved_relationships()` | Raw edges excluded from the index, with missing-endpoint flags, source locations, and reasons |
| `source_policy()` | Effective source roots, globs, and inspected/skipped/unparsed file decisions; empty for graphs without source-selection metadata |
| `entrypoint_evidence(name=None)` | Source observations for reported entrypoints and candidates, including binding status and unresolved facts |
| `entrypoint_candidates(name=None)` | Evidence whose target is outside the reported attack surface, including unresolved targets |
| `add_entrypoint_evidence(evidence)` | Store a frozen `EntrypointEvidence` after validating referenced node IDs; never promotes an entrypoint |

`EntrypointEvidence` lives in `trailmark.models.entrypoints`. Its basis is
`language`, `declaration`, `heuristic`, `reference`, or `override`; its binding
is `resolved`, `unresolved`, or `ambiguous`. Source patterns retain a heuristic
basis even when they report an entrypoint. Facts include the source occurrence,
optional source/target node IDs, symbol, scalar details, argument source text,
and explicit unresolved facts. IDs derive from the complete observation, so
distinct registrations of one handler are retained. `CodeGraph.merge()` retains
evidence, and JSON exports include `entrypoint_evidence` when present.

`QueryEngine.from_directory()` runs candidate discovery alongside detection.
For a raw graph, call
`trailmark.analysis.entrypoint_candidates.discover_entrypoint_candidates(graph)`
before constructing an engine. This pass adds evidence and reference edges;
it never labels candidates as externally reachable.

### Types

| Method | Returns |
| --- | --- |
| `generic_parameters(name)` | Generic type parameters declared by `name` |
| `type_references(name)` | Type references in `name`'s parameters, return type, raised/caught/declared exceptions, and generic bounds |

### Persistent state (Solidity)

| Method | Returns |
| --- | --- |
| `state_read_by(name)` | State variables `name` reads directly |
| `state_written_by(name)` | State variables `name` writes directly |
| `readers_of(name)` | Functions, constructors, and modifiers that read state variable `name` |
| `writers_of(name)` | Functions, constructors, and modifiers that write state variable `name` |

Each returns distinct nodes ordered by ID. See
[Solidity persistent state](languages.md#solidity-persistent-state) for what
counts as a read or write.

### Annotations and findings

| Method | Returns |
| --- | --- |
| `annotate(name, kind, description, source="manual")` | `True` if the annotation was added |
| `annotations_of(name, kind=None)` | Annotations on `name`, optionally filtered by `AnnotationKind` |
| `clear_annotations(name, kind=None)` | `True` if the node exists, whether or not anything was removed |
| `nodes_with_annotation(kind)` | Nodes carrying an annotation of `kind` |
| `findings(kind=None)` | Nodes with `finding` or `audit_note` annotations (or only `kind`), each with its matching annotations |
| `preanalysis()` | A summary of each pass; results are stored as annotations and subgraphs |
| `augment_sarif(sarif_path, *, replace_existing=True)` | Match counts for a SARIF import |
| `augment_weaudit(weaudit_path, *, replace_existing=True)` | Match counts for a weAudit import |
| `augment_binary(graph_path, *, connect_sources=True)` | Counts of imported binary nodes, edges, and source correspondences |
| `augment_binary_file(path, *, options=None)` | Native import counts, artifact IDs, completeness, and diagnostics |
| `binary_artifacts()` | Artifact identity, metadata, decoding provenance, coverage and gaps |
| `binary_ranges(name, *, artifact=None, line=None)` | Compiled ranges associated with a source or binary node, optionally filtered by artifact ID or source line |
| `source_at_address(artifact, address, *, address_kind="va")` | Source mappings and inline frames at a link-time VA, RVA, or file offset |
| `disassemble_binary(artifact, start, end, *, address_kind="va", max_instructions=256)` | Bounded instructions, source mappings, truncation, completeness, and diagnostics |

Native methods have been available since 0.8.0 and require the optional `trailmark[binary]`
extra plus host tools for ingestion/disassembly. Frozen `BinaryImportOptions`,
`BinaryLimits`, and `BinarySelection` configure tool families, exact slices,
verified local debug companions, path remapping, explicit ranges, and strictness.
See [compiled binary evidence](binaries.md) for address spaces, matching order,
stripped-code mapping files, and atomic failure behavior. Existing JSON
`augment_binary()` remains independent of the extra.

```python
from trailmark.models.annotations import AnnotationKind

engine.annotate(
    "handle_request",
    AnnotationKind.ASSUMPTION,
    "Caller has already authenticated the session token",
    source="llm",
)
engine.annotations_of("handle_request")
engine.nodes_with_annotation(AnnotationKind.FINDING)
```

Annotation kinds include `assumption`, `precondition`, `postcondition`,
`invariant`, `assertion`, `frame`, `termination`, `exceptional_condition`,
`recommendation`, `pledge`, `verification_boundary`, `contract_candidate`,
`blast_radius`, `privilege_boundary`, `taint_propagation`, `finding`, `audit_note`,
and the structured `constraint` kind. See [Findings and preanalysis](augmenting.md)
for imports and preanalysis.

### Source contracts

Each description preserves the complete clause as written, including comments
inside it and original line breaks. A single Rust attribute can contain several
Anodized fields, and a Python contract call can contain two predicates. Each
field or predicate gets its own source slice. Repeated clauses keep their
source order on each owner. The `source` identifies the parser or framework,
for example `parser:dafny` or `parser:kani`. See the
[coverage table](parser-coverage.md#verification-clauses) for supported forms.

The `location` gives the file path, one-based lines and zero-based UTF-8 byte
columns. The end position is exclusive. For a single line, slice the encoded
line with `line[start_col:end_col]`. Decode the slice after selecting the bytes.

```python
from trailmark.models import AnnotationKind
from trailmark.query.api import QueryEngine

engine = QueryEngine.from_directory("./src", language="dafny")
for node in engine.nodes_with_annotation(AnnotationKind.PRECONDITION):
    for clause in engine.annotations_of(node["id"], AnnotationKind.PRECONDITION):
        if clause["source"] == "parser:dafny":
            print(node["id"], clause["location"], clause["description"])
```

A loop clause stays on its function. Use `scope` to distinguish it from a
declaration clause and `enclosing_location` to find the loop. Other scopes
are `body`, `type`, `field`, `parameter`, `result`, and `module`. Ordinary
declaration clauses omit `scope`. The optional `keyword` identifies the
syntax, such as `reads` or `writes`. The optional `guards` list preserves
conditional predicates in outer-to-inner order. Trailmark does not evaluate
Rust configuration.

An unresolved `#[requires(...)]` or `@contract3(...)` produces a
`contract_candidate` with `possible_kind` and `confidence="uncertain"`.
Its source is `parser:rust` or `parser:python`. Unfiltered `annotations_of()`
includes candidates. A precondition search excludes them. To inspect them
separately, use the same API on a Rust or Python graph.
Conditional imports can leave a framework ambiguous even through an alias.
When the alternatives identify the same clause kind, the alias also produces
a candidate.

```python
kind = AnnotationKind.CONTRACT_CANDIDATE
for node in engine.nodes_with_annotation(kind):
    for candidate in engine.annotations_of(node["id"], kind):
        print(candidate["possible_kind"], candidate["location"], candidate["description"])
```

Use `trailmark analyze --language dafny --snapshot ./src` to retain the
annotations in `graph.annotations`. The lightweight JSON export omits them.
Use the same Trailmark build to write and read contract snapshots.
The current reader accepts format-2 annotations without the optional clause
fields. Older readers can reject new kinds or fields even when a local build
reports the same package version.

Each clause stays on the declaration that contains it. For an interface or
a refinement, follow `corresponds_to` from the original declaration to its
implementation. Missing or ambiguous declarations can leave a contract
unrecorded. A bodyless Verus declaration can own clauses on a
[`specification` node](languages.md#verus). Use the full node ID returned
by `nodes_with_annotation()` to distinguish it from a same-name function.
No verifier runs during parsing. `check_preconditions()` evaluates
only [typed parameter policies](constraints.md#entailment-and-typed-preconditions).

### Constraint evidence (v0.10.0)

`call_sites(name)` returns source occurrences, operand expressions and labels,
current target bindings, and explicit gaps. For C, C++, and Objective-C,
`bindings[*].conditional_guards` lists the [preprocessor tests](parser-coverage.md#c-family-preprocessing-limitations)
that select a guarded occurrence. The field is optional. A binding's
`confidence` describes its target independently of the build configuration.

Node and edge records in queries and `to_json()` expose the same optional
`conditional_guards` list alongside the original attributes. Inspect each
occurrence separately. An absent list cannot establish build coverage.

`annotate_constraint(...)` saves a
source-bound predicate claim; `constraints_of(name)` includes snapshot-relative
freshness, `stale_reasons`, and a human-readable `rendered` predicate. The query
summary also includes `rendered`. Typed predicates remain authoritative; display
text is not a serialization format. Claims use portable `ClaimDependencies`
digests for their occurrence, target bindings, and caller plus target signatures,
preserving unchanged claims across unrelated file edits.
`constraint_summary(name, parameter, *, assumptions=(), max_depth=8)` returns a
conditional or unknown summary for a zero-based parameter index.
Its `sites` retain each incoming route's predicate, accepted claims and gaps;
`unblock` proposes explicit assumptions for review and reuse.
`ParameterForward(ArgumentRef(i), p)` records reviewed value transfer from a caller
parameter. Each upstream wrapper requires `complete_callers:NODE_ID`;
`sites[*].forwarded` contains flat `ForwardedSummary` receipts. The shared
`max_depth` range is 0 through 32, with explicit depth, cycle and predicate-size
gaps. Caller declaration changes invalidate dependent forwarding claims.
The v0.10.0 summary shape omits the former `graph_fingerprint` field; claims
retain their own local dependency digests.
The obsolete `GraphStore.graph_fingerprint()` helper is removed; use claim
dependencies to assess freshness.
`constraint_support()` lists the capabilities of all registered frontends.
Nine frontends have conservative signature profiles; consult the
[binding boundaries](constraints.md) before relying on parameter transfer.
Missing formals, invalid arity, unresolved dispatch and possible value conversions
retain gaps. Python methods require explicit mappings; supported method profiles
keep their receiver separate from formal slots. PHP visibility is canonical lowercase.
`export_claims()` returns a portable, JSON-serializable claim artifact with its
own `claims_version=1`; it has no Trailmark version pin. `import_claims(records)`
returns imported and duplicate counts, stale records with reasons, and orphaned
records with inactive candidates. Imports retain attribution and downgrade claims
to `asserted`. GraphStore and CodeGraph use frozen `ConstraintClaims` and
`ClaimImportReport` models for these operations.
`caller_inventory(name)` returns observed `incoming` calls, separate `references`,
heuristic unresolved `candidates`, `entrypoint`, `entrypoint_evidence`, and
declared `visibility`. Each incoming record retains the full edge, including
confidence and deferred attributes, plus its call-site ID and source evidence
when available. Missing call-site records remain visible as `null` fields.
Candidate reasons are `name_match`, `dynamic_callee`, or `dispatch_primitive`.
Inventories never attest caller completeness. The graph and store return frozen
`CallerInventory` records; the query facade returns JSON-serializable dictionaries.
Missing nodes return `None` at the lower layers and `{}` through the query facade.
`constraint_entails(name, parameter, predicate, *, assumptions=(), max_depth=8)`
returns `result`, `summary_status`, `gaps`, and independent per-site decisions.
Its bounded reasoner supports `contains` and `not(contains)` as well as finite
sets, intervals, affixes and charsets. An unsupported implication stays `unknown`.
`annotate_precondition(...)` saves a typed parameter policy and signature digest;
`check_preconditions(name, *, assumptions=(), max_depth=8)` returns its status and
per-site decisions. Changed signatures yield `stale`. Saved policy assumptions
are never accepted automatically. Ordinary prose preconditions remain supported.
Evidence diffs compare typed policy meaning and signature freshness, excluding
the saved signature digest itself. Re-attesting an unchanged policy against an
updated signature does not create annotation churn; a newly stale policy does.
Claim diffs also retain imported producer attribution from `provenance`.
See [Constraint annotations](constraints.md) for the grammar, assumptions, agent
workflow, and the distinction between reviewed claims and proofs.

### Subgraphs

Named subgraphs are sets of node IDs. Preanalysis and finding imports create
them, for example `tainted`, `entrypoints:untrusted_external`, and
`sarif:error`.

| Method | Returns |
| --- | --- |
| `subgraph_names()` | Every subgraph name on the graph |
| `subgraph(name)` | The nodes in a subgraph |
| `subgraph_edges(name, *, edge_kinds=None)` | Edges whose endpoints are both in the subgraph, optionally filtered by kind |
| `connect_subgraphs(source, target, *, max_depth=20, edge_kinds=("calls",))` | Paths from any node in one subgraph to any node in another |

`GraphStore.add_subgraph()` copies membership and rejects unknown node IDs
without changing an existing group. Subgraph reads, paths, and JSON export
ignore stale members left in the mutable `CodeGraph`.
If the two subgraphs share an existing node, `connect_subgraphs()` can return
that node as a one-node path.

### Call resolution

| Method | Returns |
| --- | --- |
| `unresolved_calls(name=None)` | Each unresolved call site, optionally only those made directly by `name` |
| `call_resolution()` | Call-site counts and unresolved calls grouped by callee name |

See [Call resolution](call-resolution.md).

### Diff and export

| Method | Returns |
| --- | --- |
| `diff_against(other)` | Structural diff from `other` (the earlier snapshot) to this engine's graph |
| `to_json(indent=2)` | The graph as a JSON string |

```python
before = QueryEngine.from_directory("before/")
after = QueryEngine.from_directory("after/")
diff = after.diff_against(before)
# Keys: source_coverage {before, after}, summary_delta, nodes {added, removed, modified},
#       edges {added, removed}, entrypoints {added, removed, modified}
#       annotations, call_sites, parse_diagnostics, entrypoint_evidence {added, removed},
#       subgraphs {name: {added, removed, created, deleted}}
```

`source_coverage` contains the two graphs' per-language `source_file_counts`,
even when there are no changes. Modified nodes contain an `id` and `changes`;
each changed field has `before` and `after` values. Comparison covers:

- `name`, `kind`, `origin`, `cyclomatic_complexity`, and `line_span`;
- `parameters` (the ordered parameter names), `parameter_types`, and
  `parameter_defaults` (parallel ordered lists);
- `parameter_bindings` (the ordered binding profile, when recorded)
- `return_type`, `exception_types`, `type_parameters`, and `attributes`;
- `exception_events` (kind, syntax, confidence, expression, type hints and presence of a
  protected region; moving source locations alone does not change this field).

For a declaration present on both sides, `changes.parameter_bindings` reports
the full `before` and `after` profiles when they differ. Each slot records
`name`, `kind`, and `value_preserving`. A missing profile appears as `null`.
A known profile with no parameters appears as `[]`. For example, adding `/`
after a Python parameter can change its kind from `positional_or_keyword` to
`positional_only` even when its name, type and default stay the same.

Type references are objects with `name`, `module`, and recursive `generic_args`,
or `null` for an absent type. Type parameters contain `name`, `constraints`,
`default`, and `variance`. Attributes are objects, so their order is ignored.
Each added or removed edge contains `source`, `target`, `kind`, and `confidence`.
A confidence change appears as removal of the old edge and addition of the new
one. Parallel edges with identical endpoints, kind, and confidence are collapsed
in the edge lists; the summary delta still reflects total edge counts.

Evidence sections compare multisets, retaining duplicate records. Call identities
include a one-based occurrence ordinal among matching syntax in the same caller
and source file. Swapping claims between identical calls therefore changes the
annotation diff. Comparison excludes source positions and derived hashes; display
locations remain on added and removed calls, diagnostics and entrypoint evidence.
Named root-relative paths and canonical occurrence references make evidence
portable across checkouts and blank-line insertions. Position suffixes in callable
IDs become occurrence ordinals. Paths outside recorded roots remain explicitly
unresolved and retain their literal spelling.
Shared proxy targets use their full scoped identities rather than the source
location of their first caller. Adding an earlier caller therefore adds that
call without replacing evidence for existing calls to the same proxy.

Constraint records include their call identity, semantics, predicate, source
evidence identities, named assumptions, justification, active state and stale
reasons. Site-scoped assumptions use the same call identity. Entrypoint evidence
references use canonical source occurrences rather than location-derived IDs.
Annotation descriptions and sources remain significant, including preanalysis
annotations. Subgraph changes include membership and creation or deletion of
empty named subgraphs. Call-site changes include operands, receiver, execution,
gaps, target bindings, confidence and edge attributes.

The `relationship_guards` section compares guarded non-call relationships
using portable endpoints, relationship kind, confidence and occurrence.
Occurrence numbers start at one and count unguarded occurrences of the
same relationship too. Trailmark orders occurrences by line and column.
When positions tie or are missing, decoded guards and confidence break
the tie so graph insertion order cannot change the diff.
Each added or removed record carries the decoded
`conditional_guards` and a location when available. A guard change replaces
the evidence while the same structural edge can remain present. Guarded
calls appear under `call_sites` and declaration tests under `changes.attributes`.

For a shared node, `changes.error_evidence` compares the recorded failure
operations. The `before` and `after` objects contain the language, execution
mode, gaps, signals, error returns, result uses, handler exits, diagnostics,
awaited calls, protected callbacks and lexical regions. The `type_bindings`
map shows which exception names resolve to a different spelling in the
trace. Changing a catch alias can change that map even when the handler
text stays the same. Unused imports do not appear in it. A side with no
recorded error evidence appears as `null`. Call and callback links use the
same portable occurrence identities as the evidence sections. A missing
link target appears as `{"missing": true}`.

Region references use one-based positions within each side's lists.
`protected_by` and `handler_bodies` refer to exception events. In Java,
`resource_headers` links a resource specification to its cleanup event.
Each resource with a recorded close signal has a child region that groups
its initializer calls with that signal. Moving a call outside the header or
between resources can change the failure path even if the call stays on
the same line. The `protected_exits` and `exit_bodies` fields refer to handler exits.
Each region lists only its direct members. Calls carry their identities,
while `signals`, `returns`, `diagnostics` and `events` refer to their
respective lists. A nested region's `parent` points to its enclosing
region. Thus a call can change handler coverage without changing its
syntax or destination. The comparison omits namespace and import lookup
tables and does not run error traces or determine runtime handler matches.

Diffs compare extracted evidence and do not establish semantic equivalence. Comparison ignores
source bodies, docstrings, branch conditions, absolute positions (except node line
span), and edge locations. Outside call sites, only conditional guard attributes enter the comparison. Missing
call sites retain an explicit missing state; their original occurrence cannot be
reconstructed from a claim alone. Build both
snapshots with the same Trailmark version and language selection before
interpreting the result.

Upgrade note: strict diff validators must accept the new `annotations`,
`subgraphs`, `call_sites`, `parse_diagnostics` and `entrypoint_evidence` sections.

## JSON export

`to_json()` and `trailmark analyze`'s default JSON output contain nodes, edges, subgraphs, and a
summary. Since v0.7, graph exports also contain top-level `trailmark_version`
(the exporting package's `trailmark.__version__`) and `schema_version`
(currently `1`). `schema_version` changes for incompatible export-format
changes; additive fields may appear within a schema version. It does not
version parser behavior, so compare exports generated with the same Trailmark
version and language selection even when their schema versions match.
Unversioned exports from older releases have no declared schema version;
rebuild both snapshots with one tested version before interpreting a diff.
These fields identify the exporter, not the source revision or all settings
used to construct a graph. Trailmark does not import graph exports or
automatically validate their compatibility.

When raw relationships have absent endpoints, exports also include
`unresolved_relationships`. These relationships remain in `edges`; indexed
traversal cannot follow them until both endpoints exist. External imports and
bases can legitimately be unresolved. Inspect the inventory instead of treating
the indexed topology as a complete account of the raw evidence.

Graph exports include `exception_support` for identified frontend languages and
nonempty node `exception_events`. The [exception audit](exceptions.md) describes
their source-evidence contract and runtime coverage limits.

The JSON export omits annotations, entrypoint tags, and call-site
locations, so it does not preserve all analysis state. While the engine is
available, use `findings()`, `annotations_of()`, `attack_surface()`, and
`unresolved_calls()` for those details.

Native imports add `binary_artifacts`, `binary_ranges`, and
`binary_source_mappings` sections containing persistent evidence. Instruction
text is obtained again through bounded disassembly and is not stored in the
graph. Native call edges retain call-site addresses in edge attributes.

## Reloadable analysis snapshots

The v0.10.0 constraint API uses snapshot format 2. It adds source call sites,
parameter binding modes, and typed constraint payloads. Format-1 snapshots must
be rebuilt; see [constraint persistence](constraints.md#identity-and-persistence).

`to_snapshot()` returns a separate JSON format that preserves complete analysis
state: every node and edge with its locations and attributes, annotations,
entrypoint tags and evidence, diagnostics, source policy, subgraphs, dependencies,
and binary evidence. `QueryEngine.from_snapshot(snapshot, verify_sources=False)`
accepts that JSON string or its decoded dictionary. Loading validates the format,
schema, exporter version, typed fields, evidence identities, and graph references
before building the index. Dangling relationships are permitted only with a matching
explicit inventory. Incompatible or malformed snapshots raise `ValueError`.
Binary, proxy, and synthetic nodes may retain the line range `(0, 0)` for
unknown source locations. Source-node locations use positive line numbers.

```python
from pathlib import Path
from trailmark.query.api import QueryEngine

engine = QueryEngine.from_directory("project", language="auto")
Path("analysis.snapshot.json").write_text(engine.to_snapshot())
restored = QueryEngine.from_snapshot(Path("analysis.snapshot.json").read_text())
```

Loading does not reparse, import, or execute target source, and works without the
source checkout. `verify_sources=True` additionally requires every recorded source
file to be present with its parse-time SHA-256 digest. Manually assembled graphs
can have unfingerprinted sources; verification rejects those snapshots. Fingerprints
cover inspected files, not external dependencies or deployment configuration.

The snapshot records `snapshot_version`, `trailmark_version`, source and tool Git
revisions when available, selected-source digests, and a digest of the installed
Trailmark Python code. Pass `source_revision=` and `tool_revision=` to `to_snapshot()`
when revision identifiers come from another system. Digests distinguish modified
working trees sharing a commit. Loading requires an exact Trailmark package
version match. These checks establish compatibility and identity,
not authenticity.

`CodeGraph.to_snapshot()` and `GraphStore.to_snapshot()` return detached dictionaries;
their `from_snapshot()` class methods restore model data and indexes respectively.
The snapshot preserves finalized relationships and resolved type-file provenance;
temporary parser lookup staging is not a reusable parser session. The lightweight
`to_json()` export retains its existing persistence limits.

## Compatibility

New `NodeKind`, `EdgeKind`, and `AnnotationKind` members may be added in minor
releases. For example, `NodeKind.SCHEMA`, `TABLE`, `VIEW`, and `PROCEDURE` were
added in 0.5.0. Code that matches enum values exhaustively should handle
unknown members.

`trailmark.query.api.detect_languages` is a deprecated alias for
`trailmark.parse.detect_languages`.

### Version notes

Development builds can share a version number with the previous release.
To support both, check for the method you need. For example, use
`hasattr(engine, "error_trace")` before requesting a failure trace.

| Since | Added |
| --- | --- |
| 0.3.0 | `trailmark.parse` (`parse_file`, `parse_directory`, `detect_languages`, `supported_languages`) |
| 0.4.0 | `connect_subgraphs`, `subgraph_edges`, `generic_parameters`, `type_references`, `augment_binary`, proxy nodes |
| 0.7.0 | `state_read_by`, `state_written_by`, `readers_of`, `writers_of`, `unresolved_calls`, `call_resolution`; `replace_existing` on the finding importers; keyword-only `max_depth` on `paths_between`; directory `allow_empty`, source-file coverage in summaries and diffs, and the expanded structural diff fields above |
| 0.7.1 | `SourceRoot`, `SourcePolicy`, `parse_roots`, directory `source_policy`; `source_policy()`, `entrypoint_evidence()`, `entrypoint_candidates()`, `add_entrypoint_evidence()`, `EntrypointEvidence`, and `EdgeKind.REFERENCES` |
| 0.8.0 | `augment_binary_file`, `binary_artifacts`, `binary_ranges`, `source_at_address`, `disassemble_binary`; `BinaryImportOptions`, `BinaryLimits`, and `BinarySelection` |
| 0.9.0 | `edge_kinds` on `reachable_from`, `ancestors_of`, and `paths_between` |
| 0.9.1 | Reloadable `to_snapshot()` and `from_snapshot()` on `CodeGraph`, `GraphStore`, and `QueryEngine` |
| 0.10.0 | Source call sites, constraint annotations and summaries, entailment, preconditions, wrapper forwarding, caller inventories, and portable claim import/export; evidence-aware diffs and snapshot format 2 |
| Unreleased | [Call structure](#call-structure) with `call_metrics`, `recursive_groups`, `module_cycles` and `call_structure`, plus [failure tracing](exceptions.md#tracing-errors-through-callers) with `error_trace` |

## Source analysis diagnostics

`CodeGraph.parse_diagnostics` contains immutable `ParseDiagnostic` records.
`GraphStore.parse_diagnostics()` returns a copy; `QueryEngine.parse_diagnostics()`
returns JSON-serializable dictionaries. The exported summary includes the same
`parse_diagnostics` array. Each record identifies its language, grammar, source
location, diagnostic kind and message. Directory merges preserve diagnostics
from every inspected file independently of `source_file_counts`.

Pass `strict=True` to `parse_file`, `parse_directory` or
`QueryEngine.from_directory` to reject graphs with diagnostics. Valid empty
files remain valid. An empty diagnostic list means no problem was recorded;
it does not establish complete language coverage or compiler validation.

Empty and comment-only PowerShell and GraphQL files pass strict parsing. Strict
mode still rejects known grammar gaps, including Cairo `assert!(...)`, and
explicitly skipped Julia macros. See [parser coverage](parser-coverage.md) for
the syntax and ownership limits behind these diagnostics.
