# Parser coverage and declaration identity

Trailmark graphs describe extracted declarations and call sites. File counts
measure inspected source files. They do not establish complete language coverage,
execution, dataflow, exploitability, or dead code. Check `parse_diagnostics()`
when interpreting results; `strict=True` and CLI `--strict` reject incomplete
syntax analysis. Empty and comment-only files remain valid inputs, including
PowerShell and GraphQL inputs whose pinned grammar reports an empty-root error.

When a parser retries a file after a syntax error, `call_sites()` retains
the file's `source_parse_errors` gap even if the retry succeeds. This includes
Swift and C# retries, C macro recovery, and conditional compilation in C++ and
Objective-C. The recovered call can still have a target. Check the file
diagnostics for the original error locations.

Lean can recover a trailing unindented IO definition when a grammar error
separates the header from an intact final `do` block. Recovery requires a
definition token, a clean reparse and matching body byte ranges. In a file
with named namespaces, a separate retry accepts a final public IO definition
after the last matching `end`. The scope names must balance and the two
commands must reparse cleanly. Ambiguous scopes and quotations can prevent
recovery. Both retries retain the original diagnostics.

Swift can retry a simple `if await object.member == value` or `!=`
comparison when a syntax error hides later declarations. The retry masks
only the keyword and must parse the entire file cleanly. Swift also gives
closures in computed properties their own positions, so URL callbacks
can own calls in a view body.

## Verification clauses

The [annotation API](python-api.md#source-contracts) records explicit source
syntax. The following table gives the suffix of each `parser:` source.
Parsing runs no verifier and establishes no proof result.

| Source | Coverage |
| --- | --- |
| `dafny` | Function, method, and iterator contracts, frames, termination, subset and newtype predicates, loop clauses, assertions and assumptions |
| `fstar` | Computation contracts and decreases, direct argument and result refinements, refined types and fields, assertions, body assumptions, named assumptions and assumed signatures |
| `whyml` | Named preconditions and postconditions, pattern alternatives, exception lists, frames and aliases, termination, type and loop invariants, assertions, checks and assumptions |
| `verus` | Function and signature contracts, recommendations, termination, invariant frames, unwind conditions, type invariants, loop clauses and proof expressions |
| `move` | Named function specs, abort and success conditions, frame and termination clauses, module, type and loop invariants, assertions and assumptions |
| `kani` | `requires`, `ensures`, `modifies`, `panics_if`, `panics_only_if`, `loop_invariant`, `loop_modifies`, `loop_decreases`, and calls to `assume`, `assert` and `check` |
| `hax` | `hax_lib` contracts, `ensures_ref`, `decreases`, `refinement_type`, field `refine`, loop macros, `assert!`, `assert_prop!` and `assume!` |
| `hacspec_rust` | Verification boundaries such as `hacspec_unsafe(outside)` and the `assert_bytes_eq!`, `assert_secret_array_eq!` and `assert_secret_seq_eq!` macros |
| `prusti` | `prusti_contracts` requirements, guarantees, invariants, `terminates`, expiry pledges, trust markers, body invariants and variants, assertions and assumptions |
| `creusot` | `creusot_std` and `creusot_contracts` contracts, `maintains`, variants, loop invariants, local `Invariant` implementations, trust markers and `proof_assert!` |
| `anodized` | One clause per top-level `requires`, `ensures`, `maintains` or `decreases` field of `spec`. The enclosing span includes `captures` bindings |
| `hacspec_python` | Python speclib `contract` return annotations, `@contract3` decorators, and direct `refine` and `refine_t` predicates |

Rust resolution uses qualified paths and visible imports, including aliases,
groups and supported preludes. It follows `self::`, `super::` and `crate::` to
imports in the same file and across unambiguous, inspected `mod` declarations.
A standalone file uses its outer scope as the crate root. For example, a
Kani alias imported with `use super::gate` can still identify a precondition
after the function moves from an inline module to a separate file. The
annotation keeps the spelling and location in the new file. See the
[Rust module lookup limits](call-resolution.md#rust-limits).
Raw identifiers such as `r#kani` and `kani` introduce the same binding.
`#[hax_lib::attributes]` supplies context for bare Hax attributes inside the
marked item. `cfg_attr` predicates stay with
the guarded clauses. Trailmark leaves configuration, expansion and dependency
resolution to the Rust toolchain. Conditional imports of a verification
call or macro can supply candidates. A bare `check(x)` needs evidence of
a framework import. Ordinary assertion macros outside an identified
framework or Kani proof harness supply no verification evidence.
When matching a Kani call or a Verus proof reference, Trailmark checks
which local bindings are visible at the call. A loop variable can hide
a function in the loop body while leaving it visible after the loop.

The [`kani::contracts` module](https://model-checking.github.io/kani/crates/doc/kani/contracts/index.html)
re-exports `requires`, `ensures`, `modifies` and `proof_for_contract`.
[Kani 0.69](https://github.com/model-checking/kani/releases/tag/kani-0.69.0)
also exposes `panics_if` and `panics_only_if` there. Trailmark follows these
paths and their aliases without checking the installed Kani version.
For example, `use kani::contracts::requires as gate;` makes `#[gate(x > 0)]`
a precondition. Importing `kani::contracts::*` alone does not identify
`assume`, `assert`, `check` or loop attributes as Kani operations.

Creusot treats a [trusted proof assertion](https://github.com/creusot-rs/creusot/blob/1037e9c62cc1de57d4c3d8011b4b1591f606b390/creusot-std/src/macros.rs#L367-L368)
as an assumption. Trailmark records `#[trusted] proof_assert!(p)` accordingly.

Python resolution recognizes `speclib`, `lib.speclib` and `hacspec.speclib`,
including aliases and a single direct wildcard import. A direct assignment
to `speclib.contract3` replaces that member for later lookups through module
aliases. A decorator saved before the assignment keeps its original binding.
When a conditional assignment leaves the decorator or its module uncertain,
Trailmark records the possible predicates as candidates.
Predicates keep their individual argument spans. Named module-level refinements get
`#specification` owners. Unresolved refinements stay on the module as
candidates. A decorator retains its definition-time call.
Annotation calls follow the usual Python evaluation diagnostic below.
Dynamic receivers, expanded argument lists and unrelated imports supply
no confirmed clauses. Query `contract_candidate` for unresolved forms.

## Callable ownership and binding

When the analysis root contains `__init__.py`, Python treats that root as a
package for relative imports. It keeps the same root-relative node IDs.
For example, `from . import sessions` can lead to the inspected sibling
`sessions.py`. An absolute import such as `import json` does not select a
same-named sibling on that basis.

Python nested `def` and `async def` declarations have owner-qualified IDs such as
`file:factory.hidden`. Their calls, branches and exceptions belong to the nested
function. Nested callable bodies are also reachable through conservative `calls`
edges from their nearest callable owner, with uncertain confidence and `deferred`
metadata. This applies across frontends, including callbacks and methods of local
or anonymous classes. These edges retain possible execution paths; they do not
prove that creating or registering a callable invokes it. Python lambda calls stay
with the enclosing function; initialization traversal defers their bodies.
Local classes retain separate method owners. Python methods under class-level
`if`, `elif` and `else` keep their class owner. Trailmark records each branch
without deciding which one runs. Variadic
parameters retain names and annotations; `self` and `cls` are omitted only as
actual method receivers, and retained in free functions and static methods.
Callable-reference discovery respects parameter shadowing, including annotated
`*args` and `**kwargs`, without treating annotation names as local bindings.

Python module nodes own calls in top-level statements and explicit top-level
decorator calls. Calls in function and method bodies keep their callable owner.
Defaults, including keyword-only and lambda defaults, and class-body expressions
execute in the containing module or callable. Their calls retain source locations
and `python_execution="definition_time"` provenance; ordinary function and method
bodies remain deferred. Eager expressions bind before the new parameters exist.
Explicitly postponed annotations never become calls. Other annotation calls produce
a coverage diagnostic because target Python version and annotation evaluation policy
are not configured; Trailmark does not assume eager or deferred annotation execution.

For JavaScript, TypeScript and TSX, an explicit relative default import can
identify a locally exported function, arrow or class. The export must supply
one stable declaration. Computed defaults, property lookup on a factory
result and local shadowing can leave a proxy.

JavaScript and TypeScript retain nested functions, arrows, anonymous callbacks,
class-field arrows, object methods, CommonJS handler assignments, and anonymous
default exports. Anonymous IDs contain source positions. Moving a declaration
can change its ID. Registration and acquisition of a callable do not establish
its execution; the uncertain `deferred` edges express that distinction. Object
methods use binding-qualified IDs such as `file:api.init` and `file:admin.get`.
Concise bodies include their root call or conditional. TypeScript
uses the TSX grammar for `.tsx`; interface methods retain signature metadata.
Unknown receiver writes and conditional writes invalidate concrete-constructor
inference; expired block-local declarations do not affect an outer receiver.

Named generator declarations, including `async function*`, resolve direct calls
to their lexical owner in JavaScript, TypeScript, and TSX. A same-name outer
function does not override that binding, including for calls before the declaration.

Lexical callable parameters and locals prevent binding to unrelated same-name
functions. Such calls remain uncertain proxies with `binding_blocked` metadata,
including after directory linking. This guard does not infer callback values or
reproduce a compiler's full alias, overload, or control-flow analysis. Scope
indexes preserve language declaration order: Rust, Go and Kotlin initializers can
call the previous same-name binding. Python function names bind in their enclosing
scope; methods in module-level and function-local classes do not shadow module
functions or leak their names into an enclosing function. Java variables and parameters
occupy a separate namespace and do not block method calls.

Python assignment-expression (`:=`) targets also block unrelated function names,
including calls before the assignment and captures in nested functions. Defaults
bind these targets in the enclosing scope, rather than the function being defined.

Rust and Verus retain each same-name module function, including alternatives
under `#[cfg]`. Later definitions receive byte-offset suffixes. Each body owns
its calls. Without a selected configuration, competing definitions leave an
ambiguous call unresolved.

Rust and Verus preserve repeated same-name impl methods with source-offset
suffixes instead of combining their bodies. Ambiguous trait and concrete generic
impl dispatch remains unresolved. Declaration-owned `unsafe(no_mangle)` and
`unsafe(export_name = "symbol")` attributes expose Rust 2024 entrypoints.
Literal macro declaration templates retain source dependencies as uncertain
references, separate from runtime calls; their names do not enter runtime type lookup.

Rust closures inside functions and methods have their own
`$lambda@line_column` nodes. Each closure owns its parameters, calls and
branches, including when its body is a single expression.

Go retains grouped, variadic, function-typed and unnamed parameters. Unnamed
slots use `$argN`; variadic types retain `...`. Explicit single-type generic
calls are distinguished from locally declared generic type conversions.
Unqualified directory call inference stays within the source directory.
A call on the declared value or pointer receiver can reach a unique method
of its type in the same package and directory. Receiver shadowing, promoted
methods and chained fields prevent this inference.

Go gives direct callback arguments to selector calls such as
`mux.HandleFunc("/", func(...) { ... })` their own `$lambda@line_column` nodes.
The same rule covers a function literal returned as the sole result of a
`return` statement, passed directly to `append`, assigned to a variable or
stored in a composite literal such as `cobra.Command{Run: func(...) { ... }}`.
These nodes own their calls and branches, including calls on a captured
method receiver unless a local binding shadows it.

In `fs = append(fs, func() { work() })`, the creator owns the `append` call
and the closure owns `work()`. An uncertain `deferred` edge connects the
creator to the closure. Failure traces stop at this edge with
`unknown_execution`. Trailmark does not infer when a stored function runs
or which loop variable values it observes. In
`append(values, func() int { return read() }())`, the literal runs immediately
and the enclosing function owns `read()`. Calls inside other unmodeled
function literals also stay with the enclosing function.

PHP namespace owners appear in declaration IDs, including semicolon namespaces;
namespace separators become dots. Closures and arrows own their calls and body
metadata. First-class `(...)` acquisition and PHP 8.6 partial application create
callables without calling their targets; fixed argument expressions are evaluated
eagerly and keep their own calls. Partial references use `form="partial_application"`.
PHP 8.5 pipe stages and syntactically explicit inline invocations add located calls
to first-class callables, partials and inline closures. Dynamic pipe targets retain
uncertain, unresolved call sites; variable-held callable propagation is not modeled.
Argument unpacking still calls its target. Nullsafe and scoped calls retain sites.
Across files, PHP resolves literal class and function names through the
current namespace and explicit imports, including grouped imports and
`use function` aliases. Lookup is case-insensitive. Only unqualified,
unimported functions can fall back to a global name. The parser uses the
same naming rules for callable references. When a declaration and a namespace
would share an ID, the namespace gains a `#namespace` suffix.

A literal `Config::create()` can reach a unique visible static method.
`self` uses the declaring class body. `parent` can follow a unique inspected
direct base. Instance methods require an available instance and compatible
class scope. Duplicate declarations, inaccessible methods, arbitrary value
receivers and late-static dispatch can leave unresolved calls.
Mixed PHP/HTML `.phtml` files have a synthetic `<template>` function; executable
top-level `.php` statements have a synthetic `<script>` function. These bodies
own direct calls, including database calls, while nested functions and classes
retain their own calls. Their presence does not establish a public entrypoint.
Valid `TRUE`/`FALSE` class constant identifiers receive a narrow grammar recovery
that preserves source coordinates and diagnostics for unrelated syntax errors.
`include` and `require` variants link to inspected executable bodies when their
paths are absolute or derived from `__DIR__`/`__FILE__` with literal concatenation.
Dynamic paths and paths dependent on runtime include-path search stay unresolved.

Perl qualified subroutine names determine symbol ownership while body/default
lookup retains the lexical package. Signature defaults retain calls and nested
anonymous subroutines. Bareword statements are calls only when a preceding
subroutine declaration establishes their classification.

Lua assignments to lexical locals never create global candidates. A custom or
reassigned `_ENV` blocks free-name global inference and unproven `require`
imports, while explicit lexical bindings remain available. Module-local tables
with explicit dot or colon method definitions can resolve their own member calls
with inferred confidence. Reassigned, aliased, conditionally defined, dynamically
written or escaped tables remain conservative; this is not general table or
metatable dataflow analysis. R local assignments
respect source order; statically qualified base environment mutators invalidate
inference. Known unshadowed base quoting constructors are opaque to execution
walking. Arbitrary R nonstandard evaluation remains outside this model.

## Schema and security-language frontends

Proto nested declarations use owner-qualified IDs and retain map/oneof fields.
GraphQL schema mappings determine operation roots; extensions retain fields and
recursive list/non-null wrappers retain named type relationships. Thrift uses
source-file IDs, preserves target namespaces as metadata, and retains recursive
container types and declared exceptions. These schema graphs contain no runtime
call edges.
Custom scalars and unions are type nodes. Fields link to these declarations
through `type_uses`. Union definitions and extensions link each member to a
unique inspected object type at its source location. Ambiguous, missing or
non-object members stay unlinked.
The GraphQL frontend accepts `.graphqls` and preserves source offsets when
recovering valid quoted-string escapes rejected by the packaged grammar.

SQL retains overloads and separate relation/routine namespaces. Colliding routine
IDs gain source-position suffixes. Relation matching folds unquoted PostgreSQL
identifiers to lowercase and preserves quoted case. Recovered procedure bodies
exclude comments, strings and later statements. SQL dependencies are
`corresponds_to` edges, not runtime calls; search paths are not evaluated. Replacing
a routine overload removes its previous body dependencies and containment edge.

For SQL and PL/pgSQL functions and procedures, Trailmark infers relation
dependencies from a single plain `AS '…'` literal on either side of the
`LANGUAGE` clause. It decodes doubled apostrophes before scanning the body
and skips nested strings and comments. This inference excludes dynamic SQL,
escape strings and bodies split across adjacent literals. When the grammar
already identifies relations, those edges retain their source locations.

The routine scanner looks through `ONLY` and recognizes `USING` sources in
`MERGE` and `DELETE`. It follows comma-separated sources in the `FROM` clause
of `SELECT` and `UPDATE` and the `USING` clause of `DELETE`. Commas in
expressions and function arguments do not introduce tables. Neither do
row locks, cursor positions, `DO UPDATE` actions, `IS DISTINCT FROM` operands
or `SET work_mem FROM CURRENT` options.

A common table expression (CTE) can shadow an unqualified read.
Each source follows the CTE scope of its own query, including in views
and materialized views. In `WITH t AS (SELECT * FROM t) SELECT * FROM t`,
only the inner read names the table. `WITH RECURSIVE` makes the CTE visible
in its own definition. Schema-qualified reads and write targets still name
relations. This check covers ordinary CTE lists and nested queries. It does
not follow `SEARCH` or `CYCLE` clauses to later CTEs.

SQL can recover grouped joins when a clean reparse covers a truncated view.
The original diagnostics remain. Relation targets of `INSERT` and `DELETE`
can produce dependencies. PL/pgSQL `SELECT INTO` variables and expression
operands such as `EXTRACT(YEAR FROM stamp)` do not name tables.

Cairo module, trait, impl, struct and enum IDs retain their owners. A bundled
Cairo grammar retains generic impl declarations, including anonymous `+Trait<T>`
and named `impl Bound: Trait<T>` parameters, with concrete method owners and sites.
The grammar accepts `pub` and `pub(crate)` declarations and fields, and enum
variants without payloads. An explicit `crate::module::function` path or
imported module alias can identify a unique public sibling function. A
selected `lib.cairo` must declare that file module. Competing aliases,
private functions and unrelated trait methods cannot supply that target.
Impl namespaces are explicit containment nodes. Concrete methods of contract `abi(embed_v0)`
implementations are exposed entrypoints; private helpers remain private. The
literal `self` receiver can link to a unique inspected method in the same lexical
module when self types, impl parameter signatures, receiver modes and positional
argument counts agree. Competing or generic methods, unknown signatures and impl
type aliases remain uncertain; arbitrary receiver types are not inferred. The
pinned Cairo grammar rejects common `assert!(...)` macro statements. They produce
syntax diagnostics and cause strict parsing to fail even for compiler-valid input.

When component syntax hides later Cairo declarations, Trailmark can mask
simple single-line `component!` declarations and impl aliases together
with their attached attributes. The retry accepts syntax errors only
inside delimited function bodies. It retains byte positions and the
original diagnostics. It does not expand components or import methods
from aliases.

Aiken can retry a validator file after masking comment tokens. The retry
must parse the entire file cleanly. The original warnings and offsets remain.
Legacy anonymous validators use `<validator>@` followed by their byte offset.

Aiken parameter labels do not replace local binding names. Unapplied captures
such as `helper(_, 1)` do not imply immediate execution; pipeline application
retains its helper call. The pinned grammar does not fully support property
tests, benchmarks, destructured arguments, or soft casts. These constructs can
produce diagnostics and incomplete declarations/calls.

Zig identifier matching handles quoted names and whitespace around dots. Unnamed
extern slots use `$argN`; `...` and a `variadic` attribute preserve variadic
signatures. The pinned grammar rejects some current destructuring and labeled
switch syntax. Calls from a body with syntax recovery remain unresolved, and
strict mode rejects its diagnostics. A complete Zig version range is not claimed.

Miden `exec`, `call`, and `syscall` edges carry opcode metadata. `procref` acquires
a procedure hash and contributes no execution call. A bare `syscall.inspect`
addresses the kernel export `::$kernel::inspect`. Trailmark keeps that target
as an unresolved proxy even if a local procedure has the same name. A filename
alone cannot establish which kernel the VM uses. Qualified library targets
retain their paths as unresolved proxies when unavailable. `begin` program
blocks and `pub proc` declarations are entrypoints. The parser accepts
`mod` declarations, procedure visibility, typed pointers such as `ptr<T>`
and trailing parameter commas. A `mod.masm` can link to a unique selected
child file. A qualified `exec` or `call` can follow a unique `use` through
public modules in that same package to a public procedure. A bare invocation
cannot reach a private procedure in another file. Missing module roots and
conflicting paths can leave proxies. Some branch forms remain unsupported.

Miden signatures preserve named parameters, nested pointers and multiple
results. Signatures, simple aliases and struct fields link to unique types
declared in the same file. Each owner has one `type_uses` edge per referenced
declaration. Aliases link directly to their targets. A procedure that uses an
alias links to the alias itself. Result labels and built-in names do not
create type edges. The bundled grammar can report diagnostics on arrays,
qualified types and pointers in aliases or fields.

On a typed procedure, `@locals(N)` sets `masm_num_locals` independently of the
parameter list. Procedures without a signature retain the synthetic
`num_locals` parameter. Trailmark does not infer stack arguments at call sites.

Bash command effects use statically decoded words without shell evaluation.
An unconditional nested function definition can bind later calls in the same
body; it does not establish a script-wide binding. Alias changes after an
enclosing function was parsed do not rewrite its command sites. Earlier alias
barriers, conditional definitions, duplicate names and runtime mutations remain
conservative.
Quoted/escaped mutation builtins invalidate inference. Reserved `time` preserves
the timed call. Named `coproc` compound bodies retain enclosing function spans
and command ownership. Bash 5.3 `${ command; }` and `${| command; }` substitutions
remain grammar limitations and can produce diagnostics.

FunC can recover wildcard catches such as `catch (_)`, `catch (_, code)`,
`catch (arg, _)` and `catch (_, _)`. A bare `catch _` needs a space or tab
on each side of the underscore. Recovery requires simple catch operands
throughout the file and a clean second parse. Comments inside a header,
nested patterns or unrelated syntax errors can leave the original diagnostics.
This check does not validate every catch pattern accepted by the grammar.

FunC treats `op::item` as one name. A local declaration wins, followed by
a unique exact match in another inspected file. An unqualified suffix cannot
supply that match. FunC specialized dot/tilde declarations, bare fallbacks
and callable shadowing are retained. `method_id` identifies getters; `get_` alone does not. Sway ABI exposure
uses declaration metadata; generic impl methods retain their owners, and an
implemented ABI signature remains available with a `#declaration` suffix.
Sway records top-level `use` paths, including grouped and absolute imports.
A unique same-file inherent method can match `Type::method`, `Self::method`
or `self.field.method` when the declared struct, receiver form and arity
agree. Trait dispatch, specialized impls and competing declarations can
leave proxies.

PowerShell recognizes known built-in mutator aliases and module-qualified mutators
when suppressing stale binding inference. Function header defaults and param-block
defaults retain calls; default scriptblocks have separate bodies and signatures.
Arbitrary aliases and session state still require runtime information.

VB.NET accessor units retain property index parameters, getter types and Shared
context. Fields and property parameters shadow type/method names case-insensitively.
Array ranks on parameter names are retained, including `Main(args() As String)`.
VB.NET uses a bundled grammar with source-preserving corrections for class heritage,
generic argument parentheses, local array bounds, static primitive-type receivers,
`Using ... As New`, interpolated apostrophes and identifiers beginning with `Rem`.
Blank lines and comments can precede or separate `Option` and `Imports` statements.
File headers can contain nested `#Region` blocks of comments and blank lines.
The grammar checks their closing directives. It does not skip code inside a region.
Imports keep their original source spans. Options must still precede imports, and
imports must precede declarations.
Construction sites retain their complete spans and resolve only to a unique inspected
type and constructor; overloaded or unknown targets remain proxies. Heritage clauses
retain located `inherits` or `implements` relationships. Compiler binding and overload
selection remain outside this frontend.

Julia destructured arguments bind their lexical leaf names without flattening the
signature. Quoted syntax is data; only interpolation at the current quote level
contributes calls. Long and short callable-struct methods have receiver metadata
and separate bodies; callable-object dispatch remains uncertain. Macro expansion
and grammar recovery can still leave graphs incomplete. Skipped Julia macros emit
`unsupported_syntax` diagnostics and fail strict parsing.
Standard unqualified Julia `@inbounds` wrappers retain explicit calls in their
source bodies. An unshadowed `@static if` retains declarations from both
branches without choosing a branch. Long and short `(@main)(args)` methods
own their bodies. The newer short form `@main(args) = …` also works.
Use parentheses around `@main` in long definitions because the grammar
reports a syntax error for `function @main(args)`. Inspected macro
redefinitions, uncertain imports, dynamic loading, bare modules and syntax
recovery can keep these macros opaque. Callback values remain uncertain.
Trailmark does not infer array dispatch or expand macros.

C tag and callable namespaces retain both declarations when names coincide.
Indirect pointer calls remain uncertain. C++ anonymous namespace functions are
excluded from cross-file free-function
fallback. Static functions follow the header and include visibility rules below. Header
export annotations currently need to be repeated on extracted definitions; matching
prototype attributes through preprocessing/includes is not implemented.
C functions returning function pointers retain their own parameters, so callback
parameters still shadow same-named globals through nested declarators.

C can recover a balanced physical function body around bare block macros, including
a comment between the macro and brace, while
preserving byte offsets and the original syntax diagnostics. Recovered functions
carry `parse_incomplete` and `syntax_recovered` attributes; their calls remain
uncertain. This is source-span recovery, not preprocessing or a model of nonlocal
control flow. Conditional preprocessor groups are allowed when every branch
boundary preserves brace depth and the group closes inside the body. Brace-changing
conditionals and unbalanced bodies are not recovered as one configuration.
During recovery, literal `#if 0` and `#elif 0` arms are masked while preserving
byte offsets and line breaks. Nested branches remain disabled until their enclosing
disabled arm ends; other conditions, including C23 `#elifdef` and `#elifndef` arms,
remain potentially active. A provisional parse
can expose a function hidden by disabled prose, but masks are committed only inside
independently verified function spans.
Directives may follow leading whitespace or comments at the start of a line.
Directive classification removes line splices and comments; an
expression such as `0 /* comment */ + 1` remains potentially active.
Line-spliced comments and literals with LF or CRLF cannot contribute braces or
calls to a recovered body. Comments, spliced literals, and nonconditional directives
that the grammar misreads use opaque placeholders in that verified view; the original
byte offsets, CR/LF bytes, and diagnostics remain intact.
Unterminated block comments keep their trailing bytes opaque and remain diagnosed.
Line splices in block-macro names and adjacent comments are recognized even when
the grammar reports no syntax error; those recovered calls remain uncertain.
Standalone line splices between tokens are omitted before span verification.
Native `__try` and `__finally` blocks retain their syntax and call confidence.
Recovery verifies each function independently, so a failed candidate does not
cancel other verified spans. Unrelated remaining syntax errors remain diagnosed.

When conditional braces hide an entire C function, a separate fallback selects
at most 64 syntactic source profiles, preserving original byte offsets and line
breaks. It retains valid function shells and distinct call sites from those views.
Recovered declarations carry `conditional_source`; their uncertain edges retain
`conditional_profiles`. Repeated `defined(NAME)` predicates share one assumption.
These profiles do not expand macros or establish build feasibility. Original
diagnostics remain, and incomplete enumeration adds a coverage diagnostic. Calls
outside the visited profiles remain unknown.

C and C++ retain located `references` edges for literal function values in
initializers, assignments, and callback arguments. Lexical variables and callback
parameters block unrelated function names. Cross-file references follow the existing
linkage and header-visibility rules, including their uncertainty. Mutable callback
storage does not establish eventual invocation. Trimming consumers must explicitly
include `references` dependencies; default call reachability does not follow them.

Python literal Pyramid `include()` strings add reference evidence only when lexical
imports and assignments establish a `pyramid.config.Configurator` receiver, or an
already included configuration callable receives that registrar as its first
parameter. Absolute names and relative names under the default package can resolve
to inspected `includeme` functions. Custom constructor packages, method replacement,
shadowed constructors, and arbitrary methods named `include` are not guessed.
References preserve configuration activation and invocation uncertainty. See the
[Pyramid include contract](https://docs.pylonsproject.org/projects/pyramid/en/latest/api/config.html#pyramid.config.Configurator.include).

Single-identifier declaration macros can recover a concrete function signature
from unambiguous definitions in the file or literal quoted headers. Simple token
pasting and object-like wrapper aliases are supported; lookup and expansion are
bounded. Expansion text is capped at 16,384 characters. Line splices join macro
tokens before declaration expansion, including
with LF or CRLF, while locations retain their original physical lines.
Whitespace and trailing comments on `#undef` invalidate earlier macro definitions.
Extra tokens after its macro name also invalidate the definition conservatively.
The recorded spelling of UTF-8 macro names is preserved by `#undef`.
Declaration lookup follows at most 16 include edges and visits at most 128 files,
including the entry source.
Quoted includes must resolve inside the analyzed directory (or the source
file's parent for single-file parsing), including through symlinks. Header trees
and directive indexes are cached only for the current directory operation. The concrete
symbol becomes the callable ID, with `macro_wrapper`, `source_alias`, and
`expansion_alias` attributes preserving its source spelling. Conditional,
redefined, recursive, variadic, or stringifying wrappers can remain symbolic
`WRAPPER(name)` declarations with diagnostics. Calls keep their normal confidence
and are marked `macro_signature_unresolved`. An unexpanded macro cannot establish
injected parameters that shadow a global function; strict analyses should filter
on that attribute. Their calls can still link to real declarations.
Untyped `WRAPPER(name) { ... }` definitions retain that wrapper identity even if
the header is unavailable; argument-only names are not exposed as global aliases.
Unavailable macro definitions cannot establish compiled names. Repeated unknown
declarations retain separate source-position IDs and body ownership.
Ordinary C functions with `void`, primitive types, or object-like parameter-list
macros keep their function names, including with unknown leading specifiers.
Known declaration wrappers take precedence over type-like arguments such as `void`;
aliases still expand, while ambiguous wrapper definitions remain symbolic.
Unambiguous parameter-list macros expand into parameters; conditional definitions
leave parameters unresolved without changing the function's identity.

C callback inference is limited to file-local `static const` objects with direct
designated function initializers. It binds by object and field, records
`callback_table` / `callback_field`, and uses inferred confidence. Mutable or
conditional tables, positional initializers, unknown pointers, and shadowed
receivers remain uncertain. This does not select build configurations or infer
general callback dataflow. Recovered bodies do not infer callback-table targets.
Unresolved wrapper signatures retain normal callback-table inference, with the
same possible injected-parameter limitation. Other parse errors mark the function
`parse_incomplete` but affect confidence only at calls within an ERROR subtree or
with broken descendants. Those calls carry `syntax_error_context`; unrelated
calls and callback-table sites keep their normal binding confidence. Calls on a
callback's return value remain separate indirect sites.

C++ namespaces qualify declaration IDs, including file-local `$anonymous` owners.
Lambdas and local classes own their bodies. Lambda capture initializers stay with
the enclosing function. The C++ frontend skips calls and callback references
in unevaluated operands of `sizeof`, `decltype`, the `noexcept` operator and
simple or compound requirements. A GNU statement expression in these operands
contributes no branches or failure events. A `noexcept` function still executes
its body.
An unevaluated lambda expression creates no deferred call, but its body retains
its own calls because `decltype` can expose the closure type. This rule does
not resolve `typeid` based on dynamic types or change C variable-length arrays.

C# namespaces also qualify type IDs; local functions and
lambdas have separate owners. Anonymous `delegate` bodies retain their calls, and
curried C# and Dart lambdas assign each call to the innermost callable. Generic and
conditional-access calls are retained.

C# classes and structs use `implements` for every inspected interface in
the base list, including the first. For example, given `interface Marker {}`,
`class Item : Marker {}` implements `Marker`. Changing the declaration to
`class Marker {}` changes that edge to `inherits`. An interface uses
`inherits` for each explicit base interface. These edges have `inferred`
confidence. Trailmark adds no implicit edge to `object`.

Lookup considers enclosing types, namespaces, generic arity, `global::`,
namespace imports and simple `using` aliases. A directory parse can see
`global using` directives in other files. Each partial declaration resolves
its bases in its own scope. References to a partial type can reach its
declarations in several files. Trailmark does not read referenced assemblies
or compute generic substitutions.

Erlang can resolve `?MODULE:name(args)` when a preceding module attribute
identifies one module and the exact function and arity are exported
unconditionally. A literal `export_all` compiler option can provide this
evidence for unguarded definitions. Those functions also carry
`erlang_export_all=true` unless exported explicitly. Macro overrides,
uncertain arity and dynamic names can prevent resolution.

Java parameters retain array rank, including brackets after the parameter
name. Varargs add one array dimension. The parser records each implemented
or extended interface and uses the base name for a generic superclass.
Java lambdas and local/anonymous classes own deferred bodies. Explicit construction
and constructor chaining have located edges; unknown or overloaded constructors
remain proxies. Anonymous Java subclasses record source-located base type relationships
and resolve bare helper calls through an inspected class chain with inferred confidence.
Nearest overrides retain their signature; multiple inherited overloads, private methods,
unknown bases and cycles remain uncertain. Anonymous interface bases use `implements`;
uninspected bases retain `type_uses` rather than guessing a class or interface kind.
When inherited lookup finds no supported target, calls retain a resolved enclosing
method. That fallback is inferred for a complete inspected class chain without
interfaces and uncertain for unknown bases or interface dispatch. Known interface
declarations, inaccessible declarations and cycles block the fallback. Ambiguous
inherited overloads remain proxies. Interface default-method dispatch is not resolved.
Servlet entrypoints require servlet ancestry, an instance method,
a void return and request/response parameters. Unrecognized framework
intermediates such as `FrameworkServlet` do not establish servlet ancestry.

[Java and Kotlin type calls](call-resolution.md#java-and-kotlin-type-calls)
can also reach methods across files by package or explicit import.
Named Java subclasses can resolve [bare inherited calls](call-resolution.md#java-inherited-methods)
through an inspected superclass chain. Moving a superclass to another file
in the same package preserves the call’s declaring owner and confidence.

Swift extensions retain methods and attach to an unambiguous extracted type without
replacing its kind or source location. Local functions and closures own their bodies.
See [Swift call resolution](call-resolution.md#swift-self-and-cleanup).
For selected contextual keywords, ownership modifiers and subscript accessors,
the parser can retry with a same-width source view. A `borrowing get`
retry must restore a getter inside a property. The parser requires a clean
reparse and preserves original positions, source text and diagnostics.
Strict parsing still rejects original syntax errors.
Kotlin recursively extracts nested and companion containers. Both prefer known
lexical methods over same-named free functions and preserve uncertain callable values.
Kotlin reads generic parameters from each declaration's own type parameter list.
For example, `fun List<String>.item()` declares none, while
`fun <T> List<T>.item()` declares `T`. The graph retains declaration-site
variance and upper bounds from both inline constraints and `where` clauses.
Receiver types stay outside the positional parameter list. The graph has no
separate field for an extension receiver type.
Kotlin bare calls can distinguish local overloads with different fixed positional
arities. This requires one matching argument count and fixed signatures throughout
the nearest overload family. Defaults, variadic or extension signatures, named or
spread arguments, trailing lambdas and equal-arity overloads remain conservative;
member families with explicit supertypes, enum or data-class declarations, or
implicit `Any` method names also remain conservative because inherited or generated
candidates are incomplete. Compiler type-based overload resolution is not performed.
For direct constructions, see [Kotlin calls on a new instance](call-resolution.md#kotlin-calls-on-a-new-instance).
Reads of [Kotlin delegated properties](call-resolution.md#kotlin-delegated-properties)
can retain a possible getter as a source reference.
Recursive type and callable extraction in JavaScript, TypeScript, C++, C#, Dart,
Java, Objective-C, PHP,
Python, Kotlin and Swift, and Ruby containers and blocks, is limited to 48 extraction
levels. Deeper declarations
produce an `unsupported_syntax` diagnostic. A final per-file recursion guard keeps
directory analysis running and reports any file it cannot extract. Ruby depth
diagnostics identify block nesting. Extremely deep PHP conditional or parenthesized
expressions can still raise `RecursionError` through `parse_file`; the declaration
limit does not cover every expression form.

Objective-C message sends retain complete selectors, including empty keywords
that distinguish `send::` from `send:`. A unique `self` selector in the
same implementation can link with inferred confidence. A direct class
message such as `[Box read]` can link to `Box.+read` with inferred confidence.
The class name must appear in an earlier declaration or implementation in
the file or a local header directly imported or included with quotes before
the send. An `@class` declaration introduces a name. Trailmark still needs
an inspected method and prefers a unique body over an interface signature.
A local value or parameter named `Box` blocks this lookup. In a C function,
parameters introduced by a same-file macro also hide class names inside
nested blocks. Trailmark recognizes a whole parameter list such as
`#define ARGS id Box` in `int local(ARGS)` and single-argument declaration
wrappers such as `#define MAKE(n) int n(id Box)`. If the wrapper renames
the function, the expanded name owns the calls and captured blocks. The
`macro_wrapper`, `source_alias`, and `expansion_alias` attributes record
both spellings. Header-only definitions and unsupported expansions still
require preprocessing.

In an instance method with an ivar named `Box`, Clang treats `[Box read]`
as a class message in `.m` and an ivar message in `.mm`. Trailmark preserves
this distinction when
it sees the ivar declaration. An inherited selector alone, competing category
implementations and conflicting superclass declarations stay unresolved.

Bare instance-variable receivers can also use inspected object-pointer
declarations or default property backing ivars, including across header and
implementation files. Shadowed receivers, custom or dynamic
property implementations, ambiguous class definitions and unknown types remain
uncertain. Inherited property declarations and unavailable ancestors suppress
default backing-ivar inference; the standard `NSObject` property surface is known.
Receiver inheritance, custom synthesis and runtime dispatch are not inferred. Class
methods use `module:Class.+selector` IDs; instance methods retain
`module:Class.selector`. Blocks have separate source-position owners.

Objective-C accepts balanced standalone `NS_ASSUME_NONNULL_BEGIN` and
`NS_ASSUME_NONNULL_END` annotation regions without losing class declarations or
implementation bodies. It parses the original bytes around the annotation tokens,
preserving physical source locations, and records `objc_nullability_regions` on
the module. Redefined, unmatched, nested or cross-branch annotations stay in the
ordinary recovery path; unrelated syntax diagnostics remain visible.

Objective-C and Objective-C++ record explicit superclass and protocol
relationships with `inferred` confidence. For example,
`@interface Dog : Animal <Greeter>` inherits from `Animal` and implements
`Greeter`. A class named `Greeter` keeps `module:Greeter`, while the protocol
uses `module:@protocol(Greeter)`. Protocols inherit their explicitly listed
base protocols and own their method signatures. Protocol signatures have
`executable=False` and cannot supply delegate entrypoints. An `@optional`
signature has `objc_optional=True`. Categories and extensions can add protocol
conformance. These edges do not imply runtime dispatch.

Lookup uses earlier declarations and quoted `#import` or `#include` paths
through inspected local headers. A prior implementation can supply a
class interface when no explicit interface is available. A forward
`@class` declaration cannot supply a superclass. A forward `@protocol`
declaration needs an inspected definition. Ambiguous definitions,
unselected SDK headers, conditional declarations outside a simple include
guard and unexpanded macros can leave a relationship absent.

Objective-C recovers complete translation-unit `NS_ENUM` and `NS_OPTIONS`
typedefs as enum declarations without losing subsequent interfaces or bodies.
The enum body must parse as C enum syntax. Recovery excludes only the original
typedef byte range from the syntactic view, preserves physical source locations
and retains the original syntax diagnostics. Recovery handles at most 64 typedefs
per file; additional typedefs retain ordinary syntax diagnostics. Inspected macro overrides,
incomplete declarations and function-local typedefs stay in ordinary recovery.

Dart constructors use `module:Class.Class` and `module:Class.Class.named` IDs.
Constructor initializers and arrow bodies retain calls, and deferred local bodies
have separate owners. These syntax edges do not imply runtime dispatch inference.

Circom records `imports` edges for literal includes of selected files.
Call linking follows literal include paths and their transitive closure.
Same-file calls retain certain confidence; cross-file include bindings are
inferred. Ambiguous included template/function names remain unresolved. Main-component
arguments retain nested calls; anonymous-component `_` discard syntax is supported.

Circom 2.2 buses appear as `struct` nodes with `circom_bus` set to true.
For example, `input Point(width()) a, b;` adds a `type_uses` edge from
the owning template to the visible bus `Point` and a call to `width`.
The edge spans the type expression and records `circom_bus_role` (input,
output or intermediate) and `circom_bus_fields` (the declared names).
Each declaration group keeps its own edge. Bus fields can refer to other
buses. Lookup follows the same includes as calls. Missing, ambiguous and
non-bus declarations do not supply a type target. The parser does not
enforce the compiler version, type-check signals or expand arrays.

Move uses the bundled Move grammar pinned to MystenLabs/sui commit
`f3fd7754ebe506e2a8b1cb4e0ddb45be3e5eb6c1`, with small syntax additions recorded in
`NOTICE`. Tests cover Aptos-style inline callbacks and generic application, multiple
explicit module declarations, `acquires`, `for` ranges, compound assignments,
`package fun`, and Sui 2024-style structs. This is fixture coverage,
not a compiler-version compatibility guarantee. Address blocks remain unsupported
and produce diagnostics. Qualified/address/alias targets retain their symbols;
unknown callback values remain uncertain. `let` bindings take effect after their
initializer and respect block scopes. A syntax error affects calls in that error
context, rather than the entire file. Imports retain both dependency metadata and
`imports` edges. Logical module names include the address, such as `0x1::bank`;
unsupported address-block syntax does not synthesize a logical module node.
Move retains `requires` and `ensures` from named specification blocks as
[source contracts](python-api.md#source-contracts) on a unique function in the same module.
Both `spec increment` and `spec increment(a: address)` can name that function.
When a spec repeats the signature, its type parameters, parameters and return
type must match the declaration's tokens. Trailmark ignores comments, spacing
and trailing commas. It does not resolve equivalent types through aliases.
The same lookup applies to `aborts_if`, `aborts_with`, `succeeds_if` and
`modifies`. Named invariants attach to the function, type or module.
Only inline spec blocks supply `assert`, `assume` and `decreases` clauses.
Their enclosing span identifies the inline block. Loop invariants and
termination measures instead carry the span of the surrounding loop.
Module requirements, schemas and ambiguous targets are excluded.
Move excludes calls in inline `spec` blocks from executable bodies. Lambda
calls remain with the enclosing function. Callback values and macro expansion
do not have complete value-flow coverage.

Tact distinguishes static global calls from `self` member calls. Receiver parameters
and optional/map/bounced signature types are retained. An explicit `with`
clause can supply a unique concrete trait method when no local method wins.
Receivers stay on the declaring trait. Native calls use Tact names and keep
the backend name in `tact_native_name`. An `extends` function needs a matching
receiver type and argument count. Explicitly typed values, string literals
and inspected return types can supply the type. Duplicate extensions,
optional receivers and unresolved chains can leave proxies.
An incomplete Tact argument list leaves an uncertain proxy even when a
same-named function exists. Intact calls in the same file can still resolve.

Rego keeps logical rule IDs such as `policy:allow` and separate source-position
clause IDs such as `policy:allow.$clause@file_3_0`. Logical rules have potential
`calls` edges to their clauses, marked `rego_clause`; these represent policy
alternatives, not a runtime evaluation sequence. Calls and branches belong to the
individual clause. Defaults and clauses in different files remain separate.
Rego bracket indices accept compound references such as
`types[input.request.object.spec.type]` without entering file-wide error recovery.
The parser separates adjacent facts and value rules and retains calls in
inline and multiline `if` and `else` bodies. Directory linking follows `data`
paths and file-local imports to inspected policies, checks function arity
and uses `references` for value reads. Duplicate aliases, dynamic selectors
and ambiguous paths can block matches. For a dotted rule head such as
`found.vars[i].ref`, the static prefix `found.vars` identifies the rule.
The parser retains dynamic selectors as expressions. Conflicting arities,
malformed clauses and path collisions can prevent qualified links.

Ruby records literal top-level `require_relative` imports. A call such as
`Api.run` can target a unique public singleton method in the same file or a
directly required file. These links have `inferred` confidence. Ruby looks for
`Api` in lexical scopes before searching the innermost class’s ancestors and
then the root. Use `::Api.run` to start at the root. A nearer constant hides
outer candidates even when it lacks `run`. Unknown base classes and mixins
can prevent fallback to a root constant.

A transitive require can invalidate a target without supplying a new one.
Trailmark checks the selected files for assignments to the receiver or its
namespace, including parallel assignments. Reopened classes, conditional
requires and dynamic changes to singleton methods can leave calls unresolved.
Trailmark does not simulate load order or infer inherited singleton methods
from explicit constant receivers.

Ruby namespaces qualify nested type/method IDs. Instance methods use
`file:Class.method`; singleton methods use `file:Class.self.method`. Bare method
reads retain vcall sites while known parameters, local variables, and block
parameters remain values, including destructuring, rescue variables and loop
binders. Bare calls remain eligible for local/inherited method and cross-file
global linking; known local callable values stay uncertain. Rails actions and
Sidekiq `perform` entrypoints require
public instance-method metadata; private and singleton helpers are excluded.
Sinatra route blocks have their own callable nodes and retain their HTTP verb
and path as `ruby_sinatra_verb` and `ruby_sinatra_path`.
Inline visibility modifiers (`private def`, `protected def`, and `public def`)
retain their method declarations, bodies, and visibility without changing the
default visibility of following methods. A class’s `private` default applies
to instance methods. A following `def self.run` stays public. To hide the
singleton method, use `private_class_method :run` or `private :run` inside
`class << self`. Literal visibility changes apply in source order and leave
a same-named method on the other receiver alone.
Literal Ruby `alias_method` and `alias` declarations retain source-anchored
`references` edges and bind calls to a unique prior method body in the same
inspected class/module body and receiver. Conditional or dynamic aliases, writers,
redefinitions, inherited alias-method overrides, and stale reopened bodies keep
uncertain proxies. Later dynamic aliases can therefore block a literal alias.
Runtime metaprogramming, reopened class inheritance, and lambda-body coverage remain
limited.

Erlang callable IDs include arity: `module:function/2`. Specs, clauses, export/import
tables and call targets use the same identity. Redundant atom quotes do not
change that identity. For example, `'worker':'pick'(X)` and `worker:pick(X)`
both target `worker:pick/1`. Queries preserve the original call text. Atoms with
escapes, reserved words and names that require quotes keep their source spelling.
A local or imported function of the same arity takes precedence over the
`throw`, `error` and `exit` heuristics. Anonymous fun bodies have distinct
source-position owners. Acquiring `fun module:name/arity` adds no invocation edge.
Qualified and imported calls preserve their module, and variable targets remain
uncertain. OTP callback invocation and higher-order target recovery are not inferred.

Haskell links explicit imports to unique source module headers. Qualified
calls can use the module name or an imported alias. An unqualified call
can resolve to one visible imported function or operator even when an
unrelated file defines the same name. Named exports, import lists,
`qualified` and `hiding` constrain lookup. Multiple visible definitions,
ambiguous headers and unresolved re-exports do not establish targets.
Trailmark does not expand implicit Prelude imports or enumerate the exports
of unavailable packages.

Haskell local where/let declarations have owner-qualified IDs and separate body
metrics. Function/lambda/case binders prevent unrelated global binding. Parenthesized,
qualified, backtick and operator applications retain sites. `$` remains an ordinary
potentially shadowed operator call; no automatic function application lowering is
claimed. Calls inside Haskell do-bind expressions are retained. Unresolved
operator proxy IDs use readable names such as `$operator.plus` and
`$operator.plus_plus`. Constructor patterns do not create calls. Typeclass default bodies,
applied-type instance bodies, Template Haskell expansion and typeclass dispatch
remain incomplete.

Python follows runtime redefinition order: the last definition keeps its plain ID
unless a type owns that ID; earlier bodies use `@line_column` suffixes. Calls in the
same scope use the latest preceding definition; nested deferred scopes use the final
definition. A later class definition also wins over an earlier function of the
same name; the class retains its base ID. A local function declared inside the
calling function can rebind its parameter. A parameter still shadows a local
function declared in an enclosing function, including in C#, Kotlin and Swift.
Unresolved receiver targets retain the final names of all their enclosing owners.
Only `@overload`, `@typing.overload` and `@typing_extensions.overload` stubs are
skipped, including import aliases of `typing` and `typing_extensions` and
`from typing import overload as ...` aliases. Lambda
parameters, including defaults, shadow outer functions. Kotlin, Swift and Dart
class members shadow module names throughout the class, including before their
declaration, without leaking into outer functions. C and C++ names are visible after
their declarator, including inside
an initializer; Rust, Go and Kotlin bindings become visible after the initializer.

Python directory linking includes all module-level classes and functions and
selects the final module binding for each name in each physical source file.
Historical bodies remain available under their positioned IDs.
A definition inside a conditional branch does not establish a definite binding
after that branch; these calls remain uncertain with `binding_blocked` metadata.
Calls inside the defining branch and after unconditional definitions retain normal
binding confidence. This is conservative syntax analysis rather than a control-flow
proof, including when both branches define different bodies.
Definitions in a `try` body retain normal confidence; definitions in `except` or
`else` clauses remain conditional. Captured Python, Kotlin, Swift and C# parameters
shadow unrelated functions in nested bodies as well as in their declaring callable.

C and C++ internal-linkage functions in headers (`.h`, `.hh`, `.hpp`, `.hxx`) use
include closures to break same-name ties. A single candidate inside the closure,
in either inclusion direction, wins over candidates outside it. An unambiguous
out-of-closure fallback retains inferred confidence and carries
`include_unverified=True`, meaning the resolver could not verify the include path,
not that the caller lacks an include. It is disabled when the caller or its includes declare
a non-static prototype of that name. This also applies in polyglot C-family analysis. Statics
in source files can link when the caller includes the definition or the defining
file includes the caller, directly or transitively. Other source statics stay
unresolved. Quoted includes are checked beside the source and then at the analysis
root, inside the analyzed tree. Traversal uses directive order and breadth-first
search, with include depth capped at 16 and each closure capped at 128 headers.
Compiler `-I` directories are not searched. Results can therefore depend on the
analysis root. Unique-name linking does not select a build configuration and can
pick platform compatibility shims, such as a Windows shim called from POSIX code.
Block-scope function prototypes refer to the external function rather than
shadowing it; function-pointer variables still shadow same-name functions. In C++
block scope, identifier-only initializer arguments such as `Functor cb(cfg)` are
treated as object bindings. A prototype requires `extern` or explicitly typed parameters,
including sized types such as `unsigned`, qualified types, and struct/enum/union types.
An external block-scope prototype also disables unverified header-static fallback
in its own lexical scope, without affecting another function. Such calls carry
`external_prototype` metadata; verified include-supported targets remain eligible.
Invalid block-scope `static` prototypes remain blocked unless a same-file function
definition supplies the target, including when a misparsed macro swallows a prototype.
Java constructor binding also runs after the directory merge. JavaScript and
TypeScript arrows inherit lexical `this`; regular function expressions do not.
JavaScript and TypeScript `new` expressions retain located call edges with
`constructor_call` metadata, including default parameters and dynamic callee
expressions. Explicit local class constructors bind to their method nodes;
selected named imports also reach explicit constructor bodies after graph merging.
A static method named `constructor` is not a construction target;
unknown constructor targets remain uncertain proxies. Constructor arguments
and nested callee expressions retain their separate execution sites.
Abstract TypeScript classes own their methods. Anonymous classes have positioned
`$class@line_column` owners, and namespace classes have IDs such as
`file:NS.Inner.method`. Local classes and class expressions do not inherit the
enclosing function's `this`. Arrow-valued class fields retain method kind. Module
`const`/`let` arrows and function expressions, including exports, are callable
declarations; noncallable values remain blocked. Duplicate callable bodies retain
their own binding identities. TypeScript signature-only parameters do not introduce
runtime bindings.

In JavaScript, JSX, TypeScript and TSX, the module owns calls made while
evaluating a top-level class. The enclosing callable owns those calls for a
local class. This includes the `extends` expression, computed member names,
static field values and static blocks. For example, in
`class Box { static { mark() } run() { mark() } }`, the module calls `mark`
at the first site and `Box.run` calls it at the second. Computed keys run before
static fields and blocks, even when a key appears later in the source.
The graph preserves source locations and does not model a runtime schedule.

The class node owns instance field initializers. In `[key()] = value()`,
`key()` runs at class definition and `value()` runs at construction. An
explicit constructor retains its own body and call edges. Trailmark does not
insert an implicit call from the constructor to the field initializers.
Methods and callbacks retain their own body calls.

Repeated TypeScript namespace blocks share a container and resolve
their functions across blocks, including class/function namespace merging and
the legacy `module` spelling. A namespace merged with a function uses a separate
`$namespace` container so its members do not collide with function locals or create
deferred edges from the function. String-named ambient module IDs omit quote
delimiters; declarations without bodies do not create callable nodes. Chained calls retain separate
receiver and method edges at their complete source spans. Local literal `require`
destructuring resolves named exports and aliases, including relative directory
`index` modules; a matching source file takes precedence over a directory.
Parameters shadow outer imports through nested callbacks. Calling a whole-module
require remains an uncertain proxy;
external `node:` module IDs normalize the namespace separator to a dot. Import
resolution is cached per declaration.
Explicit ECMAScript named imports and local export aliases bind to their selected
relative source module, including directory `index` modules and TypeScript
imports with emitted JavaScript suffixes. Local parameters and declarations
still shadow imports. Export inspection stays within the selected directory
sources and languages; single-file parsing does not inspect import targets.
Type-only imports, missing exports, package imports,
default imports, and re-exports remain proxies rather than using unrelated
same-name functions elsewhere in the project.

Generator expressions and callable initializers wrapped in parentheses, `as`,
`satisfies`, type assertions or non-null assertions retain their variable binding.
Calls in JS/TS default parameter expressions belong to the callable, including
destructured defaults; nested callbacks retain their own body owners. Parameter
decorators follow method decorators: they are not calls from the method body.
Optional TypeScript parameters shadow same-name functions. Named function
expressions retain their internal recursive binding even when the graph ID uses
the variable or property receiving the expression. Getter and
setter bodies keep distinct positioned IDs and each call is extracted once.
Descendants of C# overloads inherit their owner's final positioned ID at every
nesting level. TypeScript receiver assignments are indexed once per body during a
file parse; source order, block visibility and conditional invalidation still apply.
A `do` body runs at least once and does not itself make an assignment conditional.
Local-class field initializers and static blocks do not resolve `this` or `super`
against an enclosing class; heritage expressions and computed keys retain the outer context.

Python, JavaScript, TypeScript, C++, Go and Rust calls through another call's result,
such as `f()()`, retain one
edge to `f` and a separate uncertain indirect edge for the returned callable.
The indirect proxy uses `$returned@line_column_endbyte` and `indirect_call=True`;
its full source span distinguishes it from the producer call. No return-value
type or callback dataflow is inferred.
Parentheses preserve a direct callee's lexical binding. Logical, conditional,
pointer and subscript callees use uncertain `$indirect@line_column_endbyte` proxies;
these callees do not bind to an operand, and Go parenthesized pointer conversions do not
create call edges. Named JS/TS IIFEs target their own function expression.

Ruby parentheses and argument lists always denote method calls, even when a local
variable shares the name. Receiverless variable reads use preceding bindings;
Ruby 3.4's bare implicit `it` parameter is a value inside parameterless blocks and
lambdas, just like numbered parameters.
plain attribute writers do not call the reader method; compound assignments retain
the reader call. Ruby block parameters include splats, double splats, block arguments,
destructuring, optional parameters and keyword parameters. Stabby lambda bodies retain their
calls. Explicit `self` calls do not fall back to unrelated module functions. An
ambiguous inherited method retains an uncertain `{owner}.{name}@ambiguous` target.
Swift extensions of nested types follow their type's final owner. Move module aliases
apply to qualified paths only; member imports may resolve bare calls. Macro callback
parameters retain their `$` prefix. Built-in macros such as `builtin.move:assert!`
are synthetic function nodes at `<builtin>` and count toward summary function
totals. Address-group imports such as `use 0x1::{math, vector}` register each module
alias. Alias-expanded and fully qualified calls both remain uncertain when the
target module is absent; parsing the target allows normal local or cross-file
binding confidence. Import edges name modules rather than grouped source text or `use fun` aliases.
Ruby numbered block/lambda parameters `_1` through `_9` are value reads; explicit
call syntax such as `_1()` remains a method call. Move `Self::name()` resolves
within the current module; a missing member stays uncertain.
Haskell operator proxies consistently use `$operator.<name>`, including composition
and application, without marking ordinary operators as blocked lexical values.

C++ can recover `class API Name { public: ... }` when the grammar mistakes it for
an unparameterized function definition: one uppercase marker, one class name,
and a direct `public`, `private`, or `protected` access label must be present.
The parser reparses original bytes through included ranges that omit only the
marker token, then verifies the class name and complete declaration span.
Recovered classes retain `cpp_export_marker` and marker byte offsets. Original
syntax diagnostics remain available, including unrelated errors. This bounded
recovery does not expand macros; unrecognized or ambiguous shapes stay unchanged.

C++ can recover a balanced physical function body when uppercase block macros
make the grammar split it into fake functions. Bare wrappers require a direct
statement semicolon in their block; function-like wrappers accept only empty or
literal `...` headers. Expression-bearing headers are not omitted. Original-byte
included ranges preserve every source position, existing recovery ranges, and
raw syntax diagnostics. Recovered functions retain `cpp_body_recovered` and
`cpp_block_macro_spans` provenance. This records physical source ownership without
expanding the macros or inferring their control flow. Unbalanced conditional-arm
braces, unknown literal recovery, and residual nested function definitions prevent
recovery. A bounded second class/body pass handles boundaries exposed by recovery.

C++ also retains literal namespaces and template declarations after a standalone
uppercase declaration marker. Within an inspected class, constructor and destructor
annotations can be
omitted from the syntactic view only when every local object-macro definition is
empty, `constexpr`, or `inline` (optionally with the literal
`__attribute__((always_inline))`), with no conflicting definition or `#undef`.
Consecutive proven annotations must lead to that class's exact constructor or
destructor name. Recovery preserves original bytes, source sites,
and diagnostics; `cpp_declaration_markers` records each excluded token and role.
Macro-generated namespace prefixes and unproven annotations remain unexpanded.

## Java records

Java 16+ record declarations appear as classes with `java_record=true`.
The class's `parameters` list preserves the record components in header
order. Explicit methods and constructors own their calls, branches and
failures. A compact constructor has `java_compact_constructor=true` and
takes its parameter names and types from the header. Fixed parameter lists
can carry binding evidence. Varargs retain their array type and have no
binding profile.

Trailmark records each written `implements` clause at the interface's
source location. An unavailable interface can leave an unresolved target.
Generated accessors, fields, constructors and methods have no source nodes.
An explicit accessor named `equals()` has zero arguments. It remains
distinct from the generated `equals(Object)` method. Calls that could
select an implicit constructor or accessor can remain proxies.

For a top-level record constructor or an interface named by a record,
Trailmark checks single-type imports, then the current package, then
visible types from wildcard imports. A wildcard import must yield one
accessible declaration among the inspected files. Trailmark does not
search the classpath. A record declared inside a nested block has an `@line_column`
suffix so separate blocks can use the same name. Competing constructors
remain unresolved.

For Java 25+ instance `main` methods, the record needs an accessible
zero-argument constructor. An implicit canonical constructor meets that
requirement only for a record with no components.

## C-family preprocessing limitations

C# groups direct top-level statements under `module:<top-level>`. This
source-backed function owns their calls, branches and exception handling.
Local functions and lambdas keep their module-relative IDs and separate bodies.
Minimal API registrations refer to those nodes by source position.
Statements wrapped in preprocessor directives can escape recognition.
See [startup selection](entrypoints.md#startup-and-callback-limits).

When a C# parse fails, a simple `#if NAME` guard can interrupt an enum
member, an `else` branch or a switch label. Trailmark retries those fragments
with spaces in place of the directive tokens. It keeps the guarded code,
original diagnostics and byte offsets. The retry must parse the whole file
without errors. It leaves nested guards, compound conditions and guards
with alternative branches intact. A recovered call can still depend on
which symbols the build defines.

C can infer the target of a single, unconditional forwarding macro such as
`#define wrap(a,b) target(a,b)`. The definition must precede the call and
preserve argument order. The site retains its source spelling. The edge
records `macro_wrapper` and `expansion_alias`. Competing definitions,
variadics, nested expansions and callable shadows can block the match.

Objective-C can recover literal methods after standalone declaration markers
following `@implementation` and selected `API_AVAILABLE` annotations. The
reparse must preserve intact literal methods and recover more. Original
positions and diagnostics remain available along with
`objc_declaration_markers`. Generated methods remain opaque.

The C, C++, and Objective-C frontends parse source without running a build's C preprocessor. Their bounded
recovery handles selected patterns, but these cases can still omit a function or
give it the wrong name:

| Source pattern | Current limitation | Workaround |
| --- | --- | --- |
| C++ inline `bool Read(int n) REQUIRES(!mu) { ... }` | C++ and Objective-C recover bounded uppercase trailing annotations, including bare markers; arbitrary declaration macros remain unexpanded. | Check recovery provenance and original diagnostics; preprocess unsupported forms with the project's compiler configuration. |
| `#ifdef` and `#else` arms each open `{`, with a shared closing `}` | C, C++, and Objective-C retain bounded syntactic profiles with uncertain calls; unvisited or opaque configurations remain unknown. | Review conditional provenance and diagnostics; preprocess unsupported configurations separately. |
| `#define APP_MAIN int main(...)`, followed by `APP_MAIN { ... }` | C, C++, and Objective-C recover bounded object-like signatures; unavailable or unsupported expansions remain unresolved. | Review `signature_macro`, `expansion_alias` and original diagnostics; preprocess unsupported definitions with the project's compiler configuration. |

These correspond to [#222](https://github.com/trailofbits/trailmark/issues/222),
[#224](https://github.com/trailofbits/trailmark/issues/224), and
[#226](https://github.com/trailofbits/trailmark/issues/226). Better grammar recovery
may help, but a syntax parser cannot infer arbitrary macro expansions or which
compiler configuration applies.

C++ and Objective-C recover uppercase trailing annotations after a function's
parameter list or trailing qualifiers, before its body, semicolon, constructor
initializer, pure-virtual initializer, or trailing return type. This includes
header-defined annotations and bare markers such as `NO_THREAD_SAFETY_ANALYSIS`.
A same-file definition with anything beyond empty text, `__attribute__`,
`__declspec`, or `[[...]]` attributes revokes positional recovery for that name;
so does `#undef`. Accepted definition bodies are limited to 16 KiB.
Function-body calls are never removed as annotations.
Recovery requires an error-free declaration after omission and preserves physical
source offsets. Macro arguments are limited to 4 KiB and 32 parenthesis levels;
verification uses at most four reparses. Modules retain each marker's original
byte span and `trailing_annotation` role in `cpp_declaration_markers` or
`objc_declaration_markers`. Original diagnostics remain visible, so `--strict`
still rejects recovered C++ and Objective-C source. C's native support for the
simple trailing-annotation free-function forms is unchanged. Rebuild affected
graphs: bogus macro-argument function IDs now use the source declaration's name
and owner.

C, C++, and Objective-C also recover object-like signature macros defined once
before their use. C consults literal quoted headers within the analysis root;
C++ and Objective-C use same-file definitions. Conditional definitions, duplicate
definitions, `#undef`, and function-like definitions do not establish a signature.
Definitions following syntax errors do not prove an unconditional source context,
including in C headers; aliases to those definitions remain unresolved.
Expansions exclude token pasting, strings, character literals, ellipses, braces and
semicolons. Expansion bodies and results are limited to 16 KiB, aliases to sixteen
rounds, and expanded syntax to 128 levels.

A use must start a physical source line, contain at least five identifier bytes,
and precede a body. Recovery uses a same-length placeholder and preserves prior
excluded ranges, source locations and body-call evidence. Functions retain the
expanded name, parameters and return type, with `signature_macro` and
`expansion_alias` attributes. A recovered `main` can therefore become a CLI
entrypoint. Expanded callback parameters shadow globals, including in nested
callables. C++ method declarations retain their known class owner; unknown
enclosing declarations are not guessed. Unsupported combinations still require
preprocessing. Calls introduced inside the macro's expansion are not reconstructed.
Recovered functions retain `syntax_recovered` and `parse_incomplete`, and original
diagnostics still cause strict-mode failure. Rebuild affected graphs to recover
functions omitted by older versions.

For balanced preprocessor groups, C, C++, and Objective-C keep the source calls
in each arm. A `certain` binding identifies the destination if that call is
compiled. To inspect the tests that select it, use
`call_sites(name)` and read `bindings[*].conditional_guards`. If the first arm
starts with `#ifdef LEFT` and the second starts with `#elif MODE == 2`, a call
in the second arm carries both tests below.

```json
[
  {"expression": "defined(LEFT)", "value": false},
  {"expression": "MODE == 2", "value": true}
]
```

The tests run from the outermost group inward. Each `#elif` requires all
earlier tests in that group to fail. An `#else` requires them all to fail.
Trailmark normalizes direct macro-definition tests to `defined(NAME)` and
retains other expressions without evaluating them. A macro test such as
`#if DEBUG(1)` does not call a runtime function named `DEBUG`.
Declarations and relationships store `conditional_guards` as JSON text in
their attributes. A `contains` edge follows the child declaration. A
`type_uses` edge from a signature follows the declaring unit. Base classes
and protocol adoptions follow the declaration that names them. A call or
reference follows its own source occurrence, even when its target has a
different guard. The parser still requires a visible base or protocol.
An Objective-C interface can use a base or protocol declared earlier in the
same arm or an enclosing arm. A conditional interface alone cannot supply
a base outside its arm. A category adds a protocol adoption under the
category's own guard. Its class must already be visible. A plain C call
and an Objective-C message use separate name lookup even inside a method.

Competing function definitions keep their own bodies and positioned IDs.
The same applies to repeated named C-family struct and enum definitions and
C++ classes, Objective-C interfaces, protocols and method signatures in
conditional arms. When type definitions compete, signature and inheritance
links can select the definition visible in the same physical arm. Matching
guard text in a separate group does not establish visibility. Rebuild
stored IDs for these alternatives.

Snapshot diffs report a changed guard under `call_sites` even when
the caller, callee and confidence stay the same. The absence of this field
does not establish that a call runs in every build. Check the selected
configuration with the compiler, especially for generated or recovered code.

C, C++, and Objective-C retain split-brace functions through at most 64 syntactic
profiles, without evaluating build conditions. C keeps its existing profile bytes.
C++ and Objective-C select groups whose arms have a net brace change or a negative
running brace depth. They use the first profile with fewer grammar errors for the
whole file, then union verified affected functions from the remaining profiles.
This preserves declarations inside alternative arms and their namespace or class
owners, including different owners for the same physical function. Independent
functions after the group retain their actual owner.

Affected functions retain `conditional_source`, `parse_incomplete`, and
`syntax_recovered`. Their calls stay uncertain after directory linking and carry
`conditional_profiles` provenance; call-site records retain a `conditional_source`
gap. Conflicting operand interpretations remain unknown. Original syntax diagnostics
remain visible, and modules add a `syntax_recovery` diagnostic. Incomplete profile
enumeration also adds `unsupported_syntax`. File counts and physical locations do
not multiply across profiles. A clean parse or balanced arms do not trigger this
recovery; unrecognized literal or directive syntax fails closed.

The cap permits at most 64 recovery profile parses in addition to the initial
parse; later annotation and signature recovery retain their separate bounds.
Repeated predicates share one assignment across the file. Profiles describe syntax,
not feasible compiler configurations, and do not make conditional signature-macro
definitions unconditional. Strict mode still rejects recovered source. Rebuild
affected graphs to remove bogus owners such as `n.After`. Preprocess unsupported
forms and analyze each relevant configuration separately.

Agents should use this workflow:

1. Run `trailmark analyze --language cpp --summary --json /path/to/source`
   (use `c` for C or `objc` for Objective-C), and inspect `parse_diagnostics`. Use `--strict` to reject
   graphs with diagnostics when completeness is required. Also compare expected
   entrypoints and relevant function declarations against the original source:
   zero diagnostics or unresolved calls does not establish completeness.
2. If a relevant function is missing or misnamed, inspect its original source
   and nearby directives. `links.toml` and `entrypoints.toml` cannot restore an
   omitted node. Do not attach findings to a bogus recovered name without
   checking the declaration and body.
3. Obtain the translation unit's actual compiler, include paths, language mode,
   target, and `-D`/`-U` flags from its build configuration, such as
   `compile_commands.json`. Create a separate preprocessed source view; keep the
   original source unchanged. For a small self-contained example:

   ```sh
   mkdir -p /tmp/trailmark-preprocessed
   clang++ -E -P -x c++ -D_WIN32 repro/setup.cpp \
     -o /tmp/trailmark-preprocessed/setup.cpp
   trailmark analyze --language cpp --summary --json /tmp/trailmark-preprocessed
   ```

   Adapt the compiler and flags to the project. `-P` removes line directives,
   so graph locations refer to the generated view. Retain a source map or verify
   every relevant declaration and call against the original source before
   reporting original file locations. Preprocessing may also include dependency
   headers; distinguish those declarations from authored source.
4. Analyze each relevant configuration in its own graph and record its flags.
   A single configuration omits inactive branches. Do not silently select the
   first branch or merge graphs as though every branch executes together.
   For a small known annotation or signature macro, a separately recorded,
   narrowly expanded view is also useful; expanding text can change offsets.
5. If the build configuration or macro definition is unavailable, review the
   affected source manually and report the missing graph coverage explicitly.
   Do not infer that an absent entrypoint or call is unreachable.

## Kotlin, Swift and Dart type hierarchies

Trailmark links explicit bases in top-level type headers to unique inspected
declarations with `inferred` confidence. For example, in
`class Route extends Base<Item> implements Port {}`, Dart records
`Route inherits Base` and `Route implements Port`. The first edge spans
`Base<Item>`. Neither the type argument nor a constructor argument adds a
base. These edges describe direct relationships. They do not establish
constructor execution, inherited method dispatch or compiler acceptance.

- Kotlin and Swift use the target declaration to distinguish a superclass
  (`inherits`) from an interface or protocol (`implements`). Extending an
  interface or refining a protocol uses `inherits`. Kotlin recognizes
  delegated interfaces and can link a superclass initialized in a secondary
  constructor. It checks the current package and explicit imports, including
  aliases. Wildcard imports disable lookup in other files for unqualified
  names without an explicit import.
- Swift links classes, structs and enums to protocols. An unconditional
  `extension Value: Shape` can add conformance to a unique type declared in
  the same file. The edge points to the protocol spelling in the extension
  and preserves the original type's location. A file without imports can
  also refer to a visible declaration in the same directory. That directory
  is a heuristic for a module. Trailmark skips files with top-level compiler
  directives, constrained extensions and qualified type paths.
- Dart takes the relationship from `extends` or `implements`, even when both
  targets are classes. It checks local declarations and plain relative
  imports, including prefixes. Mixins, parts, re-exports, conditional imports
  and `show` or `hide` lists require manual review.

Missing, ambiguous or inaccessible targets can leave no edge. Check the
header before ruling out a base, especially for nested types, type aliases
and declarations outside the inspected source files.

## C# hierarchy coverage limits

C# keeps ambiguous and uninspected base names in `csharp_bases` without
guessing a relationship. For an unambiguous direct exception base in
`System`, `csharp_exception_base` records the qualified name for
[catch matching](exceptions.md) without adding a source inheritance edge.
Missing imports, `using static` and constructed
enclosing types can prevent a match. Check the type declaration before
relying on a hierarchy diagram to rule out an inherited path.
