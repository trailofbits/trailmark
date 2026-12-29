# Constraint annotations

Constraint annotations let an agent save a claim about an argument at one source
call site. They preserve the argument expression, source fingerprints, evidence,
assumptions, and the producer's justification. They do not infer constraints or
prove that a claim follows from the source. This API was added in v0.10.0.

Use `call_sites(name)` to inspect operands and current target bindings,
`annotate_constraint(...)` to save a claim, `constraints_of(name)` to check its
freshness, and `constraint_summary(name, parameter)` to combine incoming claims
under explicit assumptions. `constraint_support()` describes all registered
frontends and any unverified imported languages.

## Example

Save this as `demo/app.php`. The length check deliberately refers to `$string`.

```php
<?php
function foo(string $string, array $optional = []): string {
    if (strlen($string) === 35 && substr($string, 0, 3) === "v1:" && ctype_xdigit(substr($string, 3))) {
        return bar($string, $optional);
    }
    return baz($string, $optional);
}
function bar(string $value, array $options): string { return $value; }
function baz(string $value, array $options): string { return $value; }
```

After reviewing the guards, builtin bindings, and value passed at the call, an
agent can record its reasoning:

```python
from trailmark.models import (
    ArgumentRef, ConstraintBoolean, ConstraintEvidence, ConstraintLiteral,
    ConstraintPredicate, ConstraintSlice, SourceLocation,
)
from trailmark.query.api import QueryEngine

engine = QueryEngine.from_directory("demo", language="php")
site = next(site for site in engine.call_sites("foo")
            if any(binding["target_id"].endswith(":bar") for binding in site["bindings"]))
argument = ArgumentRef(0)
suffix = ArgumentRef(0, slices=(ConstraintSlice(3, None, "bytes"),))
predicate = ConstraintBoolean("and", (
    ConstraintPredicate(argument, "length", (ConstraintLiteral("integer", 35),), "bytes"),
    ConstraintPredicate(argument, "prefix", (ConstraintLiteral("bytes", b"v1:".hex()),), "bytes"),
    ConstraintPredicate(suffix, "charset",
                        (ConstraintLiteral("bytes", b"0123456789abcdefABCDEF".hex()),), "bytes"),
))
engine.annotate_constraint(
    "foo", site["id"], predicate,
    semantics="php-8.6:byte-strings",
    evidence=(ConstraintEvidence(
        SourceLocation(site["location"]["file_path"], 3, 4), site["source_sha256"]),),
    assumptions=("php_string_builtins",),
    source="llm",
)
claims = engine.constraints_of("foo")
summary = engine.constraint_summary("bar", 0, assumptions=(
    "complete_callers", "php_string_builtins", "accept_asserted_constraints",
    f"identity_parameter_value:{site['id']}:0",
))
optional_summary = engine.constraint_summary("bar", 1, assumptions=(
    "complete_callers", "php_string_builtins", "accept_asserted_constraints",
    f"identity_parameter_value:{site['id']}:1",
))
```

The first summary is conditional. The optional argument remains unconstrained.
Changing the check to `strlen($bar)` removes the basis for the length-35 claim
about `$string`. Keep that distinction; do not repair source typos while reasoning.
PHP's [`strlen`](https://www.php.net/manual/en/function.strlen.php) measures bytes.

## Grammar version 1

`ConstraintClaim.grammar_version` is `1`. Frozen model classes in
`trailmark.models.constraints` define the grammar; query dictionaries and full
snapshots serialize those fields without executable expressions.

| Model | Meaning |
| --- | --- |
| `ArgumentRef(index, receiver=False, slices=())` | A zero-based source operand; select the receiver with `index=None, receiver=True` |
| `ParameterRef(parameter, slices=())` | A zero-based callee parameter in a summary |
| `ConstraintSlice(start, stop, unit)` | A nonnegative, half-open slice, clamped at the sequence bounds; `None` means through the end |
| `ConstraintLiteral(sort, value)` | A typed `bytes`, `text`, `integer`, `real`, `boolean`, or `null` constant |
| `ConstraintPredicate(subject, operation, values, unit=None)` | A predicate over one subject |
| `ConstraintBoolean(operation, terms=())` | `true`, `false`, `and`, `or`, or unary `not` |
| `ClaimDependencies(call_site, bindings, signatures)` | SHA-256 digests of the source occurrence, target bindings, and caller plus target signatures |
| `ParameterForward(argument, parameter)` | An explicit claim that a whole source argument carries the indexed caller parameter unchanged |

Byte literals use lowercase hexadecimal. Text literals use Unicode code points.
Real constants must be finite. Booleans do not count as integer literals.
Sequence units are `bytes`, `codepoints`, `utf16_code_units`, or `elements`;
slice and predicate units must agree. The grammar performs no encoding conversion.
Sliced subjects remain sequences: byte slices require byte literals, text slices
require text literals, and numeric ranges or mapping types cannot describe a slice.

Predicate operations are:

- `type`: one text literal naming `bytes`, `text`, `integer`, `real`, `boolean`,
  `null`, `sequence`, or `mapping`.
- `equals`: one typed value; `one_of`: a nonempty finite set of same-sort values.
- `range`: two same-sort numeric values with inclusive bounds.
- `length`: one nonnegative integer for exact length, or two for inclusive bounds.
- `prefix`, `suffix`, and `charset`: one byte or text literal with matching units.
  `charset` constrains every element, so an empty sequence satisfies it; record
  a nonempty length separately when required.
- `contains`: one nonempty byte or text literal with matching units. Express its
  absence with `ConstraintBoolean("not", (contains_predicate,))`.

`and` and `or` take nonempty tuples. `not` takes one term. Ranges, slice bounds,
literal sorts, units, and operand references are validated. Arbitrary source
expressions, regular-expression engines, solvers, and general heap relationships
are outside this grammar. Preserve unsupported reasoning in an explanatory note
and leave the corresponding constraint unknown.

Byte `prefix`, `suffix`, `charset`, and `contains` predicates use `bytes`; their text forms
use `codepoints`. Length predicates and slices also support `utf16_code_units`
and `elements`. Stored expressions may nest up to 128 levels.

## Claims and summaries

The `constraint` annotation kind requires a typed `ConstraintClaim` payload.
It describes a claim about supplied values. A required `precondition` describes
an obligation and does not establish that a caller met it.

The annotation's `source` identifies its producer, such as `llm` or `manual`.
`asserted` is the default justification. `reviewed=True` records a review
attestation; neither status is a machine proof. Schema and provenance validation
do not promote either status to verified semantics.

Summaries conjoin accepted facts at each call site and disjoin alternative
incoming sites. They preserve argument correlations conservatively when projecting
onto one parameter. Negating a fact about another argument supplies no fact about
the selected argument. An unconstrained possible incoming path yields an unknown
summary. Boolean `false` and known semantic contradictions such as `length == 35`
together with `length == 36` produce the gap `unsatisfiable_incoming_constraint`
and an unknown summary. Contradiction detection is deliberately incomplete.
Claims cannot establish dead code or justify dismissing findings.
Claims must use the same semantics profile across all incoming sites. Trailmark
does not translate between profiles; a mixture yields an unknown summary with a
`conflicting_semantics_profiles` gap, while retaining the original claims.

The caller supplies these named assumptions only after checking their meaning:

- `complete_callers`: actual entries to this callee, with compatible dispatch,
  are exactly the inspected incoming call sites in this graph and source policy.
  Visibility alone does not establish this. Check callbacks, reflection, dynamic
  dispatch, FFI, external clients, and excluded or generated code.
- `accept_asserted_constraints`: include unreviewed claims in a conditional
  summary. The default excludes them.
- `exclude_external_entrypoint:NODE_ID`: exclude a known or candidate external
  entrypoint for a deliberately narrower analysis. It remains visible as an assumption.
- `argument_mapping:CALL_SITE_ID:PARAMETER_INDEX=ARGUMENT_INDEX`: attest a specific
  unchanged value transfer from an operand to a parameter where a frontend cannot
  establish it, including any coercions or narrowing. Indices are
  zero-based. Conflicting or invalid mappings remain unknown; an individual actual
  argument never substitutes for a variadic aggregate.
- `identity_parameter_value:CALL_SITE_ID:PARAMETER_INDEX`: establish that a mapped
  operand reaches a typed parameter without conversion. Typed PHP parameters may
  coerce values, so slot matching alone does not permit constraint propagation.

Each claim can require additional named assumptions, such as unshadowed builtins
or a deployment configuration. The summary includes a claim only when its
assumptions were supplied. Reviewed signature profiles cover Python, PHP, C, Go,
Rust, Java, Solidity, JavaScript, and TypeScript. A profile requires every formal
to match the unit's parameters in order, supported labels, and valid call arity.
Profiles do not resolve runtime dispatch: calls that still target proxies remain
unknown. Receivers remain separate from the declared formal slots.

Python methods and decorated functions still need explicit mapping assumptions.
A decorator can reorder arguments even for parameters before `/`. For those
parameters, `identity_parameter_value` alone cannot establish a mapping.
Unmodeled formals revoke the entire profile, including unnamed C or Solidity
parameters, Java varargs, Rust `self` or destructuring, and JavaScript/TypeScript
destructuring or rest parameters. PHP method profiles require public visibility;
nonpublic methods and magic `__call`/`__callStatic` dispatch retain gaps, including
inherited handlers. Unknown visibility does not establish a binding.

Slot matching and value preservation are separate checks. C conversions require
an identity attestation. Go integer, Boolean and string slots, Rust integer,
Boolean and character slots, Java `String` slots, and Solidity integer, Boolean
and address slots have narrow value profiles. Other typed slots retain conversion
gaps. JavaScript/TypeScript defaults and typed PHP parameters also retain conversion
gaps. An identity assumption must cover the actual conversion at that call.
In Go, a type declaration, alias or type parameter can shadow a predeclared
name. For example, `type int float32` can cause an integer argument to round.
Trailmark checks package declarations across inspected files in the same
directory and package. Shadowed types require an identity attestation even
when an alias happens to preserve the value.
These profiles describe the reviewed source; they do not replace a language type checker.
Unpacking, implicit inputs, defaults without a supplied operand, recovered syntax,
and missing call evidence retain explicit gaps.
Receiver claims are retained at their source sites; parameter summaries currently
project supplied argument operands only.

Operand regressions cover all runtime frontends, including the thirteen added
language rows. R commas and PowerShell spacing are separators, Lua member calls
retain their receiver, and Lean application chains retain each explicit argument.
Named Aiken, Lean and Julia operands keep their labels. PowerShell parameter tokens
such as `-Label` remain `implicit`: syntax alone cannot distinguish a switch from a
value-taking parameter, so the following expression is not silently paired with it.
Bash has no modeled formal parameter list; its source claims remain queryable,
but a parameter summary cannot invent slots for its implicit positional inputs.

When source operands contain non-UTF-8 bytes, `expression` and `syntax` use escaped
display text. Their `expression_bytes` and `syntax_bytes` fields retain the original
bytes as lowercase hexadecimal. The `source_encoding_unverified` gap prevents
callee summaries from treating this display as verified text.

Summaries return `conditional` or `unknown`, their assumptions and gaps, the
participating site IDs, semantics profiles, per-site `sites`, and proposed
`unblock` assumptions. There is no unconditional proof status. No automatic
inference pass runs in this milestone.

Each `SiteContribution` records the call-site ID, caller, location, status,
projected parameter predicate, gaps, proposed assumptions, and accepted claims.
Its `forwarded` tuple contains flat `ForwardedSummary` receipts for upstream
parameters: node and parameter IDs, predicate, status, gaps, assumptions, semantics,
call-site IDs and proposed assumptions. Receipts omit nested site trees so shared
wrapper graphs do not expand into repeated evidence trees. Query the named upstream
parameter separately when reviewing its individual incoming sites.
A missing occurrence keeps its incoming caller and edge location
with `call_site_id=None` and an explicit evidence gap. One unconstrained route
remains visible beside constrained routes and keeps the overall result unknown.
The flat `gaps` field remains the union of site and callee-level gaps.

`unblock` lists assumptions that could resolve recorded gaps; the engine never
accepts them automatically. Review each attestation before passing it back to
`constraint_summary(..., assumptions=...)`.

| Gap | Proposed assumption |
| --- | --- |
| `parameter_binding_unknown` | `argument_mapping:SITE:p=i`, proposing `i=p` when that explicit operand exists |
| `parameter_value_conversion_unknown` | `identity_parameter_value:SITE:p` |
| `asserted_constraint_not_accepted` | `accept_asserted_constraints` |
| `caller_completeness_unverified` | `complete_callers` for the requested callee; `complete_callers:NODE_ID` for an upstream wrapper |
| `known_external_entrypoint` or `entrypoint_evidence_unreviewed` | `exclude_external_entrypoint:NODE` |

Mapping proposals require particular care with receivers, named arguments and
defaults; edit the operand index when the proposed source-order mapping is
inaccurate. Missing or unpacked operands can leave gaps with no valid proposal.
Stale or absent source evidence requires renewed evidence rather than an
assumption. Adding a proposed assumption alone does not guarantee a useful
summary: other routes or gaps can still leave it unknown.

## Forwarding through wrappers

After reviewing value transfer, record `ParameterForward(ArgumentRef(i), p)` at a
source call to say that argument `i` carries caller parameter `p` unchanged. Both
indices are zero-based. This claim supports whole arguments; receivers and sliced
argument relations are rejected. Return-value facts and general relations between
operands remain unsupported. The engine never infers forwarding from source text.

For a wrapper example, save this as `wrappers/app.py`:

```python
def sink(value):
    return value

def wrapper(value):
    sink(value)

def entry(value):
    if isinstance(value, str) and value.startswith("safe:"):
        wrapper(value)
```

After reviewing this path and the builtin bindings, save the two distinct claims.
Use `wrapper_engine` for this example; later PHP examples continue to use `engine`
and `summary` from the first example.

```python
from trailmark.models import (
    ArgumentRef, ConstraintEvidence, ConstraintLiteral, ConstraintPredicate,
    ParameterForward, ParameterRef, SourceLocation,
)
from trailmark.query.api import QueryEngine

wrapper_engine = QueryEngine.from_directory("wrappers", language="python")
prefix = ConstraintPredicate(ArgumentRef(0), "prefix",
                             (ConstraintLiteral("text", "safe:"),), "codepoints")
for caller, callee, predicate in (
    ("entry", "wrapper", prefix),
    ("wrapper", "sink", ParameterForward(ArgumentRef(0), 0)),
):
    wrapper_site = next(site for site in wrapper_engine.call_sites(caller)
                        if any(binding["target_id"].endswith(f":{callee}")
                               for binding in site["bindings"]))
    wrapper_engine.annotate_constraint(caller, wrapper_site["id"], predicate,
        semantics="python:text", reviewed=True, assumptions=("python_string_builtins",),
        evidence=(ConstraintEvidence(SourceLocation(**wrapper_site["location"]),
                                     wrapper_site["source_sha256"]),))
wrapper_assumptions = (
    "complete_callers", "complete_callers:app:wrapper", "python_string_builtins",
)
wrapper_summary = wrapper_engine.constraint_summary(
    "sink", 0, assumptions=wrapper_assumptions, max_depth=8,
)
wrapper_query = ConstraintPredicate(ParameterRef(0), "prefix",
                                    (ConstraintLiteral("text", "safe:"),), "codepoints")
assert wrapper_engine.constraint_entails("sink", 0, wrapper_query,
    assumptions=wrapper_assumptions)["result"] == "yes"
assert wrapper_summary["status"] == "conditional" and not wrapper_summary["gaps"]
```

Every upstream wrapper needs its own scoped `complete_callers:NODE_ID` assumption.
The root's `complete_callers` applies only to the requested callee; its scoped form
also works. Review all incoming paths and external entries at each wrapper.
Summaries return proposed scoped assumptions in `unblock`; they never adopt them.
Forwarding remains subject to argument binding, value-conversion checks, accepted
claim assumptions and consistent semantics profiles. Negating a forwarding relation
does not justify negating upstream facts and remains unknown.

`constraint_summary`, `constraint_entails`, and `check_preconditions` all accept
`max_depth=8`, with an integer range of 0 through 32. Depth zero retains direct
claims and stops forwarding. A stopped route has `forwarding_depth_exceeded`;
a repeated parameter on the current path has `forwarding_cycle`. The depth limit
takes precedence when no traversal budget remains. Unknown upstream summaries add
`forwarded_summary_unknown`. Independent local claims can still constrain a route;
all upstream gaps and proposed assumptions remain visible.

Traversal uses an explicit stack. Cached summaries respect both remaining depth
and the current cycle ancestry, so shared routes cannot borrow a larger budget or
reuse an outcome blocked by a different ancestor. Derived predicates allow at most
128 levels and 16,384 nodes. Larger expressions become unknown with
`summary_nesting_exceeded` or `summary_size_exceeded`; accepted source evidence
remains visible. Identical Boolean terms are combined without merging their
source-site records or claim provenance.

## Entailment and typed preconditions

`constraint_entails(name, parameter, predicate, *, assumptions=(), max_depth=8)`
compares a `ParameterRef` predicate with the incoming summary. It returns
`result` (`yes`, `no`, or `unknown`), `summary_status`, `gaps`, and `sites`.
Each site retains its contribution fields and its own `result`. Preserve the
assumptions and summary status when reporting a result: `yes` is conditional
on accepted evidence and the caller's explicit assumptions.

Every feasible incoming alternative must agree before the overall result can
be `yes` or `no`. A mixture of agreeing and disagreeing alternatives gives
`unknown`. Inconsistent evidence alone also gives `unknown`.
The reasoner expands conjunctions and alternatives into at most 64 conjunctions,
with at most 128 levels of predicate nesting. Exceeding either limit gives
`unknown`. Unsupported negations, multi-alternative queries, mixed sorts, and
mixed units also give `unknown`. No encoding conversion or source inference runs.

Supported decisions use these deliberately incomplete rules:

| Query | `yes` when the incoming domain… | `no` when the incoming domain… |
| --- | --- | --- |
| `equals v` | contains exactly `v` | excludes `v` |
| `one_of V` | has a finite set contained in `V` | excludes every member of `V` |
| `range` or `length` | has an interval contained in the query | has a disjoint interval |
| `prefix` or `suffix` | extends the requested affix | has an incompatible affix, insufficient length, or incompatible charset |
| `charset C` | permits only elements in `C` | requires a nonempty value from a disjoint charset, or a known character outside `C` |
| `contains c` | has a prefix, suffix, or required substring containing `c` | excludes `c`, lacks its characters, or is too short |
| `type t` | explicitly records `t` | never |

Finite sets are filtered by the other compatible facts before comparison.
A prefix `p` and a tail charset on `[len(p):]` establish a whole-value charset
of `set(p)` plus that tail charset. For the PHP example above, after the same
reviewed assumptions have been supplied:

```python
from trailmark.models import ParameterRef

no_crlf = ConstraintBoolean("not", (
    ConstraintPredicate(ParameterRef(0), "contains",
                        (ConstraintLiteral("bytes", b"\r\n".hex()),), "bytes"),
))
decision = engine.constraint_entails("bar", 0, no_crlf,
    assumptions=summary["assumptions"])
assert decision["result"] == "yes"
assert decision["summary_status"] == "conditional"
```

`annotate_precondition(name, parameter, predicate, *, semantics, assumptions=(),
source="manual", description="Input precondition")` saves a typed policy.
`Annotation.requirement` contains its `ConstraintRequirement`: the selected
parameter, predicate, signature digest, semantics profile, assumptions, and
grammar version 1. Only `precondition` annotations accept this payload; existing
prose preconditions keep their interface. Policies can use only the selected
callee parameter, including its slices.

[Source contracts](python-api.md#source-contracts) preserve the written
clauses for inspection. They have no typed policy, so `check_preconditions`
skips them. A parsed `assumption` never supplies an accepted assumption to a
constraint check. Use `annotations_of` to inspect a clause, and query
`contract_candidate` separately for unresolved framework names. To check
a supported predicate against caller evidence, add a typed policy explicitly.

`check_preconditions(name, *, assumptions=(), max_depth=8)` returns each typed
policy's description, source, requirement, status, gaps, summary status, and
per-site results. A changed declaration signature makes the policy `stale`,
including when its parameter was removed. Snapshots retain stale policies.
Saved policy assumptions are never accepted automatically: supply them after
review, or the check remains `unknown` with `precondition_assumptions_unsatisfied`.
An incompatible evidence semantics profile gives `precondition_semantics_mismatch`.
The `max_depth` option bounds the same wrapper traversal used by summaries.

## Identity and persistence

Call-site identity includes caller, language, source span, source-file SHA-256
digest, and a portable `source_key`: the selected root name and its relative POSIX
file path. The caller's within-file name identifies its scope; the source key
identifies the file, independently of checkout-derived module prefixes.
Single-file analyses use the root name `root` and the file's basename.
Identical trees with the same root names retain their IDs across checkout paths;
differently named roots remain distinct. Locations keep absolute paths for display
and digest lookup. Repeated calls to one callee remain distinct. Target rebinding
does not rename a source occurrence, but invalidates dependent claims.

`active` means the claim's local dependencies and cited source evidence match
this graph snapshot. `ConstraintClaim.dependencies` records separate SHA-256
digests for call syntax, receiver, operands, execution and gaps; target bindings,
confidence and deferred status; and caller plus target kinds, parameters and binding profiles.
The digests use canonical JSON without absolute paths. Unrelated file edits and
other graph metadata changes preserve claims whose local evidence is unchanged.
Signature receipts include the caller; regenerate receipts produced by
earlier development versions before reusing them in v0.10.0.
Freshness compares saved source receipts. Use
`QueryEngine.from_snapshot(snapshot, verify_sources=True)` when claims must match
current source files. Historical snapshots remain usable without those files.

Summaries use current local evidence without hashing the entire graph. The v0.10.0
summary format no longer includes `graph_fingerprint`; persisted claims carry their
own dependency digests. After directly editing nodes or edges, call
`GraphStore.rebuild_index()` to refresh topology and call-site binding indexes.
Ordinary annotations and named subgraphs preserve source claims.

New external-entry evidence is a summary gap, `entrypoint_evidence_unreviewed`.
The summary recomputes this gap independently of claim freshness. Check the
evidence, then use `exclude_external_entrypoint:NODE_ID` only for an explicitly
narrower analysis; that assumption remains in the result. Caller completeness
still requires a separate explicit assumption.

Full analysis snapshots use **snapshot format 2** and preserve call sites,
parameter binding modes, and typed annotations. Format-1 snapshots are rejected;
reparse their sources with this Trailmark version because the older format lacks
operand and binding evidence. The lightweight `to_json()`
export continues to omit annotations and full call-site evidence.

Changed local dependencies make stored claims stale rather than deleting them.
`constraints_of()` includes `stale_reasons`: `call_site_missing`,
`call_site_changed`, `evidence_file_missing`, `evidence_file_changed`,
`binding_changed`, or `signature_changed`. Summaries exclude stale claims.
Historical supporting evidence can refer to a changed or excluded source file.
Reloading preserves that evidence and keeps its claim inactive. New claims require
current evidence. Reparsing a changed call creates a new occurrence ID; annotations
are not migrated to that occurrence automatically. Portable IDs do not transfer
claims between parses; a fresh parse has no claims until an agent supplies them.
Missing-node reads return empty results. Invalid subjects, ownership, grammar,
evidence references, and conflicting source identities raise `ValueError`.

## Portable claim files

`export_claims()` returns an artifact with `format="trailmark.constraint_claims"`,
`claims_version=1`, `grammar_version=1`, and a `claims` array. Its version is
independent of the Trailmark version and snapshot format. Each record retains its
caller, description, producer, claim dependencies, predicate, assumptions and
justification, plus a source-site hint for review.

Evidence uses named-root `source_key` pairs, including files that have no call
sites. Export resolves paths from the graph's persisted source manifest.
Import uses the same root names and relative layout in the destination checkout;
absolute checkout paths may change. Files with the same relative name in different
roots remain distinct. Unknown roots, traversal paths and conflicting file
ownership raise `ValueError`. Evidence outside the recorded roots cannot be
exported as a portable artifact.
Merged graphs retain each component's named roots, including after snapshot
reload. A root name must identify the same path throughout the merged graph.

```python
import json
from pathlib import Path

Path("claims.json").write_text(json.dumps(engine.export_claims()))
reparsed = QueryEngine.from_directory("demo", language="php")
report = reparsed.import_claims(json.loads(Path("claims.json").read_text()))
assert report["imported"] == 1
assert not report["stale"] and not report["orphaned"]
```

`import_claims(records)` validates the complete artifact before changing the
graph. Its report contains `imported` and `duplicates` counts, `stale` records
with their specific `stale_reasons`, and `orphaned` records with at most five
candidate call sites. Imported counts include attached stale records; those
remain inactive. Re-importing the same claim is idempotent, including duplicates
within one artifact. Independent producer attribution remains distinct.
Each candidate includes its current call-site `id` for review. Root and ownership
validation also applies to orphaned records; an invalid record rejects the entire
import before any claims are attached.

Imported claims are always `asserted`. `ConstraintClaim.provenance` retains the
original producer and justification, including a previous review attestation.
Import never supplies `accept_asserted_constraints` or other saved assumptions.
An independently saved local review is retained when import identifies a duplicate.

Only an exact saved occurrence ID can attach a claim. Relocation candidates must
match the caller and file, plus at least one callee or operand expression.
Candidates are never activated automatically. Review moved code and record a new
claim before using it. Exporting a historical claim whose call-site receipt is
already missing retains the owner's file and declaration line, but cannot restore
the lost syntax, callee or operand hints.

## CLI and rendering

The `trailmark constraints` commands parse current source and load only the
sidecar files named by `--claims`. They retain no state between invocations.

```bash
trailmark constraints import src -l auto --claims claims.json --json
trailmark constraints list src -l auto --claims claims.json --node caller --json
trailmark constraints summary src -l auto --claims claims.json --node target --parameter 0 \
  --assume accept_asserted_constraints --assume complete_callers --max-depth 8 --json
trailmark constraints export src -l auto --claims claims.json --output refreshed-claims.json
```

Choose assumptions only after reviewing their requirements. Import does not
accept saved assumptions. Inspect the import report before exporting: exports
contain attached claims, including stale claims, while orphan candidates remain
inactive and appear only in the import report. See the [CLI reference](cli.md#trailmark-constraints).

`constraints_of()` and query summaries include a `rendered` display beside the
typed predicate. `trailmark.query.constraint_render.render_constraint()` also
renders a typed expression directly. It names argument subjects as `arg[I]`,
summary parameters as `p[I]`, and receivers as `receiver`. Slices use half-open
bounds. Forwarding uses `arg[I] ← caller.p[J]` to distinguish caller parameters
from callee summary subjects. Lengths and sequence predicates retain explicit units. Byte literals use
`b"..."` with `\xNN` escapes for control bytes, quotes, backslashes and non-ASCII
bytes. Named charset classes are `digits`, `hex_lower`, `hex_upper`, `hex`, and
`ascii`; other sets retain their literal characters.

Boolean grouping remains explicit, for example
`(len(p[0]) == 35 bytes ∧ prefix(p[0], b"v1:") bytes ∧ p[0][3:] bytes ⊆ hex bytes)`.
Rendering is bounded at 128 levels, 16,384 expressions and 131,072 characters.
Larger displays return `… (rendering limit exceeded)` and keep the typed predicate
intact. Display text never replaces the typed predicate, assumptions or gaps.
## Caller inventory

Use `caller_inventory(name)` before choosing a caller-completeness assumption.
Its incoming records preserve edge confidence, deferred attributes and available
call-site syntax, arguments and locations. Calls with no stored occurrence keep
their edge and return `null` for the site fields. Reference edges remain separate
from observed calls.

Unresolved or uncertain occurrences may appear as heuristic candidates with
`name_match`, `dynamic_callee`, or `dispatch_primitive` reasons. The fixed dispatch
table covers PHP `call_user_func`, `call_user_func_array`, `forward_static_call`,
`forward_static_call_array`, `invoke` and `invokeArgs`; Python `getattr`;
JavaScript/TypeScript `apply`, `call` and `Reflect.apply`; and Java `invoke`.
Candidates do not assert a target and are not an exhaustive caller list.

The inventory also includes entrypoint tags, entrypoint evidence and declared
visibility. PHP methods record `php_visibility`, defaulting to `public` when no
modifier appears; free functions have no visibility attribute. Neither visibility
nor an empty candidate list attests completeness. Reading an inventory never
changes annotations, entrypoint tags or `complete_callers` assumptions.

## Agent workflow

1. Establish the source roots, exclusions, language versions, parse diagnostics,
   and frontend capability limits. Verify current sources before reusing a snapshot
   for a current-code claim.
2. Select an exact caller and source occurrence with `call_sites()`. Inspect raw
   operands, binding confidence, receivers, unpacking, and remaining gaps.
3. Trace each argument's value through the controlling path. Check guard dominance,
   short-circuit behavior, early returns, exceptions, aliases, reassignment,
   callbacks, and side effects between validation and use. An else path negates
   the whole condition; it does not negate every conjunct separately.
4. Confirm validator identity and semantics. Record byte, code-point, code-unit,
   integer-width, overflow, locale, and deployment assumptions where relevant.
5. Save only supported predicates with source spans and named assumptions. Keep
   unrelated arguments unconstrained and leave agent claims asserted by default.
6. Before drawing callee-wide conclusions, audit all incoming paths and external
   entry routes. Request a conditional summary with the assumptions actually
   established. Report its gaps and justification limits alongside the result.
7. After code, bindings, signatures, policy, or caller inventory changes, recompute
   and review stale claims. A stored annotation is reusable reasoning evidence,
   not permission to suppress a security finding automatically.

## Frontend matrix

Every row is a capability disposition. `partial` records supported source forms,
not complete language coverage. Specification and schema relationships do not
become runtime calls. Miden's stack inputs remain implicit; Rust/Verus recovered
macro calls and other unavailable syntax retain gaps. Automatic inference is
unsupported for invocation frontends and not applicable to declarative inputs.

<!-- frontend-matrix -->

| Frontend | Call sites | Operand syntax | Parameter binding |
| --- | --- | --- | --- |
| aiken | partial | partial | unsupported |
| bash | partial | partial | unsupported |
| c | partial | partial | partial |
| c_sharp | partial | partial | unsupported |
| cairo | partial | partial | unsupported |
| circom | partial | partial | unsupported |
| cpp | partial | partial | unsupported |
| dafny | partial | partial | unsupported |
| dart | partial | partial | unsupported |
| erlang | partial | partial | unsupported |
| fstar | partial | partial | unsupported |
| func | partial | partial | unsupported |
| go | partial | partial | partial |
| graphql | not_applicable | not_applicable | not_applicable |
| haskell | partial | partial | unsupported |
| java | partial | partial | partial |
| javascript | partial | partial | partial |
| julia | partial | partial | unsupported |
| kotlin | partial | partial | unsupported |
| lean | partial | partial | unsupported |
| lua | partial | partial | unsupported |
| masm | partial | unsupported | unsupported |
| move | partial | partial | unsupported |
| objc | partial | partial | unsupported |
| perl | partial | partial | unsupported |
| php | partial | partial | partial |
| powershell | partial | partial | unsupported |
| proto | not_applicable | not_applicable | not_applicable |
| proverif | not_applicable | not_applicable | not_applicable |
| python | partial | partial | partial |
| r | partial | partial | unsupported |
| rego | partial | partial | unsupported |
| rocq | not_applicable | not_applicable | not_applicable |
| ruby | partial | partial | unsupported |
| rust | partial | partial | partial |
| solidity | partial | partial | partial |
| sql | unsupported | unsupported | unsupported |
| sway | partial | partial | unsupported |
| swift | partial | partial | unsupported |
| tact | partial | partial | unsupported |
| tamarin | not_applicable | not_applicable | not_applicable |
| thrift | not_applicable | not_applicable | not_applicable |
| tlaplus | not_applicable | not_applicable | not_applicable |
| typescript | partial | partial | partial |
| vb | partial | partial | unsupported |
| whyml | partial | partial | unsupported |
| zig | partial | partial | unsupported |
