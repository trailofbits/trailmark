# Call resolution

Trailmark resolves calls by name and scope, not by type checking. Calls it
cannot resolve are kept as edges to `proxy.unresolved:` nodes (see
[Proxy nodes](graph-model.md#proxy-nodes)). This page covers how to measure
those gaps and what they mean for reachability results.

## The report

```bash
trailmark analyze --language rust --resolution path/to/project
```

For this file:

```rust
struct Engine;
impl Engine {
    fn execute(&self) {}
}

fn make() -> Result<Engine, ()> { Ok(Engine) }

fn handle(engine: &Engine, value: Option<u8>) {
    value.unwrap();
    value.unwrap();
    engine.execute();
    helper();
}

fn helper() {}
```

the report is:

```json
{
  "call_sites": 5,
  "resolved_call_sites": 1,
  "unresolved_call_sites": 4,
  "unresolved_targets": 3,
  "affected_callers": 2,
  "unresolved_by_callee": [
    {"callee": "unwrap", "call_sites": 2, "targets": 1},
    {"callee": "Ok", "call_sites": 1, "targets": 1},
    {"callee": "execute", "call_sites": 1, "targets": 1}
  ]
}
```

| Field | Meaning |
| --- | --- |
| `call_sites` | Every `calls` edge: extracted call expressions, plus any `calls` links from `.trailmark/links.toml` and imported binary calls. Repeated calls count separately. |
| `resolved_call_sites` | Calls whose target is not an unresolved proxy: a declaration (here, `helper()`), or an external proxy from a declared link or binary import |
| `unresolved_call_sites` | Calls that point to a `proxy.unresolved:` node |
| `unresolved_targets` | Distinct unresolved proxy nodes |
| `affected_callers` | Functions with at least one unresolved call |
| `unresolved_by_callee` | Unresolved calls grouped by the final name in the call expression, sorted by call-site count (descending), then name |

`engine.execute()` is unresolved even though `engine` is declared `&Engine`,
because Trailmark does not use parameter annotations to infer receiver types.
The `unwrap` group is a syntactic label: it does not identify which `unwrap`
implementation is called. Calls to proxies that were explicitly declared
external in `.trailmark/links.toml` are not counted as unresolved.

## Inspecting call sites

```python
engine = QueryEngine.from_directory("./project", language="rust")
engine.call_resolution()            # the report above
engine.unresolved_calls()           # every unresolved call site
engine.unresolved_calls("handle")   # only calls made directly by handle
```

Each row has the caller (`source`), the proxy ID (`target`), the raw call text
(`raw_target`), the final name (`callee`), the edge `confidence`, and the call
site's `location` (or `None` if unavailable). A proxy node's own location is
only its first occurrence; use each row's `location` when a call repeats. A
name that matches no function returns `[]`.

Solidity receiver calls inside comparisons retain the callee text and each call's
own span, excluding preceding comparison operands. Repeated calls to the same
unresolved receiver member share a proxy while retaining separate call-site rows.

In Solidity, `import {Base as Parent} from "./Base.sol"` makes `Parent` the
local name of `Base`. A contract declared `is Parent` can inherit a method
or apply a modifier such as `Parent.guard(7)`. The qualifier must name the
current contract or one of its inspected ancestors. Repeated named imports
of the same declaration keep that binding. Missing, excluded or conflicting
imports leave the base unresolved, even when another file declares a contract
named `Parent`. Check `unresolved_relationships()` for the missing endpoint.

Solidity `super.calc()` can reach the nearest implemented `internal` or
`public` method in a single inheritance chain. Trailmark checks the method
name and argument count, including unnamed parameters. The inferred edge
starts at the caller and skips its own override. A directory scan can follow
named or namespace imports and a single plain import from selected relative
paths. An unrelated contract with the same name does not establish the base.

Solidity chooses the next implementation using the deployed contract's
inheritance order. Adding a descendant with multiple bases can therefore
turn an earlier `super` binding into an uncertain proxy. Missing or cyclic
bases, named arguments and overloads that require argument types also stay
unresolved. Private and external functions cannot serve as `super` targets.

The report and `unresolved_calls()` work for every supported language.

## What unresolved calls mean for results

A proxy marks where Trailmark stopped following a path. Reachability queries,
entrypoint paths, and preanalysis cannot continue past it to the real
implementation, so effects of that implementation are missing from their
results. In the [graph-model example](graph-model.md#example), `handle_request` does not appear in
`ancestors_of("Auth._check_sig")` for this reason.

To close a gap you have reviewed:

- declare the missing edge in [`.trailmark/links.toml`](links.md), or
- import an externally produced call graph with
  [`augment_binary()`](augmenting.md#binary-call-graphs) when that is the
  better source.

Hiding common proxy names, such as `unwrap`, does not restore the missing paths.

## What the report does not measure

The report counts the calls Trailmark extracted, not overall program coverage.
Code inside macros that are not expanded and implicit calls such as destructors
produce no call sites, so they are outside its counts. Zero unresolved calls is
not proof that the graph contains every executable path. A large number of
proxies does not mean calls were dropped; each one is a call that was kept but
not resolved.

[Registration evidence](entrypoints.md#registrations-and-bindings) can
identify a handler even when the framework dispatches it at runtime. A
Django view, Laravel controller action or Mojolicious controller action
can receive an entrypoint tag without a call edge from the registration.

## Solidity calls through this

In `this.read()`, the receiver denotes the current contract. Trailmark
can link the call to a unique `public` or `external` method in that contract
with inferred confidence. It checks positional argument count, including
unnamed parameters, and retains the receiver and call site. Moving the call
into a `try` block can therefore change the failure trace at that site.

This lookup excludes constructors, virtual targets, contracts with base
classes, named arguments and calls through other receivers. It does not
predict whether the external call succeeds.

## C++ out-of-line methods

Simple qualified definitions such as `Stream::flush` and `Stream::~Stream`
attach to an identifiable class or struct definition. Forward declarations do
not compete with definitions. A same-file definition takes precedence;
a cross-file owner must be unique. Classes in an anonymous namespace can own
qualified definitions in the enclosing namespace of the same source file.
Their anonymous owners never bind definitions in another file. Namespace-qualified free
functions, template-qualified owners, and ambiguous class owners are not
reclassified. Qualified declaration IDs use `.` instead of `::`, while method
names and containment reflect the class owner. For example, `Stream::flush`
becomes `stream:Stream.flush` in single-file analysis. See
[Node IDs](graph-model.md#node-ids) for directory identities and migration.

Bare calls within those methods can navigate to a unique method in that class.
Overloads and shadowing local values remain uncertain; header prototypes do
not compete with extracted method definitions.

Syntax recovery can still omit whole functions or misidentify their names when
macros supply signatures or trailing annotations. See
[C-family preprocessing limitations](parser-coverage.md#c-family-preprocessing-limitations)
for an agent workflow that checks source completeness and analyzes preprocessed views.

## Qualified C++ functions

A literal namespace path such as `detail::compare(x)` or `::outer::helper()`
can resolve to a unique earlier definition in the same file. The edge has
`inferred` confidence. A closer declaration, namespace alias, type parameter
or competing overload can block the match. The parser checks visible macro
definitions and competing declarations in directly included, selected quoted
headers. Macro qualification and declarations outside those sources can
change lookup.

For a bare or namespace-qualified call, Trailmark can reject a local
function when the call supplies more arguments than its fixed signature
allows. The limit includes unnamed and defaulted parameters. Variadic
signatures, parameter packs and unresolved signature macros do not
supply this limit.

## Java inherited methods

Inside a named Java subclass, a bare call such as `alpha(7)` can reach an
inspected superclass method with `inferred` confidence. Trailmark searches
the class chain before falling back to an enclosing method. Matching uses
fixed positional arity and keeps the nearest override of a known signature.
A static caller needs a static target. Package access must hold along the
entire inheritance path.

For `class Pair extends Base`, Trailmark checks enclosing types, explicit
imports and the current package. A qualified superclass name or a unique
inspected wildcard import can also identify the base. The same lookup
governs the superclass edge and explicit `super()` constructor chaining.

This lookup covers top-level and member classes. Competing same-arity
overloads, varargs, missing ancestors, cycles and interface dispatch can
leave inherited calls unresolved. An enclosing class’s inherited member
type can also block an import. The parser does not simulate the classpath,
infer argument types or select an override at runtime.

## Java and Kotlin type calls

A simple type name can identify a Java static method or a Kotlin object or
companion method. The type must be in the current package or visible through
an explicit import, including a Kotlin import alias. For example,
`Streams.parse(reader)` can resolve when only one accessible declaration
accepts one positional argument. These links have `inferred` confidence.
Local values, competing overloads of the same arity, computed receivers and
wildcard imports alone cannot establish this binding.

### Kotlin calls on a new instance

For `Box().work()`, Trailmark can infer a call to the member `Box.work` even
when a top-level extension has the same signature. The extension keeps its own
declaration. The inner `Box()` keeps its separate call site and can remain
unresolved.

This rule requires a unique top-level class in the current package or an
explicit import. The class must have a single accessible primary constructor
(possibly implicit) and a unique accessible member of the right arity. Both
calls must use fixed positional parameters. Trailmark accepts empty argument
lists and matching `String`, `Char`, `Boolean` and decimal `Int` literals.
Factories with the class name, shadowed names, explicit supertypes, companion
objects and competing overloads of the same arity can block inference.

### Kotlin delegated properties

Given `val label by D()`, a method that reads `label` or `this.label` can
contribute an uncertain `references` edge to `D.getValue`. The class must
have a single visible `operator fun getValue` with an `Any` or `Any?` owner
and a `KProperty<*>` parameter. Trailmark checks the direct construction of
`D` under the same restrictions as above. It skips indirect and lazy
delegates, custom accessors, simple assignments, shadowed reads and possible
`provideDelegate` redirection.

Inspect `caller_inventory()` for the reading method, the property name and
the location of each read. An implicit read adds no call site or default
execution path. A written `getValue(...)` invocation remains a call.

## Dart explicit receivers

An explicit `this.method(...)` call can navigate to a unique method in its
nearest lexical class with inferred confidence. A local value with the same
method name does not shadow explicit `this`. Missing and inherited methods,
chained receivers, and other value receivers remain unresolved. Calls through
`super.method(...)` retain their source sites without guessing inheritance.


## Dart declared factory results

A direct `final value = factory(...)` initializer can provide a receiver type
for subsequent `value.method(...)` calls in the same straight-line block.
The factory must already resolve to an ordinary function or method in the same
file and declare a simple class return type. A unique method in that class
becomes an inferred target. Mutable locals, captured or nested uses, callable
getters, generic parameters, type aliases, and nullable or compound return types
do not receive this inference.

Cross-file class lookup accepts directly imported, inspected relative `.dart`
files. Prefixed, filtered, conditional, package, missing, and re-exported type
scopes remain conservative. This pass does not propagate arbitrary expression
types or infer a factory's return type from its implementation.


## C# qualified static calls

An explicit `Type.Method(...)` call can navigate to a unique declared static
method in its namespace or enclosing type scope. Matching partial class
declarations are considered together across inspected files. Targets use
inferred confidence; overloads, generic type owners, aliases, value receivers,
and incomplete inherited scopes remain uncertain. `global::` qualification
starts at the global namespace.

Namespace imports do not justify guessing an outer type. Nearer namespace/type
names stop fallback, and local, parameter, pattern, catch, loop, lambda, and
partial-class value bindings block type interpretation. Calls are reconsidered
after directory merging so later declarations can retract a per-file candidate.


## Rust limits

Directory parsing follows direct free-function calls through explicit module
paths and `use` aliases, including `crate`, `self` and `super`. Starting at
`lib.rs`, `main.rs` or `mod.rs`, a declaration such as `mod service;` can
select either `service.rs` or `service/mod.rs`. A nested `mod api;` in
either file looks under `service/`. The selected source must supply one
unambiguous module. Competing layouts or parents, cyclic owners, excluded
files, conditional modules and `#[path]` overrides block file discovery.
An inline module under `#[cfg(test)]` still has a lexical parent. A
`crate::` import in that body starts at the known crate root even after
the surrounding module moves to a file.

The nearest visible block import takes precedence over an outer alias.
Each link in a chain of aliases resolves in the block that declares it.
A nested block can introduce its own alias without redirecting an earlier
import. An import can shadow an outer parameter or local variable. A nearer
closure parameter or a visible local variable in the importing block still
takes precedence over the import.
Raw identifiers such as `r#type` retain their source spelling in calls.
`r#chosen` and `chosen` name the same binding for shadowing.
An unresolved explicit alias cannot select an unrelated same-named function.

Trailmark does not load Cargo metadata, expand macros, evaluate build options
or check all Rust visibility rules. Directory lookup does not expand glob
imports across files or infer receiver types.

Rust code commonly produces many proxies. Common patterns:

| Pattern | Behavior |
| --- | --- |
| Standard methods: `.unwrap()`, `.expect()`, `.clone()`, `.len()` | Calls are kept; receiver types and dependency implementations are not inferred |
| Iterator chains: `.iter().map(...).collect()` | Each call is kept; intermediate result types are not propagated |
| Trait conversions: `.into()`, `.try_into()`, `TokenId::try_from()` | Trait implementations and generated methods may stay unresolved |
| External crates: `UdpSocket::bind()`, `prost_build::Config::new()` | Dependency source is not loaded |
| Generated builders: `Action::builder().timestamp(...)` | Calls are kept; the macro that generates the builder is not expanded |
| Local value receivers: `engine.execute()`, `self.side.converse()` | Receiver types are not inferred, even from explicit parameter annotations |
| Enum constructors: `ActionKind::Deposit(1)`, `Ok(...)`, `Err(...)` | Parenthesized constructors are calls and can stay proxies; a bare variant value is not a call |

Declared return types are recorded but do not resolve later calls on the
returned value. Given `make() -> Result<Engine, ()>`, the chain
`make().unwrap().execute()` records three calls, to `make`, `unwrap`, and
`execute`, but does not link `execute` to `Engine.execute`.

In `items.iter().map(|x| render(x))`, the closure owns the call to `render`.
An uncertain `deferred` edge connects the enclosing function to the closure.
The [entrypoint pass](entrypoints.md#registrations-and-bindings) can tag a
closure passed to a recognized HTTP builder. An iterator's `map` alone
does not qualify.

See [Rust and Verus](languages.md#rust-and-verus) for the scoping rules that do
resolve.

## Sway library imports

When parsing a directory, Trailmark follows [Sway `mod` declarations](https://docs.fuel.network/docs/sway/sway-program-types/libraries/).
For example, `mod lib; use lib::alpha as picked;` lets `picked(7)` reach
a public one-argument function named `alpha` in `lib.sw`. A child of that
library lives under `lib/`. Further path components need public submodules.
Qualified calls, grouped imports, absolute paths in the program root and
a single wildcard import can select the same declaration. A block import
applies only within its scope. The link has `inferred` confidence.

An unrelated file cannot provide a missing import. Private functions,
conflicting aliases and mismatched argument counts leave proxies. An
imported public trait implemented for `Contract` does not expose its
methods through the ABI. Trailmark does not evaluate dependency manifests,
follow re-export chains or check argument types.

## Julia

The `.jl` frontend extracts modules, structs, abstract and primitive types,
long and short function definitions, typed/default/variadic parameters, explicit
return types, branches, and `using`/`import` dependencies. A synthetic
`file:<script>` function owns top-level calls; module bodies have their own
script node. Anonymous functions and `do` blocks own their calls and branches.

For `struct Route{T} <: Family{T}`, the type name is `Route`. Changing
its parent preserves the IDs of its inner constructors and callable
methods. A bound such as `Route{T<:Integer}` constrains the parameter.
It does not declare a parent for `Route`.

An inferred `inherits` edge points to a unique, earlier abstract type in
the same file. The source location covers the supertype expression.
Trailmark checks the declaring module, explicit module paths and the
number of type arguments. It treats `Main` as the file's outer scope.
Nested modules do not inherit unqualified type names. Conditional,
imported, aliased and computed supertypes can remain unlinked. Dynamic
loading and skipped macros also prevent inference.

Multiple dispatch is not inferred. Every same-name method survives with an
`@line_column` ID suffix. Trailmark can infer a single compatible method by
positional argument count, accounting for optional positional defaults.
Overlapping arities, opaque signatures, keyword lists, splats and `do` blocks
prevent this selection. A unique unshadowed lexical function can resolve as
`inferred`. Script calls must follow its declaration. Conditional definitions and parameter/local/loop bindings block
inference. Nested modules do not inherit enclosing module bindings. Qualified,
broadcast, constructor, callable-object, imported/aliased, and cross-file calls
remain uncertain proxies. These are syntax-based candidates, not Julia compiler
resolution or a guarantee about runtime dispatch.

Literal `include("helpers.jl")` paths become dependencies. Interpolated or
computed paths do not. `include`, `include_string`, `eval`, and explicit global
mutation disable local inference throughout the file. No Julia code is executed.
The parser traverses `@inline`, `@noinline`, `Base.Experimental.@sync` and
unshadowed `@inbounds` wrappers. An unshadowed `@static if` preserves both
branches. Calls to conditional definitions remain uncertain. Other macro calls warn
that expansion was skipped and disable local inference; their bodies and macro
definitions are not expanded. Generated methods, implicit constructors, compiler
entrypoints, and operator desugaring are not invented. A missing edge is not proof
of dead code. Trailmark recognizes `main`, a Julia shebang, module-level HTTP.jl
registrations and listener `do` blocks within functions. For example, after
`import HTTP as H`, `H.listen!(respond, 8080)` can supply `script.handler`
evidence for a preceding `respond(stream)` definition. The registration
creates no direct call to `respond`. See [entrypoints](entrypoints.md#framework-coverage).
Syntax errors warn that the graph may be incomplete.

## Dart constructors

Dart constructor calls resolve to a unique constructor declaration in the same
file when the class name is unshadowed. This includes named constructors such
as `Context._internal()` and calls made inside factory constructors. The
`calls` edge targets the constructor method, preserving its source site for
caller and callee queries. Constructor binding has `inferred` confidence.
Imported class aliases and inferred receiver types do not participate in
constructor type lookup.

The parser retains `const Box(...)`, `new Box(...)`, `Box.new(...)` and
initializer arguments. A constructor tear-off such as `final create = Box.new`
does not invoke the constructor.
An explicit `this(...)` or `this.name(...)` redirect can target a unique
generative constructor in the same class. A factory or ordinary method
cannot satisfy a generative redirect.

A redirecting factory such as `factory Box(int n) = Impl.named;` owns a
separate `= Impl.named` call site. A call to `Box(7)` reaches `Box.Box`,
then `Impl.Impl.named`. Each hop targets a unique explicit constructor in
the same file. Missing, imported, ambiguous or shadowed targets remain
unresolved. The factory keeps its declared parameters. Since the redirect
forwards arguments implicitly, the site reports `argument_syntax_unavailable`.
The graph preserves source links even in redirect cycles that Dart rejects.
Concise constructors such as `factory make()` and `new named()` use the
same IDs as their full spellings. Dart introduced this syntax in 3.13.

## Swift self and cleanup

When Trailmark merges a Swift extension with a type declared in another file,
`call_sites()` uses the method's final node ID and preserves the location of
each call in the extension file. The full nominal path must match. For
example, `extension Result` cannot attach to `PathMonitor.Result`.
The parser keeps actors, operator declarations, initializer bodies and
deinitializers. Trailing closures keep their own callers inside the enclosing
invocation's span. Subscripts and unapplied references such as `load(id:)`
do not count as calls.

An explicit `self.method()` call resolves to a unique method on its nearest
lexical type, including merged extensions. For a callable instance,
`self(...)` uses the same lookup for `callAsFunction`. Capture rebinding,
syntax recovery, and lexical binding barriers block this inference. Overloads
and other value receivers remain unresolved. These local method bindings have
`inferred` confidence.

A unique explicit initializer can match `Box(value: x)` or `Box<Int>(value: x)`
when all external labels match. `Self.make(...)` and `Box.make(...)` can
resolve to a unique `static` or `class` method on the enclosing type or an
unambiguous top-level type. These inferred links account for omitted default
arguments on type methods and a final trailing closure. Shadowed type names,
incompatible labels and overloads can prevent a match. Directory merging can
retract a per-file match. Trailmark does not type-check Swift or infer
inherited implementations.

For initializer delegation through `self.init(...)`, Trailmark can distinguish
overloads by their external labels after merging extensions. It requires one
exact match other than the caller and a non-convenience initializer in the
type's original declaration. An initializer in a struct extension alone leaves
the compiler free to supply a memberwise initializer. An inheritance clause
on a type or any merged extension can introduce inherited, raw-value or
protocol initializers. Trailmark skips this inference in those cases.
Overloads that share labels or allow default or variadic arguments can leave
the call unresolved. The proxy then identifies the owning type.

When every parse error is inside another function's braced body, a clean
Swift caller can still resolve a type method or initializer. Its call sites
retain the file's `source_parse_errors` gap. Errors in the caller, an
unclosed body or an error at file scope still block this inference.

A Swift `defer` body belongs to its enclosing function or method. Its calls and
branches retain that owner; `defer` does not create a function call or a closure
node. Actual closures nested inside cleanup code keep their own nodes and calls.

## C# construction

Explicit C# `new Type(...)` expressions retain constructor call sites, including
construction inside a `throw` expression. A unique declared instance constructor
in the same file can resolve with `inferred` confidence. Static constructors are
excluded. Missing, implicit, generic and overloaded constructors remain uncertain
proxies; Trailmark does not select overloads by argument types. Import aliases
and generic type parameters block constructor type lookup. Potentially competing
namespace imports block binding to outer namesakes.
A `global::` type qualification retains its absolute meaning.

## C# optional-default overloads

For ordinary bare positional calls, Trailmark first removes overloads that
cannot accept the argument count. A unique exact arity can win. A competing
accessible signature on an inspected base class can prevent a match.
If the local method cannot take that many arguments, a unique public or
protected instance method on the direct base class can win by exact
arity. This lookup follows the resolved base class. An ambiguous import
cannot redirect a call to a global class with the same name.
For a single bare argument, the explicit type of a local or field
can keep the call on the derived class. Trailmark treats `T?` and `T` as
the same type here only when it can identify `T` as a class. These
inferences do not model implicit conversions or runtime dispatch.

An apparent recursive call can instead refer to an unseen generic base
method. In a class derived from `Base<Item>`, a call such as `Remove(value)`
inside `Remove(string)` stays unresolved when the inspected class `Item`
matches the declared type of `value`. An explicit `out Item value` declaration
can block a recursive match, but cannot select a target. A directly listed
base type or an implicit conversion declared on `Item` can keep the local
method eligible. This check does not resolve generic dispatch.

When all remaining candidates have identical provided parameter types,
a unique declaration with every parameter
supplied wins over declarations that need optional defaults. This inferred binding
requires ordinary positional arguments, one nongeneric class/struct declaration
context, and no uninspected base-class family. Named arguments, generic methods,
`params`, reference parameters, virtual methods, differing provided types, and
families spread across declaration contexts remain uncertain. Directory merging
rechecks the family and can retract an earlier per-file selection.
The `context` field in `csharp_optional_signature` numbers the parts of
each type within a file, starting at zero. Adding blank lines or moving
an unrelated declaration leaves this number unchanged.

## C++ cast receivers

C++ retains declared-member navigation for
`static_cast<EnclosingClass&>(value).method()` inside that class's member
functions, including identifiable out-of-line definitions. The injected class
name and a unique declared method must remain unshadowed; prototypes count toward
overload ambiguity. Local type aliases, generic classes, member using-declarations,
and incomplete or duplicate method families keep their proxies.
A plain nonvirtual method in a class without bases receives inferred confidence.
An explicit virtual method or any source base clause makes the concrete declared
target uncertain and adds `cpp_cast_dispatch_uncertain=True`, even when the base
is unavailable. This is source navigation to the declared member; it does not
claim an exhaustive set of runtime dispatch targets.
