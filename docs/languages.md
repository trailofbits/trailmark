# Language notes

This guide lists the supported frontends, their file extensions and selectors,
and the behavior specific to each language. Shared rules for node IDs, overloads,
header handling, and cross-file linking are in [Graph model](graph-model.md).

## Supported languages

| Language | Extensions | `--language` | Extracts |
| --- | --- | --- | --- |
| Python | `.py` | `python` | functions, classes, methods |
| R | `.r` | `r` | named/anonymous functions, closures, defaults, branches, calls, package/source dependencies |
| JavaScript | `.js`, `.jsx`, `.mjs`, `.cjs` | `javascript` | functions, classes, arrow functions |
| TypeScript | `.ts`, `.tsx` | `typescript` | functions, classes, interfaces, enums |
| PHP | `.php`, `.phtml` | `php` | functions, classes, interfaces, traits, script/template bodies, pipe calls and partial callable references |
| Perl | `.pl`, `.pm` | `perl` | packages, subroutines, signatures/prototypes, anonymous subs, script calls, imports |
| Ruby | `.rb` | `ruby` | methods, classes, modules, Sinatra route blocks |
| Lua | `.lua` | `lua` | local/global functions, table methods, anonymous functions, chunks, imports, direct calls |
| C | `.c`, `.h` | `c` | functions, structs, enums |
| Bash | `.sh`, `.bash` | `bash` | functions, script execution, branches, commands, literal source dependencies |
| C++ | `.cpp`, `.cc`, `.cxx`, `.hpp`, `.hh`, `.hxx` | `cpp` | functions, classes, structs, namespaces |
| C# | `.cs` | `c_sharp` | methods, classes, interfaces, structs, enums, namespaces |
| PowerShell | `.ps1`, `.psm1` | `powershell` | functions, filters, classes, methods, script blocks, parameters, command calls, imports |
| Java | `.java` | `java` | methods, classes, records, interfaces, enums |
| VB.NET | `.vb` | `vb` | namespaces, modules, types, methods, constructors/accessors, lambdas, overloads, direct calls |
| Go | `.go` | `go` | functions, methods, inline callbacks, structs, interfaces |
| Rust | `.rs` | `rust` | functions, structs, traits, enums, impl blocks, `verus!` blocks |
| Solidity | `.sol` | `solidity` | contracts, interfaces, libraries, functions, modifiers, structs, enums, state variables |
| Aiken | `.ak` | `aiken` | validators, handlers, helper functions, custom types, imports, direct and pipeline calls |
| Cairo | `.cairo` | `cairo` | functions, traits, structs, enums, impl blocks, StarkNet contracts |
| Circom | `.circom` | `circom` | templates, functions, signals, buses, components |
| Haskell | `.hs` | `haskell` | functions, data types, type classes, instances |
| Lean 4 | `.lean` | `lean` | definitions, theorems, namespaces, structures, classes, inductive types, imports, term applications, explicit symbol and typed field references |
| Dafny | `.dfy` | `dafny` | modules, classes, datatypes, functions, methods, lemmas, contracts and explicit references |
| F* | `.fst`, `.fsti` | `fstar` | declarations, interfaces, refinements, module imports, explicit references and computational applications |
| Rocq/Coq | `.v` | `rocq` | Gallina declarations, modules, assumptions, theorem statements and explicit references; select `rocq` explicitly |
| WhyML | `.mlw`, `.why` | `whyml` | modules and implicit file modules, programs, arrays, ghost code, contracts and explicit references (partial syntax coverage) |
| TLA+ | `.tla` | `tlaplus` | modules, state variables, operators, assumptions, theorems and specification references |
| Tamarin | `.spthy` | `tamarin` | rules, function and fact symbols, macros, predicates, includes, conditionals and specification references |
| ProVerif | `.pv`, `.pvl` | `proverif` | typed pi-calculus functions, events, processes, queries and symbolic references |
| Julia | `.jl` | `julia` | modules, types, direct supertypes, long/short functions, closures, signatures, branches, imports, conservative local calls |
| Erlang | `.erl` | `erlang` | functions, records, behaviours, modules |
| Miden Assembly | `.masm` | `masm` | typed procedures, structs, aliases, entrypoints, constants, invocations |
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
| GraphQL | `.graphql`, `.gql`, `.graphqls` | `graphql` | object types, root operations, fields, enums, scalars, unions |
| SQL | `.sql` | `sql` | schemas, tables, views, functions, procedures |

Pass `--language auto` to detect languages, or a comma-separated list such as
`--language python,rust`. See [Language details](#language-details) for Rust and
Verus scoping, Solidity storage access, header handling, and other per-language
behavior.

C, C++, and Objective-C directory node IDs always retain escaped filename
extensions, and C++ qualified declaration IDs use `.`; see the
[ID migration notes](graph-model.md#node-ids).
For macro-heavy C/C++ code, follow the
[preprocessing workarounds](parser-coverage.md#c-family-preprocessing-limitations)
before treating a graph as complete.

## Language details

- [Lean 4](#lean-4)
- [Dafny](#dafny)
- [F*](#f)
- [Rocq/Coq](#rocqcoq)
- [WhyML](#whyml)
- [TLA+](#tla)
- [Tamarin](#tamarin)
- [ProVerif](#proverif)
- [Bash](#bash)
- [Rust and Verus](#rust-and-verus)
- [Zig](#zig)
- [Solidity persistent state](#solidity-persistent-state)
- [Aiken](#aiken)
- [Julia](call-resolution.md#julia)
- [TypeScript](#typescript)
- [Perl](#perl)
- [Lua](#lua)
- [R](#r)
- [SQL](#sql)
- [PowerShell](#powershell)
- [C, C++, and Objective-C headers](#c-c-and-objective-c-headers)
- [VB.NET](#vbnet)

## Lean 4

The `.lean` frontend uses the Lean grammar from `tree-sitter-language-pack`.
Select it with `--language lean`, or use extension detection with
`--language auto`. Parsing does not run Lean or Lake and does not validate proofs.

Definitions (`def`, `abbrev`, `opaque`), theorems and lemmas, axioms, constants,
instances, and examples become function nodes. Structures become `struct` nodes,
classes become `trait` nodes, and inductive types become `enum` nodes. Explicit
constructors, structure fields, and class method signatures retain their owners.
Declared binder names, dependent type text, defaults, return types, doc comments,
imports, and term-level `if`/`match` branches are retained. Implicit binders remain
parameters; unnamed instance binders use `$instN`. Section variables are used to
block false name resolution and retain explicit receiver types, but elaborated
implicit parameters are not inferred.

For an attributed `where` helper, a same-width reparse can restore the
original helper declaration and owner. The helper must occur at the
expected location. If the whole file still parses as an error, one further
pass can recover a second exposed helper. Both helpers must keep their
original owners. The parser retains recursive calls, source positions
and the original diagnostics.

Namespace IDs include their qualified path, for example `file:Outer.Inner` and
`file:Outer.Inner.helper`. Sections do not add a namespace. Reopened namespaces
share an owner. Anonymous instances, examples, lambdas, and local `let` functions
use source offsets in their IDs, so moving them can change identity. Lambda,
local function, and `where` helper bodies own their calls and branches; uncertain
`deferred` edges connect them to their containing function.

Call edges describe syntactic term applications, not confirmed runtime execution
or full application. Curried applications retain one call site per application
chain. Unique named targets resolve with `inferred` confidence through namespace
lookup, simple `open` commands (including `open … in`), and
inspected transitive imports. Private declarations stay within their source file.
Same-file lookups respect declaration order, including forward references within
an explicit `mutual` block. Closer namespace matches prevent fallback to outer
symbols, including when the closer symbol is a field or type. Unqualified root
names compete with opened namespaces; protected names require qualification.
Ambiguous or unavailable targets and calls through parameters or local values
remain uncertain proxies. Temporary candidate lists are removed before export.
Import lookup
uses source paths relative to the parsed directory; Lake package search paths and
external library sources are not discovered automatically.

Explicit declaration types, binder types, and term bodies emit `references` edges
to uniquely resolved symbols. Signature references do not create calls. Lexical
bindings shadow globals in signatures, quantified propositions, and nested term
scopes. Direct field projections such as `d.width` and `(d).width` resolve only
through an explicit, uniquely resolved receiver type: a named structure/class or
a simple type application such as `Box Nat`. Field names in `{ d with width := n }`
also produce references through that receiver type. Record updates construct
immutable values; they do not emit `reads` or `writes` edges.
Structure field defaults emit references only. Lean `type_uses` edges use the same
scoped resolver and `inferred` confidence; raw retained type text does not create
additional links across namespaces, imports, languages, or source roots.

Each resolved reference occurrence retains its location, `inferred` confidence,
and a `lean_reference_context` attribute: `signature`, `body`, `projection`, or
`record_update`. Unavailable and ambiguous references are omitted without creating
proxies. Use `edge_kinds=("references",)` in `reachable_from`, `ancestors_of`, or
`paths_between` to follow them; the default remains calls only. Missing reference
edges indicate incomplete knowledge, not proof of independence or correctness.
`signature` covers top-level declaration and field headers. Type ascriptions and
local binding annotations inside term bodies keep the `body` context without
creating calls from their type expressions.

Term traversal is iterative. Simple `for x in xs do` loops bind `x` within the
loop body. Loop shapes that the grammar does not preserve emit
`unsupported_syntax` diagnostics and omit their term edges.

Tactic blocks and syntax quotations do not emit calls or references. Macro
expansion, antiquotation evaluation, elaborated proof dependencies, custom
notation, generated declarations, type-class synthesis, overload resolution,
restricted `open` commands, and scoped notation are not modeled. Restricted opens,
including `hiding` and `renaming`, are skipped rather than treated as plain opens.
Projection lookup
does not expand type aliases, infer receiver types, follow inherited fields or
coercions, or resolve generalized field notation. Declarations wrapped in
`set_option … in` and `variable … in` are retained
without evaluating compiler options. The grammar is approximate; syntax errors
remain visible in `parse_diagnostics()`
and are rejected by `--strict`. Lean exception events are unsupported, including
monadic errors, IO failures, and panic behavior. Public root definitions named `main`
can start a program. The parser records `@[export symbol]` as `lean_export`
for [entrypoint detection](entrypoints.md#framework-coverage).

## Bash

The `.sh` and `.bash` frontend extracts both function syntaxes, command calls
(including pipelines, command substitutions and subshells), branches, and literal
`source`/`.` dependencies. A synthetic `file:<script>` function owns top-level
commands. Positional arguments do not become invented formal parameters.
Unique top-level functions declared before a script call resolve as `inferred`;
function bodies can also refer to those declarations. Conditional, nested or
repeated definitions, aliases, dynamic commands, external programs, path calls,
and cross-file names stay uncertain proxies. Brace groups retain the enclosing
scope. A new definition can reach the next script call even when a deferred
body contains a possible mutator. Intervening commands, sourcing or `eval`
can prevent this inference. This also applies through `builtin` and `command`.
`command -v/-V` only inspects names.
Literal source dependencies are omitted when a same-file function or alias
shadows the source command. Function redirects and non-brace function bodies
retain their calls and branches under the function.
`command helper` records a call to the command builtin, not to a shell function.
No shell code is executed. The CLI rule recognizes `main`. A matching shell
shebang also marks the outer script as an entrypoint. Extensionless scripts need explicit
single-file parsing. Bash syntax errors warn that the graph may be incomplete.

## Rust and Verus

### Scopes and node IDs

- Items in inline modules have qualified IDs, for example `file.inner:function`.
- Methods keep their impl or trait owner.
- Functions defined inside another function keep the enclosing function in
  their ID, for example `file:outer.inner`.
- Structs, enums, traits, and inline modules defined inside a function do too:
  `file:outer.Guard.drop`, `file:outer.local.helper`. Their bodies have their
  own calls and complexity.
- When the same local name is declared in different blocks, each declaration
  gets a byte-offset suffix so the nodes stay distinct. Editing code before such
  a declaration changes its ID, so `trailmark diff` can report it as removed and
  added.

### What resolves

- Calls to local helper functions, and relative imports such as `use super::*`,
  resolve to declarations in the same file.
- Directory parsing also follows explicit `mod inner;` declarations to
  `inner.rs` or `inner/mod.rs`. The parent contains the selected file module.
  Moving `lib.inner:check` to `inner:check` changes its ID. Qualified calls,
  explicit aliases and source contracts can still resolve across that boundary.
- Bare calls search function and module scopes, and respect block scope.
- Explicit calls to known local types and modules resolve within the file.
  Associated items use paths such as `Type::method`.
- Dotted calls resolve only when the receiver names a known struct or enum.
  Other value receivers, including `self.method()`, remain unresolved.
- Repeated module functions keep separate bodies and positioned IDs.
  A call with competing `#[cfg]` definitions stays unresolved.
- Implicit destructor calls and receiver type inference are not modeled.

These rules apply to ordinary Rust as well as Verus blocks. For the patterns
that typically stay unresolved, see [Rust limits](call-resolution.md#rust-limits).

The [entrypoint pass](entrypoints.md#registrations-and-bindings) separately
checks Rust HTTP registrations. An axum, actix-web or warp builder can
identify a handler in another inspected module without creating a call edge.

### Macro template source

Literal `macro_rules!` declaration arms retain separate `template` nodes for their
source declarations, with `macro_template` metadata and uncertain `references`
dependencies. Each arm keeps its own identities and physical source spans.
Template names do not supply runtime function or type bindings. Metavariable
callees retain proxy dependencies; repetition and arms that cannot be parsed as
literal Rust declarations remain opaque with diagnostics. No macro expansion or
generated runtime dispatch is inferred.

### Rust verification libraries

The Rust frontend reads Kani, Hax, hacspec, Prusti, Creusot and Anodized
syntax in ordinary `.rs` files. The [verification coverage table](parser-coverage.md#verification-clauses)
lists the supported clauses and the evidence needed to identify each library.
An annotated trait or foreign signature gets its own non-callable `specification` node.
Kani calls such as `kani::assume(x > 0)` retain their call sites alongside
the annotation. Predicate text inside attributes and macro token trees creates
no call sites.

### Verus

The Rust parser extracts ordinary, `spec`, and `proof` functions with bodies
from `verus! { ... }` blocks, including qualified invocations such as
`vstd::prelude::verus!`. An explicit import such as `use verus as checked;`
or `use vstd::prelude::verus as checked;` also admits `checked! { ... }`
in the same module. Competing imports and attributes on the import prevent
alias resolution.

For unqualified calls, a local `macro_rules!` definition hides the same
macro name from its declaration through the rest of the module, including
later inline child modules. An earlier invocation keeps its binding.
A bare import such as `use skip as verus;` can also bind a local macro.
Trailmark leaves those invocations opaque. A qualified
`vstd::prelude::verus!` bypasses textual shadowing. Trailmark also checks
each path in a grouped import separately. For example, the absolute path
in Rust 2015's `use {::verus as checked};` bypasses a local `verus` macro.
This check uses the inspected file and does not expand macros or evaluate
`cfg`.

- Explicit `requires` and `ensures` clauses retain their text and locations
  as [source contracts](python-api.md#source-contracts). A function with a
  body owns its clauses. `returns` supplies a postcondition. `recommends`
  supplies a recommendation. `decreases`, `opens_invariants`, and `no_unwind`
  record termination, frame, and exceptional behavior.
- Loop clauses stay on the function with `scope="loop"`, including
  `invariant`, `invariant_ensures`, `invariant_except_break`, `ensures`,
  and `decreases`. Assertions and assumptions carry `scope="body"`.
  Rust and Verus closures own their clauses on the `$lambda@` node.
  Verus clauses retain `cfg` guards from enclosing Rust modules, the macro
  invocation and the declaration, followed by any local guards.
- A `#[verifier::type_invariant]` spec predicate can appear in an impl or
  as a free function. Trailmark attaches its body to a unique local struct
  or enum identified by the receiver or a direct type argument.
- Direct calls in contracts, type invariants, assertions and proof blocks
  become `references` edges when the callee resolves to a unique function
  or method in the file. The edge records the callee's spelling and location
  with `reference_context` set to `contract` or `proof`. This includes calls
  inside quantifiers and closures in a proof or contract. Local parameters
  can shadow a callee, including throughout an `assert forall` proof.
  Calls in the ordinary bodies of `proof fn` and `spec fn` declarations
  retain their existing edges.
- A bodyless signature, `axiom fn` or `assume_specification` with explicit
  clauses gets its own `specification` node. Its `declaration_role` is
  `signature`, `axiom` or `assume_specification`. Named signatures use
  `#specification` in the ID. Repeated declarations and external specifications
  use byte offsets to stay distinct. These nodes supply no executable target.
  An external specification keeps the written target as its name. Trailmark
  does not bind it to an implementation.
- The Verus grammar supports only brace-delimited blocks. `verus!(...)` and
  `verus![...]` are skipped with a warning.
- Each block is parsed independently. Blocks with syntax errors produce a
  warning with the file and block location.
- The Verus grammar is compiled on first use. If it cannot be built or loaded,
  Trailmark logs a warning, skips Verus blocks, and continues parsing the rest
  of the file as ordinary Rust. See [Installation](installation.md#bundled-grammars).

### Not extracted

- Trailmark does not expand arbitrary macros. Literal Verus invocations inside
  opaque macros or function bodies are skipped with a warning, and uninvoked
  `macro_rules!` definitions are not expanded.
- Trailmark omits bodyless signatures that lack recognized clauses.
- Verus contract and proof expressions create no runtime call edges.

## Zig

The `.zig` frontend extracts functions (including extern declarations), named
structs, enums and unions, nested container methods, signatures, branches,
and literal `@import` dependencies. IDs include the container, for example
`file:Server.handle`. A public free `main` is a CLI entrypoint. An `export fn`
is an untrusted API entrypoint. `pub fn` alone is not an external entrypoint.

Bare calls and explicit calls through named local containers resolve within the
file. A unique local variable with an explicit named-container type can bind
member calls within its lexical block after its declaration. The direct `.init()`
initializer of that typed local can bind to the same container; these bindings
have `inferred` confidence. Simple pointer annotations are supported. Duplicate
bindings, parameters and captures block this inference throughout the function.

An unshadowed parameter such as `b: Box` or `b: *const Box` can also bind
`b.get()` to `Box.get` with inferred confidence. Trailmark requires a unique
named container in the same file. The method must accept that container by
value or by read-only pointer as its first parameter, even when the parameter
is named `_`. It also checks the number of explicit arguments. Local bindings,
payload captures, imported types and ambiguous declarations block this lookup.
Trailmark leaves mutable pointer receivers outside this inference.

A literal `const Self = @This()` can identify the current file or named
container. `Self.helper()` and methods called on a first parameter of that
type can resolve within it. A read-only receiver cannot supply a mutable
pointer. Other value receivers, imported modules, function pointers, and builtins remain
uncertain. Local bindings and captures conservatively shadow declarations.
Comptime execution, generated/anonymous types, test blocks, and container methods
declared inside function bodies are not analyzed. Zig syntax errors produce a
warning; the resulting graph may be incomplete.

## Solidity persistent state

Calls such as `Math.min(a, b)` can reach a library in the same file or
an inspected relative named import, including an alias. The argument count
must select one accessible member. Unnamed parameters count toward arity.
Shadowed library names, competing imports and equal-arity overloads prevent
this inference. The call span excludes surrounding operators.

The Solidity parser records which functions read and write contract storage.

```python
engine = QueryEngine.from_directory("./contracts", language="solidity")
engine.state_read_by("Token.transfer")     # state variables transfer reads
engine.state_written_by("Token.transfer")  # state variables transfer writes
engine.readers_of("Token.balances")        # functions that read balances
engine.writers_of("Token.balances")        # functions that write balances
```

**Nodes.** Each persistent storage declaration in a contract becomes a
`state_variable` node, with an ID such as `token:Token.balances`, a
`declared_type` attribute, and a `contains` edge from its contract. Constants,
immutables, and transient variables are excluded.

**Edges.** Functions, constructors, and modifiers get direct `reads` and
`writes` edges to the declarations they access, with a source location for each
occurrence. Repeated accesses are separate edges in the JSON export. The four
query methods return distinct nodes, ordered by ID, and `[]` for unknown names.

Modifier applications retain `calls` edges tagged `solidity_call_kind=modifier`,
including inherited modifiers. Repeated applications retain separate source sites.
Argument-expression calls belong to the applying declaration; modifier bodies
own their calls and storage accesses. This does not expand modifier control flow.

| Syntax | Recorded as |
| --- | --- |
| Assignment, `delete x` | write |
| Compound assignment (`x += 1`), increment, decrement | read and write |
| Struct member, mapping entry, array element | access to the owning state declaration; index expressions are read separately |
| `.push()` and `.pop()` on dynamic arrays and `bytes` | read and write, including through nested mapping/array paths and same-file struct members whose type is known |
| A library method that happens to be named `push` or `pop` | no storage write |
| Call options such as `{value: v, salt: s}` | the labels are not state accesses; the expressions `v` and `s` are analyzed |

Parameters, named returns, and local variables respect lexical scope, so a local
that shadows a state variable is not a state access. Initializer expressions
read enclosing bindings before the new local binding takes effect.

**Limits.** This is syntax-based, declaration-level dependency information, not
an EVM storage-slot or mapping-key analysis.

- Only state declared in the same contract is resolved. Inherited state,
  storage aliases, library effects, inline assembly, `delegatecall`, and
  external calls are not followed.
- Declaration initializers and compiler-generated public getters are not
  modeled.
- Modifier bodies own their accesses. The effects of a modifier are not
  copied to the direct state-access edges of functions that use it. Call
  traversal can reach the modifier without propagating its storage effects.
- State edges do not change the default call traversals.
- An absent edge is not proof that a function cannot access storage.
- Other language parsers do not yet emit state-access edges.

## Aiken

The `.ak` frontend represents validators as contracts and their handlers as
methods, for example `file:payments.spend`. All six purposes (`mint`, `spend`,
`withdraw`, `publish`, `vote`, `propose`) and explicit `else` fallbacks are
untrusted API entrypoints. Legacy anonymous validators also support purpose
functions such as `fn spend`. Helper functions and tests are extracted without
being promoted to entrypoints. Custom records, enums, type aliases (represented
as structs with `aiken_type_kind=alias`), and import dependencies are retained.

Direct calls and pipeline stages resolve to known lexical functions or explicit
same-file validator handlers. Named validators require a qualifier such as
`payments.mint` to call a handler. A bare `mint` can refer to a helper or an
import even inside the `mint` handler. Parameters and pattern bindings conservatively
shadow names throughout a function. Anonymous functions get separate nodes
with byte-offset IDs; their calls and branches belong to those nodes. Editing
earlier source can change these IDs. Passing a function as an argument does not
create a call edge to it. Aiken can resolve public functions through exact
`use` paths, aliases and selective imports, including in pipelines and
anonymous functions. A module must be unique within the inspected source
tree, package root or `lib` directory. Private functions, conflicting aliases
and shadowed names cannot establish this binding. Higher-order dispatch
stays uncertain.
Aiken syntax errors produce a warning and can leave an incomplete graph.

## TypeScript

TypeScript and TSX share JavaScript's handling of explicit relative default
imports. A stable function, arrow or class export can supply a target.
TypeScript resolves direct calls and straightforward receivers assigned with
`new ConcreteClass()`. Interface dispatch through manifests, computed property
names, dependency-injection containers, and other dynamic mechanisms is
best-effort and often stays unresolved.

For [HTTP registrations](entrypoints.md#javascript-and-typescript), a
parameter typed as `FastifyInstance`, `Hono` or `OpenAPIHono` can identify
the router. Trailmark checks imports from `fastify`, `hono` and
`@hono/zod-openapi` respectively. Imported aliases and type-only imports
work for these annotations. Parentheses around a router type preserve its
binding, including in `router: (Hono<Env>)`. Union and intersection types
stay unresolved. Casting an unknown receiver at the call site does not
identify a router. A constructor call still requires a runtime import.
Local types that shadow the imported name block this inference.

## Perl

The Perl 5 frontend (`.pl`, `.pm`) extracts packages, named subroutine bodies,
anonymous subs, signatures/defaults, branches, and literal `use`, `require` and
`do FILE` dependencies. Prototypes are retained as `perl_prototype` metadata,
not mistaken for formal parameters. Forward declarations do not create duplicate
implementations. Package names qualify IDs (`file:Example.helper`); anonymous and
repeated definitions have byte-offset suffixes. `file:<script>` owns top-level
execution, while anonymous subs own their bodies.

Unique same-file package functions resolve as `inferred`, including explicit
package-qualified calls. Lexical subs are retained but calls through their
bindings stay uncertain. They shadow package functions within their lexical
scope. A preceding top-level `use` can identify a unique package at its
matching `.pm` path. Qualified calls can then reach a declared subroutine.
Bare named imports also require an explicit list, Exporter's `import` and
a stable literal `our @EXPORT_OK`. Competing imports, dynamic exports,
typeglob writes and custom import functions block this inference.

A literal qualified code reference such as `\&Pages::show` in a top-level
expression can produce an inferred `references` edge. The package must
have a unique inspected `.pm` file and the function must have one stable
top-level definition. Top-level `use Pages ()` loads the package without
exporting symbols. A direct bareword `require Pages` can also link the
`imports` edge, but it must precede the code reference to establish its
target. Indirect calls through code references, receiver methods and
AUTOLOAD remain uncertain. Typeglob assignment, subroutine undefinition
and `eval` disable local inference throughout the file.
Trailmark treats heredoc contents as data and never executes Perl or generated
assembly. It recognizes a Perl shebang in `.pl` scripts and named `main`
functions. [Mojolicious and Dancer registrations](entrypoints.md#registrations-and-bindings)
can identify a handler without creating a call edge. Syntax errors warn that
the graph may be incomplete.
Regex escapes and character classes are supported, including the pattern from
OpenSSL's `arm-xlate.pl` that older grammar releases rejected.

## Lua

The `.lua` frontend extracts local and global function declarations, functions
assigned to named variables or table fields, anonymous functions, parameters
(including implicit `self` for colon methods), branches, and literal `require`
dependencies. A synthetic `file:<chunk>` function owns top-level execution.
Table methods use IDs such as `file:M.handle`; nested functions include their
enclosing function. Repeated names and anonymous functions gain byte-offset
suffixes, which can change when earlier source is edited.

Calls to unreassigned local functions resolve with `certain` confidence.
Parameters, lexical blocks, loop variables, and declaration order affect name
lookup; a local binding is not visible in its own initializer. Local function
declarations do support recursion. Any reassignment makes calls through that
binding uncertain throughout its scope. Calls to a unique same-file global
function are `inferred`; global mutation can prevent that inference.

An unmodified local `require` result can identify one selected `name.lua`
or `name/init.lua` that returns a local table. Dot and colon calls can reach
explicit methods on that table. A direct `local require = require` capture
can keep this binding. A shadowed `require` does not create an import.
Custom loaders, competing files, reassignment, escapes
and dynamic member writes prevent inference. General metatable dispatch and
callback targets remain uncertain. Named `main` functions follow the generic
entrypoint rule. A Lua shebang marks the outer chunk. Trailmark recognizes
[LÖVE 11.5 callbacks](entrypoints.md#löve-callbacks) in `main.lua`. Other host
callbacks need overrides. Lua syntax errors produce a warning and can leave
an incomplete graph.

For a direct [`dofile`](https://www.lua.org/manual/5.5/manual.html#pdf-dofile)
with one plain relative `.lua` path, `lua.dofile` evidence relates the
written call to a chunk selected under the same source root. For example,
`src/app.lua` calling `dofile("lib.lua")` can identify `lib.lua` at the
root. The process working directory determines which file Lua opens. A
missing or excluded file leaves the target unresolved. A shadowed loader
does not establish this reference. Escapes, parent paths, computed names
and arbitrary environment updates are outside the rule. The original call
stays in the graph. The evidence adds no call to the chunk or entrypoint tag.

## R

The R frontend detects `.r` and `.R` through case-insensitive extension matching.
It extracts functions assigned with `<-`, `=`, or `->`, nested closures, anonymous
functions (including shorthand syntax), defaults/variadics, branches, explicit
calls/native-pipe call stages, and literal `library`, `require` and `source`
dependencies. `file:<script>` owns top-level execution. Anonymous and repeated
names gain byte-offset suffixes; nested functions retain their enclosing owner.

Unique unreassigned lexical functions resolve as `inferred`. Parameters,
assignments and loop variables conservatively shadow names throughout their
function environment. Top-level calls also respect declaration order. An
unshadowed bare call in a closure can reach a unique unconditional function
in a sibling file under the same `R/` directory. This excludes script-level
calls and other packages. Namespace and object dispatch, aliases, S3/S4
methods, callbacks and nonstandard evaluation stay uncertain. Superassignment, dynamic assignment,
source loading and environment evaluation disable inference throughout the file.
A dynamic `character.only=TRUE` package argument is not a literal dependency.
Trailmark never evaluates promises or runtime environments. It recognizes
Rscript shebangs, named `main` functions, file-level Plumber routes and
[Shiny server arguments](entrypoints.md#registrations-and-bindings), including
servers inside gadget functions. Syntax errors produce an incomplete-graph warning.

## SQL

SQL support is PostgreSQL-oriented. Stored functions and procedures are
database entrypoints. Trailmark does not infer grants. It extracts schemas, tables, views,
functions, and procedures, plus `corresponds_to` edges from routines and views
to the objects they reference. It is not a SQL dialect validator and does not
analyze query semantics. The SQL grammar ships as the `tree-sitter-sql` wheel
dependency, so it does not use the shared grammar cache.
Routine recovery respects top-level statement boundaries, including quoted bodies,
so adjacent functions keep separate spans and parameters. Recovered functions and
procedures retain inferred relation dependencies; syntax diagnostics remain visible.

## PowerShell

The `.ps1`/`.psm1` frontend extracts functions, filters, classes and methods,
header and `param` parameters, type annotations/defaults, branches, literal
`Import-Module`/`using module` dependencies, and command/pipeline calls.
`file:<script>` owns top-level execution; anonymous script blocks own their
bodies with byte-offset IDs. An `else` or `elseif` on a new line after an
assigned `if` stays in its containing callable. Repeated declarations also
gain offset suffixes.

For `class Route : Base, IDisposable`, Trailmark adds an `inferred` `inherits`
edge from `Route` to a unique inspected class named `Base`. It checks the first
simple name only, case-insensitively. A top-level class in the same script
must precede its use. A later declaration blocks a same-named import.
Directory parsing also checks leading literal `using module ./lib.psm1`
directives with exact relative paths to inspected script modules.
`Import-Module` does not make classes available for this lookup.

The first name can itself be an interface. Trailmark leaves external .NET
types and interface implementations unlinked. Check the header directly for
qualified or generic names, nested declarations, ambiguous imports and
modules loaded by name. A diagnostic in a later interface can coexist
with an intact class edge.

Unique lexical function names resolve case-insensitively as `inferred`, respecting
script declaration order. Scoped names, receiver/static method dispatch, aliases,
call operators and callbacks remain uncertain proxies. Alias/function-provider
mutation, imports, dot-sourcing and expression evaluation disable local inference
throughout the file. Trailmark does not evaluate session state or auto-detect
module manifests (`.psd1`). It recognizes `main` case-insensitively, literal
`Export-ModuleMember -Function` exports and scripts with parameters or a
PowerShell shebang. Default `.psm1` exports appear as
[candidates](entrypoints.md#powershell-script-modules) until another rule
tags them. Syntax errors warn that the graph may be incomplete.

## C call extraction

Grouping a function name preserves the direct target. For example,
`(serve)(value)` calls the function without invoking a function-like macro
named `serve`. The call site retains its parentheses. A visible object-like
macro can still replace `serve`, and a local callback can hide the function.
Both cases block the direct match.

With unresolved preprocessing, `(Name)(value)` could also cast `value` to a
type supplied by a header. Without a visible declaration in the current
translation unit, Trailmark keeps an uncertain indirect site and retains
calls inside the operand. A header alone cannot establish a direct target.
This ambiguity also applies to `(Name)(x, y)` because a cast can contain a
comma expression. An extra pair of parentheses in `((Name))(value)` or an
empty argument list in `(Name)()` rules out a cast.

In C input with no unresolved preprocessing directives, a visible typedef can
disambiguate a parenthesized cast from an indirect call. GCC diagnostic pragmas
can remain in a preprocessed translation unit. Calls inside the cast operand
remain in the graph.

Under the same preprocessing conditions, Trailmark can recover
`(factory())(value)` when the grammar reads it as a cast. The visible
function declaration or definition must accept an empty argument list.
The inner call targets `factory`. The outer call stays indirect and keeps
its own arguments. A local value or parameter named `factory` blocks this
recovery. Trailmark skips cast disambiguation in recovered function bodies,
including bodies reconstructed from conditional compilation profiles.
Ordinary calls in those bodies can still appear with uncertain confidence.

## C, C++, and Objective-C headers

C, C++, and Objective-C directory scopes accept `.h` headers when the frontend
is selected. A header is inspected once: Objective-C takes precedence when
selected, then C++, then C, independent of language-list order. The C++ parser
also handles `.hpp`, `.hh`, and `.hxx`. A tree containing only `.h` headers
requires an explicit language; `.h` alone does not trigger automatic detection.
When C++ is detected from another source extension, its `.h` headers are included.
See [Directory parsing](graph-model.md#directory-parsing) for extension matching
rules.

The C parser also recovers definitions inside optional C++ namespace wrappers
whose opening and closing braces use matching positive `#ifdef` guards. Original
syntax diagnostics remain visible; arbitrary C++ syntax is not interpreted as C.
Whitespace and trailing comments on the separating `#endif` are accepted.
Alternative `#elif`/`extern "C"` linkage arms are left intact with their diagnostics.
Physical-body recovery respects line-spliced comments and literals with LF or CRLF.
It also recognizes spliced block-macro names and comments before directives.
Recovery retains potentially active C23 `#elifdef` and `#elifndef` arms and native
`__try`/`__finally` blocks.
C functions returning function pointers keep their own parameters and callback shadows.

In Objective-C and Objective-C++, a function pointer parameter such as
`int (*read)(int)` hides a free function named `read`. Calls through pointer
variables or captured parameters keep uncertain sites in the calling function,
method or block. Trailmark does not infer which value a pointer holds.
A `static` function in a separate source file cannot satisfy an unrelated
external declaration. For static helpers in headers, the Objective-C frontend
checks quoted `#import` and `#include` paths using the
[C-family visibility rules](parser-coverage.md#callable-ownership-and-binding).

The C and C++ parsers recover functions inside preprocessor conditional blocks
and tree-sitter error nodes, so code that does not parse cleanly as a whole
still yields its functions.

C++ structs retain `inherits` edges for their base classes, including implicit
public inheritance and explicit access specifiers. C++ directory IDs always
include escaped filename extensions, as do C and Objective-C directory IDs.
Inline and out-of-line C++ qualified declaration
IDs use `.`. See [Node IDs](graph-model.md#node-ids) for examples and migration.
The [C-family preprocessing limitations](parser-coverage.md#c-family-preprocessing-limitations)
guide covers omitted signatures, trailing annotation macros, and conditional
branches that split braces, with workarounds for agents.

Trailmark checks libuv registrations in `.c`, `.cc`, `.cpp` and `.cxx` files.
Qt slots can resolve across C++ files in one directory.
See [registration limits](entrypoints.md#registrations-and-bindings).

The Objective-C parser retains recognized method definitions inside conditional
implementation blocks, including nested `#if`, `#elif`, and `#else` arms. It
preserves their class owners and physical call sites without evaluating the
preprocessor conditions. Methods that the grammar cannot recognize remain a
syntax-recovery limitation.

## VB.NET

The `vb` frontend targets Visual Basic .NET (`.vb`), not VB6 or VBA. It extracts
namespaces, modules, classes/structures/interfaces/enums, methods, constructors,
property accessor bodies, lambdas, parameters/defaults/types, return types,
branches and imports. IDs include containers (`file:Demo.App.Main`); overloads
are distinct nodes with source-position suffixes. Lambdas own their bodies and
have byte-offset IDs. Method and parameter attributes can appear on the
same line as their declarations. In `Sub Run(<Input> value As String)`,
the attribute belongs to `value` and cannot mark `Run` as an entrypoint.

Classes, structures, interfaces and enums nested in a type keep their full
container path. The same applies to types declared inside a standard module.
For example, `Class Item` inside `Module App` in `tools.vb` has ID
`tools:App.Item`. Simple signature types and heritage references use the
nearest visible declaration, ignoring case. Public module members can also
be visible by their short name in the containing namespace. A nested class
outside a module normally needs its container name from another scope.
Private types remain local to their owner. Conflicting declarations, generic
parameters and incomplete syntax can prevent a link. This lookup does not
expand imports, infer type arguments or model inherited nested members.
`New Outer.Item(42)` keeps one constructor site and its original argument.

A VB.NET [member `Implements` clause](https://learn.microsoft.com/en-us/dotnet/visual-basic/reference/language-specification/type-members#interface-method-implementation)
can list one or more interface members on a `Sub`, `Function` or `Property`.
For example, `Sub Push() Implements ILog.Write, ISink.Send` keeps `Push` as
the caller. Property bodies keep their getter and setter owners. Only a
type-level `Implements` clause adds interface relationships. Trailmark
does not validate signature compatibility or infer interface dispatch.

Unique same-container calls and explicit calls through known local modules or
Shared methods resolve case-insensitively as `inferred`. Parameter/local shadows,
overloads, unknown receivers, delegates, aliases, inheritance and cross-file
calls stay uncertain; the compiler's overload/type resolution is not reproduced.
Calls are extracted from explicit invocations and bare call statements; implicit
property access and compiler-generated calls are not modeled.

In `CInt(Value())`, only `Value()` is a call. The same rule applies to
other cast keywords, including `CType`, `DirectCast` and `TryCast`.
`GetType(Box)` names a type. Escaped or qualified forms such as
`[CInt](n)` and `obj.GetType()` remain calls.

`New Box(Size()) {}` allocates an array and calls `Size()` without
calling `Box.New`. Explicit calls in bounds and initializers remain
visible. `New Box(Size())` constructs an object, including when followed
by a `With` or `From` initializer.
Constructor sites retain their arguments. When an unrelated declaration is
damaged, intact ordinary methods can retain bare same-container links.
Recovery does not infer qualified, conditional or ambiguous targets.

Classes and structures own their `Operator` methods. For example,
`sample:Box.Operator CType` owns the explicit calls in its conversion body.
Overloads keep separate source-position suffixes. Trailmark does not choose
which operator implements `a = b` or `CType(a, Integer)`.

Local declarations such as `Dim x As New Box(Value())` retain both the
constructor and the call to `Value`. In `Read(Of Integer)(offset)`, only
`offset` is a value argument. Parameter and argument lists can break after
the opening parenthesis, after a comma or before the closing parenthesis.
Expressions can continue after a binary operator, a local assignment or
the `:=` in a named argument. In `Show(value:= x &` followed on the next
line by `Part())`, the complete concatenation is one argument to `Show`.

`AddHandler` and `RemoveHandler` preserve calls in both operands. For example,
`AddHandler Source(form).Shown, AddressOf Receiver(form).Close` calls
`Source(form)` and `Receiver(form)`. `AddressOf` takes a method reference
without calling `Close`. Inline and multiline `Sub` lambdas own their calls,
including bare calls. The graph marks these callbacks as deferred and does
not predict when an event will invoke them.

Explicit Main methods are CLI entrypoints when they belong to a Module or are
Shared, accept no parameters or one String() parameter, and return nothing or
Integer. Instance Main methods are excluded, including lowercase `main`.
Generated application-framework entrypoints require overrides. The grammar
can still report syntax errors on valid VB.NET programs. Check the
incomplete-graph warning before relying on recovered calls.

## Schema frontends and FunC/Sway declarations

Tact traits retain their method and receiver declarations as owned nodes.
Contract and trait `with` clauses produce `inherits` edges. A unique concrete
trait method can supply a `self` call. Receivers remain on their declaring
trait. The parser does not expand virtual dispatch.

Cairo qualified calls resolve to visible local module and impl declarations,
including explicit `super` imports and aliases. Unknown imports, ambiguous
aliases, and generic path heads remain unresolved rather than choosing a
same-name local implementation. Explicit crate paths and module aliases can
identify public sibling functions in inspected modules. General trait
dispatch stays uncertain.

Rego retains same-file bare, negated, and indexed rule dependencies as
`references` from the owning clause to the rule aggregate. These policy
dependencies can be traversed with clause dispatch edges; they do not claim
runtime function calls. Parameters, `some` bindings, and local assignments block
same-name rule binding. Recovery files retain diagnostics without guessing these
bindings. Explicit `data` paths and file-local imports can identify rules
in selected policies. The parser does not evaluate OPA policies.

Proto retains nested messages/enums, map fields and oneof members. IDs include
lexical owners, and public imports retain the actual filename. Field and RPC
types retain their source spelling. A leading dot starts lookup at the root.
Relative names search enclosing message and package scopes. Once the first
component binds, missing members stay unresolved. A single-file parse sees
local declarations. A directory parse also follows direct imports and public
reexports using paths relative to the inspected root. It does not infer
additional `protoc` include paths. Missing or ambiguous targets yield no
`type_uses` edge.

GraphQL honors
explicit schema root mappings and SDL extension fields in single-file and
directory parses. List/non-null wrappers remain recursive TypeRefs so named
leaf types retain dependency edges. GraphQL `implements` clauses retain interface
relationships for object types, interfaces, and SDL extensions.
GraphQL fields can name custom scalars and unions. Each union member can
link to a unique inspected object type through `type_uses`. Comments, commas
and byte order marks inside GraphQL types do not change the wrappers or
named dependencies. A `#` inside a quoted or block string stays part of the
value. A bare carriage return ends a GraphQL comment. Source locations
count line feeds and use UTF-8 byte columns.
Input object fields have `schema_role=input_field` and retain their
declared types, including non-null constraints.
Thrift IDs use source-file identity instead
of the first target-language namespace; namespaces remain metadata. Container
arguments and declared throws are represented as type references.
Thrift service `extends` clauses retain `inherits` edges to local services and
services qualified by an included file, with the base reference's source span.

FunC dot/tilde method variants retain specialized declarations and bare fallback
semantics. Function-valued parameters and locals block unrelated same-name
binding. Getters use `method_id` metadata and `run_ticktock` is a reserved
entrypoint; a `get_` prefix alone no longer makes a private function callable.
Sway ABI entrypoints use declaration metadata, including implemented methods.
The parser records `sway_public` on public declarations, including public impl methods. Generic impl methods
retain their own type containers. Implemented ABI signatures
are retained with a `#declaration` suffix alongside concrete method bodies.

In a Sway contract, `impl Read for Contract` can implement either an ABI or
an ordinary trait. Trailmark checks declarations in the same file, including
those written after the implementation. A local `trait Read` or `pub trait Read`
does not expose its methods through the contract ABI. The same rule applies
to `::Read` and generic traits such as `Read<u64>`. A qualified name such as
`service::Read` cannot borrow the local declaration. If the interface is
unavailable, Trailmark still treats an implementation on `Contract` as a
possible API. Check the compiled ABI before relying on that classification.

See [Parser coverage and declaration identity](parser-coverage.md) for callable
ownership, conservative binding, schema identity changes and pinned grammar limits.

## Dafny

Dafny uses Dafny 4 function syntax. Modules, classes, traits, datatypes, fields,
functions, methods and lemmas retain declaration roles. Contracts and proof statements
produce references; ghost declarations and lemma uses do not create computational calls.
A quantifier's `{:trigger ...}` expressions record proof references to visible
declarations. Trigger expressions do not add computational calls.
Generic-call lookahead consumes complete type identifiers, including qualified names
longer than 63 characters, while bounding recursive type nesting.
Proof expressions keep their computational continuations outside the proof context,
including assertions, assumptions and calculations nested in branches.
Input parameters retain source order and types; constructors and iterators retain
their own roles. Arrow-typed parameter applications retain uncertain callback sites
without binding to same-name global functions. Contracts and proof uses remain
references; ghost parameters and inner shadowing binders do not become runtime callbacks.
Nested calls require computational enclosing callees and non-ghost
argument positions. Named ghost constructor fields retain `ghost` metadata. Aliases and opened modules
resolve against inspected imports, including sibling modules. Datatype destructors have
type-level aliases, and newtype members retain their own declarations. File includes resolve by their exact path relative to
the including file, within the inspected sources; missing files remain dependencies. Receiver/type inference, export-set semantics,
verification and compilation are not performed. Older function-syntax modes and
compiler-specific options are not interpreted.

Named and default constructors in `new C(...)`, `new C.Init(...)` and
`new C<T>.Init(...)` resolve against explicit class members. The graph
retains the class reference when the name denotes a class. Ghost
constructors and ghost arguments remain references. Array allocations and
implicit default constructors supply no constructor call.

An explicit `extends` clause links a unique visible trait with `inherits`.
A module's `refines` clause references its parent. The refining module can
use the parent's direct, concrete opened imports. Unique classes, traits
and callable declarations of matching name, role and arity gain
`corresponds_to` edges from the original to the refinement. Trailmark
does not assemble a full refinement chain or infer member dispatch.

Explicit `requires` and `ensures` clauses, including iterator yield clauses,
stay on their declaring owner as [source contracts](python-api.md#source-contracts).
Trailmark also records `reads`, `modifies`, `decreases`, loop invariants,
subset and newtype predicates, and explicit assertions and assumptions.
For a statement-expression such as `assert P(x); f(x)`, the assertion ends
at the semicolon and the call to `f` retains its computational context.
Constant initializers can also own assertions and assumptions.
Dafny assumes `expect` conditions during verification and checks them at
runtime. Trailmark records an assumption with `keyword="expect"`.
Lambda requirements and quantified statement postconditions do not describe
the enclosing declaration. Receiver-dependent discriminators and export-set
lookup remain incomplete.

## F*

F* parses `.fst` and `.fsti` declarations, module aliases/imports, refinements and
explicit references. Interfaces retain their source locations and correspond to unique
implementations. Computational applications, including implicit `Tot`, produce calls;
implementations inherit effect, lemma and visibility metadata from matching `val` declarations.
The inherited `effect` string is retained on unannotated implementations, including
matches in a companion interface. Explicit implementation effects are preserved;
ambiguous signatures do not supply an effect.
Cross-module calls target the inspected `.fsti` signature when one exists. To follow
that signature into its unique implementation, pass
`edge_kinds=("calls", "corresponds_to")` to `reachable_from`, `ancestors_of`, or
`paths_between`. Default call-only traversal stops at the interface; correspondence
records source evidence rather than another runtime call.
Explicit `requires` and `ensures` in the result computation type remain
[source contracts](python-api.md#source-contracts) on the declaration that states them.
The shorthand `Lemma p` supplies a postcondition with `keyword="Lemma"`.
Its span ends after the predicate, before any measure or SMT trigger.
Trailmark records `decreases` and direct parameter and result refinements,
including result types of `Tot`, `GTot`, `Pure`, and `Ghost`. Type aliases
and record fields can supply invariants. An `assert` or `assume` expression
belongs to the function body. A named `assume` formula gets a `specification`
node. An `assume val` signature retains the assumption and its own clauses.
Higher-order arguments and nested functions do not supply contracts to the
enclosing declaration.
Quantifier patterns (`{:pattern ...}`) record proof references to visible declarations.
Proof and type uses remain references. Ghost effect abbreviations and erased results do not
produce calls. Inspected interfaces bound exports, and later opens take precedence. Lexical binders, including local patterns
and dependent arrows, block unrelated global targets. Private declarations stay local;
parameter types and refinements retain dependencies. Bound callback applications and unavailable
application heads in bodies or proofs retain uncertain references to non-executable,
owner-scoped proxies, including each source site; these proxies never establish calls.
Grouping parentheses around literal identifier, qualified-name and operator heads preserve
application sites and argument contexts; computed heads are not resolved by guessing a branch.
Arguments of an unknown returned callee retain references.
Ordinary option directives are accepted without evaluating their settings.
Includes re-export inspected module members;
plain opens do not. Restricted imports and renamings produce diagnostics and are not
treated as unrestricted opens. Pulse bodies, quotations and
splices produce unsupported-syntax diagnostics. Elaboration, tactics, effect aliases and
extraction are not evaluated. Record projections do not fall back to unrelated global
functions; receiver-dependent field resolution remains incomplete.

## Rocq/Coq

Rocq/Coq retains Gallina source references without claiming kernel proof dependencies.
Definitions, fixpoints, inductives, records, fields, section assumptions and theorem statements
keep their declaration roles. Each assumption group retains its own type. Section
binders stop at the matching `End`, which restores any outer binding. Explicit
Require and Import statements bound cross-file visibility. Export propagates short-name openings without inventing qualified module
members. Selective imports and source Load commands are diagnosed as unsupported.
Match scrutinees and branch bodies retain references with branch-local pattern binders.
Module signature clauses retain references in the module namespace, separate from terms.
Tactics and notation expansion produce diagnostics; lemma dependencies occurring only
in proofs are absent. Each file receives at most one tactic-coverage diagnostic; no proof success, axiom closure, extraction behavior or runtime calls are
inferred. Implicit and inductive binders, mutual fixpoint bodies and section imports
retain their lexical boundaries. From/Require imports use directory identities or
explicit -Q/-R mappings in the nearest _CoqProject file; other load-path configuration
is not evaluated. Sentence recovery preserves later declarations after malformed commands.
Recovered Rocq and WhyML declarations and references keep their original source coordinates,
including leading whitespace before the first syntax node.
Advanced functors, generated declarations, Include expansion and notation declarations
remain incomplete. Select `--language rocq` explicitly for `.v` files because the
extension also denotes Verilog; automatic detection excludes `.v`.

## WhyML

WhyML uses an independently authored syntax subset with explicit coverage limits. It
retains modules, scopes, abstract or algebraic types, record fields, logical functions,
predicates, propositions, let/val declarations and contracts. Program applications are
distinguished from ghost and contract references. Unavailable program callees retain
uncertain application sites; calls in their arguments also retain uncertain execution
status. Known ghost callees and ghost argument positions suppress runtime calls.
Explicit `requires` and `ensures` clauses retain optional names as
[source contracts](python-api.md#source-contracts). Each `returns` or
`raises` clause with one or more pattern-condition pairs supplies a single
postcondition. Bare exception lists supply an `exceptional_condition`.
Named results such as `: (r:int)` and `: (left:int, right:int)` bind names
in postconditions. They do not add input parameters or shadow functions
in the precondition or executable body.
Trailmark records `reads`, `writes`, and `alias` even for empty effects.
It also records `variant`, `diverges`, type and loop invariants, and
`assert`, `check`, and `assume` expressions.
Custom infix applications and parenthesized operator names retain both
operands. Calls in contracts, lemmas and metas produce logical references.
A nonrecursive declaration cannot capture an opened predicate in its own
contract. Parameters retain source order and types. Scope imports, nested
comments and local binders are handled structurally.
Use export propagates inspected members; use import opens them only locally. The grammar
accepts implicit file modules, array indexing and updates, sequence slices
such as `s[i ..]`, `s[.. j]` and `s[i .. j]`, labels, `raise`, `by`/`so`, metas,
record literals, mutual `let rec ... with` groups and trailing semicolons.
Complete later modules can be recovered after an unsupported body without promoting
its local lets to declarations. Clone expansion is diagnosed. Inductive declarations,
advanced patterns, operator sections, module interfaces and Why3 transformations remain
incomplete; a clean syntax parse does not establish type correctness or verification.

On the pinned Why3 example tree (`AdaCore/why3@02050ad`, 481 `.mlw`/`.why` files),
mean per-file syntax-error line coverage fell from 44% to 15%; 43 files still had errors
covering more than half their lines. Both runs completed without crashes. These figures
measure syntax recovery, not declaration or dependency accuracy.

## TLA+

TLA+ edges describe specification dependencies. Operators, functions, constants,
variables, assumptions and theorem statements are retained.
LET definitions retain separate lexical nodes, their own body references and recursive
dependencies. Their names stay within the enclosing LET; specification references do
not produce deferred call edges.
Visible `Nat` and infix operator declarations receive references at their uses.
An unnamed local instance opens names after its declaration. A named instance
requires the corresponding prefix.
EXTENDS controls cross-file visibility transitively, including enclosing modules. Separators and RECURSIVE forward
declarations are accepted; parameters, LAMBDA, quantifier and LET binders shadow globals. LOCAL definitions retain private visibility. Named INSTANCE nodes retain substitution
references, and single-component `I!Op` uses can reference inspected template members.
WITH substitutions are diagnosed because the template is not instantiated. Proof steps
retain private, non-executable source owners and `references` edges for expressions and
BY/USE/DEF citations. Step labels resolve only within their proof hierarchy and source
order; unavailable or ambiguous citations remain uncertain proxies. Proof binders that
need elaboration block module-level namesake binding. A diagnostic still marks each
proof as unchecked. Complex prefixed subexpressions and PlusCal translation remain unsupported. User-defined
symbolic operator dependencies and inherited instance aliases remain incomplete. No transition system, proof outcome or model-checking result is inferred;
specification references never become calls.

## Tamarin

Tamarin graphs describe rule and formula references to symbols. Functions, rules,
restrictions, lemmas, macros and predicates retain their source roles; fact symbols
are identified by name and syntactic argument count at their first occurrence and
marked implicit. Rule fact references distinguish premise, action and conclusion; fact
nodes retain persistence. Declaration kinds use separate namespaces. Macro applications link
to macro definitions, and predicate applications link to predicate definitions,
including within embedded restrictions. Parenthesized predicates and
function terms in equalities retain distinct symbolic references, including
under negation. Bodies retain their own dependencies.
Substitution is not performed. Bare nullary functions retain references, while
quoted names, sorted variables, parameters and local binders do not become constant
references. Activated builtin signatures and explicit builtin applications retain
symbolic dependencies, following the
[message theory definitions](https://tamarin-prover.com/manual/master/book/004_cryptographic-messages.html).

Include directives retain file dependencies. Directory analysis links inspected
`.spthy` fragments by exact paths relative to the including file, transitively;
unambiguous include trees share fact identities and symbol scope. Single-file analysis
does not load included files. Shared fragments included by several independent theories
are not instantiated separately. Private function symbols remain
visible across includes: `attacker_private` describes attacker access, not source
module visibility. Conditional blocks retain both branches and mark their declarations
`conditional`; flags and boolean conditions are not evaluated, and ambiguous alternative
definitions are not guessed. Directives do not consume the following source line.

Common rule/function attributes, `all-traces`, destructor builtin variants and deprecated
`axiom` declarations are accepted. Proof skeletons, variants, tactics, embedded text and SAPIC processes produce
unsupported-syntax diagnostics. Facts do not imply rule-to-rule execution edges,
traces, attacker deductions or successful proofs.

## ProVerif

ProVerif retains symbolic specification references without inventing runtime calls.
Types, functions, process macros, events, predicates, free names and queries have
separate declaration roles. Input, new, let, assignment, replication and query binders
shadow globals only in their branches and continuations. Settings (`set`, `param`) are
accepted without evaluation; weaksecret, noninterf and nounif retain distinct roles
and references without claiming equivalent verification semantics. Destructors declared by
`reduc` retain their own nodes. Table `get` patterns bind only their success branch;
process continuations extend across unparenthesized parallel composition. Declaration
macros retain namespaced members and expansion references without instantiating them.
Horn clauses and ignored CryptoVerif declarations are diagnosed once per opaque boundary.
Directory analysis can infer references to a unique same-directory `.pvl` declaration,
marked `library_resolution=directory`; competing libraries produce diagnostics.
Explicit `-lib` ordering, process reduction, attacker knowledge and verification outcomes
are not inferred.
