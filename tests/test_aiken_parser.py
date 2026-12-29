"""Aiken parser behavior through Trailmark's public factories."""

from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parse import detect_languages, parse_directory, parse_file
from trailmark.parsers.aiken.parser import _Extractor
from trailmark.query.api import QueryEngine


def _source(tmp_path: Path, text: str) -> Path:
    assert not Parser(get_language("aiken")).parse(text.encode()).root_node.has_error
    path = tmp_path / "sample.ak"
    path.write_text(text)
    return path


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("owner", "expected"), [("sample", "sample:run"), ("sample:validator", "sample:validator.run")]
)
def test_callable_ids_keep_the_module_and_lexical_owner(owner: str, expected: str) -> None:
    extractor = _Extractor(CodeGraph(language="aiken"), "sample", "sample.ak")
    assert extractor.child_id(owner, "run") == expected


@pytest.mark.mutation_fast
def test_types_signatures_imports_and_branches(tmp_path: Path) -> None:
    path = _source(
        tmp_path,
        """use aiken/collection/list
pub type State<a> { value: a }
type Action { Add(Int) Stop }
type Count = Int
fn positive(n: Int) -> Bool { if n > 0 { True } else { False } }
validator payments(owner: ByteArray) {
  spend(datum: Option<State<Int>>, redeemer: Int, _ref: Data, _tx: Data) { positive(redeemer) }
  else(_) { fail }
}
""",
    )
    graph = parse_file(str(path))
    assert graph.nodes["sample:payments"].kind == NodeKind.CONTRACT
    assert graph.nodes["sample:payments"].parameters[0].name == "owner"
    unit = graph.nodes["sample:payments.spend"]
    assert unit.kind == NodeKind.METHOD
    assert unit.parameters[0].type_ref and unit.parameters[0].type_ref.name == "Option<State<Int>>"
    assert unit.return_type and unit.return_type.name == "Bool"
    assert dict(unit.attributes)["aiken_handler"] == "spend"
    assert graph.nodes["sample:State"].type_parameters[0].name == "a"
    assert graph.nodes["sample:Action"].kind == NodeKind.ENUM
    assert dict(graph.nodes["sample:Count"].attributes)["aiken_type_kind"] == "alias"
    assert graph.nodes["sample:positive"].cyclomatic_complexity == 2
    assert graph.dependencies == ["aiken/collection/list"]
    assert any(
        e.source_id == unit.id and e.target_id == "sample:positive" and e.kind == EdgeKind.CALLS
        for e in graph.edges
    )


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "purpose", ["mint", "spend", "withdraw", "publish", "vote", "propose", "else"]
)
def test_handlers_are_reachable_entrypoints(tmp_path: Path, purpose: str) -> None:
    args = "_" if purpose == "else" else "d, r, ref, tx" if purpose == "spend" else "r, target, tx"
    _source(
        tmp_path,
        f"fn helper() {{ True }} validator payments {{ {purpose}({args}) {{ helper() }} }}",
    )
    assert detect_languages(str(tmp_path)) == ["aiken"]
    graph = parse_directory(str(tmp_path), language="auto")
    assert graph.source_file_counts == {"aiken": 1}
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    surface = engine.attack_surface()
    assert len(surface) == 1
    assert surface[0]["node_id"] == f"sample:payments.{purpose}"
    assert surface[0]["trust_level"] == "untrusted_external"
    assert surface[0]["asset_value"] == "high"
    assert engine.entrypoint_paths_to("helper")


@pytest.mark.mutation_fast
def test_pipeline_calls_once_per_stage(tmp_path: Path) -> None:
    path = _source(
        tmp_path, "fn first(x) { x } fn second(x, y) { x } fn f(x) { x |> first |> second(1) }"
    )
    graph = parse_file(str(path))
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.source_id, e.target_id, e.confidence) for e in calls] == [
        ("sample:f", "sample:first", EdgeConfidence.CERTAIN),
        ("sample:f", "sample:second", EdgeConfidence.CERTAIN),
    ]


@pytest.mark.mutation_fast
def test_public_imports_bind_by_module_path_and_alias(tmp_path: Path) -> None:
    package = tmp_path / "lib" / "pkg"
    package.mkdir(parents=True)
    (package / "numbers.ak").write_text("pub fn abs(x: Int) -> Int { x }\n")
    (package / "lists.ak").write_text("pub fn first(xs) { xs }\n")
    (tmp_path / "other.ak").write_text("pub fn abs(x) { x }\n")
    source = _source(
        tmp_path,
        "use pkg/numbers as arithmetic\n"
        "use pkg/lists.{first as head}\n"
        "fn run(xs) { head(xs) |> arithmetic.abs }\n"
        "fn nested(xs) { fn(x) { lists.first(x) } }\n",
    )
    graph = parse_directory(str(tmp_path), language="aiken", strict=True)
    assert {e.target_id for e in graph.edges if e.kind == EdgeKind.IMPORTS} == {
        "lib.pkg.numbers",
        "lib.pkg.lists",
    }
    assert set(graph.dependencies) == {"pkg/numbers", "pkg/lists"}
    calls = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and not dict(e.attributes).get("deferred")
    ]
    assert {e.target_id for e in calls} == {"lib.pkg.numbers:abs", "lib.pkg.lists:first"}
    assert all(e.confidence == EdgeConfidence.INFERRED for e in calls)
    assert any("<lambda>" in e.source_id and e.target_id == "lib.pkg.lists:first" for e in calls)
    assert len(QueryEngine.from_graph(graph).call_sites("sample:run")) == 2
    standalone = parse_file(str(source))
    assert not any(e.target_id.startswith("lib.pkg.") for e in standalone.edges)


@pytest.mark.mutation_fast
def test_imports_respect_local_bindings_and_visibility(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "items.ak").write_text("fn hidden(x) { x }\npub fn first(x) { x }\n")
    (package / "other.ak").write_text("pub fn first(x) { x }\npub fn unique(x) { x }\n")
    (tmp_path / "sibling.ak").write_text("pub fn sibling(x) { x }\n")
    _source(
        tmp_path,
        "use pkg/items.{first as head}\n"
        "use pkg/other as also\n"
        "fn shadow(items) { items.first(1) }\n"
        "fn pattern(x) { expect Some(head) = x head(1) }\n"
        "fn hidden() { items.hidden(1) }\n"
        "fn unknown() { first(1) }\n"
        "fn unimported() { unique(1) }\n"
        "fn filenames() { sibling(sample(1)) }\n"
        "fn unaliased() { other.first(1) }\n",
    )
    graph = parse_directory(str(tmp_path), language="aiken", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 8
    assert all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in calls)


@pytest.mark.mutation_fast
def test_duplicate_import_roots_are_not_guessed(tmp_path: Path) -> None:
    for root in (tmp_path, tmp_path / "lib"):
        (root / "pkg").mkdir(parents=True)
        (root / "pkg" / "items.ak").write_text("pub fn first(x) { x }\n")
    _source(tmp_path, "use pkg/items\nfn run() { items.first(1) }\n")
    graph = parse_directory(str(tmp_path), language="aiken", strict=True)
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_callback_and_import_do_not_bind_to_namesakes(tmp_path: Path) -> None:
    _source(
        tmp_path,
        """use foreign/checks.{check as verify}
fn check(x) { True }
fn parameter(check: fn(Int) -> Bool) { check(1) }
fn patterns(x) { expect Some(check) = x check(1) }
fn imported() { checks.check(1) }
fn aliases() { verify(1) }
fn locals() { let check = unknown check(1) }
""",
    )
    (tmp_path / "external.ak").write_text("fn verify(x) { True }")
    graph = parse_directory(str(tmp_path), language="aiken")
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 5
    assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in calls)
    assert all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in calls)


def test_anonymous_calls_have_their_own_owner(tmp_path: Path) -> None:
    path = _source(tmp_path, "fn helper(x) { x } fn outer() { let f = fn(x) { helper(x) } True }")
    graph = parse_file(str(path))
    lambdas = [u for u in graph.nodes.values() if u.name.startswith("<lambda>")]
    assert len(lambdas) == 1
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    deferred = [e for e in calls if dict(e.attributes).get("deferred")]
    assert [(e.source_id, e.target_id, e.confidence) for e in deferred] == [
        ("sample:outer", lambdas[0].id, EdgeConfidence.UNCERTAIN)
    ]
    assert [(e.source_id, e.target_id) for e in calls if e not in deferred] == [
        (lambdas[0].id, "sample:helper")
    ]


def test_sibling_validator_handlers_stay_distinct(tmp_path: Path) -> None:
    path = _source(
        tmp_path, "validator a { mint(r,p,t) { True } } validator b { mint(r,p,t) { False } }"
    )
    graph = parse_file(str(path))
    assert {u.id for u in graph.nodes.values() if u.kind == NodeKind.METHOD} == {
        "sample:a.mint",
        "sample:b.mint",
    }


@pytest.mark.mutation_fast
def test_handler_names_require_a_validator_qualifier(tmp_path: Path) -> None:
    source = """use cardano/address.{Credential}
use cardano/assets.{PolicyId}
use cardano/transaction.{Transaction}
fn mint(n: Int) -> Bool { n > 0 }
validator payment {
  mint(n: Int, _p: PolicyId, _tx: Transaction) { mint(n) }
  withdraw(n: Int, _c: Credential, _tx: Transaction) { n |> mint }
  else(_) { mint(1) }
}
pub fn invoke(n: Int, p: PolicyId, tx: Transaction) -> Bool { payment.mint(n, p, tx) }
"""
    path = _source(tmp_path, source)
    for imported in (False, True):
        if imported:
            # Moving the helper into a library changes only the bare calls.
            (tmp_path / "numeric.ak").write_text("pub fn mint(n: Int) -> Bool { n > 0 }\n")
            path.write_text(
                source.replace("fn mint(n: Int) -> Bool { n > 0 }", "use numeric.{mint}")
            )
        graph = parse_directory(str(tmp_path), language="aiken", strict=True)
        engine = QueryEngine.from_directory(str(tmp_path), language="aiken")
        target = "numeric:mint" if imported else "sample:mint"
        confidence = EdgeConfidence.INFERRED if imported else EdgeConfidence.CERTAIN
        assert [
            (e.source_id, e.target_id, e.confidence, e.location.start_line)
            for e in graph.edges
            if e.kind == EdgeKind.CALLS and e.location
        ] == [
            ("sample:payment.mint", target, confidence, 6),
            ("sample:payment.withdraw", target, confidence, 7),
            ("sample:payment.else", target, confidence, 8),
            ("sample:invoke", "sample:payment.mint", EdgeConfidence.CERTAIN, 10),
        ]
        (site,) = engine.call_sites("sample:payment.mint")
        assert site["syntax"] == "mint(n)"
        assert site["bindings"] == [{"target_id": target, "confidence": confidence.value}]
        assert {row["node_id"] for row in engine.attack_surface()} == {
            "sample:payment.mint",
            "sample:payment.withdraw",
            "sample:payment.else",
        }


@pytest.mark.mutation_fast
def test_handler_spelling_cannot_resolve_unknown_or_shadowed_calls(tmp_path: Path) -> None:
    _source(
        tmp_path,
        """fn spend(n: Int) -> Bool { n > 0 }
validator payment {
  mint(n, p, t) { mint(n, p, t) }
  spend(_d, n, _ref, _tx) {
    let spend = fn(i) { i < 0 }
    spend(n)
  }
}
""",
    )
    graph = parse_directory(str(tmp_path), language="aiken", strict=True)
    calls = [
        edge
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and not dict(edge.attributes).get("deferred")
    ]
    assert [edge.source_id for edge in calls] == ["sample:payment.mint", "sample:payment.spend"]
    assert all(edge.confidence == EdgeConfidence.UNCERTAIN for edge in calls)
    assert all(graph.nodes[edge.target_id].kind == NodeKind.PROXY for edge in calls)


@pytest.mark.mutation_fast
def test_parse_errors_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "broken.ak"
    path.write_text("validator broken { spend(")
    parse_file(str(path))
    assert "Aiken syntax errors" in caplog.text
