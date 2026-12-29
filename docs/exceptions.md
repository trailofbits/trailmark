# Exception evidence and support audit

These capability profiles describe the built-in frontends. Languages with
source nodes emitted by [parser plugins](plugins.md) report unverified exception
support; a built-in language profile does not establish plugin coverage.

Trailmark retains source evidence about exceptional execution and publishes its
limits through `QueryEngine.exception_events(name)` and `exception_support()`.
This audit covers every registered frontend. Its regression corpus lives under
`tests/fixtures/exceptions/`; `tests/test_exceptions.py` checks ownership,
source spans, event kinds, confidence, diagnostics and JSON behavior.

The corpus verifies specific grammar cases, not runtime conformance. Examples
may refer to external types or helpers. No language runtime version, compiler
flags, error preferences, dialect semantics or program execution is inferred
from successful parsing. Read the source diagnostics as well as this matrix.
An empty exception list is not proof that a function cannot fail.

## Evidence contract

Events record `raise`, `rethrow`, `handler`, `cleanup`, `propagate`, `terminate`
and `declares` separately. They retain unknown operands, handler headers, type
hints, source coordinates and lexical protected regions where available.
A protected region is not a runtime dispatch edge. Events inside a modeled nested
callable belong to that callable, including declarations sharing one source line.
Only a callable's own signature declares exceptions; function types in its
parameters, return type, locals or lambdas do not. Events outside any modeled
callable belong to the module, but they do not make it a raising function.
Go function literals, Rust closures/async blocks and Ruby blocks without their own graph nodes
are omitted from events rather than assigned to the enclosing function. Embedded
Verus macro bodies are also omitted. Their absence does not establish safety.

Constructor-like call names are syntactic type hints; they can denote factories.
Variable operands remain expressions rather than invented type names.
Python bare raises infer unshadowed builtin exception names and explicit,
undecorated classes defined in the same file, including nested class members.
Explicit imports from `builtins` keep their source aliases. Parameters, assigned
values, conditional definitions, unknown imports and dynamic writes leave the
type unknown; constructor calls retain syntactic hints without binding proof.
Swift `throw Type.member(...)` names `Type` for a lowercase member, such as an enum
case or factory, and the full name for a capitalized nested type. Solidity
`revert("reason")` has no error type. Handler types are separate from directly
raised types. A TypeScript catch annotation is
not an exception filter. Thrift throws describe declarations, not implementation
execution. Query type references include raised, caught and declared type hints.
The legacy `exception_types` field retains frontend-specific metadata, including
Thrift declarations and Ruby hints that can include blocks; use the event kinds
and coverage boundaries when examining direct source evidence.

`certain` means the exceptional construct itself is explicit syntax. Failure-API
calls and macros whose dispatch is unresolved remain `uncertain` candidates.
Known local callable targets or callable parameters suppress such candidates.
A bare Ruby `raise` or `fail` is an uncertain `rethrow` of the current exception.
Bare names used as assignment values or call arguments are not classified.
Call-based wrappers whose arguments include the protected body, such as R
`tryCatch`, Lua `pcall`, Ruby `catch` and Haskell `bracket`, record the callee
name as their expression.
These confidence values do not establish that a statement executes, that a call
reaches the builtin, or that an exception escapes its function.

JSON retains nonempty node `exception_events` and top-level `exception_support`.
Structural diffs compare event kind, syntax, operand, type hints, confidence and
presence of a protected region. Relocating source alone does not change events.
For shared declarations, `changes.error_evidence` also compares failure
operations and their handler coverage. For example, moving a call outside
a `try` block changes the region's membership even if the call and the
handler retain the same syntax. See the [diff fields](python-api.md#diff-and-export)
for the comparison rules and limits.
Missing node queries return an empty list; unknown frontend profiles are unverified.

## Tracing errors through callers

Start at the declaration that contains the failure. The query follows its own
failure sites toward callers. All built-in frontends support the query. For a
schema or proof, the path can end at a declaration or verification goal.

```python
trace = engine.error_trace("Parser.read", max_depth=8, max_paths=100)
for path in trace.get("paths", []):
    for step in path["steps"]:
        print(step["node_id"], step["location"]["start_line"], step["action"])
    print(path["outcome"])
```

The CLI returns the same JSON with `trailmark analyze --error-trace Parser.read src`.
Each path indexes `origins` from zero and includes the original failure as its
first step. Caller steps carry a `call_site_id` when available. For example,
if a caller invokes `read()` twice and catches only the first call, the trace
can show both a `caught` path and a `graph_boundary` path. A boundary means the
graph has no observed caller to follow. External callers may still exist.

Check `candidates` for unresolved calls and `gaps` for missing evidence.
The query follows bound calls at their recorded confidence. An uncertain
catch can produce both a handler path and a `possible_bypass` path.
The default limits are eight caller transitions (allowed range 0–32)
and 100 paths (positive integer). Depth zero still evaluates local handlers.
The path limit also bounds the separate candidate list. Cycles and exhausted
budgets set `truncated`. An empty report for an unknown
node is `{}`. Parser plugins and older snapshots without trace evidence
report `unsupported_or_missing_error_evidence`.

### Reading the paths

An origin identifies a possible operation. Its confidence describes the
source evidence. A certain assertion can still pass. A `tested` result means
the caller inspected the value. Check the following code to learn how the
caller responds. A `terminated` path may include several callers affected
by an abort. Those callers do not resume normal execution on that path.

The tracer uses the same call-site identities across languages. It stops at
unresolved execution and language boundaries. For example, in this Python
function the first call can reach the handler and the second ends at
`async_boundary` because the caller never awaits that coroutine.

```python
async def run():
    try:
        await read()
        read()
    except ValueError:
        pass
```

For an async `read` that explicitly raises `ValueError`, inspect
`engine.error_trace("read")`. Direct awaits also have coverage in JavaScript,
TypeScript, C#, Rust and Dart. A returned `Promise.reject(...)` can reach
an awaiting caller. A generator call can end at `generator_boundary`.
Scheduling, later awaits through aliases and promise chains remain uncertain.

### Failure mechanisms

- **Go** uses zero-based result positions declared as `error`. A nonliteral
  result may be nil at runtime. The trace follows direct returns, simple local
  assignments, nil checks, named results and sequential `fmt.Errorf` formats
  with a [wrapping verb](https://pkg.go.dev/fmt#Errorf). A check alone cannot
  establish recovery. Look for a later forward, wrap, replacement or consumption.
  Reassignment, aliases and complex control flow can leave a use unknown.
  Discarded results, goroutines and deferred calls end the path separately.
  A panic follows a separate path. A directly deferred function literal
  that calls `recover()` can produce both `recovered` and bypass paths.
  The tracer cannot prove which defers ran or whether recovery succeeded.
- **Java and PHP** use ordered catches, explicit type hints, known inheritance,
  and a limited set of built-in exception families. The trace follows simple
  rethrows, replacement throws and returns through enclosing cleanup. A throw
  inside a catch skips its siblings. Complex exits produce a gap. A Java
  `throws` declaration alone cannot start a trace.
- **Java resource cleanup** follows the source order rules for
  [try-with-resources](https://docs.oracle.com/javase/specs/jls/se27/html/jls-14.html#jls-14.20.3).
  For `try (R r = new R())`, inspect the uncertain `references` edge to
  `R.close`. The resource declaration supplies the location. Trailmark
  looks for a unique inspected top-level or member class that directly implements
  `AutoCloseable` or `Closeable` and defines a public zero-argument
  `void close()` method. An explicit `close()` retains its own call site.
  An implicit close adds no call site.

  An empty close body contributes no failure. A single typed throw can
  contribute an uncertain `resource_close` origin, even on normal completion
  or early return. A literal null resource contributes neither a close
  reference nor a failure. Factories, existing variables and unavailable
  implementations can leave an `unknown_resource_close_target` gap.
  Other close bodies can leave an `unknown_resource_close_effect` gap.

  When a failure is already propagating, `possible_suppressed_close` steps
  show potential secondary failures in reverse resource order. A failed
  initializer includes only earlier resources. The primary failure selects
  the catch before any explicit `finally`. For a body consisting of a throw,
  or a later resource with a single typed throw, a secondary close origin
  ends at `suppressed`. These candidates depend on successful acquisition.
  The trace cannot establish all control-flow paths or runtime suppression
  settings. A [graph diff](python-api.md) shows which initializer calls
  belong to the resource header. Moving a factory call before `try` can
  put its failure outside the catch.
- **PHP** treats [`trigger_error`](https://www.php.net/manual/en/function.trigger-error.php)
  and its alias `user_error` as diagnostics. The default severity is
  `E_USER_NOTICE`. Each diagnostic records the call expression and `severity`.
  A warning can resume execution or enter a locally registered
  [error handler](https://www.php.net/manual/en/function.set-error-handler.php).
  The trace recognizes simple closures, named functions, constant masks and
  restoration in the same owner. Returning false delegates to the default
  handler. The standard `E_USER_ERROR` outcome is termination, and passing that
  level is deprecated since PHP 8.4. Only a callback throw starts exception
  unwinding here. Unknown ambient registrations leave a gap alongside the
  standard outcome. The trace does not follow registration changes across calls.
- **Python, JavaScript, TypeScript, C++, C#, Objective-C, Kotlin, VB.NET,
  Swift, Ruby, Dart, Julia, Perl, Erlang, PowerShell, Solidity, Tact and FunC**
  use each frontend's protected regions, handler syntax and simple exits.
  Coverage includes Python and Java assertion candidates and simple C++
  `noexcept` boundaries. Filters, untyped operands and incomplete hierarchies
  can leave several possible routes. A protected region only covers calls
  the parser can locate and bind.
  For C#, a direct `System` exception base can establish a catch even
  when the framework source is absent. For example, with `using System;`,
  `class NotFound : InvalidOperationException {}` lets
  `catch (InvalidOperationException)` handle `throw new NotFound()`.
  The tracer checks the base name and the catch in their own scopes.
  Ambiguous imports can still leave a possible bypass.
  For FunC, `catch (_, code)` and other simple wildcard handlers retain
  their written headers. A call inside the handler falls outside its own
  protected region and can reach an enclosing handler.
- **Rust, Zig, Swift, Cairo, Sway, Move and Aiken** retain explicit failures
  in recognized result types or error unions. The tracer follows direct
  forwards, selected checks, wrapping and fallbacks. Rust `?` in a function
  returning `Option` does not start an error trace. Swift `try?` and `try!`
  affect thrown errors independently of a returned `Result`. Unresolved uses
  end at `unknown_result_use`. Zig `pub` preserves error returns, `try`
  propagation and `catch` fallbacks on both functions and container methods.
  Panic, abort and revert have separate paths.
- **C, C++ and Objective-C** treat conventional sentinels such as `-1` and
  `NULL` as uncertain candidates. Matching C jump-buffer spellings can suggest
  a `nonlocal_jump` target. Ruby symbol tags can also suggest a nonlocal target.
  These paths retain a possible bypass. **Bash** distinguishes literal failure
  statuses, direct tests and exits. Pipelines and trap execution remain unknown.
- **Lua** follows inline and locally resolved function operands of `pcall`
  and `xpcall`. In `pcall(f())`, evaluating `f()` happens outside that
  protection. **R** and **Haskell** use the protected operand of recognized
  wrappers such as `tryCatch`, `catch` and `handle`. Handler effects, lazy
  evaluation and runtime rebinding can change the outcome.
- **Circom, Miden Assembly, Aiken, Cairo, Move and Sway** can report
  termination at explicit assertions, failures, panics, aborts or reverts.
  Traces do not establish proof validity, rollback or transaction outcomes.
- **SQL** retains `RAISE` candidates in dollar-quoted PL/pgSQL routines,
  distinguishing diagnostics from exceptions. The SQL frontend lacks
  routine call sites. **Rego** reports a literal zero divisor at the physical
  clause and the logical rule as `undefined_or_error`.
- **Lean, F* and WhyML** retain selected explicit failure operations.
  **Dafny** distinguishes executable `expect` from verification clauses.
  Assertions, theorems, lemmas and queries can yield `proof_obligation`,
  including in **Rocq, TLA+, Tamarin and ProVerif**. Rocq `Fail` records an
  expected failure. These outcomes say nothing about whether a proof succeeds.
- **Thrift** reports `declared_exception`. **GraphQL** non-null results
  and **Protocol Buffers** RPCs returning `google.rpc.Status` can report
  `schema_contract`. Generated implementations require separate analysis.
  GraphQL retains the full result type in one `non_null` origin. For example,
  `[Item!]` constrains each element and `[Item]!` constrains the list.
  Input object fields and arguments do not create result origins.
- **Binary nodes** can show observed calls to named failure routines such
  as `abort`, `__cxa_throw` and `runtime.gopanic`. Steps include a call-site
  `address` where available. Symbols are uncertain evidence. The
  `binary_unwind_unknown` gap marks the lack of recovered unwind behavior.

## Frontend matrix

Every cell is a capability disposition: `partial` means reviewed cases exist,
`unsupported` means the model does not currently provide the capability, and
`not_applicable` means it is outside this frontend's source model. No row claims
complete language support. `unverified` is reserved for unknown/imported languages.

The table describes `exception_events`. The separate `error_trace` query can
also use return positions, diagnostics and contracts. Check
`exception_support()` for interprocedural propagation and implicit execution.
PHP and Lua report partial implicit execution for the callbacks described above.
Binary exception-flow recovery remains unsupported.

| Frontend | Events | Type hints | Handlers | Cleanup | Declarations | Boundary |
| --- | --- | --- | --- | --- | --- | --- |
| python | partial | partial | partial | partial | not_applicable | No exception-group matching, context-manager suppression or cancellation analysis. |
| r | partial | not_applicable | partial | partial | not_applicable | Named wrappers are uncertain. Restarts, lazy evaluation and handler effects remain unknown. |
| javascript | partial | partial | partial | partial | not_applicable | Arbitrary thrown values remain unknown; promise failures and coercion callbacks are not inferred. |
| typescript | partial | partial | partial | partial | not_applicable | Catch binding annotations are not handler filters; disposal and promise effects are not inferred. |
| php | partial | partial | partial | partial | not_applicable | Traces distinguish Error and Exception and follow simple local diagnostic handlers. Magic methods and ambient registrations remain unknown. |
| perl | partial | not_applicable | partial | unsupported | not_applicable | die calls are uncertain; eval syntax does not model $@, destructor timing or string-generated code. |
| ruby | partial | partial | partial | partial | not_applicable | raise/catch/throw calls can be overridden; retry, nonlocal targets and coercion effects are not resolved. Unmodeled blocks are omitted from events. |
| lua | partial | not_applicable | partial | unsupported | not_applicable | Protected-call and error candidates can be shadowed; closing and GC metamethods are not inferred. |
| c | partial | not_applicable | partial | unsupported | not_applicable | setjmp/longjmp are uncertain named calls; signals, SEH and cleanup extensions are not modeled. |
| bash | partial | not_applicable | partial | unsupported | not_applicable | trap names are uncertain; errexit contexts, pipeline statuses and trap execution are not modeled. |
| cpp | partial | partial | partial | unsupported | partial | Simple noexcept boundaries are recognized. Implicit RAII cleanup, constructor failure and ABI dispatch remain unknown. |
| c_sharp | partial | partial | partial | partial | not_applicable | Filters remain syntax; disposal, async effects and runtime filter order are not analyzed. |
| powershell | partial | not_applicable | partial | partial | not_applicable | Explicit throw/catch/finally are retained; nonterminating errors and preference-dependent behavior are not inferred. |
| java | partial | partial | partial | partial | partial | Traces follow explicit throws through ordered catches and simple cleanup exits. Declarations and implicit resource failures remain separate. |
| vb | partial | partial | partial | partial | not_applicable | Structured handlers are retained; legacy On Error/Resume and disposal effects are not modeled. |
| go | partial | not_applicable | partial | partial | not_applicable | Error results have a separate trace. Panic recovery and goroutine propagation remain unknown. Unmodeled function literals are omitted from events. |
| rust | partial | not_applicable | unsupported | unsupported | not_applicable | The ? operator propagates values; panic candidates do not establish unwind versus abort, Drop or FFI behavior. Embedded Verus macro bodies and unmodeled closures or async blocks are omitted from events. |
| zig | partial | not_applicable | partial | partial | not_applicable | try/catch/defer/errdefer syntax is retained; error-set inference, panic and cleanup guarantees are not analyzed. |
| solidity | partial | partial | partial | unsupported | not_applicable | Catch regions protect the attempted external call; rollback, low-level return flags and panic matching are not inferred. |
| aiken | partial | not_applicable | not_applicable | not_applicable | not_applicable | fail/expect are failure syntax; validator outcomes and evaluation effects are not proved. |
| cairo | partial | not_applicable | not_applicable | unsupported | not_applicable | Panic candidates are uncertain. Result traces cover explicit failures and omit transaction rollback. |
| circom | partial | not_applicable | not_applicable | not_applicable | not_applicable | Assertion candidates are distinct from constraint enforcement; witness and proof outcomes are not established. |
| haskell | partial | not_applicable | partial | partial | not_applicable | Named applications are uncertain; laziness, saturation, masking and asynchronous exceptions are not resolved. |
| lean | unsupported | unsupported | unsupported | unsupported | unsupported | Named failure applications supply trace evidence. Elaboration and tactic execution remain unknown. |
| dafny | unsupported | unsupported | unsupported | unsupported | unsupported | Assertions and executable expect clauses supply trace evidence. Verification and compiled outcomes remain unknown. |
| fstar | unsupported | unsupported | unsupported | unsupported | unsupported | Named failures supply trace evidence. Effects and extracted-code behavior remain unknown. |
| rocq | unsupported | unsupported | unsupported | unsupported | unsupported | Rocq proof checking and extracted-program failures are not modeled; no exception events are emitted. |
| whyml | unsupported | unsupported | unsupported | unsupported | unsupported | Traces distinguish raises clauses from explicit raises. Verification outcomes remain unknown. |
| tlaplus | unsupported | unsupported | unsupported | unsupported | unsupported | TLA+ specifications do not establish runtime exception behavior; no exception events are emitted. |
| tamarin | unsupported | unsupported | unsupported | unsupported | unsupported | Tamarin trace semantics and proof search do not establish runtime exceptions; no exception events are emitted. |
| proverif | unsupported | unsupported | unsupported | unsupported | unsupported | ProVerif process blocking and verification results do not establish runtime exceptions; no exception events are emitted. |
| julia | partial | not_applicable | partial | partial | not_applicable | Named throw/rethrow/error calls are uncertain; task failures and finalizers are not inferred. |
| erlang | partial | partial | partial | partial | not_applicable | Exception classes and after syntax are retained; process exit signals and catch dispatch are not resolved. |
| masm | partial | not_applicable | not_applicable | not_applicable | not_applicable | Assertion instructions may fail; VM failure and proof validity are not modeled as typed exceptions. |
| swift | partial | partial | partial | partial | partial | throws and throw remain distinct; typed throws grammar coverage, try variants and cancellation are incomplete. |
| objc | partial | partial | partial | partial | not_applicable | @throw/@catch/@finally are retained; ARC cleanup and Objective-C++ exception interoperability are not inferred. |
| kotlin | partial | partial | partial | partial | unsupported | Throw expressions are retained; @Throws, resource use and coroutine cancellation effects are not inferred. |
| dart | partial | partial | partial | partial | not_applicable | Throw/rethrow and on-only handlers are retained; futures, zones and async cleanup are incomplete. |
| move | partial | not_applicable | not_applicable | not_applicable | not_applicable | Traces retain abort and explicit Result failures. Transaction rollback remains unknown. |
| tact | partial | not_applicable | partial | unsupported | not_applicable | Named throws are uncertain; VM exit codes, bounce handling and message-state effects are not resolved. |
| func | partial | not_applicable | partial | unsupported | not_applicable | Try/catch syntax and uncertain throw calls are retained; VM stack restoration and exit codes are not inferred. |
| sway | partial | not_applicable | not_applicable | unsupported | not_applicable | Named revert/assert candidates are uncertain; contract rollback and external call failure are not inferred. |
| rego | unsupported | not_applicable | not_applicable | not_applicable | not_applicable | Undefined policy results and builtin evaluation errors require runtime configuration; no exception events are emitted. |
| proto | not_applicable | not_applicable | not_applicable | not_applicable | not_applicable | This frontend describes schemas; RPC implementation failures are outside the input. |
| thrift | partial | partial | not_applicable | not_applicable | partial | Declared exceptions describe the RPC contract, not implementation throws or runtime handling. |
| graphql | not_applicable | not_applicable | not_applicable | not_applicable | not_applicable | This frontend describes schemas; resolver exceptions and null propagation are outside the input. |
| sql | unsupported | unsupported | unsupported | unsupported | unsupported | PL/pgSQL RAISE candidates can accompany syntax diagnostics. Handler selection and transactional effects remain unknown. |

## Findings and remediation

The implementation closes missing throw capture in Kotlin, Swift and Dart and
qualified constructor-name capture in PHP. It preserves throws whose types are
unknown, rethrows, handler types and lexical cleanup evidence instead of reducing
all exceptional behavior to a flat list of names. Bare returns and breaks remain
separate from throws. Each frontend now has an explicit tested disposition,
including schema-only inputs and SQL grammar failure.

The remaining work requires different analysis capabilities:

1. **Runtime dispatch and propagation.** Extend static traces to resolve dynamic
   values, complete type hierarchies, filters and exception groups. Compare
   each extension with compiler or runtime evidence.
2. **Implicit execution and interrupted invariants.** Recover callback,
   destructor, resource-disposal and coercion execution with provenance and
   conservative uncertainty. Include mutation during callbacks, partially built
   objects, handler failure and cleanup that raises or suppresses another error.
3. **Runtime-specific failures.** Keep fatal bailouts, cancellation, panic/abort,
   transaction rollback, VM failure and ordinary error-return propagation distinct.
   Check configuration and version boundaries rather than treating all as throws.
4. **Grammar boundaries.** Extend PL/pgSQL body parsing and review incomplete
   forms such as Swift typed throws and embedded Verus macro bodies with focused cases.
   Existing syntax diagnostics must remain visible until those forms are supported.
5. **Compiled exceptional flow.** Recover call-site ranges, landing pads,
   personality functions and cleanup/handler actions with ABI-specific adapters.
   Existing binary call extraction does not establish exception-flow completeness.

## Compiled exception audit

The native importer was reviewed separately from source parsers. Its ELF,
Mach-O and PE adapters establish containers, function ranges, source mappings
and ordinary call evidence. None recovers exception-table actions, landing-pad
dispatch, personality semantics or implicit cleanup edges. The existing JSON
binary call-graph importer does not add those capabilities either.

`tests/fixtures/exceptions/unwind.cpp` provides a concrete boundary check: a
throwing callee, a guard destructor and a typed catch. The native integration
test compiles it with `-std=c++17 -O0 -g -fexceptions -fno-inline`, verifies an
exception-table section exists, and imports its function ranges without executing
the image. Source evidence records the catch; it does not infer the guard's
destructor call during unwinding. Even an import with `complete=true` does not
certify exceptional control-flow completeness.

The local run used Apple clang 21.0.0, arm64 Mach-O, LLVM tools 23.1.4 and LIEF
1.0.0-d05b3499b. ELF and PE exception dispatch remain unsupported by code review;
this host run does not establish their ABI behavior. Follow-up fixtures must
separate Itanium/LSDA, Windows SEH/C++ metadata and other runtime-specific
mechanisms instead of assigning a generic exception edge to every call.

## PHP interruption audit

`php_interruptions.php` covers source ownership for `__wakeup`, `__unserialize`,
`__toString`, an error-handler closure, a destructor sink and a finally block
that raises. It preserves the names `Exception`, `Error` and `Throwable` rather
than treating them as interchangeable. A direct call inside a destructor is
retained; the graph does not invent a caller for implicit destruction or coercion.

The optional `tests/test_exception_runtime.py` runs the self-contained
`php_runtime.php` with `php -n`. On PHP 8.5.12 it verified:

- A string conversion changes previously checked state, throws `Error`, bypasses
  an `Exception` handler, and still executes `finally` before the outer handler.
- A user warning invokes a callback that throws `ErrorException`.
- Deserialization invokes `__unserialize` rather than `__wakeup` when both
  exist, and initialization can fail inside that callback.
- An exception raised in `finally` replaces the earlier exception, which remains
  available through the previous-exception chain.

These tests distinguish observed runtime execution from the parser's direct
throw hints. The runtime probe requires PHP 7.4 or newer: PHP's
[magic-method documentation](https://www.php.net/manual/en/language.oop5.magic.php)
dates `__unserialize` and throwing from `__toString` to that version. Earlier
runtimes require separate fatal-error tests. The
[error-handler contract](https://www.php.net/manual/en/function.set-error-handler.php)
also excludes several fatal/compile error categories; an error callback does not
make all failures catchable. Shutdown, cyclic GC, session/stream callbacks,
extension reentrancy and engine memory safety remain unverified by this corpus.

## Cross-language review seeds

Use the PHP cases as questions to test against each runtime, rather than assuming
the same exploit transfers:

| Review question | Candidate boundaries | Evidence still needed |
| --- | --- | --- |
| Can user code mutate a value between validation and use? | PHP coercion/error callbacks; JavaScript getters, proxies and coercions; Python properties and special methods; Ruby conversions; R lazy arguments | Actual callback dispatch, alias identity and mutation order |
| Does failure run a sensitive cleanup action or replace the original failure? | C++ destructors; Java resources; C#/VB disposal; Python context managers; Go/Zig/Swift defers; Lua closing hooks | Runtime version, cleanup order, suppression, replacement or termination rules |
| Can restoration expose a partially initialized object? | PHP unserialization; Java object streams; Python pickle; Ruby Marshal; application serializers | Reachable hooks, object lifetime and side effects before initialization completes |
| Does a handler cover the relevant failure family? | PHP Error versus Exception; PowerShell terminating versus nonterminating errors; Erlang exception classes versus process signals; Rust unwind versus abort | Configuration, runtime matching and process/thread boundaries |
| Is failure being mistaken for a catchable exception? | C nonlocal jumps/signals; Solidity/Move/Sway rollback; Cairo/Tact/FunC/assembly VM failure; Rego undefined results; SQL transactional errors | Target-specific state, rollback and continuation semantics |
| Can execution be interrupted outside an explicit throw? | Haskell asynchronous exceptions; cancellation in Kotlin/Swift/Dart; JavaScript promises; FFI in native languages | Scheduling, masking, callback and cancellation semantics |

These are prioritization hypotheses, not detected vulnerabilities. The support
matrix states which syntax Trailmark currently retains; proving a path requires
the missing dispatch and runtime evidence.

## Security research basis

Akshay's [2019 McSema article](https://blog.trailofbits.com/2019/01/21/how-mcsema-handles-c-exceptions/)
shows why ordinary calls alone do not recover exceptional control flow: handler
and cleanup dispatch depends on runtime behavior and compiler metadata. It guides
this audit's separation of source evidence from inferred execution. The
[Itanium exception ABI](https://itanium-cxx-abi.github.io/cxx-abi/abi-eh.html)
is one platform model, not a universal model for every language or binary format.

Stefan Esser's [2009 interruption research](https://www.blackhat.com/presentations/bh-usa-09/ESSER/BHUSA09-Esser-PostExploitationPHP-SLIDES.pdf)
motivates tests for native operations that invoke user callbacks while holding
assumptions about mutable values. Error handlers, conversions and user handlers
can invalidate those assumptions. His [2010 code-reuse presentation](https://media.blackhat.com/bh-us-10/presentations/Esser/BlackHat-USA-2010-Esser-Utilizing-Code-Reuse-Or-Return-Oriented-Programming-In-PHP-Application-Exploits-slides.pdf)
adds deserialization-triggered magic methods and object-controlled call chains.
[His SPL type-confusion report](https://www.sektioneins.de/blog/14-08-27-unserialize-typeconfusion.html)
keeps application-level object injection distinct from engine memory corruption.

These produce audit hypotheses, not vulnerability claims about current runtimes:
mutate a checked value during a callback; reach a sensitive operation during
cleanup; deserialize an object whose initialization fails; bypass an Exception
handler with a different Throwable branch; or interrupt native cleanup with a
fatal bailout. Transfer those questions to other languages' coercions, getters,
finalizers, context managers, disposal hooks, lazy evaluation and FFI boundaries.
Confirm each runtime's rules before asserting that a cross-language variant exists.

## Reproduction

Run `uv run pytest -q tests/test_exceptions.py` for the bounded corpus, and the
full repository checks from `CONTRIBUTING.md` for integration. Snapshot changes
must be reviewed separately; never update snapshots during CI or mutation tests.
Run `uv run pytest -q tests/test_exception_runtime.py` for the optional PHP probe.
With the binary extra and LLVM tools installed, run
`uv run pytest -q tests/test_native_binary.py::test_exception_metadata_does_not_imply_recovered_exception_dispatch`
for the host compiled fixture. Missing optional tools produce a skip, not a
verified runtime or binary result.

Audit environment: tree-sitter 0.26.1, tree-sitter-language-pack 1.25.2, tree-sitter-sql 0.3.13. Bundled grammar sources are versioned with
this checkout. Runtime/ABI versions remain unverified unless separately recorded.
