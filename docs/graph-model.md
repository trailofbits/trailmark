# Graph model

A `CodeGraph` holds nodes (`CodeUnit`), directed edges (`CodeEdge`),
annotations, entrypoint tags, named subgraphs, and the dependencies the parser
saw imported.

```mermaid
classDiagram
    class CodeGraph {
        language: str
        root_path: str
        nodes: dict[str, CodeUnit]
        edges: list[CodeEdge]
        call_sites: dict[str, CallSite]
        parameter_bindings: dict[str, tuple[ParameterBinding]]
        annotations: dict[str, list[Annotation]]
        entrypoints: dict[str, EntrypointTag]
        subgraphs: dict[str, set[str]]
        dependencies: list[str]
        add_annotation(node_id, annotation)
        clear_annotations(node_id, kind=None)
        merge(other)
        unresolved_calls()
    }

    class CodeUnit {
        id: str
        name: str
        kind: NodeKind
        origin: NodeOrigin
        location: SourceLocation
        parameters: tuple[Parameter]
        return_type: TypeRef
        exception_types: tuple[TypeRef]
        exception_events: tuple[ExceptionEvent]
        type_parameters: tuple[TypeParameter]
        cyclomatic_complexity: int
        branches: tuple[BranchInfo]
        docstring: str
    }

    class CodeEdge {
        source_id: str
        target_id: str
        kind: EdgeKind
        confidence: EdgeConfidence
        location: SourceLocation
    }

    class Annotation {
        kind: AnnotationKind
        description: str
        source: str
        location: SourceLocation | None
        keyword: str | None
        scope: ContractScope | None
        enclosing_location: SourceLocation | None
        guards: tuple
        possible_kind: AnnotationKind | None
        confidence: str | None
    }

    class EntrypointTag {
        kind: EntrypointKind
        trust_level: TrustLevel
        description: str
        asset_value: AssetValue
    }

    CodeGraph "1" *-- "*" CodeUnit
    CodeGraph "1" *-- "*" CodeEdge
    CodeGraph "1" *-- "*" Annotation
    CodeGraph "1" *-- "*" EntrypointTag
```

Nodes and edges also carry an `attributes` tuple of parser-specific key/value
pairs, such as Solidity visibility or the raw text of an unresolved call.

`type_parameters` lists the generic parameters declared by that source item.
For example, in a TypeScript `class Box<T>` with a method `select<U>`, the
class declares `T` and the method declares `U`. A use such as `Box<number>`
or a string containing `template<Ghost>` introduces no parameters. A
declaration can record written bounds and defaults without resolving them.

## Exception evidence

`CodeUnit.exception_events` retains immutable source occurrences. Each event has
a `kind`, `location`, grammar `syntax`, `confidence`, optional `expression`, syntactic `types`
and optional `protected_region`. Kinds are `raise`, `rethrow`, `handler`,
`cleanup`, `propagate`, `terminate` and `declares`. The latter three kinds allow
frontends to distinguish error propagation and termination from throwing.
An empty event list or empty type list does not mean a function cannot fail.

`protected_region` associates a handler or finally clause with its lexical try
body. Events do not establish runtime handler matching, exception propagation,
cleanup guarantees, or implicit destructor/callback calls. Constructor names are
syntax hints, not resolved runtime types; call syntax can also invoke a factory.
Unknown operands remain visible in `expression` without becoming type names.
Thrown variable names and handler binding annotations are not exception types.
`functions_that_raise()` searches the legacy `exception_types` field, not
transitive effects. Module-level raises remain module events and are not
reported as raising functions. That field can also contain declaration
metadata in schema frontends such as Thrift. Use event kinds to distinguish direct throws, handler
types and declarations.
`exception_events(name)` returns JSON-serializable evidence; missing names return
`[]`. GraphStore and CodeGraph return immutable event objects for known IDs and
an empty tuple for missing IDs. No new execution edges are inferred from events.

Exception evidence is currently collected by the Python, JavaScript, TypeScript,
C++, C#, Java, Objective-C, Kotlin, Swift, Dart and PHP frontends. Kotlin, Swift
and Dart now retain throws whose grammar nodes also represent other control
transfers. Bare returns and breaks do not become throw events. PHP preserves
qualified exception constructor names. Evidence belongs to the smallest modeled
owning callable, including same-line nested declarations. The audit documents
unmodeled closures and other omitted forms. JSON exports include nonempty
`exception_events`; structural diffs compare event content independently of line
movement. Additional frontends retain failure, handler, cleanup, or declaration
evidence as described in the [39-frontend exception audit](exceptions.md).
Ordinary calls with failure-related names are `uncertain` candidates because
names can be shadowed. Known local callable targets and callable parameters
suppress those candidates. Syntax events alone do not prove builtin dispatch.

`exception_support()` describes each inspected language using `partial`,
`unsupported`, `not_applicable` or `unverified` status for event extraction, type
hints, handlers, cleanup, throwing declarations, interprocedural propagation,
implicit execution and binary exception flow. These are frontend capability
profiles, not a completeness certificate for the input. Unknown imported languages
stay unverified. JSON exports retain these profiles alongside nonempty events.

`CodeGraph.error_evidence` maps source owners to frozen facts about error
results and their uses, handler exits, PHP diagnostics, suspension points,
protected calls and other language-specific failure signals. Format-2 snapshots
preserve these facts. Older snapshots without them load with a coverage gap. A fresh parse
supplies the missing evidence. `CodeGraph.error_trace()` and
`GraphStore.error_trace()` return a frozen `ErrorTrace` or `None` for a missing
ID. The query derives paths on demand and leaves ordinary call edges unchanged.
For binary nodes it uses observed calls and symbol names. The `address` on
each step records a binary call site when available. Schema contracts and
proof obligations end at their source declarations.

## Node kinds

| Kind | Used for |
| --- | --- |
| `function` | Free functions and other standalone callables, such as Miden procedures and Rego rules |
| `method` | Functions owned by a class, struct, trait, impl, contract, or service |
| `class` | Classes |
| `module` | Files, packages, and language modules |
| `struct` | Structs and records |
| `interface` | Interfaces, protocols, and ABI declarations |
| `type` | Other named Go types, including scalar, slice, and function types |
| `trait` | Traits and type classes |
| `enum` | Enumerations |
| `namespace` | Namespaces and declared packages |
| `contract` | Smart contracts |
| `state_variable` | Persistent contract storage (Solidity) |
| `library` | Solidity libraries |
| `template` | Circom templates |
| `specification` | Rust and Verus signatures with clauses, Verus external specifications, named F* assumptions, and named Python speclib refinements |
| `schema` | SQL schemas |
| `table` | SQL tables |
| `view` | SQL views |
| `procedure` | SQL procedures |
| `proxy` | Placeholders for unresolved or external call targets |
| `binary_region` | Selected executable ranges without established function boundaries |

A `specification` node owns source clauses and cannot serve as a call target.
Name lookup in queries and diagrams prefers an implementation, then a standalone
specification, then a proxy. An exact ID always takes precedence.

## Node origins

| Origin | Meaning |
| --- | --- |
| `source` | Parsed from a source file |
| `proxy` | Created for a call target that has no declaration in the graph |
| `binary` | Imported from an external binary-analysis graph or a linked native image |
| `synthetic` | Created by a parser for a construct with no named declaration, such as a Circom `component main` or a Miden Assembly `begin` block |

## Edge kinds

| Kind | From &rarr; to |
| --- | --- |
| `calls` | Caller &rarr; callee (or a proxy for it) |
| `reads` | Function, constructor, or modifier &rarr; state variable it reads (Solidity) |
| `writes` | Function, constructor, or modifier &rarr; state variable it writes (Solidity) |
| `inherits` | Subtype &rarr; base type |
| `implements` | Type &rarr; interface or trait it implements |
| `contains` | Owner &rarr; member (module &rarr; function, class &rarr; method, contract &rarr; state variable) |
| `imports` | Module &rarr; imported module, when the frontend emits [import edges](#import-edges) |
| `type_uses` | Function &rarr; type declaration named in its parameters, return type, exceptions, or generic bounds |
| `references` | A callable or declarative source &rarr; a referenced symbol or file; does not imply execution |
| `corresponds_to` | Source node &rarr; matching binary function/region, SQL routine/view &rarr; dependency, or formal signature &rarr; implementation |
| `resolves_to` | Reserved; no built-in pass emits it, but `.trailmark/links.toml` may declare it |
| `specializes` | Reserved; no built-in pass emits it, but `.trailmark/links.toml` may declare it |

Reachability queries (`ancestors_of`, `reachable_from`, path queries) follow
only `calls` edges unless a method takes an `edge_kinds` argument.

For a [Kotlin delegated property](call-resolution.md#kotlin-delegated-properties),
a `references` edge can connect the reading method to a candidate getter.
Each edge has `uncertain` confidence, the read's source location,
`reference_context="kotlin_delegated_read"` and the `property` name.

Lean emits `references` for uniquely resolved explicit symbol uses in signatures
and term bodies, including fields of explicitly typed receivers. These edges
represent syntactic dependencies, without claiming runtime execution or complete
proof dependencies. Each occurrence remains a separate edge. JSON exports include
an optional `location` on `references`, using the same source-location object as
`reads` and `writes`; edges without a location omit the key. This is an additive
export change within schema version 1.

For [Java resource cleanup](exceptions.md#failure-mechanisms), a located
`references` edge can link the owner to a candidate `close()` implementation.
It has `uncertain` confidence, `reference_context="java_resource_close"`,
the `resource` name and a zero-based `close_order` within the resource list.
Order excludes literal nulls and assumes successful initialization.

### Import edges

The following frontends can emit `imports` edges when they recognize an
import, include or module declaration.

- Aiken (`aiken`), Bash (`bash`), Cairo (`cairo`), Circom (`circom`),
  Dafny (`dafny`), F* (`fstar`), FunC (`func`) and Haskell (`haskell`)
- Julia (`julia`), Lean (`lean`), Lua (`lua`), Miden Assembly (`masm`),
  Move (`move`), Perl (`perl`) and PowerShell (`powershell`)
- Protocol Buffers (`proto`), Python (`python`), R (`r`), Rego (`rego`),
  Rocq (`rocq`), Ruby (`ruby`) and Sway (`sway`)
- Tact (`tact`), Tamarin (`tamarin`), Thrift (`thrift`), TLA+ (`tlaplus`),
  VB.NET (`vb`), WhyML (`whyml`) and Zig (`zig`)

Other frontends may record imported names only in the graph's `dependencies`
list. Module-dependency diagrams render only explicit `imports` edges.

Python directory parsing records imports from module and callable scopes to
inspected modules, including inspected parent packages initialized by a dotted
import. These edges describe static import sites, including conditional imports.

## Example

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
exact call site where the path was lost.

See [Call resolution](call-resolution.md) for working with proxies.

## Edge confidence

| Confidence | Meaning |
| --- | --- |
| `certain` | Read directly from syntax |
| `inferred` | Bound by a heuristic, such as a unique name match across files, a call through a receiver, or a declared link |
| `uncertain` | Dynamic dispatch, an ambiguous target, or an overload that needs argument types |

Confidence records how the parser bound an edge, not whether its target was
found. In the [Python example](#example), the unresolved receiver call
`auth.verify()` is `inferred`; an unresolved bare call such as `deny()` is
`certain`. Confidence varies by frontend: unresolved qualified calls in Rego,
Sway, and Tact are `uncertain`. To find unresolved calls, look for edges to
`proxy.unresolved:` nodes or use
[`unresolved_calls()`](call-resolution.md) rather than filtering on
`uncertain`. Generic `type_uses` edges are `certain` even though they come from name
matching. Lean resolves explicit types with its own namespace, import, visibility,
and declaration-order rules and marks those `type_uses` edges `inferred`.

C, C++ and Objective-C record lexical preprocessor tests separately from
confidence. A guarded call can have a `certain` destination. Its
`conditional_guards` describe the call site, and the destination declaration
can carry different tests. See [preprocessing limits](parser-coverage.md#c-family-preprocessing-limitations).

Compound signatures can name more than one local declaration. For example,
`fn read(p: Option<&Page>) -> Result<Line, ()>` can link to both `Page`
and `Line`. The written parameter and result stay intact in `type_references()`.
A repeated name adds one `type_uses` edge per target and owner.

Within one source file, the parser follows C struct and enum tags, Erlang
record names in the first specification signature, Go pointers, slices,
arrays, maps and result lists, Rust references, pointers, tuples, arrays
and generic type arguments, and Zig pointers, slices, arrays, nullable
types and error union payloads. This lookup skips qualified paths and
array length expressions. It does not expand aliases or resolve imported
types inside these wrappers.

Rust looks up an unqualified signature type in the nearest enclosing
block before the module. A block item can appear before or after the
signature. An alias, an import or competing declarations can hide an outer
type without supplying a target. On affected declarations,
`rust_scoped_type_names` lists the bare names already checked in lexical
scope so a later graph merge cannot add a spurious module-level edge.
The names are sorted and separated by spaces.

Call edge attributes can preserve binding provenance. `import_binding` marks a
definite Python lexical import binding or a JavaScript/TypeScript literal
`require` named-export binding and prevents unrelated free-function fallback.
Python directory parsing resolves such calls when a single inspected declaration
matches the imported path. `indirect_call` records pointer, field-call or
returned-call syntax and remains present if callback-table inference later gives
the edge an inferred target.
The confidence describes target resolution, while this attribute describes syntax.
Lean uses `binding_blocked` on unresolved calls to prevent generic fallback;
`binding_reason` distinguishes `lexical_callable` from `lean_unresolved`. A raw
name that matches a module ID still becomes a proxy when its binding is blocked.
Lean does not export temporary lookup candidates or the `import_binding` flag.
`include_unverified=True` marks a C/C++ header-static link for which the resolver
could not verify an include path in either direction. It does not establish that
the caller lacks an include: compiler search paths and translation-unit context
may supply one. Consumers can distinguish these fallback links from verified
include-supported links without changing the edge's confidence.
`external_prototype` records a C/C++ prototype visible at a call site and prevents
unverified header-static fallback; the eventual target can be a same-file static
definition. `static_prototype` names an invalid block-scope static prototype; calls
remain blocked unless a same-file function definition supplies the target.
Python, JavaScript, TypeScript, C++, Go and Rust returned-call expressions use
distinct `$returned@line_column_endbyte` proxies with uncertain confidence.
Compound, pointer and subscript callees use `$indirect@line_column_endbyte` proxies
with `indirect_call=True`; an operand's name does not establish the call target.

## Node IDs

IDs have the form `module:function`, `module:Class`, or `module:Class.method`.

- **Directory module IDs** are root-relative dotted paths: `src/auth/token.py`
  becomes `src.auth.token` when parsing its project directory. Single-file
  parsing uses the file stem instead (`token`); `__init__.py` uses its parent
  directory's name. Languages with declared packages or namespaces can use
  those identities instead, as described below.
- **C-family directory module IDs** always include the escaped file extension:
  `src/lib.cpp` becomes `src.lib\.cpp`, and `src/lib.h` becomes `src.lib\.h`.
  The same rule applies to C (`src.lib\.c`) and Objective-C (`src.lib\.m`).
  Adding a header or another file with the same stem does not rename existing
  C-family nodes. Single-file parsing retains the file stem. C++ qualified declaration
  IDs use `.` for both inline and out-of-line members, such as
  `src.lib\.cpp:lib.Box.run`; the source spelling remains available in names
  for definitions whose owner cannot be identified.
- **Colliding module IDs** include an escaped file extension. If `app.py` and
  `app.rs` both exist, their modules are `app\.py` and `app\.rs`. If `pkg.py`
  and `pkg/__init__.py` both exist, they are `pkg\.py` and `pkg.__init__\.py`.
  Other module IDs that do not collide keep the plain form.
- **Nested declarations** include their owners: Java nested classes are
  `module:Outer.Inner`, and Solidity contract-level structs and enums are
  `module:Contract.Name`.
- **Repeated callables** in Python and overloads in Solidity, C++, Java, C#, Kotlin,
  and Swift keep separate
  declarations and bodies. Colliding callable IDs gain an `@line_column` suffix,
  for example `token:Token.f@12_4`. If Swift overloads in separate extension
  files would get the same ID, Trailmark appends a number, as in
  `Item:Item.update@2_4_2`. When a type and a callable share an ID, the type
  keeps the base ID.
  Nested declarations inherit their owner's final positioned ID. JavaScript and
  TypeScript getter/setter bodies also retain distinct positioned callable IDs.
- **Go initializers** keep `file:init` when a file declares one. Repeated
  `init` functions in a file get separate `@line_column` suffixes, as do
  repeated blank functions and methods. Each body owns its calls and failure
  evidence. Bare calls cannot select these declarations. The graph does
  not model Go's initialization order.
- **Rust local items** keep their enclosing function in the ID, and repeated
  local names gain a byte-offset suffix. See [Rust](languages.md#rust-and-verus).
- **Declared package IDs** (for example, Protobuf packages) are not renamed.
  Thrift uses source-file module identity; target-language namespaces are
  metadata and never merge declarations from independent IDL files.
  An unresolved collision between languages raises
  `ValueError` rather than merging unrelated nodes.

Position-based suffixes change when code above the declaration changes, so
`trailmark diff` reports the declaration as removed and added.

When upgrading from 0.9.1, rebuild C-family graphs and snapshots, then refresh node IDs
in `links.toml`, `entrypoints.toml`, saved queries, and annotations. Previously
uncolliding C-family directory modules gain their extensions, and C++ qualified
declaration IDs replace `::` with `.`. Old IDs are not aliases for the new IDs.
Other file-based frontends retain the collision-dependent rule above: keep their
selected source scope fixed while reusing saved IDs, or regenerate configs and
queries after adding colliding filenames. A graph's IDs describe its selected
source scope, not a permanent global symbol registry.

## Call structure

`CodeGraph.call_structure()` computes an immutable `CallStructure` from the
current graph. `GraphStore.call_structure()` reuses that report until the next
`rebuild_index()`. After editing nodes or edges directly, rebuild the index
before querying the store again. The [Python queries](python-api.md#call-structure)
return independent JSON-compatible copies.

The report filters individual `calls` edges by confidence and source origin
before combining repeated pairs. Its `CallMetrics` rows retain isolated functions
and methods. Each `CallGroup` records member IDs and the function pairs that
connect them. Module groups use the defining module in the node ID and preserve
`root::` prefixes. A method attached to a type in another file still belongs to
its defining module. An unqualified ID has no module and contributes only to
function-level results. Reports are computed on demand and leave graph exports
and snapshots unchanged.

## Proxy nodes

A call whose target has no declaration in the graph becomes an edge to a proxy
node instead of being dropped:

- `proxy.unresolved:<raw-symbol>` for calls Trailmark could not resolve.
- `proxy.external:<name>` for endpoints declared external in
  `.trailmark/links.toml` and for calls out of an imported binary graph.

Proxies make the point where resolution stopped visible in traversals. Every
call site is still recorded separately, with its location; see
[Call resolution](call-resolution.md). When several graphs are merged, proxies
with the same identity are shared. If two different unresolved symbols escape
to the same `proxy.unresolved:` ID, or one collides with a real node, the
later proxy gains a hash suffix (`__<hash>`). Colliding `proxy.external:`
identities raise `ValueError` instead.

## Directory parsing

When parsing a directory:

- Walks skip dot directories, VCS and cache directories, `node_modules`,
  `vendor`, `venv`, `build`, and `dist`, and do not traverse directory
  symlinks. A directory named `lib` is included.
- Registered file-extension matching is case-insensitive for detection,
  directory parsing, and entrypoint dispatch. `.C` selects C, not C++. `.H`
  alone does not select a language. Single-file parsing accepts an explicit
  `language` that overrides detection.
- C and Objective-C both accept `.h`. When both are selected, headers use the
  Objective-C grammar, which also retains C declarations. Each physical header
  is parsed once. The C++ parser accepts `.hpp`, `.hh`, and `.hxx`, and does
  not walk `.h`.
- Explicit language lists ignore empty entries and remove duplicates, keeping
  first-occurrence order. At least one supported language is required.
- A package module in one language may span several files. Unexpected node-ID
  collisions across languages raise `ValueError` before merging.

## Cross-file resolution

After each file is parsed, Trailmark links the graph by name:

- Directory parsing resolves bare cross-file calls to a unique free-function
  candidate, with `inferred` confidence. Ambiguous cross-file calls stay
  unresolved. A free-function match never binds to an unrelated class method.
- Python directory candidates include all module-level classes and functions,
  using the final module binding for each name in each source file. Earlier
  redefinitions are retained for body analysis. These are name-based candidates;
  linking does not establish that a Python import executes successfully.
- Unqualified Solidity and C++ calls prefer a method in the caller's own
  container.
- Solidity calls can bind to a unique internally callable method through
  resolved inheritance edges, with `inferred` confidence. Inherited overloads
  and competing base methods stay unresolved. A missing external base does not
  discard a unique local or free-function match, but that match is `inferred`.
- `inherits` and `implements` edges link to unique type declarations within one
  language before entrypoint detection runs. These links generally use names
  and `inferred` confidence. Python bases use lexical import and local bindings,
  so an unavailable or ambiguous Python base never falls back to an unrelated name.
  Solidity bases respect [named and namespace imports](call-resolution.md)
  and a single plain import. An unavailable or ambiguous import in these cases
  cannot select an unrelated type by name.
- `type_uses` edges link type names to type declarations. They are linked
  within each language first; in a polyglot parse, a reference still unmatched
  after that can link to a same-named type in another language. A recorded
  generic parameter hides an unrelated type of the same name in its own
  declaration and directly enclosed methods. Written type names remain
  visible in `type_references()`, including bounds. Receiver-based containment
  alone does not extend the generic scope. Lean owns its
  type-use resolution and does not take this cross-language fallback.
  FunC atomic and polymorphic types cannot bind to foreign classes.
- Calls that need overload resolution stay unresolved and `uncertain`.
  Trailmark does not choose an overload by argument types.

Compiler-level import, receiver, and overload semantics are not modeled. See
[Language notes](languages.md) for per-language rules.

Go containment resolves receiver declarations within the same directory and
package. Method IDs retain their defining file; their `contains` edge can originate
in another file. Duplicate declarations remain uncertain. Named scalar and other
non-struct types use `type` nodes.

Raw relationships with absent endpoints remain in `CodeGraph.edges` and lightweight
JSON exports. `unresolved_relationships()` exposes the excluded relationships, missing
endpoints, source locations, and reasons at the query layer. Indexed traversal includes
only relationships whose two endpoints exist; it never fabricates source declarations.
This inventory covers missing endpoints, separately from unresolved call proxies.


Nested callable declarations also have conservative owner-to-body `calls` edges
with `uncertain` confidence and a `deferred` attribute. This keeps callback paths
visible in reachability queries without asserting immediate invocation. Confidence
records target binding; a parse error elsewhere in a C function does not by itself
lower confidence. Broken call contexts carry `syntax_error_context`; recovered C
bodies retain their documented uncertain calls.

## Declaration and specification evidence

Declarative frontends can retain `declaration_role`, `qualified_name`, `signature`,
`assumed`, and `executable` attributes. These describe explicit source syntax,
not verifier acceptance or runtime behavior. `references` edges retain their
`reference_context` and source spelling. Specification references do not become
calls: a computational application requires evidence for both declarations and
the application context. Ambiguous or unavailable targets remain unlinked.
Signature and implementation evidence can remain separate source nodes joined
by `corresponds_to`; neither location is overwritten. Imported modules are
resolved only within inspected sources, and explicit external imports remain
module proxies. Language adapters establish binder scopes and declaration order.

Parser annotations preserve each explicit contract clause and its source span.
`Annotation.location` is optional. Snapshots and annotation queries omit that field
for unlocated annotations. A source contract carries no `requirement` payload.
An optional `scope` identifies a nested clause on its existing owner.
The optional `enclosing_location` spans the containing syntax in the same
file. A declaration can omit `scope` and still report the surrounding
attribute or call when it contains several clauses.
An optional `keyword` and ordered `guards` preserve the source form and
configuration predicates. Only a `contract_candidate` carries `possible_kind`
and `confidence="uncertain"`. Evidence diffs compare these details and occurrence
counts while ignoring both source positions.
See [Source contracts](python-api.md#source-contracts) for the supported parsers.

Nested applications gain calls only when every enclosing callee resolves to an
explicitly computational declaration with non-ghost argument positions. Unknown,
proof-only or erased arguments keep applications as references; contracts and proof regions keep their own
reference context. Passing a function value does not create an application.

For adapters built on the shared formal parser, unresolved reference spellings are omitted;
external explicit imports remain proxies. A missing edge therefore does not establish
that a dependency is absent. Type-use edges reuse scope-checked type references rather
than rebinding raw type names globally. Syntax diagnostics coalesce nested error ranges
and report at most 256 individual errors per file plus a summary. Declaration nesting
beyond 128 levels produces a coverage diagnostic.

## Constraint evidence (v0.10.0)

`CodeGraph.call_sites` holds immutable `CallSite` records with source spans,
SHA-256 fingerprints, raw operands, receivers, and execution gaps. Their IDs
identify source occurrences independently of target lookup. `parameter_bindings`
retains reviewed signature binding modes where available. The `constraint`
annotation kind adds a typed payload to `Annotation`; legacy prose annotations
retain their existing interface. Full snapshots preserve this evidence in format 2.
`ConstraintClaim.dependencies` stores portable digests of its source occurrence,
target bindings, and caller plus target signatures. Cited source-file digests remain separate
evidence; unrelated graph changes preserve matching local claims.
`ConstraintClaim.provenance` contains immutable `ClaimProvenance` records for
imported producer attestations. Import preserves the producer and saves the claim
as `asserted`. Portable `ConstraintClaims` artifacts use `ClaimRecord`,
`PortableClaim`, `ClaimSiteHint`, and root-relative `ClaimEvidence` records;
`ClaimImportReport` separates attached records, duplicates, stale evidence and
inactive orphan candidates. Their `claims_version=1` is independent of snapshots.
`ConstraintSummary.sites` contains immutable `SiteContribution` records with each
incoming route's predicate, accepted claims, gaps and proposed `unblock` assumptions.
`ParameterForward` is an explicit whole-argument relation to a caller parameter.
Its summaries retain flat `ForwardedSummary` receipts in each site's `forwarded`
tuple. These receipts preserve upstream conditions and source IDs without nesting
an entire shared graph into each incoming route.
`Annotation.requirement` optionally holds a frozen `ConstraintRequirement` on a
`precondition`: a selected parameter predicate, signature digest, semantics and
explicit assumptions. Snapshots retain policies whose signatures have changed;
checks report them as `stale`. `ConstraintEntailment`, `SiteEntailment`, and
`PreconditionCheck` retain model objects in storage; QueryEngine returns dictionaries.

See [Constraint annotations](constraints.md) for the versioned predicate grammar,
source invalidation, conditional summaries, and frontend capability matrix.
