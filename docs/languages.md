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
| Ansible | `.yml`, `.yaml`, `.j2` | `ansible` | plays, roles, tasks, templates, local imports, selected artifact flows and Jinja references |

Pass `--language auto` to detect languages, or a comma-separated list such as
`--language python,rust`. See [Language details](#language-details) for Rust and
Verus scoping, Solidity storage access, header handling, and other per-language
behavior.

## Ansible

Ansible detection selects conventional files under `roles/` (including nested
role namespaces), standalone role directories with `tasks/main.yml`, and
`playbooks/` directories. It also selects top-level playbooks and sibling task
files named by local static playbook imports. A nested `hosts:` setting in an
unrelated YAML file is not a playbook marker. It does not claim all YAML as
Ansible.
Explicit `parse_file(..., language="ansible")` accepts a standalone YAML or
Jinja file. Files ignored by automatic detection remain visible in the source
manifest as unparsed.

The frontend records play and task structure, local static imports, handler
notifications, and source-located artifact operations for selected modules. It recognizes the short and `ansible.builtin` or
`ansible.legacy` forms of those selected modules. Local role identities include
their directory, so same-named roles in separate project trees stay distinct.
File-copy loops with literal `loop` or `with_items` lists retain separate items;
`remote_src: true` places a copy source on the target host. Template analysis
recognizes Jinja variable reads
and `lookup('file', ...)` and `lookup('template', ...)` references without
rendering. Register-result loops have an inferred link to their producer.
Artifact identities combine a symbolic path with a host context. Static play
and delegation ancestry can refine that context; variable-driven host selection,
dynamic imports, unknown modules, arbitrary filters, and runtime task results
remain unresolved. Shell, command, and raw task effects are not inferred.
A graph describes checked-in provisioning instructions, not an executed
playbook or deployed state. `--strict` rejects unresolved imports and YAML
syntax errors.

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
monadic errors, IO failures, and panic behavior. A function named `main` follows
the generic CLI entrypoint rule.

## Bash

The `.sh` and `.bash` frontend extracts both function syntaxes, command calls
(including pipelines, command substitutions and subshells), branches, and literal
`source`/`.` dependencies. A synthetic `file:<script>` function owns top-level
commands. Positional arguments do not become invented formal parameters.
Unique top-level functions declared before a script call resolve as `inferred`;
function bodies can also refer to those declarations. Conditional, nested or
repeated definitions, aliases, dynamic commands, external programs, path calls,
and cross-file names stay uncertain proxies. Sourcing or `eval` disables local
inference throughout that file because it can change command bindings. This
also applies through `builtin` and `command`; `command -v/-V` only inspects names.
Literal source dependencies are omitted when a same-file function or alias
shadows the source command. Function redirects and non-brace function bodies
retain their calls and branches under the function.
`command helper` records a call to the command builtin, not to a shell function.
No shell code is executed. `main` follows the generic entrypoint rule; script
execution needs an entrypoint override. Extensionless scripts need explicit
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
- Bare calls search function and module scopes, and respect block scope.
- Explicit calls to known local types and modules resolve within the file.
  Associated items use paths such as `Type::method`.
- Dotted calls resolve only when the receiver names a known struct or enum.
  Other value receivers, including `self.method()`, remain unresolved.
- Implicit destructor calls and receiver type inference are not modeled.

These rules apply to ordinary Rust as well as Verus blocks. For the patterns
that typically stay unresolved, see [Rust limits](call-resolution.md#rust-limits).

### Macro template source

Literal `macro_rules!` declaration arms retain separate `template` nodes for their
source declarations, with `macro_template` metadata and uncertain `references`
dependencies. Each arm keeps its own identities and physical source spans.
Template names do not supply runtime function or type bindings. Metavariable
callees retain proxy dependencies; repetition and arms that cannot be parsed as
literal Rust declarations remain opaque with diagnostics. No macro expansion or
generated runtime dispatch is inferred.

### Verus

The Rust parser extracts ordinary, `spec`, and `proof` functions with bodies
from `verus! { ... }` blocks, including qualified invocations such as
`vstd::prelude::verus!`.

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
- Function signatures without bodies are not extracted.
- Calls in `requires` and `ensures` clauses are not extracted.

## Zig

The `.zig` frontend extracts functions (including extern declarations), named
structs, enums and unions, nested container methods, signatures, branches,
and literal `@import` dependencies. IDs include the container, for example
`file:Server.handle`. `main` uses the generic CLI entrypoint rule; `export fn`
is an untrusted API entrypoint. `pub fn` alone is not an external entrypoint.

Bare calls and explicit calls through named local containers resolve within the
file. A unique local variable with an explicit named-container type can bind
member calls within its lexical block after its declaration. The direct `.init()`
initializer of that typed local can bind to the same container; these bindings
have `inferred` confidence. Simple pointer annotations are supported. Duplicate
bindings, parameters and captures block this inference throughout the function.
Other value receivers, imported modules, function pointers, and builtins remain
uncertain. Local bindings and captures conservatively shadow declarations.
Comptime execution, generated/anonymous types, test blocks, and container methods
declared inside function bodies are not analyzed. Zig syntax errors produce a
warning; the resulting graph may be incomplete.

## Solidity persistent state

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
untrusted API entrypoints. Helper functions and tests are extracted without
being promoted to entrypoints. Custom records, enums, type aliases (represented
as structs with `aiken_type_kind=alias`), and import dependencies are retained.

Direct calls and pipeline stages resolve to known lexical functions or explicit
same-file validator handlers. Parameters and pattern bindings conservatively
shadow names throughout a function. Anonymous functions get separate nodes
with byte-offset IDs; their calls and branches belong to those nodes. Editing
earlier source can change these IDs. Passing a function as an argument does not
create a call edge to it. Imported/aliased calls and higher-order dispatch stay
uncertain; Trailmark does not evaluate Plutus scripts or infer callback targets.
Aiken syntax errors produce a warning and can leave an incomplete graph.

## TypeScript

TypeScript resolves direct calls and straightforward receivers assigned with
`new ConcreteClass()`. Interface dispatch through manifests, computed property
names, dependency-injection containers, and other dynamic mechanisms is
best-effort and often stays unresolved.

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
bindings stay uncertain; their names conservatively shadow package functions
throughout the enclosing function. Coderefs, receiver methods, imported aliases,
AUTOLOAD and cross-file names remain uncertain proxies. Typeglob assignment,
subroutine undefinition and `eval` disable local inference throughout the file.
No Perl or generated assembly is executed or analyzed as generated output;
heredoc contents are data. Script execution needs an entrypoint override;
`main` uses the generic rule. Syntax errors warn that the graph may be incomplete.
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

Table/receiver dispatch, callbacks, aliases, metatables, `_ENV` behavior, and
cross-file global/import binding are not resolved. These calls remain uncertain
proxies even when a function elsewhere has the same name. A shadowed `require`
does not create an import. Named `main` functions follow the generic entrypoint
rule; chunk execution and host callbacks require entrypoint overrides. Lua
syntax errors produce a warning and can leave an incomplete graph.

## R

The R frontend detects `.r` and `.R` through case-insensitive extension matching.
It extracts functions assigned with `<-`, `=`, or `->`, nested closures, anonymous
functions (including shorthand syntax), defaults/variadics, branches, explicit
calls/native-pipe call stages, and literal `library`, `require` and `source`
dependencies. `file:<script>` owns top-level execution. Anonymous and repeated
names gain byte-offset suffixes; nested functions retain their enclosing owner.

Unique unreassigned lexical functions resolve as `inferred`. Parameters,
assignments and loop variables conservatively shadow names throughout their
function environment; top-level calls also respect declaration order. Namespace
and object dispatch, aliases, S3/S4 methods, callbacks, cross-file bindings and
nonstandard evaluation stay uncertain. Superassignment, dynamic assignment,
source loading and environment evaluation disable inference throughout the file.
A dynamic `character.only=TRUE` package argument is not a literal dependency.
Promises and runtime environments are not evaluated. Script execution needs an
entrypoint override; `main` follows the generic rule. Syntax errors produce an
incomplete-graph warning.

## SQL

SQL support is PostgreSQL-oriented. It extracts schemas, tables, views,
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
bodies with byte-offset IDs. Repeated declarations also gain offset suffixes.
Unique lexical function names resolve case-insensitively as `inferred`, respecting
script declaration order. Scoped names, receiver/static method dispatch, aliases,
call operators and callbacks remain uncertain proxies. Alias/function-provider
mutation, imports, dot-sourcing and expression evaluation disable local inference
throughout the file. Dynamic scoping, module exports and session state are not
evaluated, and manifests (`.psd1`) are not auto-detected. Script execution and host
callbacks need entrypoint overrides; exact lowercase `main` uses the generic
rule. Syntax errors warn that the graph may be incomplete.

## C call extraction

In C input with no unresolved preprocessing directives, a visible typedef can
disambiguate a parenthesized cast from an indirect call. GCC diagnostic pragmas
can remain in a preprocessed translation unit. Calls inside the cast operand
remain in the graph.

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
have byte-offset IDs.

Unique same-container calls and explicit calls through known local modules or
Shared methods resolve case-insensitively as `inferred`. Parameter/local shadows,
overloads, unknown receivers, delegates, aliases, inheritance and cross-file
calls stay uncertain; the compiler's overload/type resolution is not reproduced.
Calls are extracted from explicit invocations and bare call statements; implicit
property access and compiler-generated calls are not modeled.

Explicit Main methods are CLI entrypoints when they belong to a Module or are
Shared, accept no parameters or one String() parameter, and return nothing or
Integer. Instance Main methods are excluded, including lowercase `main`.
Generated application-framework entrypoints require overrides. The packaged
grammar has gaps, including generic method syntax; syntax errors produce an
incomplete-graph warning even for some valid VB.NET programs.

## Schema frontends and FunC/Sway declarations

Tact traits retain their method and receiver declarations as owned nodes.
Contract and trait `with` clauses produce `inherits` edges. Imported trait bodies
and virtual dispatch are not expanded; unresolved inherited calls remain explicit.

Cairo qualified calls resolve to visible local module and impl declarations,
including explicit `super` imports and aliases. Unknown imports, ambiguous
aliases, and generic path heads remain unresolved rather than choosing a
same-name local implementation. Cross-file crate and trait dispatch are not inferred.

Rego retains same-file bare, negated, and indexed rule dependencies as
`references` from the owning clause to the rule aggregate. These policy
dependencies can be traversed with clause dispatch edges; they do not claim
runtime function calls. Parameters, `some` bindings, and local assignments block
same-name rule binding. Recovery files retain diagnostics without guessing these
bindings. Cross-file policy data resolution and OPA evaluation are not performed.

Proto retains nested messages/enums, map fields and oneof members; IDs include
lexical owners, and public imports retain the actual filename. GraphQL honors
explicit schema root mappings and SDL extension fields in single-file and
directory parses. List/non-null wrappers remain recursive TypeRefs so named
leaf types retain dependency edges. GraphQL `implements` clauses retain interface
relationships for object types, interfaces, and SDL extensions.
Thrift IDs use source-file identity instead
of the first target-language namespace; namespaces remain metadata. Container
arguments and declared throws are represented as type references.
Thrift service `extends` clauses retain `inherits` edges to local services and
services qualified by an included file, with the base reference's source span.

FunC dot/tilde method variants retain specialized declarations and bare fallback
semantics. Function-valued parameters and locals block unrelated same-name
binding. Getters use `method_id` metadata and `run_ticktock` is a reserved
entrypoint; a `get_` prefix alone no longer makes a private function callable.
Sway ABI entrypoints use declaration metadata, including implemented methods;
generic impl methods retain their own type containers. Implemented ABI signatures
are retained with a `#declaration` suffix alongside concrete method bodies.

See [Parser coverage and declaration identity](parser-coverage.md) for callable
ownership, conservative binding, schema identity changes and pinned grammar limits.

## Dafny

Dafny uses Dafny 4 function syntax. Modules, classes, traits, datatypes, fields,
functions, methods and lemmas retain declaration roles. Contracts and proof statements
produce references; ghost declarations and lemma uses do not create computational calls.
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
compiler-specific options are not interpreted. Refinement/inheritance edges, constructor
calls from `new`, receiver-dependent discriminators and export-set lookup remain incomplete.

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
keep their declaration roles. Explicit Require and Import statements bound cross-file
visibility. Export propagates short-name openings without inventing qualified module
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
Parameters retain source order
and types. Scope imports, nested comments and local binders are handled structurally.
Use export propagates inspected members; use import opens them only locally. The grammar
accepts implicit file modules, array indexing and updates, labels, `raise`, `by`/`so`,
metas, record literals, mutual `let rec ... with` groups and trailing semicolons.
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
including within embedded restrictions. Bodies retain their own dependencies;
substitution is not performed. Bare nullary functions retain references, while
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
