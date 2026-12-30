"""Regression tests that keep README.md and docs/ in sync with the code.

Three kinds of checks live here:

- Inventories compare what the code exposes (CLI flags, QueryEngine methods,
  enum values, languages) with what the guides document.
- Executable examples run snippets taken from the docs and compare the
  results with what the surrounding prose claims.
- Pinned contracts tie specific statements of behavior to the guide that
  documents them, so moving or deleting a caveat is a deliberate change.

Text comparisons collapse whitespace, so rewrapping a paragraph never breaks
a test.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import re
import tomllib
from enum import Enum
from fractions import Fraction
from functools import cache
from pathlib import Path
from typing import cast

import pytest

import trailmark
from trailmark.cli import _add_binary_options, build_parser
from trailmark.models.annotations import AnnotationKind, AssetValue, EntrypointKind, TrustLevel
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind, NodeOrigin
from trailmark.parse import _LANGUAGE_EXTENSIONS, parse_directory, parse_file, supported_languages
from trailmark.plugins import PARSER_API_VERSION, ParseRequest, ParserPlugin, ParserSource
from trailmark.query.api import QueryEngine


def _find_repo_root() -> Path:
    """Locate the repo root by walking up until we find README.md + pyproject.toml.

    Supports running documentation checks from isolated source checkouts.
    """
    for candidate in Path(__file__).resolve().parents:
        if (candidate / "README.md").exists() and (candidate / "pyproject.toml").exists():
            return candidate
    msg = "Could not locate repo root (README.md + pyproject.toml)"
    raise RuntimeError(msg)


REPO_ROOT = _find_repo_root()
README = REPO_ROOT / "README.md"
PYPROJECT = REPO_ROOT / "pyproject.toml"
DOCS = REPO_ROOT / "docs"
REPO_URL_PREFIX = "https://github.com/trailofbits/trailmark/blob/main/"
LINKED_FILES = (
    "README.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    *sorted(f"docs/{path.name}" for path in DOCS.glob("*.md")),
)


@cache
def _raw(relative: str) -> str:
    return (REPO_ROOT / relative).read_text()


@cache
def _flat(relative: str) -> str:
    """Return a document with every whitespace run collapsed to one space."""
    return " ".join(_raw(relative).split())


def _flatten(text: str) -> str:
    return " ".join(text.split())


def _code_block_after(relative: str, marker: str, language: str) -> str:
    """Return the first fenced code block of ``language`` that follows ``marker``."""
    text = _raw(relative)
    start = text.index(marker)
    match = re.compile(rf"```{language}\n(.*?)```", re.DOTALL).search(text, start)
    assert match, f"No ```{language} block after {marker!r} in {relative}"
    return match.group(1)


@pytest.fixture(scope="module")
def pyproject_data() -> dict[str, object]:
    return tomllib.loads(PYPROJECT.read_text())


# ── Pinned contracts ──────────────────────────────────────────────────

PINNED_CONTRACTS: tuple[tuple[str, str], ...] = (
    ("docs/ci-and-release.md", "publication workflow uses the same staging action"),
    (
        "docs/ci-and-release.md",
        "Only the first mutation baseline on a push to main writes this cache",
    ),
    ("docs/ci-and-release.md", "Package and release builds generate their own sources"),
    (
        "docs/mutation-testing.md",
        "retaining every test as fallback and validating each complete neutral order",
    ),
    ("README.md", "Inspect explicit preconditions and postconditions with source spans"),
    ("docs/python-api.md", "Each description preserves the complete clause"),
    ("docs/python-api.md", "`parser:dafny`"),
    ("docs/python-api.md", "Use the same Trailmark build to write and read contract snapshots"),
    ("docs/graph-model.md", "`Annotation.location` is optional"),
    ("docs/graph-model.md", "The optional `enclosing_location` spans the containing syntax"),
    ("docs/constraints.md", "They have no typed policy"),
    ("docs/languages.md", "Named and default constructors in `new C(...)`"),
    ("docs/languages.md", "A module's `refines` clause references its parent"),
    ("README.md", "Verus specifications without bodies"),
    ("README.md", "Rust and Verus closures own their verification clauses"),
    ("docs/languages.md", "Verus clauses retain `cfg` guards"),
    ("docs/languages.md", "Constant initializers can also own assertions"),
    ("docs/languages.md", 'an assumption with `keyword="expect"`'),
    ("docs/languages.md", "The shorthand `Lemma p` supplies a postcondition"),
    ("docs/languages.md", "Named results such as `: (r:int)`"),
    ("docs/parser-coverage.md", "It follows `self::`, `super::` and `crate::`"),
    ("docs/parser-coverage.md", "Both `spec increment` and `spec increment(a: address)`"),
    ("docs/parser-coverage.md", "A decorator saved before the assignment"),
    ("docs/parser-coverage.md", "Conditional imports of a verification call or macro"),
    ("docs/parser-coverage.md", "When a conditional assignment leaves the decorator"),
    ("docs/python-api.md", "Conditional imports can leave a framework ambiguous"),
    ("docs/languages.md", 'Loop clauses stay on the function with `scope="loop"`'),
    ("docs/languages.md", "A `#[verifier::type_invariant]` spec predicate"),
    ("docs/languages.md", "`reference_context` set to `contract` or `proof`"),
    ("docs/languages.md", "inside quantifiers and closures in a proof or contract"),
    ("docs/parser-coverage.md", "When matching a Kani call or a Verus proof reference"),
    ("docs/languages.md", "use verus as checked;"),
    ("docs/languages.md", "An earlier invocation keeps its binding"),
    ("docs/languages.md", "`vstd::prelude::verus!` bypasses textual shadowing"),
    ("docs/languages.md", "`use {::verus as checked};` bypasses a local `verus` macro"),
    ("docs/languages.md", "`signature`, `axiom` or `assume_specification`"),
    ("docs/languages.md", "Trailmark omits bodyless signatures that lack recognized clauses"),
    ("docs/graph-model.md", "A `specification` node owns source clauses"),
    ("docs/graph-model.md", "class declares `T` and the method declares `U`"),
    ("docs/python-api.md", "A bodyless Verus declaration can own clauses"),
    ("docs/languages.md", "in the result computation type remain"),
    ("docs/languages.md", "Bare exception lists supply an `exceptional_condition`"),
    ("docs/languages.md", "direct parameter and result refinements"),
    ("docs/languages.md", "signature retains the assumption and its own clauses"),
    ("docs/languages.md", "subset and newtype predicates"),
    ("docs/python-api.md", "A precondition search excludes them"),
    ("docs/python-api.md", "zero-based UTF-8 byte columns"),
    ("docs/graph-model.md", "ignoring both source positions"),
    ("docs/graph-model.md", "Compound signatures can name more than one local declaration"),
    ("docs/graph-model.md", "in the nearest enclosing block before the module"),
    ("docs/graph-model.md", "`rust_scoped_type_names` lists the bare names"),
    ("docs/graph-model.md", "This lookup skips qualified paths"),
    ("docs/parser-coverage.md", "## Verification clauses"),
    ("docs/parser-coverage.md", "a single direct wildcard import"),
    ("docs/parser-coverage.md", "an identified framework or Kani proof harness"),
    ("docs/parser-coverage.md", "use kani::contracts::requires as gate;"),
    ("docs/parser-coverage.md", "Importing `kani::contracts::*` alone does not identify"),
    ("README.md", "Query unresolved contract candidates separately"),
    ("docs/parser-coverage.md", "Move retains `requires` and `ensures`"),
    (
        "docs/parser-coverage.md",
        "Only inline spec blocks supply `assert`, `assume` and `decreases`",
    ),
    ("docs/parser-coverage.md", "Unresolved refinements stay on the module"),
    ("docs/python-api.md", "`to_snapshot()` returns a separate JSON format"),
    ("docs/python-api.md", "Loading does not reparse, import, or execute target source"),
    ("docs/python-api.md", "`verify_sources=True`"),
    ("docs/graph-model.md", "an unavailable or ambiguous Python base never falls back"),
    ("docs/graph-model.md", "Go containment resolves receiver declarations"),
    ("docs/graph-model.md", "generic parameter hides an unrelated type of the same name"),
    ("docs/graph-model.md", "FunC atomic and polymorphic types cannot bind to foreign classes"),
    ("docs/parser-coverage.md", "Go gives direct callback arguments to selector calls"),
    ("docs/parser-coverage.md", "the creator owns the `append` call"),
    ("docs/parser-coverage.md", "Failure traces stop at this edge with `unknown_execution`"),
    ("docs/parser-coverage.md", "These nodes own their calls and branches"),
    ("docs/parser-coverage.md", "a function literal returned as the sole result"),
    ("docs/parser-coverage.md", "Rust closures inside functions and methods"),
    ("docs/entrypoint-patterns.md", "including unnamed parameters in C23"),
    ("docs/entrypoint-patterns.md", "an ellipsis disqualifies the definition"),
    ("docs/call-resolution.md", "the closure owns the call to `render`"),
    ("docs/entrypoints.md", "Unary gRPC methods require an embedded server stub"),
    ("docs/entrypoints.md", "stable local aliases"),
    ("docs/entrypoint-patterns.md", "Grouping parentheses preserve the HTTP handler binding"),
    (
        "docs/entrypoint-patterns.md",
        "its address blocks resolution, even inside a branch or closure",
    ),
    ("docs/entrypoints.md", "`axum.route`, `actix-web.route` and `warp.route`"),
    ("docs/entrypoints.md", "Direct closures bind by source position"),
    ("docs/entrypoints.md", "An immutable local alias can bind to the named handler"),
    (
        "docs/entrypoint-patterns.md",
        "initializer and keeps `selected` in the registration evidence",
    ),
    ("docs/entrypoint-patterns.md", "Mutable bindings, alias chains and computed handler values"),
    ("docs/entrypoints.md", "Ktor requires a routing import"),
    ("docs/entrypoints.md", "An object or companion method needs [`@JvmStatic`]"),
    ("docs/entrypoint-patterns.md", "a unique top-level extension with a Ktor receiver"),
    (
        "docs/entrypoint-patterns.md",
        "An explicitly imported verb can also appear in `with(server)`",
    ),
    ("docs/entrypoints.md", "Inline modules and path overrides block conventional file lookup"),
    ("docs/entrypoint-patterns.md", "single-file Cargo targets under `src/bin`"),
    ("docs/entrypoint-patterns.md", "keeps that type across a plain assignment"),
    ("docs/entrypoints.md", "a known local factory return takes precedence"),
    ("docs/entrypoints.md", "a function declaration or a callable `const`"),
    ("docs/entrypoints.md", "Script and module functions named `main` qualify for startup"),
    ("docs/parser-coverage.md", "after the last matching `end`"),
    ("docs/parser-coverage.md", "syntax errors only inside delimited function bodies"),
    ("docs/parser-coverage.md", "An unshadowed `@static if` retains declarations"),
    ("docs/call-resolution.md", "Calls to conditional definitions remain uncertain"),
    ("docs/entrypoints.md", "`ktor.route` evidence records the verb"),
    ("docs/entrypoint-patterns.md", "returning `IActionResult` can match by convention"),
    ("docs/entrypoint-patterns.md", "A field typed `WebApplication` needs a file-level"),
    ("docs/entrypoints.md", "Apple delegate callbacks require instance methods"),
    ("docs/entrypoints.md", "`AppKit.NSApplication`, `UIKit.UIApplication` and `UIKit.UIScene`"),
    ("docs/entrypoints.md", "launch preparation and completion, background fetch"),
    ("docs/entrypoints.md", "Swift `static`, `class` and `@nonobjc` methods do not qualify"),
    ("docs/entrypoints.md", "tests/fixtures/entrypoints/README.md"),
    ("docs/entrypoints.md", "rule `python.main_module` identifies the call site and target"),
    ("docs/entrypoints.md", "a recognized guard keeps `python.main_guard`"),
    ("docs/entrypoints.md", "`vapor.route` checks typed router parameters"),
    ("docs/entrypoints.md", "`routes.get(use: index)`"),
    ("docs/entrypoints.md", "For `webSocket`, `onUpgrade:` accepts a closure"),
    ("docs/entrypoints.md", "method taking `Request` then `WebSocket`"),
    ("docs/entrypoints.md", "Parentheses can group a callback."),
    ("docs/entrypoints.md", "`swiftui.open_url` binds"),
    ("docs/entrypoints.md", "only that method keeps the Swift `main_name` fallback"),
    ("docs/entrypoints.md", "Selecting this default also removes unrelated Swift CLI fallbacks"),
    ("docs/entrypoints.md", "`swiftui.app` records the attribute on the type"),
    ("docs/entrypoints.md", "An explicit zero-argument type method `main` takes precedence"),
    ("docs/entrypoints.md", "Regal `report contains` rules"),
    ("docs/entrypoints.md", "top-level `onRequest` whose first positional parameter"),
    ("docs/entrypoints.md", "a prefix such as `api` in `api.RequestContext`"),
    ("docs/entrypoints.md", "[`as _`](https://dart.dev/language/libraries) as a wildcard"),
    ("docs/entrypoints.md", "[`_middleware.dart`](https://dart-frog.dev/basics/middleware/)"),
    ("docs/entrypoints.md", "`HTTP.listen` or `HTTP.listen!`"),
    ("docs/entrypoints.md", "`import HTTP as H` and `import HTTP: listen! as start`"),
    ("docs/entrypoints.md", "one positional request or stream without mandatory"),
    ("docs/call-resolution.md", "`H.listen!(respond, 8080)` can supply `script.handler`"),
    ("docs/entrypoints.md", "`love.run`, `love.update` and `love.draw`"),
    ("docs/entrypoints.md", "Here only `game.draw` receives a LÖVE tag."),
    ("docs/entrypoints.md", "`wheelmoved`, `touchpressed`, `touchreleased` and `touchmoved`"),
    ("docs/languages.md", "LÖVE 11.5 callbacks"),
    ("docs/entrypoint-patterns.md", "Qualified `Servant.Server` also matches"),
    ("docs/entrypoint-patterns.md", "a, b :: Config -> (Http.Server Api)"),
    ("docs/entrypoint-patterns.md", "This table selects `getHealth` and `handlePingR`"),
    ("docs/entrypoints.md", "flat inline route table"),
    ("docs/entrypoint-patterns.md", "can also export `websocket_handle/2`"),
    ("docs/entrypoint-patterns.md", "io.awspring.cloud.messaging.listener.annotation.SqsListener"),
    ("docs/parser-coverage.md", "Lean can recover a trailing unindented IO definition"),
    ("docs/parser-coverage.md", "Swift can retry a simple"),
    ("docs/parser-coverage.md", "single-line `component!` declarations and impl aliases"),
    ("docs/parser-coverage.md", "Aiken can retry a validator file"),
    ("docs/call-resolution.md", "`Base.Experimental.@sync`"),
    ("docs/languages.md", "including public impl methods"),
    ("docs/entrypoint-patterns.md", "Unnamed parameters count toward the signature"),
    ("docs/entrypoint-patterns.md", "Reads take `uv_stream_t *`, `ssize_t` and `const uv_buf_t *`"),
    ("docs/entrypoints.md", "`libuv.stream` rule checks the third argument"),
    ("docs/entrypoints.md", "C startup names at global scope"),
    ("docs/entrypoints.md", "`qt.connect` matches selected Qt input signals"),
    ("docs/entrypoints.md", "`c.constructor` and `cpp.constructor` rules"),
    ("docs/entrypoints.md", "`objc.load` points to the selector"),
    ("docs/entrypoints.md", "These native hooks leave `runtime_activation` unresolved"),
    ("docs/languages.md", "Qt slots can resolve across C++ files in one directory"),
    ("docs/entrypoints.md", "Parentheses can group the registrar, signal, context or callback."),
    ("docs/entrypoints.md", "`&(Window::submit)` for a nonstatic member function."),
    ("docs/languages.md", "`Sub Push() Implements ILog.Write, ISink.Send` keeps `Push`"),
    ("docs/languages.md", "type-level `Implements` clause adds interface relationships"),
    ("docs/languages.md", "An axum, actix-web or warp builder"),
    ("docs/entrypoint-patterns.md", "At least one must come from the stub package"),
    ("docs/entrypoint-patterns.md", "Both packages must share the same nearest `go.mod`"),
    ("docs/entrypoint-patterns.md", "A same-file factory can also bind"),
    ("docs/entrypoint-patterns.md", "both branches must lead to a router"),
    ("docs/entrypoint-patterns.md", "single-field tuple struct"),
    ("docs/entrypoint-patterns.md", "delete|options|query|any|match"),
    ("docs/entrypoint-patterns.md", "introduced `Route::query` for the HTTP `QUERY` method"),
    ("docs/entrypoint-patterns.md", "`warp::fs::dir`"),
    ("docs/entrypoint-patterns.md", "must start with a warp path or verb filter"),
    ("docs/entrypoint-patterns.md", "Trailmark tags the trailing verb lambda"),
    ("docs/entrypoint-patterns.md", "An async main attribute on `async fn main()`"),
    ("docs/entrypoint-patterns.md", "`#[actix_rt::main]` and `#[rocket::main]`"),
    ("docs/entrypoint-patterns.md", r"`Sensio\Bundle\FrameworkExtraBundle\Configuration\Route`"),
    ("docs/entrypoint-patterns.md", "using that legacy class does not qualify"),
    ("docs/entrypoint-patterns.md", "use tokio::main as launch;"),
    ("docs/entrypoint-patterns.md", "A local module can hide a crate name"),
    ("docs/entrypoint-patterns.md", "launcher supplied only through `cfg_attr`"),
    ("docs/entrypoints.md", "Grouping parentheses preserve the callback."),
    ("docs/entrypoints.md", "its own `onOpenURL` in the same file"),
    ("docs/entrypoint-patterns.md", "The second argument supplies buffers"),
    ("docs/entrypoint-patterns.md", "String-based connections and custom signals do not match"),
    ("docs/parser-coverage.md", "at most 64 syntactic source profiles"),
    ("docs/parser-coverage.md", "Function-body calls are never removed as annotations"),
    ("docs/entrypoints.md", "`main` and `recv_internal` both receive internal messages"),
    ("docs/parser-coverage.md", "4 KiB and 32 parenthesis levels"),
    ("docs/parser-coverage.md", "`trailing_annotation` role"),
    ("docs/parser-coverage.md", "still rejects recovered C++ and Objective-C source"),
    ("docs/parser-coverage.md", "already included configuration callable receives that registrar"),
    (
        "docs/parser-coverage.md",
        "Trimming consumers must explicitly include `references` dependencies",
    ),
    (
        "docs/parser-coverage.md",
        "Python assignment-expression (`:=`) targets also block unrelated function names",
    ),
    (
        "docs/parser-coverage.md",
        "Named generator declarations, including `async function*`, resolve direct calls",
    ),
    (
        "docs/call-resolution.md",
        "Solidity receiver calls inside comparisons retain the callee text",
    ),
    ("docs/call-resolution.md", "or apply a modifier such as `Parent.guard(7)`"),
    ("docs/call-resolution.md", "conflicting imports leave the base unresolved"),
    ("docs/graph-model.md", "Solidity bases respect [named and namespace imports]"),
    (
        "docs/call-resolution.md",
        "Solidity `super.calc()` can reach the nearest implemented `internal` or `public` method",
    ),
    (
        "docs/call-resolution.md",
        "Adding a descendant with multiple bases can therefore turn an earlier `super` binding",
    ),
    (
        "docs/languages.md",
        "The inherited `effect` string is retained on unannotated implementations",
    ),
    ("docs/languages.md", "Routine recovery respects top-level statement boundaries"),
    ("docs/entrypoint-patterns.md", "### VM entry pragmas"),
    ("docs/entrypoint-patterns.md", "A literal `false` disables it"),
    ("docs/entrypoint-patterns.md", "Trailmark accepts `_.pragma` from a core import only if"),
    ("docs/entrypoint-patterns.md", "`// @dart=3.6` selects Dart 2.12 through 3.6"),
    ("docs/entrypoint-patterns.md", "`dart.vm_entry_point` candidate with `build_condition`"),
    ("docs/entrypoint-patterns.md", "Flutter lifecycle methods such as `build`"),
    ("docs/parser-coverage.md", "Inline visibility modifiers"),
    ("docs/languages.md", "Proof expressions keep their computational continuations"),
    ("docs/languages.md", "Recovered Rocq and WhyML declarations and references"),
    ("docs/languages.md", "Thrift service `extends` clauses retain `inherits` edges"),
    ("docs/languages.md", "GraphQL `implements` clauses retain interface"),
    ("docs/languages.md", "byte order marks inside GraphQL types"),
    ("docs/languages.md", "A bare carriage return ends a GraphQL comment"),
    ("docs/languages.md", "Input object fields have `schema_role=input_field`"),
    ("docs/languages.md", "Tact traits retain their method and receiver declarations"),
    ("docs/parser-coverage.md", "Explicit ECMAScript named imports"),
    ("docs/parser-coverage.md", "`constructor_call` metadata"),
    ("docs/languages.md", "LET definitions retain separate lexical nodes"),
    ("docs/parser-coverage.md", "An unconditional nested function definition"),
    ("docs/parser-coverage.md", "Module-local tables"),
    ("docs/parser-coverage.md", "Rego bracket indices accept compound references"),
    ("docs/installation.md", "Rego uses a bundled grammar"),
    ("docs/parser-coverage.md", "selected named imports also reach explicit constructor bodies"),
    ("docs/parser-coverage.md", "Literal Ruby `alias_method` and `alias` declarations"),
    ("docs/parser-coverage.md", "Standard unqualified Julia `@inbounds` wrappers"),
    ("docs/parser-coverage.md", "Objective-C recovers complete translation-unit"),
    ("docs/parser-coverage.md", "Objective-C accepts balanced standalone"),
    ("docs/languages.md", "Step labels resolve only within their proof hierarchy"),
    ("docs/parser-coverage.md", "C++ also retains literal namespaces"),
    ("docs/languages.md", "File includes resolve by their exact path"),
    ("docs/languages.md", "Dafny uses Dafny 4 function syntax"),
    ("docs/entrypoints.md", "groups files in an `include` cycle before identifying roots"),
    ("docs/entrypoints.md", "Importing a module does not include a file with the same name"),
    ("docs/entrypoints.md", "Unresolved includes leave visible startup methods eligible"),
    ("docs/entrypoints.md", "A marked method takes precedence over `Main`"),
    ("docs/entrypoints.md", "`{:main false}` also marks a method"),
    ("docs/languages.md", "`{:trigger ...}` expressions record proof references"),
    ("docs/languages.md", "Quantifier patterns (`{:pattern ...}`) record proof references"),
    ("docs/languages.md", "Unavailable program callees retain"),
    ("docs/languages.md", "Template names do not supply runtime function or type bindings"),
    ("docs/languages.md", "Input parameters retain source order and types"),
    ("docs/languages.md", "Arrow-typed parameter applications retain uncertain callback sites"),
    ("docs/languages.md", "Includes re-export inspected module members"),
    ("docs/languages.md", "Private declarations stay local"),
    ("docs/languages.md", "Arguments of an unknown returned callee retain references"),
    (
        "docs/languages.md",
        "Bound callback applications and unavailable application heads in bodies or proofs "
        "retain uncertain references",
    ),
    (
        "docs/languages.md",
        "Pulse bodies, quotations and splices produce unsupported-syntax diagnostics",
    ),
    ("docs/languages.md", "Export propagates short-name openings"),
    (
        "docs/languages.md",
        "Rocq/Coq retains Gallina source references without claiming kernel proof dependencies",
    ),
    ("docs/languages.md", "automatic detection excludes `.v`"),
    ("docs/languages.md", "Use export propagates inspected members"),
    ("docs/languages.md", "such as `s[i ..]`, `s[.. j]` and `s[i .. j]`"),
    ("docs/languages.md", "mutual `let rec ... with` groups"),
    (
        "docs/languages.md",
        "WhyML uses an independently authored syntax subset with explicit coverage limits",
    ),
    ("docs/languages.md", "TLA+ edges describe specification dependencies"),
    ("docs/languages.md", "Visible `Nat` and infix operator declarations receive references"),
    ("docs/languages.md", "Each assumption group retains its own type"),
    ("docs/languages.md", "visibility transitively, including enclosing modules"),
    ("docs/languages.md", "Conditional blocks retain both branches"),
    ("docs/languages.md", "Bare nullary functions retain references"),
    ("docs/languages.md", "Include directives retain file dependencies"),
    ("docs/languages.md", "Activated builtin signatures"),
    ("docs/languages.md", "Tamarin graphs describe rule and formula references to symbols"),
    (
        "docs/languages.md",
        "ProVerif retains symbolic specification references without inventing runtime calls",
    ),
    ("docs/languages.md", "diagnosed once per opaque boundary"),
    ("docs/entrypoints.md", "except declarations explicitly marked non-executable"),
    ("docs/entrypoints.md", "can receive a `List<String>`, even when that parameter is optional"),
    (
        "tests/fixtures/binary/README.md",
        "supplies unstripped symbols only after every executable byte matches",
    ),
    (
        "docs/binaries.md",
        "Each unambiguous folded alias can add its own inferred source correspondence",
    ),
    ("docs/binaries.md", "Named import entries remain distinct binary functions"),
    ("docs/binaries.md", "are inferred `tail` transfers"),
    ("docs/binaries.md", "Explicit mappings take precedence within their byte ranges"),
    ("docs/binaries.md", "transitions between matching hot/cold symbol fragments"),
    ("docs/languages.md", 'Alternative `#elif`/`extern "C"` linkage arms are left intact'),
    ("docs/languages.md", "opening and closing braces use matching positive `#ifdef` guards"),
    (
        "docs/languages.md",
        "Whitespace and trailing comments on the separating `#endif` are accepted.",
    ),
    (
        "docs/languages.md",
        "Physical-body recovery respects line-spliced comments and literals with LF or CRLF.",
    ),
    (
        "docs/languages.md",
        "C functions returning function pointers keep their own parameters and callback shadows.",
    ),
    (
        "docs/languages.md",
        "Recovery retains potentially active C23 `#elifdef` and `#elifndef` arms",
    ),
    (
        "docs/parser-coverage.md",
        "Native `__try` and `__finally` blocks retain their syntax and call confidence.",
    ),
    (
        "docs/parser-coverage.md",
        "Extra tokens after its macro name also invalidate the definition conservatively.",
    ),
    ("README.md", "optional `trailmark[binary]` extra"),
    (
        "docs/binaries.md",
        "Native ingestion is explicit; directory parsing does not inspect binaries",
    ),
    ("docs/binaries.md", "All ranges are half-open"),
    (
        "docs/binaries.md",
        "Snapshot reloads and binary imports apply the same structural evidence checks",
    ),
    ("docs/binaries.md", "Ambiguous candidates remain unmatched"),
    ("docs/binaries.md", "Default traversal still follows only `calls`"),
    ("docs/binaries.md", "Strict mode rejects incomplete imports atomically"),
    ("docs/binaries.md", "changed content is rejected"),
    ("docs/binaries.md", "PDB GUID/age must match before symbolization"),
    ("docs/augmenting.md", "`augment_binary()` imports a JSON call graph"),
    ("docs/entrypoints.md", "Candidate discovery never promotes a reference to an entrypoint"),
    ("docs/entrypoints.md", "terminal names alone never bind a declaration"),
    ("docs/entrypoints.md", "Registration does not create a call edge to the handler"),
    ("docs/entrypoints.md", "`postgresql.trigger` evidence to a stored function"),
    ("docs/entrypoints.md", "Trigger arguments do not select an overload"),
    ("docs/entrypoints.md", "reparses the top-level trigger statement"),
    ("docs/entrypoints.md", "Unqualified names retain `search_path` uncertainty"),
    ("docs/entrypoints.md", "`group(prefix, options, run)`"),
    ("docs/entrypoints.md", "`guard(options, run)`"),
    ("docs/entrypoints.md", "Neither the group callback nor a guard hook becomes a handler"),
    ("docs/entrypoint-patterns.md", "Inline group and guard callbacks receive a child router"),
    ("docs/entrypoint-patterns.md", "### Elysia"),
    ("docs/entrypoints.md", "Elysia HTTP registrations"),
    ("docs/entrypoints.md", "the exact inspected file takes precedence"),
    ("docs/entrypoints.md", "`export const GET = wrap(localHandler)`"),
    ("docs/entrypoints.md", "Legacy Deno standard library `serve` imports"),
    ("docs/entrypoints.md", "`if (import.meta.main)` guard"),
    ("docs/entrypoints.md", "`ecmascript.main_guard` evidence links each call site"),
    ("docs/entrypoints.md", "`@MessagePattern` and `@EventPattern` mark `third_party`"),
    ("docs/entrypoints.md", "Unbound bare names still match by convention"),
    ("docs/entrypoint-patterns.md", "a type-only import blocks the bare-name convention"),
    ("docs/entrypoint-patterns.md", "`@nestjs/websockets` for `SubscribeMessage`"),
    ("docs/entrypoints.md", "argument to `app.openapi` supplies the request handler"),
    ("docs/entrypoint-patterns.md", "`app.openapi(config, handler, hook)`"),
    ("docs/entrypoint-patterns.md", "retains the written path template"),
    ("docs/entrypoint-patterns.md", "`http`, `https`, `node:http` and `node:https`"),
    ("docs/entrypoint-patterns.md", "exported handlers in `+server.js` and `+server.ts`"),
    ("docs/entrypoint-patterns.md", "`ExportedHandler` annotation, assertion or `satisfies`"),
    ("docs/languages.md", "parameter typed as `FastifyInstance`, `Hono` or `OpenAPIHono`"),
    ("docs/languages.md", "`router: (Hono<Env>)`. Union and intersection types stay unresolved"),
    ("docs/entrypoints.md", "`(app.get)('/ok', serve)` selects the same handler"),
    ("docs/entrypoints.md", "Computed keys and conditional method selection stay unresolved"),
    ("docs/entrypoints.md", "contract apply to every supported frontend"),
    ("docs/entrypoints.md", "decorated with `pyramid.view.view_config`"),
    ("docs/entrypoints.md", "Without that table, look for an uppercase initial"),
    ("docs/entrypoint-patterns.md", "A method listed for another service does not qualify"),
    ("docs/entrypoint-patterns.md", "Both unary and streaming methods take two positional"),
    ("docs/entrypoint-patterns.md", "registration function alone does not reveal its RPC names"),
    ("docs/entrypoints.md", "standard methods on `ModelViewSet[Model]`"),
    ("docs/entrypoints.md", "an explicit import can include the package prefix"),
    ("docs/entrypoint-patterns.md", "check its literal `__all__` list or tuple"),
    ("docs/parser-coverage.md", "Python methods under class-level `if`, `elif` and `else`"),
    ("docs/call-resolution.md", "an entrypoint tag without a call edge from the registration"),
    ("docs/entrypoints.md", "Existing `main` and framework tags take precedence"),
    ("docs/entrypoints.md", "imports visible at the method, including aliases and grouped imports"),
    ("docs/entrypoint-patterns.md", "within the same namespace block"),
    ("docs/entrypoint-patterns.md", "in the global namespace remains a convention"),
    ("docs/entrypoints.md", "Callback arrays can use `__CLASS__`"),
    ("docs/entrypoints.md", "After `register Sinatra::Namespace`"),
    ("docs/entrypoints.md", "invoke protected or private `perform` methods"),
    ("docs/entrypoints.md", "`@MutationMapping` and `@SubscriptionMapping`"),
    ("docs/entrypoints.md", "A `@RabbitHandler` method needs `@RabbitListener`"),
    ("docs/entrypoints.md", "Plumber route annotations can span blank lines"),
    ("docs/entrypoint-patterns.md", "the app's server takes precedence"),
    ("docs/entrypoints.md", "`shinyApp`, `shinyServer` and `runGadget`"),
    ("docs/entrypoints.md", "`require_login` from `Dancer2::Plugin::Auth::Extensible`"),
    ("docs/entrypoints.md", "`$self->routes` or a local router"),
    ("docs/entrypoints.md", "needs a unique controller in the same package tree"),
    ("docs/entrypoint-patterns.md", "`index` in `Site::Controller::HomePage`"),
    ("docs/languages.md", "servers inside gadget functions"),
    ("docs/languages.md", "Mojolicious and Dancer registrations"),
    ("docs/languages.md", "A literal qualified code reference"),
    ("docs/entrypoints.md", "the referenced function need only be loaded"),
    ("docs/entrypoint-patterns.md", "loads the package at compile time, even below the route"),
    ("docs/entrypoint-patterns.md", "A `views.py` filename alone is insufficient"),
    ("docs/entrypoint-patterns.md", "wrapped call such as `sys.exit(run())`"),
    ("docs/entrypoint-patterns.md", "directly or in a `'uses'` entry"),
    ("docs/entrypoint-patterns.md", "literal `namespace` options on enclosing `Route::group`"),
    ("docs/entrypoint-patterns.md", "enables one literal namespace prefix"),
    ("docs/entrypoint-patterns.md", "A nested class needs its own listener"),
    ("docs/entrypoint-patterns.md", "`io.awspring.cloud.sqs.annotation.SqsListener`"),
    ("docs/parser-coverage.md", "runtime include-path search stay unresolved"),
    ("docs/python-api.md", "`SourcePolicy` applies the same selection contract"),
    ("docs/python-api.md", "a canonical file belongs to the first root that selects it"),
    ("docs/parser-coverage.md", "synthetic `<template>` function"),
    ("docs/parser-coverage.md", "presence does not establish a public entrypoint"),
    ("docs/parser-coverage.md", "`TRUE`/`FALSE` class constant identifiers"),
    ("docs/parser-coverage.md", "PHP 8.5 pipe stages"),
    ("docs/parser-coverage.md", 'Partial references use `form="partial_application"`'),
    ("docs/parser-coverage.md", "variable-held callable propagation is not modeled"),
    ("docs/entrypoints.md", "PHP partial application records `partial_application` references"),
    ("docs/parser-coverage.md", "Calls keep their normal confidence"),
    ("docs/parser-coverage.md", "the last definition keeps its plain ID"),
    ("docs/parser-coverage.md", "Java constructor binding also runs after the directory merge"),
    ("docs/parser-coverage.md", "Anonymous Java subclasses record source-located base type"),
    ("docs/parser-coverage.md", "Interface default-method dispatch is not resolved"),
    ("docs/parser-coverage.md", "Named Java subclasses can resolve [bare inherited calls]"),
    ("docs/call-resolution.md", "an inspected superclass method with `inferred` confidence"),
    ("docs/call-resolution.md", "Package access must hold along the entire inheritance path"),
    ("docs/call-resolution.md", "the superclass edge and explicit `super()` constructor chaining"),
    ("docs/languages.md", 'edge_kinds=("calls", "corresponds_to")'),
    ("docs/languages.md", "longer than 63 characters"),
    ("docs/languages.md", "`sample:Box.Operator CType` owns the explicit calls"),
    ("docs/graph-model.md", "formal signature &rarr; implementation"),
    ("docs/languages.md", "`tools:App.Item`"),
    ("docs/languages.md", "Private types remain local to their owner"),
    ("docs/languages.md", "`New Outer.Item(42)` keeps one constructor site"),
    ("docs/parser-coverage.md", "VB.NET uses a bundled grammar with source-preserving corrections"),
    ("docs/parser-coverage.md", "Blank lines and comments can precede or separate `Option`"),
    ("docs/parser-coverage.md", "File headers can contain nested `#Region` blocks of comments"),
    ("docs/languages.md", "attribute belongs to `value` and cannot mark `Run` as an entrypoint"),
    ("docs/languages.md", "`AddHandler` and `RemoveHandler` preserve calls in both operands"),
    ("docs/languages.md", "Inline and multiline `Sub` lambdas own their calls"),
    ("docs/installation.md", "VB.NET also uses a bundled grammar"),
    ("docs/parser-coverage.md", "arrows inherit lexical `this`"),
    ("docs/parser-coverage.md", "`{owner}.{name}@ambiguous`"),
    ("docs/skills-compatibility.md", "Path queries have no confidence filter"),
    ("docs/skills-compatibility.md", "It excludes uncertain edges, including deferred"),
    ("docs/skills-compatibility.md", "SARIF description-only bases"),
    ("docs/entrypoint-patterns.md", "`pub proc foo` declarations"),
    (
        "docs/skills-compatibility.md",
        "The release tag, pyproject version, runtime version, "
        "dated changelog heading, wheel metadata and root sdist `PKG-INFO` must agree.",
    ),
    ("docs/parser-coverage.md", "Erlang callable IDs include arity: `module:function/2`."),
    ("docs/parser-coverage.md", "both target `worker:pick/1`."),
    ("docs/entrypoints.md", "A quoted behaviour such as `-behaviour('gen_server').`"),
    ("docs/entrypoint-patterns.md", "Redundant atom quotes work in behaviour, export"),
    ("docs/entrypoint-patterns.md", "`nowarn_export_all` does not enable exports"),
    ("docs/entrypoints.md", "A literal, unconditional `-compile(export_all).`"),
    ("docs/parser-coverage.md", "`erlang_export_all=true` unless exported explicitly"),
    ("docs/parser-coverage.md", "singleton methods use `file:Class.self.method`."),
    ("docs/parser-coverage.md", "Receivers stay on the declaring trait"),
    ("docs/languages.md", "In `CInt(Value())`, only `Value()` is a call"),
    ("docs/languages.md", "`GetType(Box)` names a type"),
    ("docs/languages.md", "`New Box(Size()) {}` allocates an array"),
    ("docs/parser-coverage.md", "Logical rules have potential `calls` edges to their clauses"),
    ("docs/parser-coverage.md", "Constructor patterns do not create calls."),
    ("docs/parser-coverage.md", "`parse_incomplete` and `syntax_recovered` attributes"),
    ("docs/parser-coverage.md", "`macro_wrapper`, `source_alias`, and `expansion_alias`"),
    ("docs/parser-coverage.md", "file-local `static const` objects"),
    ("docs/installation.md", "Bundled grammars** ship as C sources"),
    ("docs/installation.md", "Both scanners preserve Unicode code points in block comments"),
    (
        "docs/entrypoints.md",
        "Future imports and conditional bindings do not establish definite decorator",
    ),
    ("docs/entrypoints.md", "XML numeric references accept leading zeroes"),
    ("docs/python-api.md", "copies membership and rejects unknown node IDs"),
    ("docs/python-api.md", "ignore stale members left in the mutable `CodeGraph`"),
    ("docs/cli.md", "Distinct graph nodes receive distinct Mermaid identifiers"),
    ("docs/roadmap.md", "These corrections do not close the wider language audit backlog"),
    ("docs/roadmap.md", "Version 0.8.0 shipped fixes"),
    ("docs/roadmap.md", "current mutation gate runs across 32 shards"),
    ("docs/graph-model.md", "Specification references do not become calls"),
    (
        "docs/graph-model.md",
        "explicitly computational declaration with non-ghost argument positions",
    ),
    ("docs/languages.md", "including implicit `Tot`"),
    ("docs/languages.md", "lemma dependencies occurring only in proofs are absent"),
    ("docs/languages.md", "Module signature clauses retain references in the module namespace"),
    ("docs/languages.md", "mean per-file syntax-error line coverage fell from 44% to 15%"),
    ("docs/languages.md", "premise, action and conclusion"),
    ("docs/languages.md", "library_resolution=directory"),
    ("docs/graph-model.md", "unresolved reference spellings are omitted"),
    ("docs/graph-model.md", "256 individual errors per file plus a summary"),
    # Installation and bundled grammars
    (
        "docs/parser-coverage.md",
        "Known declaration wrappers take precedence over type-like arguments",
    ),
    ("docs/languages.md", "Grouping a function name preserves the direct target"),
    ("docs/languages.md", "The call site retains its parentheses"),
    ("docs/languages.md", "A header alone cannot establish a direct target"),
    ("docs/languages.md", "empty argument list in `(Name)()` rules out a cast"),
    ("docs/languages.md", "`(factory())(value)` when the grammar reads it as a cast"),
    ("docs/languages.md", "The outer call stays indirect"),
    ("docs/languages.md", "skips cast disambiguation in recovered function bodies"),
    ("docs/languages.md", "disambiguate a parenthesized cast from an indirect call"),
    ("docs/ci-and-release.md", "tests/release_preflight.py --tag vX.Y.Z --dist dist/release"),
    ("CONTRIBUTING.md", "CI tests Python 3.12 through 3.15."),
    ("docs/installation.md", "CI tests Python 3.12 through 3.15."),
    ("docs/installation.md", "`tree-sitter-language-pack` 1.25.2 or newer, below 2.3"),
    ("docs/installation.md", 'languages.Pack.new() if hasattr(languages, "Pack") else languages'),
    ("docs/installation.md", "native Point lifetime regression"),
    ("docs/installation.md", "Root-owned grammar caches are supported"),
    ("docs/installation.md", "loads prebuilt language-pack grammars directly from the Nix store"),
    ("docs/installation.md", "The Apple Silicon Nix package requires macOS 15 or later."),
    ("docs/installation.md", "not group- or other-writable"),
    ("docs/installation.md", "C compiler (`cc`)"),
    ("docs/installation.md", "Python development headers"),
    ("docs/installation.md", "write access"),
    ("docs/installation.md", "Compared with v0.8.0, Cairo, VB.NET and Rego"),
    ("docs/installation.md", "The new Dafny, F*, Rocq, WhyML, Tamarin and ProVerif frontends"),
    ("docs/installation.md", "Lean and TLA+ use downloaded language-pack grammars"),
    ("docs/installation.md", "`--language python,javascript`"),
    ("docs/installation.md", "build or load failure stops the analysis"),
    ("docs/installation.md", "continues parsing ordinary Rust"),
    ("docs/installation.md", "uses the prebuilt `tree-sitter-rust` wheel"),
    ("docs/exceptions.md", "Only a callable's own signature declares exceptions"),
    ("docs/exceptions.md", "Zig `pub` preserves error returns"),
    ("docs/exceptions.md", "Python bare raises infer unshadowed builtin exception names"),
    ("docs/parser-coverage.md", "Python module nodes own calls in top-level statements"),
    ("docs/exceptions.md", "they do not make it a raising function"),
    ("docs/exceptions.md", "A bare Ruby `raise` or `fail` is an uncertain `rethrow`"),
    ("docs/exceptions.md", "record the callee name as their expression"),
    ("docs/exceptions.md", "has no error type"),
    ("docs/exceptions.md", "An implicit close adds no call site"),
    ("docs/exceptions.md", "A failed initializer includes only earlier resources"),
    ("docs/graph-model.md", '`reference_context="java_resource_close"`'),
    ("docs/graph-model.md", "Module-level raises remain module events"),
    ("docs/installation.md", "compiled source contents, Python ABI"),
    ("docs/installation.md", "Tree-sitter CLI 0.27.3"),
    ("docs/installation.md", "run `npm ci` with npm install scripts enabled"),
    ("docs/ci-and-release.md", "up to three attempts per download"),
    ("docs/ci-and-release.md", "Tests load parsers from these verified local assets"),
    ("docs/ci-and-release.md", "installed language-pack version before loading parsers"),
    ("docs/installation.md", "generated parser and headers are gitignored"),
    ("docs/installation.md", "The build hook pins each generated grammar's ABI"),
    ("docs/installation.md", "installing published packages needs neither"),
    # Mutation testing
    ("CONTRIBUTING.md", "tests.benchmark_analysis /path/to/corpus --language python --repeat 7"),
    ("CONTRIBUTING.md", "`graph_sha256` fingerprints of the complete graph output"),
    ("docs/cli.md", "`--source-root`, `--include`, and `--exclude` options, were added in 0.7.1."),
    (
        "docs/python-api.md",
        "bindings to uniquely matching Python definitions in other selected roots.",
    ),
    ("docs/python-api.md", "calls with existing lexical import bindings"),
    ("docs/python-api.md", "Relative imports stay within their root"),
    ("docs/python-api.md", "| 0.7.1 | `SourceRoot`, `SourcePolicy`, `parse_roots`"),
    ("docs/python-api.md", "| 0.8.0 | `augment_binary_file`"),
    ("docs/python-api.md", "| 0.9.0 | `edge_kinds`"),
    ("docs/python-api.md", "| 0.9.1 | Reloadable `to_snapshot()` and `from_snapshot()`"),
    ("docs/python-api.md", "Native methods have been available since 0.8.0"),
    ("docs/cli.md", "This command has been available since 0.8.0"),
    ("docs/binaries.md", "been available since 0.8.0"),
    ("CONTRIBUTING.md", "tests.run_mutations --reviewed --workers=4"),
    ("docs/mutation-testing.md", "tests.run_mutations --workers=4"),
    ("CONTRIBUTING.md", "tests.mutation_gate"),
    ("docs/mutation-testing.md", "`coverage/gremlins/progress.jsonl` for confirmed outcomes"),
    ("docs/mutation-testing.md", "confirmed kills by all assigned mutants"),
    ("docs/mutation-testing.md", "a drop of at most one percentage point"),
    ("docs/mutation-testing.md", "At most 0.1% of all mutants may time out"),
    (
        "docs/mutation-testing.md",
        "tests.mutation_campaign coverage/outcomes --shards=32 --scope=reviewed",
    ),
    ("docs/mutation-testing.md", "including outside the reviewed scope"),
    (
        "docs/entrypoints.md",
        "PHP `namespace\\` prefixes resolve first-class function and method references",
    ),
    (
        "docs/mutation-testing.md",
        "pushes to main and the workflow's manual trigger cover the whole repository",
    ),
    ("docs/mutation-testing.md", "on `v*` release tags and on manual dispatch"),
    ("docs/mutation-testing.md", "component unit tests run first"),
    (
        "docs/mutation-testing.md",
        "Snapshot and binary model mutants start with `test_snapshots.py`",
    ),
    ("docs/python-api.md", "newline characters in POSIX filenames"),
    ("docs/python-api.md", "directories, including consecutive globstar segments"),
    ("docs/python-api.md", "Binary, proxy, and synthetic nodes may retain the line range `(0, 0)`"),
    (
        "docs/mutation-testing.md",
        "Shared-helper mutants retain tests from every language that covers the line",
    ),
    ("docs/mutation-testing.md", "`--workers=4` already enables parallel execution"),
    ("docs/mutation-testing.md", "`TRAILMARK_MUTATION_PRECOMPILE=1` for coverage runs"),
    (
        "docs/mutation-testing.md",
        "The job discards compiled code with its private temporary directory",
    ),
    ("docs/mutation-testing.md", "time before the first test across successful neutral checks"),
    (
        "docs/mutation-testing.md",
        "Each mutant and neutral verification subprocess gets a private pytest",
    ),
    ("docs/mutation-testing.md", "CI runs 32 mutation shards concurrently with four workers each"),
    (
        "docs/mutation-testing.md",
        "New pushes supersede earlier mutation runs on the same PR or main",
    ),
    ("docs/mutation-testing.md", "Download shared baseline receipts from the baseline artifact"),
    (
        "docs/mutation-testing.md",
        "`TRAILMARK_REQUIRE_BINARY_TOOLS=1` so missing native-image dependencies fail",
    ),
    ("docs/mutation-testing.md", "--shard=INDEX/TOTAL"),
    ("docs/mutation-testing.md", "mutants with identical ordered test lists"),
    ("docs/mutation-testing.md", "--plan-shards=32"),
    (
        "docs/mutation-testing.md",
        "Without a planned baseline the runner deals each file's mutants round-robin",
    ),
    ("docs/mutation-testing.md", "tests.mutation_gate --shard=1/32"),
    ("docs/mutation-testing.md", "all 32 mutation shards to pass validation"),
    ("docs/mutation-testing.md", "Shards reuse that baseline without replaying the clean suite"),
    ("docs/mutation-testing.md", "The runner selects tests that executed the line"),
    ("docs/mutation-testing.md", "--test-group=full --test-selection=full --test-order=component"),
    ("docs/mutation-testing.md", "--baseline-shard=1/1"),
    ("docs/mutation-testing.md", "attributes shared fixture setup and teardown to every consumer"),
    (
        "docs/mutation-testing.md",
        "gate verifies each reported test selection against the saved plan",
    ),
    ("docs/mutation-testing.md", "--baseline-shard=INDEX/TOTAL"),
    ("docs/mutation-testing.md", "Full component audits use eight baseline partitions"),
    ("docs/mutation-testing.md", "the pools share a ceiling of 32 runners"),
    ("docs/mutation-testing.md", "supply their directory with `--baselines=PATH`"),
    ("docs/mutation-testing.md", "with neutral instrumentation and per-test coverage"),
    ("docs/mutation-testing.md", "neutral failure-prefix"),
    ("docs/mutation-testing.md", "collects the same selected tests, runs through the failing test"),
    ("docs/mutation-testing.md", "longest prefix also validates its shorter failure prefixes"),
    ("docs/mutation-testing.md", "git -C ROOT rev-parse HEAD"),
    ("docs/mutation-testing.md", "Missing, stale or incomplete receipts fail the run"),
    (
        "docs/mutation-testing.md",
        "Runner and dependency changes do not expand pull-request mutation scope",
    ),
    ("docs/mutation-testing.md", "weekly on Monday at 06:00 UTC, on `v*` release tags"),
    ("docs/mutation-testing.md", "each dependent mutant counts as a timeout"),
    ("docs/mutation-testing.md", "A candidate timeout on a reference kill counts as a lost kill"),
    ("docs/mutation-testing.md", "pins pytest-gremlins 1.14.3"),
    ("docs/mutation-testing.md", "Harness failures and unrelated internal errors remain errors"),
    (
        "docs/mutation-testing.md",
        "Avoid elapsed-time assertions, pytest timeout markers and test subprocess deadlines",
    ),
    ("docs/mutation-testing.md", "the fast pool by default (`--test-group=fast`)"),
    ("docs/mutation-testing.md", "tests.compare_mutations coverage/reference coverage/fast"),
    ("docs/mutation-testing.md", "tests.benchmark_mutations --workers=4 --repeat=3"),
    ("docs/mutation-testing.md", "Mutation campaigns use the fast pool by default"),
    (
        "docs/mutation-testing.md",
        "tests.compare_mutations coverage/full coverage/fast --allow-coverage-reference",
    ),
    ("docs/mutation-testing.md", "--max-lost-kill-percent=0"),
    ("docs/mutation-testing.md", "up to 1% of the full reference's kills"),
    ("docs/mutation-testing.md", "Extra candidate kills do not offset lost kills"),
    ("docs/mutation-testing.md", "including dataclass fields and function defaults"),
    ("docs/mutation-testing.md", "work counters use Python's monitoring API alongside coverage"),
    ("docs/mutation-testing.md", "fingerprints native tools on `PATH` and at configured paths"),
    ("docs/mutation-testing.md", "`mutation-audit.yml` runs weekly on Monday at 06:00 UTC"),
    ("docs/mutation-testing.md", "Pull requests run one mutation campaign, using the fast pool"),
    # CLI output streams
    ("docs/python-api.md", "| 0.10.0 | Source call sites"),
    ("docs/skills-compatibility.md", "## Constraint annotations (v0.10.0)"),
    ("docs/constraints.md", "ConstraintClaim.grammar_version"),
    ("docs/constraints.md", "Candidates are never activated automatically"),
    ("docs/constraints.md", "Imported claims are always `asserted`"),
    ("docs/constraints.md", "independent of the Trailmark version and snapshot format"),
    ("docs/python-api.md", "own `claims_version=1`"),
    ("docs/graph-model.md", "immutable `ClaimProvenance` records"),
    ("docs/skills-compatibility.md", "import never activates a candidate"),
    ("docs/constraints.md", "Evidence uses named-root `source_key` pairs"),
    ("docs/constraints.md", "Merged graphs retain each component's named roots"),
    ("docs/constraints.md", "Each candidate includes its current call-site `id`"),
    ("docs/constraints.md", "validation also applies to orphaned records"),
    ("docs/constraints.md", "Schema and provenance validation"),
    ("docs/constraints.md", "`type int float32` can cause an integer argument to round."),
    ("docs/constraints.md", "unsatisfiable_incoming_constraint"),
    ("docs/constraints.md", "semantic contradictions such as `length == 35`"),
    ("docs/constraints.md", "Every feasible incoming alternative must agree"),
    ("docs/constraints.md", "at most 64 conjunctions"),
    ("docs/constraints.md", "Saved policy assumptions are never accepted automatically"),
    (
        "docs/constraints.md",
        "parameter, predicate, signature digest, semantics profile, assumptions",
    ),
    ("docs/constraints.md", "sidecar files named by `--claims`"),
    ("docs/constraints.md", "Display text never replaces the typed predicate"),
    ("docs/constraints.md", "16,384 expressions and 131,072 characters"),
    ("docs/python-api.md", "human-readable `rendered` predicate"),
    ("docs/skills-compatibility.md", "imported claims never grant assumptions"),
    ("docs/cli.md", "Stale or orphaned records still exit 0"),
    ("docs/constraints.md", "## Caller inventory"),
    ("docs/constraints.md", "Candidates do not assert a target"),
    ("docs/constraints.md", "Reading an inventory never"),
    ("docs/python-api.md", "Inventories never attest caller completeness"),
    ("docs/skills-compatibility.md", "Inventories never set `complete_callers`"),
    ("docs/python-api.md", "independent per-site decisions"),
    ("docs/python-api.md", "compare typed policy meaning and signature freshness"),
    ("docs/python-api.md", "Claim diffs also retain imported producer attribution"),
    ("docs/graph-model.md", "`Annotation.requirement` optionally holds"),
    ("docs/skills-compatibility.md", "Check for `stale` policies after signature changes"),
    ("docs/constraints.md", "portable `source_key`"),
    ("docs/constraints.md", "Portable IDs do not transfer"),
    ("docs/constraints.md", "refresh topology and call-site binding indexes"),
    ("docs/constraints.md", "canonical JSON without absolute paths"),
    ("docs/constraints.md", "entrypoint_evidence_unreviewed"),
    ("docs/constraints.md", "Each `SiteContribution` records"),
    (
        "docs/graph-model.md",
        "incoming route's predicate, accepted claims, gaps and proposed `unblock` assumptions.",
    ),
    ("docs/constraints.md", "Mapping proposals require particular care with receivers"),
    ("docs/constraints.md", "A decorator can reorder arguments even for parameters before `/`."),
    ("docs/python-api.md", "`unblock` proposes explicit assumptions for review and reuse"),
    ("docs/graph-model.md", "immutable `SiteContribution` records"),
    ("docs/skills-compatibility.md", "review its proposed `unblock` assumptions"),
    ("docs/constraints.md", "without hashing the entire graph"),
    ("docs/python-api.md", "omits the former `graph_fingerprint` field"),
    ("docs/python-api.md", "one-based occurrence ordinal"),
    ("docs/python-api.md", "Evidence sections compare multisets"),
    ("docs/python-api.md", "Shared proxy targets use their full scoped identities"),
    ("docs/python-api.md", "strict diff validators must accept"),
    ("docs/cli.md", "counts changes to annotations, call sites, parse diagnostics"),
    ("docs/skills-compatibility.md", "source identities and occurrence ordinals"),
    ("docs/python-api.md", "obsolete `GraphStore.graph_fingerprint()` helper is removed"),
    ("docs/python-api.md", "preserving unchanged claims across unrelated file edits"),
    ("docs/constraints.md", "Sliced subjects remain sequences"),
    ("docs/constraints.md", "Changing the check to `strlen($bar)`"),
    ("docs/constraints.md", "An unconstrained possible incoming path yields an unknown"),
    (
        "docs/constraints.md",
        "Claims must use the same semantics profile across all incoming sites.",
    ),
    ("docs/constraints.md", "snapshot format 2"),
    ("docs/constraints.md", "Reloading preserves that evidence and keeps its claim inactive."),
    (
        "docs/skills-compatibility.md",
        "Feature-detect all five methods before enabling this workflow",
    ),
    ("docs/python-api.md", "constraint_summary(name, parameter, *, assumptions=(), max_depth=8)"),
    ("docs/constraints.md", "Every upstream wrapper needs its own scoped"),
    ("docs/constraints.md", "128 levels and 16,384 nodes"),
    ("docs/constraints.md", "Cached summaries respect both remaining depth"),
    ("docs/constraints.md", "summary_size_exceeded"),
    ("docs/graph-model.md", "flat `ForwardedSummary` receipts"),
    ("docs/skills-compatibility.md", "retain cycle, depth, semantics and predicate-size gaps"),
    ("docs/cli.md", "`trailmark augment --json`"),
    ("docs/cli.md", "JSON to stdout"),
    ("docs/cli.md", "import summaries to stderr"),
    ("docs/cli.md", "zero matching source files"),
    ("docs/cli.md", "--allow-empty"),
    ("docs/cli.md", "Both sides must inspect source files"),
    ("docs/python-api.md", "allow_empty=True"),
    ("docs/python-api.md", "CodeGraph.source_file_counts"),
    ("docs/python-api.md", "CodeGraph.parse_diagnostics"),
    ("docs/cli.md", "--strict"),
    # Parallel parsing
    ("docs/python-api.md", "Set `TRAILMARK_JOBS` to a number of worker processes"),
    ("docs/python-api.md", "so the resulting graph is identical\nto a serial parse"),
    ("docs/python-api.md", "On macOS, Windows and in threaded callers, they use `spawn`"),
    ("docs/python-api.md", 'if __name__ == "__main__":'),
    ("docs/cli.md", "honor `TRAILMARK_JOBS`"),
    ("docs/augmenting.md", "originalUriBaseIds"),
    ("docs/languages.md", "Thrift IDs use source-file identity"),
    (
        "docs/languages.md",
        "Cairo qualified calls resolve to visible local module and impl declarations",
    ),
    ("docs/languages.md", "Rego retains same-file bare, negated, and indexed rule dependencies"),
    ("docs/languages.md", "Modifier applications retain `calls` edges"),
    ("docs/entrypoints.md", "run_ticktock"),
    ("docs/python-api.md", "parameter_types"),
    ("docs/python-api.md", "parameter_defaults"),
    ("docs/python-api.md", "source_coverage"),
    ("docs/python-api.md", "removal of the old edge and addition of the new"),
    ("docs/python-api.md", "do not establish semantic equivalence"),
    ("README.md", "trailmark analyze --summary --json"),
    ("docs/cli.md", "same object as `QueryEngine.summary()`"),
    ("docs/cli.md", "cannot be combined with `--complexity`"),
    ("docs/python-api.md", "`trailmark_version`"),
    ("docs/python-api.md", "`schema_version` (currently `1`)"),
    ("docs/python-api.md", "Unversioned exports from older releases"),
    ("docs/python-api.md", "does not version parser behavior"),
    ("docs/languages.md", "Intervening commands, sourcing or `eval` can prevent this inference"),
    ("docs/languages.md", "Function redirects and non-brace function bodies"),
    # Rust and Verus
    ("docs/languages.md", "`verus!` blocks"),
    ("docs/languages.md", "brace-delimited blocks"),
    ("docs/languages.md", "pub fn` alone is not an external entrypoint"),
    ("docs/languages.md", "Comptime execution, generated/anonymous types"),
    ("docs/languages.md", "`--language lean`"),
    ("docs/languages.md", "Parsing does not run Lean or Lake and does not validate proofs"),
    ("docs/languages.md", "file:Outer.Inner.helper"),
    ("docs/languages.md", "inspected transitive imports"),
    ("docs/languages.md", "Tactic blocks and syntax quotations do not emit calls or references"),
    ("docs/languages.md", "lean_reference_context"),
    ("docs/languages.md", "Missing reference"),
    ("docs/languages.md", "antiquotation evaluation, elaborated proof dependencies"),
    ("docs/languages.md", "Same-file lookups respect declaration order"),
    ("docs/languages.md", "an explicit `mutual` block"),
    ("docs/languages.md", "protected names require qualification"),
    ("docs/languages.md", "including `hiding` and `renaming`, are skipped"),
    ("docs/languages.md", "Structure field defaults emit references only"),
    ("docs/languages.md", "Term traversal is iterative"),
    ("docs/languages.md", "local binding annotations inside term bodies keep the `body` context"),
    ("docs/graph-model.md", "type-use resolution and does not take this cross-language fallback"),
    ("docs/python-api.md", 'reachable_from(name, *, edge_kinds=("calls",))'),
    ("docs/python-api.md", 'ancestors_of(name, *, edge_kinds=("calls",))'),
    ("docs/python-api.md", 'paths_between(src, dst, *, max_depth=20, edge_kinds=("calls",))'),
    ("docs/python-api.md", "An empty tuple traverses no edges; invalid kinds raise"),
    ("docs/graph-model.md", "an optional `location` on `references`"),
    ("docs/entrypoints.md", "Public root `main` definitions and explicit `@[export symbol]`"),
    ("docs/entrypoints.md", "An ambiguous path suffix stays unresolved"),
    ("docs/entrypoints.md", "Ambiguous overloads remain candidates under `aspnet.route`"),
    ("docs/entrypoints.md", "A matching interpreter shebang marks the outer script body"),
    ("docs/entrypoints.md", "Celery detection uses the binding at each decorator"),
    ("docs/entrypoint-patterns.md", "`.task` on an imported receiver remains a heuristic"),
    ("docs/entrypoints.md", "nearest single `.csproj` within a selected root"),
    ("docs/entrypoints.md", "`csharp.top_level` evidence leaves `project_membership` unresolved"),
    ("docs/entrypoints.md", "`java.main` evidence leaves `classpath` unresolved"),
    ("docs/entrypoints.md", "`String...` parameter takes precedence over a no-argument method"),
    ("docs/graph-model.md", "Go initializers** keep `file:init`"),
    ("docs/languages.md", "A leading dot starts lookup at the root"),
    ("docs/languages.md", "direct imports and public reexports"),
    (
        "docs/parser-coverage.md",
        "unevaluated operands of `sizeof`, `decltype`, the `noexcept` operator",
    ),
    ("docs/parser-coverage.md", "contributes no branches or failure events"),
    ("docs/parser-coverage.md", "C# groups direct top-level statements under `module:<top-level>`"),
    ("docs/parser-coverage.md", "Varargs add one array dimension"),
    ("docs/languages.md", "Stored functions and procedures are database entrypoints"),
    ("docs/call-resolution.md", "module-level HTTP.jl registrations"),
    ("docs/parser-coverage.md", "Minimal API registrations refer to those nodes"),
    ("docs/parser-coverage.md", "`ruby_sinatra_verb` and `ruby_sinatra_path`"),
    ("docs/entrypoint-patterns.md", "Registration alone creates no call edge"),
    ("README.md", "Find registered handlers, script entrypoints, and public APIs"),
    ("docs/languages.md", "file.inner:function"),
    ("docs/languages.md", "vstd::prelude::verus!"),
    ("docs/languages.md", "file:outer.inner"),
    ("docs/languages.md", "file:outer.Guard.drop"),
    ("docs/languages.md", "file:outer.local.helper"),
    ("docs/languages.md", "Bare calls search function and module"),
    ("docs/languages.md", "`Type::method`"),
    ("docs/languages.md", "including `self.method()`, remain unresolved"),
    ("docs/languages.md", "ordinary Rust as well as"),
    ("docs/languages.md", "removed and added"),
    ("docs/languages.md", "use super::*"),
    ("docs/languages.md", "opaque macros or function bodies"),
    ("docs/languages.md", "file:<chunk>"),
    ("docs/languages.md", "A shadowed `require` does not create an import"),
    ("docs/languages.md", "The process working directory determines which file Lua opens"),
    ("docs/languages.md", "The evidence adds no call to the chunk or entrypoint tag"),
    ("docs/entrypoints.md", "records `lua.dofile` candidates at direct literal loads"),
    ("docs/languages.md", "syntax errors produce a warning"),
    # Solidity persistent state
    ("docs/entrypoints.md", "`solidity.getter` evidence on the existing state variable"),
    ("docs/entrypoints.md", "Public constants, immutables and transient variables"),
    ("docs/entrypoints.md", "Legacy settings leave `compiler_version` unresolved"),
    ("docs/entrypoints.md", "`sui.init` rule records a candidate"),
    ("docs/entrypoints.md", "`move_dialect`, `module_publication`"),
    ("docs/languages.md", "state_variable"),
    ("docs/languages.md", "file:payments.spend"),
    ("docs/languages.md", "Named validators require a qualifier"),
    ("docs/languages.md", "Aiken can resolve public functions through exact `use` paths"),
    ("docs/languages.md", "An absent edge is not proof"),
    ("docs/languages.md", "storage aliases"),
    ("docs/languages.md", "Other language parsers do not yet emit state-access edges"),
    # Julia dispatch and macro limits
    ("docs/parser-coverage.md", "Long and short `(@main)(args)` methods"),
    ("docs/entrypoints.md", "`julia.main` records the first unshadowed `@main`"),
    ("docs/call-resolution.md", "Multiple dispatch is not inferred"),
    ("docs/call-resolution.md", "Anonymous functions and `do` blocks own their calls"),
    ("docs/call-resolution.md", "For `struct Route{T} <: Family{T}`, the type name is `Route`"),
    ("docs/languages.md", "modules, types, direct supertypes"),
    # Query semantics
    ("docs/python-api.md", "Path queries return distinct node-ID sequences"),
    ("docs/python-api.md", "exact node ID first"),
    ("docs/python-api.md", "before applying those tiers to"),
    ("docs/python-api.md", "`:name` suffix, then `.name` suffix"),
    ("docs/python-api.md", "maximum edge count (default 20)"),
    ("docs/python-api.md", "max_depth=20"),
    ("docs/python-api.md", "first one parsed wins"),
    ("docs/python-api.md", "retains the supplied mutable graph"),
    ("docs/python-api.md", "`rebuild_index()` after direct structural edits"),
    (
        "docs/python-api.md",
        "JSON export omits annotations, entrypoint tags, and call-site locations",
    ),
    ("docs/python-api.md", "from trailmark.parse import parse_directory, parse_file"),
    ("docs/python-api.md", 'graph = parse_file("path/to/file.py")'),
    ("docs/languages.md", "Unique lexical function names resolve case-insensitively"),
    # Finding imports
    ("docs/augmenting.md", "`replace_existing=False`"),
    ("docs/augmenting.md", "preserves the graph's previous state"),
    ("docs/augmenting.md", "not data flow"),
    ("docs/languages.md", "Prototypes are retained as `perl_prototype` metadata"),
    ("docs/languages.md", "Regex escapes and character classes are supported"),
    # Call resolution
    ("docs/call-resolution.md", "--resolution"),
    ("docs/call-resolution.md", "receiver types"),
    ("docs/call-resolution.md", "outside its counts"),
    ("docs/call-resolution.md", "Zero unresolved calls is not proof"),
    ("docs/call-resolution.md", "In `this.read()`, the receiver denotes the current contract"),
    ("docs/languages.md", "A dynamic `character.only=TRUE` package argument"),
    # Graph model and directory parsing
    ("docs/graph-model.md", "@line_column"),
    ("docs/graph-model.md", "Each physical header is parsed once"),
    ("docs/graph-model.md", "Registered file-extension matching is case-insensitive"),
    ("docs/graph-model.md", "pkg.__init__\\.py"),
    ("docs/graph-model.md", "do not traverse directory symlinks"),
    ("docs/graph-model.md", "Directory parsing resolves bare cross-file calls"),
    ("docs/graph-model.md", "Ambiguous cross-file calls stay unresolved"),
    ("docs/graph-model.md", "no built-in pass emits it"),
    ("docs/graph-model.md", "rather than filtering on `uncertain`"),
    ("docs/python-api.md", "changing them does not change the graph"),
    ("docs/augmenting.md", "keeps both copies"),
    ("docs/links.md", "recorded but not traversed"),
    ("docs/languages.md", "Instance Main methods are excluded"),
    ("docs/entrypoints.md", "explicit Module/Shared Main methods"),
    # Configuration files
    ("docs/links.md", "target_external = true"),
    ("docs/links.md", "source_external = true"),
    (
        "docs/entrypoints.md",
        "Explicit `node` references that match nothing are skipped with a warning",
    ),
)


@pytest.mark.parametrize(("relative", "phrase"), PINNED_CONTRACTS)
def test_pinned_contract_is_documented(relative: str, phrase: str) -> None:
    assert _flatten(phrase) in _flat(relative), f"{relative} no longer says: {phrase!r}"


def test_links_toml_uses_per_endpoint_external_flags() -> None:
    """Docs describe per-endpoint external flags, never an entry-level `external`."""
    for relative in LINKED_FILES:
        assert re.search(r"(?<!source_)(?<!target_)external = true", _raw(relative)) is None


# ── Installation and package metadata ─────────────────────────────────


def test_language_pack_floor_matches_pyproject(pyproject_data: dict[str, object]) -> None:
    project = cast("dict[str, object]", pyproject_data["project"])
    dependencies = cast("list[str]", project["dependencies"])
    assert "tree-sitter-language-pack>=1.25.2,<2.3" in dependencies


def test_binary_extra_and_limits_match_public_contract(pyproject_data: dict[str, object]) -> None:
    from trailmark.models import BinaryLimits

    project = cast("dict[str, object]", pyproject_data["project"])
    extras = cast("dict[str, list[str]]", project["optional-dependencies"])
    assert extras["binary"] == ["lief>=1.0,<2"]
    limits = BinaryLimits()
    assert (limits.tool_timeout, limits.import_timeout) == (30, 300)
    assert limits.max_output_bytes == 64 * 1024 * 1024
    assert limits.max_instructions == 1_000_000
    binary = _subparsers(build_parser())["binary"]
    assert _find_option(binary, "--max-instructions").default == 256
    assert _find_option(binary, "--language").default == "auto"


def test_import_edge_frontends_match_documentation() -> None:
    section = re.search(
        r"^### Import edges\n(.*?)(?=^##)", _raw("docs/graph-model.md"), re.S | re.M
    )
    assert section is not None
    documented = set(re.findall(r"\(`(\w+)`\)", section.group(1)))
    parsers = REPO_ROOT / "src/trailmark/parsers"
    emitting = {
        path.parent.name
        for path in parsers.glob("*/*.py")
        if "EdgeKind.IMPORTS" in (source := path.read_text()) or ".import_(" in source
    }
    assert documented == emitting
    assert "graph-model.md#import-edges" in _raw("docs/cli.md")


@pytest.mark.parametrize("relative", ["README.md", "docs/installation.md", "CONTRIBUTING.md"])
def test_python_version_matches_pyproject(
    relative: str,
    pyproject_data: dict[str, object],
) -> None:
    """Every stated Python version requirement must match pyproject.toml."""
    match = re.match(r">=\s*(\d+\.\d+)", _read_requires_python(pyproject_data))
    assert match, "Unexpected requires-python format"
    found = re.findall(r"Python\s*(?:&ge;|>=)\s*(\d+\.\d+)", _raw(relative))
    assert found, f"{relative} does not state a Python version requirement"
    assert set(found) == {match.group(1)}


def test_dunder_version_matches_pyproject(pyproject_data: dict[str, object]) -> None:
    project = cast("dict[str, object]", pyproject_data["project"])
    assert trailmark.__version__ == project["version"]


def test_sdist_ships_docs(pyproject_data: dict[str, object]) -> None:
    """The sdist contains these tests, so it must contain the files they read."""
    table = pyproject_data
    for key in ("tool", "hatch", "build", "targets", "sdist"):
        table = cast("dict[str, object]", table[key])
    included = cast("list[str]", table["only-include"])
    assert set(LINKED_FILES) <= set(included)
    assert "docs" not in included


def test_mutation_score_table_matches_campaign_gate() -> None:
    from tests.mutation_campaign import MAX_DROP, MAX_TIMEOUT_RATE, REFERENCE

    guide = _raw("docs/mutation-testing.md")
    for label, scope in (("Reviewed files", "reviewed"), ("Repository", "repository")):
        row = next(line for line in guide.splitlines() if line.startswith(f"| {label} |"))
        _, _, _, counts, minimum, _ = row.split("|")
        kills, total = counts.replace(",", "").split("/")
        assert Fraction(int(kills), int(total)) == REFERENCE[scope]
        assert minimum.strip() == f"{float(REFERENCE[scope] - MAX_DROP):.3%}"
    assert f"At most {float(MAX_TIMEOUT_RATE):.1%} of all mutants may time out" in _flat(
        "docs/mutation-testing.md"
    )


# ── CLI ────────────────────────────────────────────────────────────────


def _subparsers(parser: argparse.ArgumentParser) -> dict[str, argparse.ArgumentParser]:
    result = {}
    for action in parser._actions:  # noqa: SLF001
        if isinstance(action, argparse._SubParsersAction):  # noqa: SLF001
            for name, child in action.choices.items():
                result[name] = child
                result.update(
                    (f"{name} {nested}", value) for nested, value in _subparsers(child).items()
                )
    return result


def _find_option(parser: argparse.ArgumentParser, flag: str) -> argparse.Action:
    for action in parser._actions:  # noqa: SLF001
        if flag in action.option_strings:
            return action
    msg = f"Option `{flag}` not registered on parser"
    raise AssertionError(msg)


def test_every_subcommand_is_documented() -> None:
    for command in _subparsers(build_parser()):
        assert f"## `trailmark {command}`" in _raw("docs/cli.md"), f"`{command}` lacks a section"


def _documented_cli_options(text: str) -> dict[str, set[str]]:
    sections = re.split(r"^#{2,3} `trailmark ([^`]+)`\s*$", text, flags=re.MULTILINE)
    introduction = sections[0]
    commands = dict(zip(sections[1::2], sections[2::2], strict=True))
    result = {}
    for command, section in commands.items():
        words = command.split()
        parents = (commands[" ".join(words[:count])] for count in range(1, len(words)))
        scope = "\n".join((introduction, *parents, section))
        result[command] = set(
            re.findall(r"(?<![\w-])(?:--[A-Za-z][\w-]*|-[A-Za-z])(?![\w-])", scope)
        )
    if {"augment", "binary"} <= result.keys():
        # Both commands deliberately share the binary tool/range option table.
        shared = argparse.ArgumentParser(add_help=False)
        _add_binary_options(shared)
        flags = {flag for action in shared._actions for flag in action.option_strings}
        result["augment"].update(result["binary"] & flags)
    return result


def test_cli_option_inventory_distinguishes_tokens_and_command_sections() -> None:
    options = _documented_cli_options(
        "# CLI\nShared `--parser-options`.\n"
        "## `trailmark diff`\nUse `--repo`.\n"
        "## `trailmark constraints`\nShared `--claims`.\n"
        "### `trailmark constraints list`\nUse `--node`.\n"
        "### `trailmark constraints summary`\nUse `--parameter`.\n"
        "## `trailmark augment`\nUse `--binary`.\n"
        "## `trailmark binary`\nUse `--backend` and `--disassemble`.\n"
    )
    assert "--parser" not in options["diff"]
    assert "--repo" not in options["constraints list"]
    assert "--node" not in options["constraints summary"]
    assert options["constraints summary"] == {"--parser-options", "--claims", "--parameter"}
    assert "--backend" in options["augment"]
    assert "--disassemble" not in options["augment"]


def test_every_cli_option_is_documented() -> None:
    documented = _documented_cli_options(_raw("docs/cli.md"))
    for command, parser in _subparsers(build_parser()).items():
        for action in parser._actions:  # noqa: SLF001
            for flag in action.option_strings:
                if flag in {"-h", "--help"}:
                    continue
                assert flag in documented.get(command, set()), (
                    f"`trailmark {command} {flag}` is not documented in docs/cli.md"
                )


def test_analyze_synopsis_covers_output_modes() -> None:
    synopsis = _code_block_after("docs/cli.md", "## `trailmark analyze`", "bash")
    analyze = _subparsers(build_parser())["analyze"]
    (output,) = analyze._mutually_exclusive_groups  # noqa: SLF001
    modes = {option.option_strings[0] for option in output._group_actions}  # noqa: SLF001
    assert modes <= set(re.findall(r"--[a-z-]+", synopsis))
    assert "--error-trace NAME [--max-depth N] [--max-paths N]" in _flatten(synopsis)


def test_analyze_defaults_match_docs() -> None:
    analyze = _subparsers(build_parser())["analyze"]
    assert _find_option(analyze, "--language").default == "python"
    complexity = _find_option(analyze, "--complexity")
    assert complexity.default is None
    assert "-c" in complexity.option_strings
    assert _find_option(analyze, "--call-structure").default is False
    assert "The default is `python`" in _flat("docs/cli.md")
    assert _find_option(analyze, "--no-progress").default is False
    cli_doc = _flat("docs/cli.md")
    assert "When stderr is a terminal" in cli_doc
    assert "completed/total file counts for that language in the current source root" in cli_doc
    assert "Progress never appears in stdout" in cli_doc


def test_snapshot_cli_options_and_exit_status_are_documented() -> None:
    commands = _subparsers(build_parser())
    assert _find_option(commands["analyze"], "--snapshot").default is False
    for command in ("analyze", "diff"):
        assert _find_option(commands[command], "--preanalysis").default is False
    guide = _flat("docs/cli.md")
    assert "## Output and exit status" in guide
    assert "3 for incomplete binary evidence" in guide
    assert "Graph-evolution and review-gate workflows use `--preanalysis --snapshot`" in guide
    assert "Complete reloadable analysis as compact JSON" in guide


def test_snapshot_diff_inputs_and_source_selection_are_documented() -> None:
    diff = _subparsers(build_parser())["diff"]
    assert _find_option(diff, "--include").default == []
    assert _find_option(diff, "--exclude").default == []
    guide = _flat("docs/cli.md")
    assert "Snapshot inputs preserve historical evidence" in guide
    assert "The command never reparses a snapshot automatically" in guide
    assert "including temporary git worktrees" in guide
    assert "parameter or return types, `parameter_bindings`" in guide
    assert "diff snapshots, directories, and git revisions" in _flat("README.md")
    assert "signatures, parameter bindings" in _flat("README.md")
    api = _flat("docs/python-api.md")
    assert "`changes.parameter_bindings` reports the full `before` and `after` profiles" in api
    assert "A missing profile appears as `null`." in api
    assert "A known profile with no parameters appears as `[]`." in api


# ── Python API ─────────────────────────────────────────────────────────


def _public_query_methods() -> list[str]:
    return [
        name
        for name, member in inspect.getmembers(QueryEngine, predicate=callable)
        if not name.startswith("_")
    ]


def test_every_public_query_method_is_documented() -> None:
    api_doc = _raw("docs/python-api.md")
    for name in _public_query_methods():
        assert f"{name}(" in api_doc, f"QueryEngine.{name}() is not documented"


@pytest.mark.mutation_fast
def test_exception_evidence_contract_is_documented() -> None:
    from trailmark.models import ExceptionEventKind

    guide = _flat("docs/graph-model.md")
    for kind in ExceptionEventKind:
        assert f"`{kind.value}`" in guide
    assert "does not mean a function cannot fail" in guide
    assert "Events do not establish runtime handler matching" in guide
    assert "Unknown operands remain visible" in guide
    assert "`exception_events(name)`" in guide
    assert "`exception_events`" in _flat("docs/python-api.md")
    assert "`exception_support()`" in _flat("docs/python-api.md")
    assert "`error_trace(name)`" in _flat("README.md")
    assert "error_trace(name, *, max_depth=8, max_paths=100)" in _flat("docs/python-api.md")
    assert "--error-trace NAME" in _flat("docs/cli.md")
    assert 'hasattr(engine, "error_trace")' in _flat("docs/skills-compatibility.md")
    assert "CodeGraph.error_evidence" in guide
    assert "Compare failure evidence with `trailmark diff`" in _flat("README.md")
    assert "An `error_evidence` change on a modified node" in _flat("docs/cli.md")
    api = _flat("docs/python-api.md")
    assert "`changes.error_evidence` compares the recorded failure operations" in api
    assert "The `type_bindings` map shows which exception names" in api
    assert "Region references use one-based positions" in api
    assert "`resource_headers` links a resource specification to its cleanup event" in api
    assert "groups its initializer calls with that signal" in api
    assert "Each region lists only its direct members" in api
    trace = _flat("docs/exceptions.md")
    assert "operations and their handler coverage" in trace
    assert "All built-in frontends" in _flat("README.md")
    for term in (
        "graph_boundary",
        "possible_bypass",
        "possible_suppressed_close",
        "unknown_resource_close_target",
        "unknown_resource_close_effect",
        "Moving a factory call before `try` can put its failure outside the catch",
        "a direct `System` exception base can establish a catch",
        "For FunC, `catch (_, code)` and other simple wildcard handlers",
        "ambient",
        "trigger_error",
        "fmt.Errorf",
        "async_boundary",
        "generator_boundary",
        "unknown_result_use",
        "nonlocal_jump",
        "declared_exception",
        "proof_obligation",
        "schema_contract",
        "`[Item!]` constrains each element and `[Item]!` constrains the list",
        "Input object fields and arguments do not create result origins",
        "binary_unwind_unknown",
    ):
        assert term in trace
    assert "--language rust --error-trace decode" in _flat("docs/cli.md")
    assert "Binary steps include an `address`" in _flat("docs/python-api.md")
    for document in ("docs/cli.md", "docs/python-api.md"):
        assert "`exception_support` for identified frontend languages" in _flat(document)
        assert "nonempty node `exception_events`" in _flat(document)
    from trailmark.models.exception_support import exception_support_for

    audit = _raw("docs/exceptions.md")
    rows = re.findall(r"^\| ([a-z_]+) \|", audit, re.MULTILINE)
    assert set(rows) == set(supported_languages())
    for language in supported_languages():
        support = exception_support_for(language)
        row = (
            "| "
            + " | ".join(
                [
                    language,
                    support.events.value,
                    support.type_hints.value,
                    support.handlers.value,
                    support.cleanup.value,
                    support.declarations.value,
                    support.notes,
                ]
            )
            + " |"
        )
        assert row in audit
    prose = _flatten(audit)
    assert "ordinary calls alone do not recover exceptional control flow" in prose
    assert "2009 interruption research" in prose
    assert "vulnerability claims about current runtimes" in prose
    assert "PHP 8.5.12" in prose
    assert "Cross-language review seeds" in prose
    binaries = _flat("docs/binaries.md")
    assert "`complete=true` does not certify exceptional control-flow completeness" in binaries
    assert "handler dispatch and implicit unwind cleanup are not reconstructed" in binaries


def test_documented_methods_exist() -> None:
    """Every method in the python-api.md reference tables exists on QueryEngine."""
    documented = re.findall(r"^\| `([a-z_]+)\(", _raw("docs/python-api.md"), re.MULTILINE)
    assert documented, "No method rows found in docs/python-api.md"
    missing = sorted(set(documented) - set(_public_query_methods()))
    assert not missing, f"docs/python-api.md documents missing methods: {missing}"


@pytest.mark.parametrize(
    ("method", "documented_signature"),
    re.findall(r"^\| `([a-z_]+)(\([^`]*\))` \|", _raw("docs/python-api.md"), re.MULTILINE),
)
def test_documented_signatures_match(
    method: str,
    documented_signature: str,
) -> None:
    """Compare each complete row, including argument names and keyword-only markers."""
    signature = inspect.signature(getattr(QueryEngine, method))
    parameters = [
        parameter.replace(annotation=inspect.Parameter.empty)
        for name, parameter in signature.parameters.items()
        if name != "self"
    ]
    rendered = str(
        signature.replace(parameters=parameters, return_annotation=inspect.Signature.empty)
    ).replace("'", '"')
    assert documented_signature == rendered, f"{method}() row should show {method}{rendered}"


# ── Enums ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("relative", "enum"),
    [
        ("docs/graph-model.md", NodeKind),
        ("docs/graph-model.md", NodeOrigin),
        ("docs/graph-model.md", EdgeKind),
        ("docs/graph-model.md", EdgeConfidence),
        ("docs/augmenting.md", AnnotationKind),
        ("docs/python-api.md", AnnotationKind),
        ("docs/entrypoints.md", EntrypointKind),
        ("docs/entrypoints.md", TrustLevel),
        ("docs/entrypoints.md", AssetValue),
    ],
)
def test_every_enum_value_is_documented(relative: str, enum: type[Enum]) -> None:
    text = _raw(relative)
    missing = [member.value for member in enum if f"`{member.value}`" not in text]
    assert not missing, f"{relative} does not document {enum.__name__} values {missing}"


# ── Supported languages ───────────────────────────────────────────────

_HEADER_EXTENSIONS = {"c": {".h"}, "objc": {".h"}}


def _language_rows() -> list[list[str]]:
    section = re.search(
        r"^## Supported languages\n(.*?)(?=^#)", _raw("docs/languages.md"), re.S | re.M
    )
    assert section, "Could not find '## Supported languages' in docs/languages.md"
    rows = []
    for line in section.group(1).splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0] not in {"Language", "---"}:
            rows.append(cells)
    assert rows, "No rows parsed from the Supported languages table"
    return rows


def test_language_keys_match_registry() -> None:
    keys = [row[2].strip("`") for row in _language_rows()]
    assert len(keys) == len(set(keys)), "Duplicate --language keys in language guide"
    assert set(keys) == set(supported_languages())


def test_android_callback_scope() -> None:
    assert "use the direct component base and parameter types" in _flat("docs/entrypoints.md")
    guide = _flat("docs/entrypoint-patterns.md")
    assert "API 35 overloads with a trailing `ComponentCaller`" in guide
    assert "except the final `onBind`, plus `onStartJob` and `onStopJob`" in guide
    assert "This fallback excludes the two job callbacks" in guide


def test_entrypoint_coverage_lists_every_frontend() -> None:
    section = _raw("docs/entrypoints.md").split("## Framework coverage", 1)[1].split("###", 1)[0]
    rows = re.findall(r"^\| ([^|]+?) \| (.+) \|$", section, re.MULTILINE)
    languages = [name for name, _ in rows if name not in {"Language", "---"}]
    assert sorted(languages) == sorted(row[0] for row in _language_rows())


def test_go_erlang_initialization_evidence() -> None:
    guide = _flat("docs/entrypoints.md")
    for text in (
        "initialization hooks without adding attack-surface tags or caller edges",
        "`go.init` identifies each package-level `init` declaration",
        "Receiver methods named `init` do not qualify",
        "`erlang.on_load` points from a literal `-on_load(Name/0).`",
        "in the same module, even without an export",
        "keeps the directive and leaves the target unresolved",
    ):
        assert text in guide


def test_script_hooks_retain_runtime_uncertainty() -> None:
    section = (
        _flat("docs/entrypoints.md")
        .split("### Script lifecycle hooks", 1)[1]
        .split("### Startup and callback limits", 1)[0]
    )
    assert "Lifecycle evidence adds no entrypoint tags or call edges" in section
    for rule in (
        "php.register_shutdown_function",
        "bash.trap_exit",
        "ruby.at_exit",
        "perl.BEGIN",
        "r.onLoad",
    ):
        assert f"`{rule}`" in section
    assert "`r.onLoad` resolves the binding to a direct, two-parameter `.onLoad`" in section
    assert "unresolved `package_context` and `namespace_loading`" in section


def test_language_extensions_match_registry() -> None:
    for _name, extensions, key, _extracts in _language_rows():
        documented = {item.strip().strip("`") for item in extensions.split(",")}
        language = key.strip("`")
        expected = set(_LANGUAGE_EXTENSIONS[language]) | _HEADER_EXTENSIONS.get(language, set())
        assert documented == expected, f"Language-guide extensions for {language} drifted"


def test_powershell_script_module_export_evidence() -> None:
    guide = _flat("docs/entrypoints.md")
    assert "`powershell.implicit_export` records direct functions and filters" in guide
    assert "`manifest_exports`, `import_selection` and `runtime_activation` unresolved" in guide
    assert "An empty `Export-ModuleMember` disables default exports" in guide
    assert "A later declaration of the same kind updates the exported body" in guide
    assert "Default `.psm1` exports appear as [candidates]" in _flat("docs/languages.md")


def test_language_overview_links_to_registry_checked_inventory() -> None:
    assert (
        "[language guide](https://github.com/trailofbits/trailmark/blob/main/docs/languages.md#supported-languages)"
        in _raw("README.md")
    )


# ── Executable examples ───────────────────────────────────────────────


def test_module_ids_depend_on_parse_scope(tmp_path: Path) -> None:
    source = tmp_path / "src" / "auth" / "token.py"
    source.parent.mkdir(parents=True)
    source.write_text("def verify(): pass\n")
    assert "token:verify" in parse_file(str(source)).nodes
    assert "src.auth.token:verify" in parse_directory(str(tmp_path)).nodes
    init = source.parent / "__init__.py"
    init.write_text("def initialize(): pass\n")
    assert "auth:initialize" in parse_file(str(init)).nodes
    guide = _flat("docs/graph-model.md")
    assert "**Directory module IDs** are root-relative dotted paths" in guide
    assert "Single-file parsing uses the file stem instead" in guide
    assert "`__init__.py` uses its parent directory's name" in guide


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("language", "suffix", "source", "confidence"),
    [
        ("python", "py", "def f():\n    auth.verify()\n", EdgeConfidence.INFERRED),
        ("rego", "rego", "package p\nallow { coin.transfer(1) }\n", EdgeConfidence.UNCERTAIN),
        ("sway", "sw", "script; fn f() { coin::transfer(); }", EdgeConfidence.UNCERTAIN),
        (
            "tact",
            "tact",
            "contract C { fun f(other: C) { other.transfer(); } }",
            EdgeConfidence.UNCERTAIN,
        ),
    ],
)
def test_unresolved_confidence_varies_by_frontend(
    tmp_path: Path, language: str, suffix: str, source: str, confidence: EdgeConfidence
) -> None:
    path = tmp_path / f"sample.{suffix}"
    path.write_text(source)
    calls = parse_file(str(path), language=language).unresolved_calls()
    assert len(calls) == 1
    assert calls[0].confidence == confidence
    guide = _flat("docs/graph-model.md")
    assert "In the [Python example](#example)" in guide
    assert "Confidence varies by frontend" in guide


def test_readme_quick_start_uses_released_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The install command selects a release, even while the guides track main."""
    example = _code_block_after("README.md", "## Quick start", "python")
    notes = _raw("docs/python-api.md").split("### Version notes", 1)[1].split("\n## ", 1)[0]
    for method in (
        "call_metrics",
        "recursive_groups",
        "module_cycles",
        "call_structure",
        "error_trace",
    ):
        assert f"`{method}`" in notes
    for row in notes.splitlines():
        if row.startswith("| Unreleased |"):
            for method in re.findall(r"`(\w+)`", row):
                if hasattr(QueryEngine, method):
                    monkeypatch.delattr(QueryEngine, method)

    project = tmp_path / "path/to/project"
    project.mkdir(parents=True)
    (project / "client.py").write_text("def verify_signature(): pass\n")
    monkeypatch.chdir(tmp_path)
    exec(compile(example, "readme-quick-start", "exec"), {})  # noqa: S102


@pytest.mark.mutation_fast
def test_documented_example_graph(tmp_path: Path) -> None:
    """The README and guide diagrams match the guide's executable example."""
    (tmp_path / "app.py").write_text(
        _code_block_after("docs/graph-model.md", "Given `app.py`", "python")
    )
    engine = QueryEngine.from_directory(str(tmp_path))
    graph = json.loads(engine.to_json())
    for relative, marker in (
        ("README.md", "## Example graph"),
        ("docs/graph-model.md", "Trailmark produces this graph"),
    ):
        mermaid = _code_block_after(relative, marker, "mermaid")
        for label in re.findall(r'\["([^"]+)"\]', mermaid):
            assert label in graph["nodes"], f"{relative} shows {label}, which is not a node"
    calls = {(e["source"], e["target"]) for e in graph["edges"] if e["kind"] == "calls"}
    assert ("app:handle_request", "proxy.unresolved:auth.verify") in calls
    assert ("app:Auth.verify", "app:Auth._check_sig") in calls
    assert [n["id"] for n in engine.ancestors_of("Auth._check_sig")] == ["app:Auth.verify"]
    unresolved = engine.unresolved_calls("handle_request")
    assert [row["target"] for row in unresolved] == ["proxy.unresolved:auth.verify"]


def test_active_job_visibility_example(tmp_path: Path) -> None:
    source = _code_block_after("docs/entrypoint-patterns.md", "### Rails Active Job", "ruby")
    (tmp_path / "example.rb").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "example:SendReceipt.perform"
    assert entry["description"] == "Rails Active Job perform method"
    assert entry["attributes"]["ruby_visibility"] == "private"


def test_shared_route_handler_example(tmp_path: Path) -> None:
    source = _code_block_after("docs/entrypoints.md", "Registrations and bindings", "javascript")
    (tmp_path / "app.js").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert [row["node_id"] for row in engine.attack_surface()] == ["app:status"]
    routes = [row for row in engine.entrypoint_evidence() if row["rule"] == "express.route"]
    assert sorted(row["details"]["path"] for row in routes) == ["/health", "/ready"]


@pytest.mark.parametrize(
    ("section", "fence", "suffix", "description"),
    [
        ("### Django REST Framework", "python", "py", "Django REST Framework viewset action"),
        ("combines the literal namespace", "ruby", "rb", "Sinatra route block"),
        ("### Plumber routes", "r", "R", "Plumber HTTP handler"),
        ("### Shiny gadgets", "r", "R", "Shiny HTTP handler"),
        ("### Mojolicious routers", "perl", "pm", "Mojolicious HTTP handler"),
        ("### Spring GraphQL", "java", "java", "Spring GraphQL handler"),
        ("### Spring messaging listeners", "java", "java", "RabbitMQ listener"),
    ],
)
def test_framework_registration_examples(
    tmp_path: Path, section: str, fence: str, suffix: str, description: str
) -> None:
    source = _code_block_after("docs/entrypoint-patterns.md", section, fence)
    (tmp_path / f"example.{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    [entry] = engine.attack_surface()
    assert entry["description"] == description
    if fence == "ruby":
        assert entry["attributes"]["ruby_sinatra_path"] == "/v1/status"


@pytest.mark.mutation_fast
def test_call_structure_example(tmp_path: Path) -> None:
    source = _code_block_after("docs/python-api.md", "as `src/parity.py`", "python")
    (tmp_path / "parity.py").write_text(source)
    report = QueryEngine.from_directory(str(tmp_path)).call_structure()
    assert report["resolved_call_pairs"] == 2
    assert report["recursive_groups"][0]["members"] == ["parity:even", "parity:odd"]
    assert report["module_cycles"] == []
    assert "The two counts exclude the function itself" in _flat("docs/python-api.md")
    assert "Repeated calls count once" in _flat("docs/cli.md")
    assert "`GraphStore.call_structure()`" in _flat("docs/graph-model.md")
    assert "trailmark analyze --call-structure src" in _flat("README.md")


def test_call_resolution_example(tmp_path: Path) -> None:
    """docs/call-resolution.md shows the exact report for its example file."""
    source = _code_block_after("docs/call-resolution.md", "For this file", "rust")
    (tmp_path / "lib.rs").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    documented = json.loads(_code_block_after("docs/call-resolution.md", "the report is", "json"))
    assert engine.call_resolution() == documented


def test_solidity_state_example(tmp_path: Path) -> None:
    (tmp_path / "token.sol").write_text(
        "contract Token { mapping(address => uint) balances;"
        "function transfer(address to, uint amount) public { balances[to] += amount; } }"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="solidity")
    for query in (engine.state_read_by, engine.state_written_by):
        assert [node["id"] for node in query("Token.transfer")] == ["token:Token.balances"]
    for query in (engine.readers_of, engine.writers_of):
        assert [node["id"] for node in query("Token.balances")] == ["token:Token.transfer"]
    assert engine.callees_of("Token.transfer") == []
    assert "token:Token.balances" in _raw("docs/languages.md")


def test_call_sites_are_distinguished_from_targets(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("fn handle() { value.unwrap(); value.unwrap(); }")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    report = engine.call_resolution()
    assert report["unresolved_call_sites"] == 2
    assert report["unresolved_targets"] == 1
    assert len(engine.unresolved_calls("handle")) == 2


# ── Links ──────────────────────────────────────────────────────────────

_FENCE = re.compile(r"^```.*?^```", re.DOTALL | re.MULTILINE)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*(?:\s#+)?$", re.MULTILINE)


def _github_slug(heading: str) -> str:
    """Approximate GitHub's heading anchor algorithm for ASCII headings."""
    text = re.sub(r"[^\w\- ]", "", heading.lower())
    return text.replace(" ", "-")


@cache
def _anchors(relative: str) -> frozenset[str]:
    seen: dict[str, int] = {}
    anchors: set[str] = set()
    for heading in _HEADING.findall(_FENCE.sub("", _raw(relative))):
        slug = _github_slug(heading)
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return frozenset(anchors)


def _prose(relative: str) -> str:
    """Return a document without fenced or inline code, where links are literal."""
    return _INLINE_CODE.sub("", _FENCE.sub("", _raw(relative)))


def _link_target(relative: str, url: str) -> tuple[str, str] | None:
    """Map a link to (repo-relative file, anchor), or None for external links."""
    if url.startswith(REPO_URL_PREFIX):
        url = url.removeprefix(REPO_URL_PREFIX)
        base = REPO_ROOT
    elif re.match(r"[a-z]+:", url):
        return None
    else:
        base = (REPO_ROOT / relative).parent
    path, _, anchor = url.partition("#")
    target = (base / path).resolve() if path else (REPO_ROOT / relative)
    return target.relative_to(REPO_ROOT).as_posix(), anchor


def test_docs_index_links_to_every_public_guide() -> None:
    index = "docs/README.md"
    links = {
        target[0]
        for url in _LINK.findall(_prose(index))
        if (target := _link_target(index, url)) is not None
    }
    assert {name for name in LINKED_FILES if name.startswith("docs/")} - {index} <= links


def test_documentation_links_lead_to_index(pyproject_data: dict[str, object]) -> None:
    project = cast("dict[str, object]", pyproject_data["project"])
    urls = cast("dict[str, str]", project["urls"])
    index = "docs/README.md"
    assert urls["Documentation"] == REPO_URL_PREFIX + index
    assert urls["Documentation"] in _LINK.findall(_prose("README.md"))
    assert index in _LINK.findall(_prose("CONTRIBUTING.md"))


@pytest.mark.parametrize(
    "relative",
    (*LINKED_FILES, "tests/fixtures/binary/README.md", "tests/fixtures/entrypoints/README.md"),
)
def test_internal_links_resolve(relative: str) -> None:
    _check_internal_links(relative)


@pytest.mark.skipif((REPO_ROOT / "PKG-INFO").is_file(), reason="AGENTS.md is checkout-only")
def test_agent_guide_links_to_preprocessing_limits() -> None:
    _check_internal_links("AGENTS.md")
    assert (
        "[preprocessing limitations and agent workarounds]"
        "(docs/parser-coverage.md#c-family-preprocessing-limitations)" in _flat("AGENTS.md")
    )


def _check_internal_links(relative: str) -> None:
    for url in _LINK.findall(_prose(relative)):
        resolved = _link_target(relative, url)
        if resolved is None:
            continue
        target, anchor = resolved
        assert (REPO_ROOT / target).exists(), f"{relative} links to missing {url}"
        if anchor and target.endswith(".md"):
            assert anchor in _anchors(target), f"{relative} links to missing anchor {url}"


def test_readme_links_work_on_pypi() -> None:
    """PyPI renders README.md without the repository, so links must be absolute."""
    for url in _LINK.findall(_prose("README.md")):
        assert re.match(r"[a-z]+:", url), f"README.md link {url} breaks on PyPI"


def _read_requires_python(pyproject_data: dict[str, object]) -> str:
    project = cast("dict[str, object]", pyproject_data["project"])
    value = project.get("requires-python")
    assert isinstance(value, str), "requires-python is missing or not a string"
    return value


@pytest.mark.parametrize(
    "marker",
    [
        "`file:factory.hidden`",
        "`binding_blocked`",
        "TSX grammar",
        "`unsafe(no_mangle)`",
        "source-offset",
        "`$argN`",
        "lexical package",
        "`_ENV`",
        "quoting constructors",
        "relation/routine namespaces",
        "`abi(embed_v0)`",
        "property tests, benchmarks",
        "destructured arguments",
        "soft casts",
        "labeled switch",
        "`procref`",
        "`pub proc`",
        "Bash 5.3",
        "`coproc`",
        "`method_id`",
        "`#declaration`",
        "`deferred`",
        "`macro_signature_unresolved`",
        "`syntax_error_context`",
        "`assert!(...)`",
        "generic impl declarations",
        "literal `self` receiver",
        "`unsupported_syntax`",
        "`package fun`",
        "`file:api.init`",
        "`$operator.plus_plus`",
        "breadth-first search",
        "include depth capped at 16",
        "closure capped at 128 headers",
        "Compiler `-I` directories are not searched",
        "platform compatibility shims",
        "latest preceding definition",
        "C#, Dart, Java, Objective-C",
        "builtin.move:assert!",
        "Arrow-valued class fields retain method kind",
        "comment between the macro and brace",
        "literal `#if 0` and `#elif 0` arms",
        "masks are committed only inside independently verified function spans",
        "Line-spliced comments and literals with LF or CRLF cannot contribute braces or calls",
        "Directive classification removes line splices and comments",
        "Expansion text is capped at 16,384 characters",
        "Declaration lookup follows at most 16 include edges and visits at most 128 files",
        "including the entry source",
        "Unterminated block comments keep their trailing bytes opaque and remain diagnosed",
        "Line splices join macro tokens before declaration expansion",
        "callback parameters still shadow same-named globals through nested declarators",
        "Callable-reference discovery respects parameter shadowing",
        "Directives may follow leading whitespace or comments at the start of a line",
        "Standalone line splices between tokens are omitted before span verification",
        "The recorded spelling of UTF-8 macro names is preserved by `#undef`",
        "Line splices in block-macro names and adjacent comments are recognized",
        "Whitespace and trailing comments on `#undef` invalidate earlier macro definitions",
        "`include_unverified=True`",
        "include closures to break same-name ties",
        "Block-scope function prototypes",
        "import aliases of `typing` and `typing_extensions`",
        "`file:NS.Inner.method`",
        "`$class@line_column`",
        "Parameters shadow outer imports through nested callbacks",
        "matching source file takes precedence over a directory",
        "curried C# and Dart lambdas",
        "Extremely deep PHP conditional or parenthesized expressions",
        "Alias-expanded and fully qualified calls both remain uncertain",
        "Module `const`/`let` arrows and function expressions",
    ],
)
def test_parser_coverage_contracts(marker: str) -> None:
    assert marker in _flat("docs/parser-coverage.md")


@pytest.mark.parametrize(
    "marker",
    [
        "`import_binding`",
        "`indirect_call`",
        "Repeated callables** in Python",
        "definite Python lexical import binding",
        "including inspected parent packages initialized by a dotted import",
    ],
)
def test_round3_graph_model_contracts(marker: str) -> None:
    assert marker in _flat("docs/graph-model.md")


def test_augmentation_filesystem_path_contract() -> None:
    assert "percent-decoded exactly once" in _flat("docs/augmenting.md")
    assert "literal `#`, `?` and `%` characters are preserved" in _flat("docs/augmenting.md")


def test_header_link_provenance_contract() -> None:
    assert "`include_unverified=True`" in _flat("docs/graph-model.md")
    assert "could not verify an include path in either direction" in _flat("docs/graph-model.md")
    assert "does not establish that the caller lacks an include" in _flat("docs/graph-model.md")


@pytest.mark.parametrize(
    "marker",
    [
        "calling function can rebind its parameter",
        "function declared in an enclosing function",
        "identifier-only initializer arguments",
        "signature-only parameters do not introduce runtime bindings",
        "the module owns calls made while evaluating a top-level class",
        "The enclosing callable owns those calls for a local class",
        "Computed keys run before static fields and blocks",
        "The class node owns instance field initializers",
        "Repeated TypeScript namespace blocks share a container",
        "splats, double splats",
        "`from typing import overload as ...` aliases",
    ],
)
def test_round5_binding_contracts(marker: str) -> None:
    assert marker in _flat("docs/parser-coverage.md")


@pytest.mark.parametrize(
    "marker",
    [
        "final module binding",
        "inside a conditional branch",
        "external block-scope prototype",
        "Generator expressions",
        "default parameter expressions",
        "Getter and setter bodies",
        "Descendants of C# overloads",
        "different fixed positional arities",
        "message such as `[Box read]` can link to `Box.+read` with inferred confidence",
        "distinguish `send::` from `send:`",
        "parameters introduced by a same-file macro also hide class names inside nested blocks",
        "the expanded name owns the calls and captured blocks",
        "as a class message in `.m` and an ivar message in `.mm`",
        "imported or included with quotes before the send",
        "conflicting superclass declarations stay unresolved",
        "default property backing ivars",
        "indexed once per body",
        "`$returned@line_column_endbyte`",
        "numbered block/lambda parameters",
        "Move `Self::name()`",
    ],
)
def test_release_followup_coverage_contracts(marker: str) -> None:
    assert marker in _flat("docs/parser-coverage.md")


def test_release_followup_graph_contracts() -> None:
    text = _flat("docs/graph-model.md")
    assert "`external_prototype`" in text
    assert "`$returned@line_column_endbyte`" in text
    assert "`Item:Item.update@2_4_2`" in text
    assert "Nested declarations inherit their owner's final positioned ID" in text


@pytest.mark.parametrize(
    "path,marker",
    [
        ("docs/graph-model.md", "all module-level classes and functions"),
        ("docs/graph-model.md", "C++, Go and Rust returned-call expressions"),
        ("docs/graph-model.md", "`static_prototype`"),
        ("docs/graph-model.md", "`$indirect@line_column_endbyte`"),
        ("docs/skills-compatibility.md", "binding's ID"),
        ("docs/skills-compatibility.md", "separate `$namespace`"),
        ("docs/parser-coverage.md", "object-like parameter-list"),
        ("docs/parser-coverage.md", "Known declaration wrappers take precedence"),
        ("docs/parser-coverage.md", "Definitions in a `try` body"),
        ("docs/parser-coverage.md", "Captured Python, Kotlin, Swift and C# parameters"),
        ("docs/parser-coverage.md", "Parameter decorators follow method decorators"),
        ("docs/parser-coverage.md", "A `do` body runs at least once"),
        ("docs/parser-coverage.md", "callees do not bind to an operand"),
        ("docs/parser-coverage.md", "bare implicit `it`"),
    ],
)
def test_final_parser_followup_contracts(path: str, marker: str) -> None:
    assert marker in _flat(path)


def test_zig_typed_local_navigation_contract() -> None:
    text = _flat("docs/languages.md")
    assert "unique local variable with an explicit named-container type" in text
    assert "direct `.init()` initializer" in text
    assert "parameters and captures block this inference" in text
    assert "b: *const Box" in text
    assert "`b.get()` to `Box.get` with inferred confidence" in text
    assert "payload captures, imported types and ambiguous declarations" in text
    assert "leaves mutable pointer receivers outside this inference" in text


@pytest.mark.parametrize(
    ("guide", "passage"),
    [
        ("call-resolution", "A literal namespace path such as `detail::compare(x)`"),
        ("parser-coverage", "An incomplete Tact argument list leaves an uncertain proxy"),
        ("parser-coverage", "`call_sites()` retains the file's `source_parse_errors` gap"),
        ("call-resolution", "The limit includes unnamed and defaulted parameters"),
        ("parser-coverage", "restore a getter inside a property"),
        ("parser-coverage", "Kotlin reads generic parameters from each declaration's own"),
        ("call-resolution", "a Kotlin object or companion method"),
        ("call-resolution", "For `Box().work()`, Trailmark can infer a call to the member"),
        ("call-resolution", "An implicit read adds no call site or default execution path"),
        ("graph-model", '`reference_context="kotlin_delegated_read"` and the `property` name'),
        ("parser-coverage", "can retain a possible getter as a source reference"),
        (
            "call-resolution",
            "positional argument count, accounting for optional positional defaults",
        ),
        ("call-resolution", "unique generative constructor in the same class"),
        ("call-resolution", "removes overloads that cannot accept the argument count"),
        ("call-resolution", "protected instance method on the direct base class"),
        ("call-resolution", "the explicit type of a local or field"),
        ("languages", "an attributed `where` helper"),
        ("languages", "Both helpers must keep their original owners"),
        ("languages", "Brace groups retain the enclosing scope"),
        ("languages", "A literal `const Self = @This()`"),
        ("languages", "Unnamed parameters count toward arity"),
        ("languages", "a stable literal `our @EXPORT_OK`"),
        ("languages", "An unmodified local `require` result"),
        ("languages", "`impl Read for Contract` can implement either an ABI or an ordinary trait"),
        ("languages", "`service::Read` cannot borrow the local declaration"),
        ("languages", "a sibling file under the same `R/` directory"),
        ("languages", "after an assigned `if` stays in its containing callable"),
        ("languages", "intact ordinary methods can retain bare same-container links"),
        ("languages", "Local declarations such as `Dim x As New Box(Value())`"),
        ("languages", "`offset` is a value argument"),
        ("languages", "the complete concatenation is one argument to `Show`"),
        ("languages", "Custom infix applications and parenthesized operator names"),
        ("languages", "Parenthesized predicates and function terms in equalities"),
        ("parser-coverage", "Python treats that root as a package for relative imports"),
        ("parser-coverage", "an explicit relative default import"),
        ("parser-coverage", "including alternatives under `#[cfg]`"),
        ("parser-coverage", "declared value or pointer receiver"),
        ("parser-coverage", "grouped imports and `use function` aliases"),
        ("parser-coverage", "the namespace gains a `#namespace` suffix"),
        ("parser-coverage", "Union definitions and extensions link each member"),
        ("parser-coverage", "For SQL and PL/pgSQL functions and procedures"),
        ("parser-coverage", "looks through `ONLY` and recognizes `USING` sources"),
        ("parser-coverage", "Each source follows the CTE scope of its own query"),
        ("parser-coverage", "A common table expression (CTE) can shadow"),
        ("parser-coverage", "SQL can recover grouped joins"),
        (
            "parser-coverage",
            "A bare `syscall.inspect` addresses the kernel export `::$kernel::inspect`.",
        ),
        ("parser-coverage", "a unique public sibling function"),
        ("parser-coverage", "A `mod.masm` can link to a unique selected child file"),
        ("languages", "typed procedures, structs, aliases, entrypoints, constants, invocations"),
        ("parser-coverage", "struct fields link to unique types declared in the same file"),
        ("parser-coverage", "Trailmark does not infer stack arguments at call sites."),
        ("parser-coverage", "FunC treats `op::item` as one name"),
        ("parser-coverage", "FunC can recover wildcard catches"),
        ("parser-coverage", "throughout the file and a clean second parse"),
        ("parser-coverage", "Sway records top-level `use` paths"),
        ("call-resolution", "An unrelated file cannot provide a missing import"),
        ("call-resolution", "A child of that library lives under `lib/`"),
        ("parser-coverage", "Erlang can resolve `?MODULE:name(args)`"),
        ("parser-coverage", "Circom records `imports` edges"),
        ("parser-coverage", "Circom 2.2 buses appear as `struct` nodes"),
        ("parser-coverage", "Each declaration group keeps its own edge"),
        ("languages", "templates, functions, signals, buses, components"),
        ("parser-coverage", "Move excludes calls in inline `spec` blocks"),
        ("parser-coverage", "An `extends` function needs a matching receiver type"),
        ("parser-coverage", "Directory linking follows `data` paths and file-local imports"),
        ("parser-coverage", "the static prefix `found.vars` identifies the rule"),
        ("parser-coverage", "Ruby records literal top-level `require_relative` imports"),
        ("parser-coverage", "a unique public singleton method in the same file"),
        ("parser-coverage", "A transitive require can invalidate a target"),
        ("parser-coverage", "A following `def self.run` stays public"),
        ("parser-coverage", "`private_class_method :run` or `private :run` inside `class << self`"),
        ("parser-coverage", "Haskell links explicit imports to unique source module headers"),
        ("parser-coverage", "one visible imported function or operator"),
        ("parser-coverage", "unconditional forwarding macro"),
        ("parser-coverage", "`objc_declaration_markers`"),
    ],
)
def test_language_linking_guides(guide: str, passage: str) -> None:
    assert passage in _flat(f"docs/{guide}.md")


def test_swift_self_and_cleanup_resolution_contract() -> None:
    text = _flat("docs/call-resolution.md")
    assert "`call_sites()` uses the method's final node ID" in text
    assert "preserves the location of each call in the extension file" in text
    assert "`self.method()` call resolves to a unique method" in text
    assert "`self(...)` uses the same lookup for `callAsFunction`" in text
    assert "Capture rebinding, syntax recovery" in text
    assert "`extension Result` cannot attach to `PathMonitor.Result`" in text
    assert "`Self.make(...)` and `Box.make(...)`" in text
    assert "when all external labels match" in text
    assert "initializer delegation through `self.init(...)`" in text
    assert "on a type or any merged extension can introduce inherited" in text
    assert "Overloads that share labels or allow default or variadic arguments" in text
    assert "A Swift `defer` body belongs to its enclosing function or method" in text
    assert "a clean Swift caller can still resolve a type method or initializer" in text
    assert "retain the file's `source_parse_errors` gap" in text
    assert "Actual closures nested inside cleanup code keep their own nodes and calls" in text


def test_csharp_base_type_contract() -> None:
    text = _flat("docs/parser-coverage.md")
    assert "including the first" in text and "`class Item : Marker {}` implements `Marker`" in text
    assert "An interface uses `inherits` for each explicit base interface" in text
    assert "Each partial declaration resolves its bases in its own scope" in text
    assert "ambiguous and uninspected base names in `csharp_bases`" in text
    assert "`csharp_exception_base` records the qualified name" in text
    assert "first listed base as `inherits`" not in text


def test_mvc_http_attribute_contract() -> None:
    assert "`NonController` excludes the class" in _flat("docs/entrypoints.md")
    guide = _flat("docs/entrypoint-patterns.md")
    assert "A C# class method defaults to private" in guide
    assert "A VB.NET class method defaults to public" in guide
    assert "snippets without a controller name or marker" in guide
    assert "a concrete controller can inherit a public HTTP action" in guide
    assert "written parameter types and passing modes" in guide
    assert "Both C# action checks honor aliases for `NonAction` and `NonController`" in guide


def test_csharp_constructor_site_contract() -> None:
    text = _flat("docs/call-resolution.md")
    assert "Explicit C# `new Type(...)` expressions retain constructor call sites" in text
    assert "Static constructors are excluded" in text
    assert "namespace imports block binding to outer namesakes" in text


def test_powershell_declared_class_bases() -> None:
    guide = _flat("docs/languages.md")
    for phrase in (
        "an `inferred` `inherits` edge from `Route`",
        "A later declaration blocks a same-named import",
        "leading literal `using module ./lib.psm1`",
        "`Import-Module` does not make classes available",
        "The first name can itself be an interface",
        "types and interface implementations unlinked",
    ):
        assert phrase in guide


def test_java_servlet_version_contract() -> None:
    assert "Jakarta Servlet 6.1 `doPatch`" in _flat("docs/entrypoints.md")
    text = _flat("docs/entrypoint-patterns.md")
    assert "public `service(ServletRequest, ServletResponse)` overload" in text
    assert "leaves `servlet_version` unresolved" in text
    assert "`javax.servlet` API has no `doPatch` callback" in text


def test_cpp_h_directory_discovery_contract() -> None:
    text = _flat("docs/languages.md")
    assert "C, C++, and Objective-C directory scopes accept `.h` headers" in text
    assert "Objective-C takes precedence when selected, then C++, then C" in text
    assert "`.h` alone does not trigger automatic detection" in text


def test_objc_free_function_scope_contract() -> None:
    text = _flat("docs/languages.md")
    assert "Calls through pointer variables or captured parameters keep uncertain sites" in text
    assert "A `static` function in a separate source file cannot satisfy" in text
    assert "checks quoted `#import` and `#include` paths" in text


def test_objc_type_relationship_contract() -> None:
    guide = _flat("docs/parser-coverage.md")
    assert "`@interface Dog : Animal <Greeter>` inherits from `Animal` and implements" in guide
    assert "protocol uses `module:@protocol(Greeter)`" in guide
    assert "`executable=False` and cannot supply delegate entrypoints" in guide
    assert "An `@optional` signature has `objc_optional=True`" in guide
    assert "A forward `@class` declaration cannot supply a superclass" in guide
    assert "These edges do not imply runtime dispatch" in guide


def test_objc_conditional_implementation_contract() -> None:
    guide = _flat("docs/languages.md")
    assert "Objective-C parser retains recognized method definitions inside conditional" in guide
    assert "without evaluating the" in guide
    assert "preprocessor conditions" in guide


def test_cpp_out_of_line_method_contract() -> None:
    guide = _flat("docs/call-resolution.md")
    assert "Simple qualified definitions such as `Stream::flush` and `Stream::~Stream`" in guide
    assert "Forward declarations do" in guide
    assert "not compete with definitions" in guide
    assert "Qualified declaration IDs use `.` instead of `::`" in guide
    assert "Overloads and shadowing local values remain uncertain" in guide


def test_cpp_identity_and_preprocessing_contracts() -> None:
    identities = _flat("docs/graph-model.md")
    assert "C-family directory module IDs** always include the escaped file extension" in identities
    assert "Single-file parsing retains the file stem" in identities
    assert "Old IDs are not aliases for the new IDs" in identities
    languages = _flat("docs/languages.md")
    assert "C++ structs retain `inherits` edges" in languages
    guide = _flat("docs/parser-coverage.md")
    for text in (
        "## C-family preprocessing limitations",
        "REQUIRES(!mu)",
        "#define APP_MAIN int main(...)",
        "recover object-like signature macros defined once",
        "expanded syntax to 128 levels",
        "Definitions following syntax errors do not prove an unconditional source context",
        "Expanded callback parameters shadow globals",
        "Calls introduced inside the macro's expansion are not reconstructed",
        "compile_commands.json",
        "clang++ -E -P -x c++",
        "graph locations refer to the generated view",
        "Analyze each relevant configuration in its own graph",
        "report the missing graph coverage explicitly",
        "For balanced preprocessor groups",
        "bindings[*].conditional_guards",
        "A `contains` edge follows the child declaration",
        "Competing function definitions keep their own bodies",
        "base or protocol declared earlier in the same arm",
        "A category adds a protocol adoption under the category's own guard",
        "A plain C call and an Objective-C message use separate name lookup",
        "definition visible in the same physical arm",
        '{"expression": "defined(LEFT)", "value": false}',
        '{"expression": "MODE == 2", "value": true}',
        "Snapshot diffs report a changed guard under `call_sites`",
        "first profile with fewer grammar errors",
        "different owners for the same physical function",
        "at most 64 recovery profile parses",
        "calls stay uncertain after directory linking",
    ):
        assert text in guide
    for guide in ("python-api", "cli", "skills-compatibility"):
        assert "`relationship_guards`" in _flat(f"docs/{guide}.md")
    assert "decoded guards and confidence break the tie" in _flat("docs/python-api.md")
    assert "bindings[*].conditional_guards" in _flat("docs/python-api.md")
    assert "Node and edge records in queries" in _flat("docs/python-api.md")
    assert "A guarded call can have a `certain` destination" in _flat("docs/graph-model.md")
    assert "preprocessor conditions around C, C++, and Objective-C calls" in _flat("README.md")


def test_kotlin_swift_dart_type_hierarchy_contract() -> None:
    guide = _flat("docs/parser-coverage.md")
    for text in (
        "Kotlin, Swift and Dart type hierarchies",
        "unique inspected declarations with `inferred` confidence",
        "`Route inherits Base` and `Route implements Port`",
        "refining a protocol uses `inherits`",
        "current package and explicit imports",
        "preserves the original type's location",
        "heuristic for a module",
        "plain relative imports, including prefixes",
        "Missing, ambiguous or inaccessible targets can leave no edge",
    ):
        assert text in guide


def test_dart_constructor_resolution_contract() -> None:
    text = _flat("docs/call-resolution.md")
    assert "Dart constructor calls resolve to a unique constructor declaration" in text
    assert "`Context._internal()`" in text
    assert (
        "Imported class aliases and inferred receiver types do not participate in "
        "constructor type lookup."
    ) in text
    assert "`const Box(...)`, `new Box(...)`, `Box.new(...)`" in text
    assert "A redirecting factory such as `factory Box(int n) = Impl.named;`" in text
    assert "separate `= Impl.named` call site" in text
    assert "forwards arguments implicitly, the site reports `argument_syntax_unavailable`" in text
    assert "redirect cycles that Dart rejects" in text


def test_dart_explicit_receiver_contract() -> None:
    guide = _flat("docs/call-resolution.md")
    assert "An explicit `this.method(...)` call can navigate to a unique method" in guide
    assert "`super.method(...)` retain their source sites without guessing inheritance" in guide


def test_dart_declared_factory_result_contract() -> None:
    guide = _flat("docs/call-resolution.md")
    assert "A direct `final value = factory(...)` initializer can provide a receiver type" in guide
    assert "callable getters, generic parameters, type aliases" in guide
    assert "infer a factory's return type from its implementation" in guide


def test_csharp_qualified_static_call_contract() -> None:
    guide = _flat("docs/call-resolution.md")
    assert "An explicit `Type.Method(...)` call can navigate to a unique declared static" in guide
    assert "Matching partial class declarations are considered together" in guide
    assert "later declarations can retract a per-file candidate" in guide


def test_csharp_module_initializer_contract() -> None:
    guide = _flat("docs/entrypoints.md")
    for text in (
        "For C# 9+, `csharp.module_initializer` records",
        "It adds no attack-surface tag or caller edge",
        "nonvirtual `static void` method with a body and no parameters",
        "nongeneric and accessible from the module",
        "explicit aliases and competing source types",
        "Global imports use the same project groups",
        "suppressed by `Conditional`",
    ):
        assert text in guide


def test_csharp_optional_default_tie_contract() -> None:
    guide = _flat("docs/call-resolution.md")
    assert "a unique declaration with every parameter supplied wins" in guide
    assert "families spread across declaration contexts remain uncertain" in guide
    assert "can retract an earlier per-file selection" in guide
    assert "An apparent recursive call can instead refer to an unseen generic base" in guide
    assert "can block a recursive match, but cannot select a target" in guide
    assert "This lookup follows the resolved base class" in guide
    assert "`csharp_optional_signature` numbers the parts of each type within a file" in guide


def test_csharp_conditional_recovery_contract() -> None:
    guide = _flat("docs/parser-coverage.md")
    assert "a simple `#if NAME` guard can interrupt an enum member" in guide
    assert "It keeps the guarded code, original diagnostics and byte offsets" in guide
    assert "The retry must parse the whole file without errors" in guide


def test_cpp_export_marker_recovery_contract() -> None:
    guide = _flat("docs/parser-coverage.md")
    assert "verifies the class name and complete declaration span" in guide
    assert "Recovered classes retain `cpp_export_marker` and marker byte offsets" in guide
    assert "syntax diagnostics remain available, including unrelated errors" in guide


def test_cpp_cast_declared_member_navigation_contract() -> None:
    guide = _flat("docs/call-resolution.md")
    assert "prototypes count toward overload ambiguity" in guide
    assert "any source base clause makes the concrete declared target uncertain" in guide
    assert "`cpp_cast_dispatch_uncertain=True`" in guide
    assert "does not claim an exhaustive set of runtime dispatch targets" in guide


def test_cpp_physical_block_macro_recovery_contract() -> None:
    guide = _flat("docs/parser-coverage.md")
    assert "Expression-bearing headers are not omitted" in guide
    assert "`cpp_body_recovered` and `cpp_block_macro_spans` provenance" in guide
    assert "physical source ownership without expanding the macros" in guide
    assert "raw syntax diagnostics" in guide


@pytest.mark.mutation_fast
def test_constraint_guide_example_saves_only_conditional_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    demo = tmp_path / "demo"
    demo.mkdir()
    (demo / "app.php").write_text(_code_block_after("docs/constraints.md", "Save this as", "php"))
    monkeypatch.chdir(tmp_path)
    namespace: dict = {}
    snippet = _code_block_after("docs/constraints.md", "agent can record", "python")
    exec(compile(snippet, "constraint-guide", "exec"), namespace)  # noqa: S102
    assert namespace["claims"][0]["active"]
    assert namespace["claims"][0]["constraint"]["justification"] == "asserted"
    assert namespace["summary"]["status"] == "conditional"
    assert len(namespace["summary"]["predicate"]["terms"]) == 3
    assert namespace["optional_summary"]["status"] == "unknown"
    php_engine, php_summary = namespace["engine"], namespace["summary"]
    wrappers = tmp_path / "wrappers"
    wrappers.mkdir()
    (wrappers / "app.py").write_text(
        _code_block_after("docs/constraints.md", "For a wrapper example", "python")
    )
    wrapper = _code_block_after("docs/constraints.md", "After reviewing this path", "python")
    exec(compile(wrapper, "wrapper-constraint-guide", "exec"), namespace)  # noqa: S102
    assert namespace["engine"] is php_engine and namespace["summary"] is php_summary
    entailment = _code_block_after(
        "docs/constraints.md", "reviewed assumptions have been supplied", "python"
    )
    exec(compile(entailment, "constraint-entailment-guide", "exec"), namespace)  # noqa: S102
    assert namespace["decision"]["result"] == "yes"
    portable = _code_block_after("docs/constraints.md", "## Portable claim files", "python")
    exec(compile(portable, "portable-claim-guide", "exec"), namespace)  # noqa: S102
    assert namespace["report"]["imported"] == 1


@pytest.mark.mutation_fast
def test_wrapper_guide_requires_scoped_completeness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "wrappers"
    folder.mkdir()
    (folder / "app.py").write_text(
        _code_block_after("docs/constraints.md", "For a wrapper example", "python")
    )
    monkeypatch.chdir(tmp_path)
    namespace: dict = {}
    snippet = _code_block_after("docs/constraints.md", "After reviewing this path", "python")
    exec(compile(snippet, "wrapper-constraint-guide", "exec"), namespace)  # noqa: S102
    assert namespace["wrapper_summary"]["status"] == "conditional"
    assert namespace["wrapper_summary"]["gaps"] == ()
    assert namespace["wrapper_summary"]["sites"][0]["forwarded"][0]["node_id"] == "app:wrapper"


@pytest.mark.mutation_fast
def test_constraint_matrix_matches_every_frontend_profile() -> None:
    from trailmark.models.constraint_support import constraint_support_for

    guide = _flat("docs/constraints.md")
    for phrase in (
        "Reviewed signature profiles cover Python, PHP, C, Go,",
        "valid call arity",
        "Unmodeled formals revoke the entire profile",
        "including inherited handlers",
        "PowerShell parameter tokens",
        "Bash has no modeled formal parameter list",
    ):
        assert _flatten(phrase) in guide
    assert "Nine frontends have conservative signature profiles" in _flat("docs/python-api.md")
    assert "Do not derive argument mappings" in _flat("docs/skills-compatibility.md")
    for language in supported_languages():
        profile = constraint_support_for(language)
        assert (
            f"| {language} | {profile.call_sites} | {profile.argument_syntax} | "
            f"{profile.parameter_binding} |" in guide
        )


def test_parser_plugin_contract_and_example(tmp_path: Path) -> None:
    """The published extension example uses the actual versioned API and model."""
    text = _flat("docs/plugins.md")
    assert f"`PARSER_API_VERSION` is currently **{PARSER_API_VERSION}**" in text
    assert '[project.entry-points."trailmark.parsers"]' in text
    assert "Unselected plugins are neither discovered nor imported" in text
    assert "Built-in parsers remain the default" in _flat("docs/cli.md")
    assert "report **unverified** exception support" in text
    assert 'parsers={"cpp": "clang"}' in _flat("docs/python-api.md")
    namespace: dict[str, object] = {}
    exec(_code_block_after("docs/plugins.md", "## Implementing a plugin", "python"), namespace)  # noqa: S102
    plugin = namespace["plugin"]
    assert isinstance(plugin, ParserPlugin)
    assert plugin.api_version == PARSER_API_VERSION
    source = tmp_path / "example.c"
    source.write_text("// selected, declaration-free source\n")
    request = ParseRequest("c", str(tmp_path), (ParserSource(str(source), r"example\.c"),))
    graph = plugin.parse(request)
    module = graph.nodes[r"example\.c"]
    assert module.kind == NodeKind.MODULE
    assert module.location.file_path == str(source)
    assert module.location.start_line == module.location.end_line == 1
    assert graph.source_digests == {str(source): hashlib.sha256(source.read_bytes()).hexdigest()}
    QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot(), verify_sources=True)


def test_java_record_contract() -> None:
    assert "methods, classes, records, interfaces, enums" in _flat("docs/languages.md")
    guide = _flat("docs/parser-coverage.md")
    for text in (
        "## Java records",
        "classes with `java_record=true`",
        "record components in header order",
        "`java_compact_constructor=true`",
        "Varargs retain their array type and have no binding profile",
        "each written `implements` clause",
        "Generated accessors, fields, constructors and methods have no source nodes",
        "An explicit accessor named `equals()` has zero arguments",
        "A wildcard import must yield one accessible declaration",
        "separate blocks can use the same name",
        "the record needs an accessible zero-argument constructor",
    ):
        assert text in guide


def test_dotnet_attribute_resolution_scope() -> None:
    assert "local namespace and type aliases" in _flat("docs/entrypoints.md")
    guide = _flat("docs/entrypoint-patterns.md")
    assert "legacy in-process model uses `Microsoft.Azure.WebJobs.FunctionName`" in guide
    assert "alias takes precedence over the local spelling" in guide
    assert "does not reconstruct build-wide imports" in guide


def test_javascript_and_typescript_handler_binding_limits() -> None:
    guide = _flat("docs/entrypoints.md")
    patterns = _flat("docs/entrypoint-patterns.md")
    assert "The file must directly export the handler" in guide
    assert "a single inspected `.ts` or `.tsx` file with the same stem" in guide
    assert "the fallback is ambiguous and the handler remains unresolved" in patterns
    assert "at most one explicit named re-export" in patterns
    assert "Multiple return paths and async factories stay unresolved" in patterns
    assert "Both forms retain `export_value` uncertainty" in guide
    assert "`receiver_binding`, `handler_binding` and `wrapper_result` as unresolved" in patterns


def test_rust_external_module_limits() -> None:
    assert "Moving `lib.inner:check` to `inner:check` changes its ID" in _flat("docs/languages.md")
    assert "Kani alias imported with `use super::gate`" in _flat("docs/parser-coverage.md")
    guide = _flat("docs/call-resolution.md")
    assert "Competing layouts or parents, cyclic owners, excluded files" in guide
    assert "An inline module under `#[cfg(test)]` still has a lexical parent" in guide
    assert "Each link in a chain of aliases resolves in the block that declares it" in guide
    assert "without redirecting an earlier import" in guide
    assert "An import can shadow an outer parameter or local variable" in guide
    assert "`r#chosen` and `chosen` name the same binding" in guide
    assert "An unresolved explicit alias cannot select an unrelated same-named function" in guide
