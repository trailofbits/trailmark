from __future__ import annotations

from pathlib import Path

import pytest

from tests.parse_work import parse_work
from trailmark.models.annotations import AnnotationKind
from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeOrigin, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

FIXTURE = Path(__file__).parent / "fixtures/kat/fstar/taxonomy.fst"


# Run this bounded parse first. Every F* parse computes the ghost effect fixed point.
@pytest.mark.mutation_fast
def test_ghost_effect_aliases_reach_a_fixed_point(tmp_path: Path) -> None:
    path = tmp_path / "Effects.fst"
    path.write_text(
        "module Effects\neffect Erased (a:Type) = GTot a\n"
        "effect Hidden (a:Type) = Erased a\n"
        "let proof (x:int) : Hidden int = x\nlet run (x:int) : Tot int = x\n"
    )
    graph, _ = parse_work(path, language="fstar", max_work=100_000)
    functions = {node.name: dict(node.attributes) for node in graph.nodes.values()}
    assert functions["proof"]["executable"] is False
    assert functions["run"]["executable"] is True


@pytest.mark.mutation_fast
@pytest.mark.parametrize("interface", [False, True])
def test_only_explicit_signature_clauses_get_contracts(tmp_path: Path, interface: bool) -> None:
    signature = (
        "val check : x:int -> Pure int\n"
        "  (requires (x > 0))\n"
        "  (ensures (fun r ->\n     r == x))\n"
        "  (decreases x)\n"
    )
    path = tmp_path / "Demo.fst"
    path.write_text("module Demo\n" + ("" if interface else signature) + "let check x = x\n")
    if interface:
        path = path.with_suffix(".fsti")
        path.write_text("module Demo\n" + signature)
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    (owner,) = graph.annotations
    assert dict(graph.nodes[owner].attributes)["signature"] is True
    clauses = graph.annotations[owner]
    assert {a.source for a in clauses} == {"parser:fstar"}
    assert [(a.kind, a.description) for a in clauses] == [
        (AnnotationKind.PRECONDITION, "requires (x > 0)"),
        (AnnotationKind.POSTCONDITION, "ensures (fun r ->\n     r == x)"),
        (AnnotationKind.TERMINATION, "decreases x"),
    ]
    assert clauses[0].location == SourceLocation(str(path), 3, 3, 3, 19)
    assert clauses[1].location == SourceLocation(str(path), 4, 5, 3, 12)


@pytest.mark.mutation_fast
def test_explicit_result_clauses_follow_their_own_binding(tmp_path: Path) -> None:
    path = tmp_path / "Group.fst"
    path.write_text(
        "module Group\n"
        "let rec first x : Lemma (requires True) = ()\n"
        "and second x : Lemma (ensures False) = ()\n"
        "val wrapped : (a:int -> (M.Lemma ((requires True)) (ensures True)))\n"
    )
    graph = parse_file(str(path), strict=True)
    assert {
        owner: [a.description for a in items] for owner, items in graph.annotations.items()
    } == {
        "Group:Group.first": ["requires True"],
        "Group:Group.second": ["ensures False"],
        "Group:Group.wrapped": ["requires True", "ensures True"],
    }


@pytest.mark.mutation_fast
def test_nested_clauses_and_assertions_are_not_declaration_contracts(tmp_path: Path) -> None:
    path = tmp_path / "Scope.fst"
    path.write_text(
        "module Scope\n"
        "val callback : f:(int -> Lemma (requires True) (ensures True)) -> Tot int\n"
        "val nested : Tot (int -> Lemma (requires True) (ensures True))\n"
        "let local x = let inner y : Lemma (requires True) (ensures True) = () in ()\n"
        "let apply (h:int -> Lemma (requires True)) : Tot int = 0\n"
        "let body () = (requires True)\nlet check () = assert True\n"
        "val wrapped : M.wrapper (requires True)\n"
        "val holes : Lemma (requires _) (ensures _)\n"
        'let text = "ensures True"\n(* val ignored : Lemma (requires True) *)\n'
    )
    annotations = parse_file(str(path), strict=True).annotations
    assert list(annotations) == ["Scope:Scope.check"]
    (proof,) = annotations["Scope:Scope.check"]
    assert (proof.kind, proof.scope, proof.description) == (
        AnnotationKind.ASSERTION,
        "body",
        "assert True",
    )


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "declaration",
    [
        "val broken : Lemma (ensures )",
        "let f (x:int) : Lemma (requires True) =",
        "val quoted : Lemma (requires (`(True)))",
        "let quoted = `(Lemma (requires True))",
    ],
)
def test_recovered_and_quoted_clauses_are_excluded(tmp_path: Path, declaration: str) -> None:
    path = tmp_path / "Broken.fst"
    path.write_text(f"module Broken\n{declaration}\n")
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert not graph.annotations


@pytest.mark.mutation_fast
def test_smt_pattern_keeps_proof_references_and_respects_binders(tmp_path: Path) -> None:
    path = tmp_path / "Proof.fst"
    path.write_text(
        "module Proof\n"
        "let test (x:int) = x\n"
        "let shadow (x:int) = x\n"
        "let check (n:int) =\n"
        "  assert (forall shadow. {:pattern test shadow} test shadow == shadow);\n"
        "  test n\n"
    )
    graph = parse_file(str(path), strict=True)
    assert [
        (
            e.kind,
            e.location.start_line,
            e.location.start_col,
            dict(e.attributes)["reference_context"],
        )
        for e in graph.edges
        if e.source_id == "Proof:Proof.check" and e.location and e.target_id == "Proof:Proof.test"
    ] == [
        (EdgeKind.REFERENCES, 5, 35, "proof"),
        (EdgeKind.REFERENCES, 5, 48, "proof"),
        (EdgeKind.REFERENCES, 6, 2, "body"),
        (EdgeKind.CALLS, 6, 2, "body"),
    ]
    assert not any(
        e.target_id == "Proof:Proof.shadow" and e.kind != EdgeKind.CONTAINS for e in graph.edges
    )


@pytest.mark.mutation_fast
@pytest.mark.parametrize("effect", ["Tot", "ML", "Stack", "Lemma"])
@pytest.mark.parametrize("interface", [False, True])
def test_implementation_inherits_signature_effect(
    tmp_path: Path, effect: str, interface: bool
) -> None:
    result = "True" if effect == "Lemma" else "int"
    body = "()" if effect == "Lemma" else "x"
    signature = f"val target : int -> {effect} {result}\n"
    path = tmp_path / "Effects.fst"
    path.write_text(
        "module Effects\n" + ("" if interface else signature) + f"let target x = {body}\n"
    )
    if interface:
        (tmp_path / "Effects.fsti").write_text("module Effects\n" + signature)
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    nodes = [node for node in graph.nodes.values() if node.name == "target"]
    assert len(nodes) == 2
    assert {dict(node.attributes)["effect"] for node in nodes} == {effect}
    correspondence = [edge for edge in graph.edges if edge.kind == EdgeKind.CORRESPONDS_TO]
    assert len(correspondence) == 1
    assert dict(graph.nodes[correspondence[0].source_id].attributes)["signature"] is True
    assert not dict(graph.nodes[correspondence[0].target_id].attributes)["signature"]


@pytest.mark.mutation_fast
def test_explicit_implementation_effect_is_preserved(tmp_path: Path) -> None:
    path = tmp_path / "Effects.fst"
    path.write_text(
        "module Effects\nval target : int -> ML int\nlet target (x:int) : Tot int = x\n"
    )
    graph = parse_file(str(path), strict=True)
    implementation = next(
        node
        for node in graph.nodes.values()
        if node.name == "target" and not dict(node.attributes).get("signature")
    )
    assert dict(implementation.attributes)["effect"] == "Tot"


def test_ambiguous_signature_effect_is_not_inherited(tmp_path: Path) -> None:
    path = tmp_path / "Effects.fst"
    path.write_text(
        "module Effects\nval target : int -> Tot int\n"
        "val target : int -> ML int\nlet target x = x\n"
    )
    graph = parse_file(str(path), strict=True)
    implementation = next(
        node
        for node in graph.nodes.values()
        if node.name == "target" and not dict(node.attributes).get("signature")
    )
    assert dict(implementation.attributes)["effect"] == ""


@pytest.mark.mutation_fast
def test_specification_positions_stay_references(tmp_path: Path) -> None:
    path = tmp_path / "Contexts.fst"
    path.write_text(
        "module Contexts\nlet helper (x:int) : int = x\n"
        "let a (x:int) = assert (helper x == x); x\n"
        "let b (x:int) = let z : y:int{helper y > 0} = x in z\n"
        "let runtime (x:int) : int = helper x\n"
    )
    graph = parse_file(str(path), strict=True)
    pairs = {
        (graph.nodes[e.source_id].name, graph.nodes[e.target_id].name)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS
    }
    assert pairs == {("runtime", "helper")}
    assert {
        graph.nodes[e.source_id].name for e in graph.edges if e.kind == EdgeKind.REFERENCES
    } == {"a", "b", "runtime"}


@pytest.mark.mutation_fast
def test_signature_effects_and_privacy_propagate(tmp_path: Path) -> None:
    (tmp_path / "Base.fst").write_text(
        "module Base\nprivate val hidden : int -> Tot int\nlet hidden x = x\n"
        "val proof : int -> Lemma True\nlet proof x = hidden x\n"
        "val f : int -> Tot int\nlet f x = x\nlet run x = f x\n"
    )
    (tmp_path / "Use.fst").write_text("module Use\nopen Base\nlet leaked x = hidden x\n")
    graph = parse_directory(str(tmp_path), language="fstar", strict=True)
    calls = {
        (graph.nodes[e.source_id].name, graph.nodes[e.target_id].name)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS
    }
    assert calls == {("run", "f")}
    assert not any(
        e.kind == EdgeKind.REFERENCES
        and graph.nodes[e.source_id].name == "leaked"
        and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
        for e in graph.edges
    )
    proof = next(
        n
        for n in graph.nodes.values()
        if n.name == "proof" and not dict(n.attributes).get("signature")
    )
    assert dict(proof.attributes)["declaration_role"] == "lemma"


@pytest.mark.mutation_fast
def test_operator_and_unopened_qualified_applications(tmp_path: Path) -> None:
    (tmp_path / "Base.fst").write_text("module FStar.Base\nlet f (x:int) : int = x\n")
    (tmp_path / "Use.fst").write_text(
        "module Use\nlet ( +^ ) (x:int) (y:int) : int = x+y\n"
        "let op_At (x:int) (y:int) : int = x+y\n"
        "let a (x:int) : int = x +^ x\nlet b (x:int) : int = ( +^ ) x x\n"
        "let c (x:int) : int = x @ x\nlet d (x:int) : int = x `op_At` x\n"
        "let q (x:int) : int = FStar.Base.f x\nlet r (x:int) : int = Base.f x\n"
    )
    graph = parse_directory(str(tmp_path), language="fstar", strict=True)
    calls = {
        (graph.nodes[e.source_id].name, graph.nodes[e.target_id].name)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS
    }
    assert calls == {
        ("a", "op_Plus_Hat"),
        ("b", "op_Plus_Hat"),
        ("c", "op_At"),
        ("d", "op_At"),
        ("q", "f"),
        ("r", "f"),
    }


@pytest.mark.mutation_fast
def test_roles_references_calls_and_shadowing() -> None:
    graph = parse_file(str(FIXTURE), strict=True)
    names = {n.id: n.name for n in graph.nodes.values()}
    edges = {(names[e.source_id], names[e.target_id], e.kind) for e in graph.edges}
    assert ("run", "identity", EdgeKind.CALLS) in edges
    assert ("proof", "positive", EdgeKind.REFERENCES) in edges
    assert ("proof", "identity", EdgeKind.REFERENCES) in edges
    assert not any(a in {"proof", "apply"} and kind == EdgeKind.CALLS for a, _, kind in edges)
    assert not any(
        graph.nodes[e.source_id].name == "apply"
        and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES
    )
    trusted = next(n for n in graph.nodes.values() if n.name == "trusted")
    assert dict(trusted.attributes)["assumed"] is True
    engine = QueryEngine.from_graph(graph)
    assert {n["name"] for n in engine.reachable_from("proof", edge_kinds=("references",))} == {
        "positive",
        "identity",
        "op_Greater_Equals",
    }
    assert engine.reachable_from("proof") == []


@pytest.mark.mutation_fast
def test_interfaces_keep_both_locations_and_resolve_imported_signatures(tmp_path: Path) -> None:
    (tmp_path / "Base.fst").write_text("module Base\nlet f (x:int) : Tot int = x\n")
    (tmp_path / "Base.fsti").write_text("module Base\nval f : int -> Tot int\n")
    (tmp_path / "Use.fst").write_text(
        "module Use\nmodule B = Base\nlet run (x:int) : Tot int = B.f x\n"
    )
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    functions = [n for n in graph.nodes.values() if n.name == "f"]
    assert len(functions) == 2
    assert {Path(n.location.file_path).suffix for n in functions} == {".fst", ".fsti"}
    assert any(e.kind == EdgeKind.CORRESPONDS_TO for e in graph.edges)
    references = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert len(references) == 1
    assert dict(graph.nodes[references[0].target_id].attributes)["signature"] is True


@pytest.mark.mutation_fast
def test_call_traversal_can_follow_interface_correspondence(tmp_path: Path) -> None:
    (tmp_path / "A.fsti").write_text("module A\nval pub : nat -> nat\n")
    (tmp_path / "A.fst").write_text(
        "module A\nlet hidden (x:nat) : nat = x + 1\nlet pub x = hidden x\n"
    )
    (tmp_path / "B.fst").write_text("module B\nopen A\nlet run (x:nat) : nat = pub x\n")
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    engine = QueryEngine.from_graph(graph)
    assert {n["name"] for n in engine.reachable_from("B:B.run")} == {"pub"}
    assert {
        n["name"] for n in engine.reachable_from("B:B.run", edge_kinds=("calls", "corresponds_to"))
    } == {"pub", "hidden"}
    implementation = next(n.id for n in graph.nodes.values() if n.name == "hidden")
    assert "run" in {
        n["name"]
        for n in engine.ancestors_of(implementation, edge_kinds=("calls", "corresponds_to"))
    }


@pytest.mark.mutation_fast
def test_local_binders_and_local_opens(tmp_path: Path) -> None:
    (tmp_path / "Base.fst").write_text("module Base\nlet f (x:int) : Tot int = x\n")
    path = tmp_path / "Use.fst"
    path.write_text(
        "module Use\nopen Base\nlet a (x:int) = let f = x in f\n"
        "let b (x:int) = let open Base in f x\n"
        "let c (x:int) = (fun f -> f x) (fun y -> y)\n"
    )
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    refs = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
    ]
    assert [(graph.nodes[e.source_id].name, graph.nodes[e.target_id].name) for e in refs] == [
        ("b", "f")
    ]


def test_opaque_pulse_is_diagnosed_instead_of_silently_counted(tmp_path: Path) -> None:
    path = tmp_path / "Embedded.fst"
    path.write_text("module Embedded\n#lang-pulse\nfn hidden() { () }\n")
    graph = parse_file(str(path))
    assert any(d.kind == "unsupported" for d in graph.parse_diagnostics)
    assert not any(n.name == "hidden" for n in graph.nodes.values())
    with pytest.raises(ValueError, match="diagnostic"):
        parse_file(str(path), strict=True)


def test_computational_expression_in_lemma_argument_is_not_a_call(tmp_path: Path) -> None:
    path = tmp_path / "Erase.fst"
    path.write_text(
        "module Erase\nlet f (x:int) : Tot int = x\n"
        "let p (x:int) : Lemma True = ()\n"
        "let run (x:int) : Tot int = let _ = p (f x) in x\n"
    )
    graph = parse_file(str(path), strict=True)
    assert any(
        e.kind == EdgeKind.REFERENCES and graph.nodes[e.target_id].name == "f" for e in graph.edges
    )
    assert not any(e.kind == EdgeKind.CALLS for e in graph.edges)


@pytest.mark.mutation_fast
def test_nested_computation_types_private_and_directives(tmp_path: Path) -> None:
    path = tmp_path / "Scopes.fst"
    path.write_text(
        'module Scopes\n#set-options "--fuel 0"\n#push-options\n#pop-options\n'
        "type t = int\nlet p (x:int) : Tot bool = true\n"
        "private let f (x:t{p x}) : Tot t = x\n"
        "let run (x:int) : Tot int = f (f x)\n"
    )
    graph = parse_file(str(path), strict=True)
    f = next(n for n in graph.nodes.values() if n.name == "f")
    assert dict(f.attributes)["private"] is True
    assert f.parameters[0].name == "x"
    assert {
        graph.nodes[e.target_id].name
        for e in graph.edges
        if e.source_id == f.id and e.kind == EdgeKind.REFERENCES
    } == {"t", "p"}
    assert len([e for e in graph.edges if e.kind == EdgeKind.CALLS]) == 2


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("let rec x (y:int) : Tot int = x y in x 0", 0),
        ("match 0 with | x when x > 0 -> x | _ -> 0", 0),
        ("let f (x:int) = x in x", 1),
        ("let (x,y) = (0,1) in x", 0),
        ("(fun x -> x) 0", 0),
        ("let x = x in x", 1),
    ],
)
def test_binding_scope_boundaries(tmp_path: Path, expression: str, expected: int) -> None:
    path = tmp_path / "Bind.fst"
    path.write_text(f"module Bind\nlet x = 3\nlet run = {expression}\n")
    graph = parse_file(str(path), strict=True)
    assert (
        len(
            [
                e
                for e in graph.edges
                if e.kind == EdgeKind.REFERENCES
                and graph.nodes[e.source_id].name == "run"
                and graph.nodes[e.target_id].name == "x"
                and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
            ]
        )
        == expected
    )


@pytest.mark.mutation_fast
def test_labels_pattern_bindings_and_deep_patterns(tmp_path: Path) -> None:
    path = tmp_path / "Patterns.fst"
    path.write_text(
        "module Patterns\nlet field = 1\n"
        "type r = { field:int }\nlet record = { field = 0 }\n"
        "let (a,b) = (0,1)\n"
        "let deep = let " + "(" * 650 + "x" + ")" * 650 + " = 0 in x\n"
    )
    graph = parse_file(str(path), strict=True)
    assert {"a", "b", "deep"} <= {n.name for n in graph.nodes.values()}
    assert not any(
        e.kind == EdgeKind.REFERENCES and graph.nodes[e.source_id].name == "record"
        for e in graph.edges
    )


def test_private_declarations_stay_in_their_module(tmp_path: Path) -> None:
    (tmp_path / "Base.fst").write_text(
        "module Base\n"
        "private let hidden (x:int) : Tot int = x\n"
        "let public (x:int) : Tot int = hidden x\n"
    )
    (tmp_path / "Use.fst").write_text(
        "module Use\nopen Base\nlet run (x:int) : Tot int = hidden x\n"
    )
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    assert {
        (graph.nodes[e.source_id].name, graph.nodes[e.target_id].name)
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
    } == {("public", "hidden")}


@pytest.mark.mutation_fast
def test_mutual_binding_parameters_do_not_leak(tmp_path: Path) -> None:
    path = tmp_path / "Mutual.fst"
    path.write_text(
        "module Mutual\nlet x = 0\nlet rec f (x:int) : Tot int = x and g (y:int) : Tot int = x\n"
    )
    graph = parse_file(str(path), strict=True)
    refs = [
        (graph.nodes[e.source_id].name, graph.nodes[e.target_id].name)
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES
    ]
    assert refs == [("g", "x")]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("directive,expected", [("include", {"c", "p"}), ("open", set())])
def test_reexports_retain_constants_and_reusable_predicates(
    tmp_path: Path, directive: str, expected: set[str]
) -> None:
    (tmp_path / "Base.fst").write_text("module Base\nlet c = 1\nlet p (x:int) = x = c\n")
    (tmp_path / "Second.fst").write_text("module Second\nlet extra = 2\n")
    (tmp_path / "Middle.fst").write_text(f"module Middle\n{directive} Base\n{directive} Second\n")
    (tmp_path / "Use.fst").write_text("module Use\nopen Middle\nlet run = p c\n")
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    assert {
        graph.nodes[e.target_id].name
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES
        and graph.nodes[e.source_id].name == "run"
        and graph.nodes[e.target_id].origin == NodeOrigin.SOURCE
    } == expected


@pytest.mark.parametrize("directive", ["#pop-options", "#show-options", "#restart-solver"])
def test_empty_directives_preserve_the_following_declaration(
    tmp_path: Path, directive: str
) -> None:
    path = tmp_path / "Directives.fst"
    path.write_text(f"module Directives\n#push-options\n{directive}\nlet retained = 1\n")
    assert any(n.name == "retained" for n in parse_file(str(path), strict=True).nodes.values())


@pytest.mark.mutation_fast
@pytest.mark.parametrize("directive", ["include Base {c}", "open Base {c as renamed}"])
def test_restricted_imports_are_not_treated_as_unrestricted(tmp_path: Path, directive: str) -> None:
    (tmp_path / "Base.fst").write_text("module Base\nlet c = 1\nlet hidden = 2\n")
    (tmp_path / "Use.fst").write_text(f"module Use\n{directive}\nlet retained = hidden\n")
    graph = parse_directory(str(tmp_path), "fstar")
    assert any("restricted imports" in d.message for d in graph.parse_diagnostics)
    assert any(n.name == "retained" for n in graph.nodes.values())
    assert not any(e.kind == EdgeKind.REFERENCES for e in graph.edges)


def test_interface_exports_and_later_opens(tmp_path: Path) -> None:
    (tmp_path / "Base.fsti").write_text("module Base\nval public : int -> Tot int\n")
    (tmp_path / "Base.fst").write_text("module Base\nlet hidden x = x\nlet public x = x\n")
    (tmp_path / "Other.fst").write_text("module Other\nlet public x = x\n")
    (tmp_path / "Use.fst").write_text(
        "module Use\nopen Base\nopen Other\nlet run x = public x\nlet absent x = Base.hidden x\n"
    )
    graph = parse_directory(str(tmp_path), "fstar", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 1
    assert dict(graph.nodes[calls[0].target_id].attributes)["qualified_name"] == "Other.public"


@pytest.mark.mutation_fast
def test_monadic_and_dependent_binders_shadow_globals(tmp_path: Path) -> None:
    path = tmp_path / "Binders.fst"
    path.write_text(
        "module Binders\nlet x = 0\nlet y = 0\n"
        "let a (q:int) = let* x = q in x\n"
        "let b (q:int) = x <-- q; x\n"
        "let c (p:(x:int & y:int{y>x})) = p\n"
        "let positive () = x\n"
    )
    graph = parse_file(str(path), strict=True)
    assert {
        graph.nodes[e.source_id].name
        for e in graph.edges
        if e.kind == EdgeKind.REFERENCES and graph.nodes[e.target_id].name in {"x", "y"}
    } == {"positive"}


@pytest.mark.mutation_fast
def test_erased_effect_alias_and_result_types(tmp_path: Path) -> None:
    path = tmp_path / "Effects.fst"
    path.write_text(
        "module Effects\neffect Erased (a:Type) = GTot a\n"
        "let f (x:int) = x\nlet proof (x:int) : Erased int = f x\n"
        "let ty (x:int) : Type = int\nlet run x = f x\n"
    )
    graph = parse_file(str(path), strict=True)
    assert {graph.nodes[e.source_id].name for e in graph.edges if e.kind == EdgeKind.CALLS} == {
        "run"
    }
    ty = next(n for n in graph.nodes.values() if n.name == "ty")
    assert dict(ty.attributes)["executable"] is False


@pytest.mark.parametrize(
    ("language", "suffix", "declarations"),
    [("fstar", ".fst", "module M\ntype a = int\nlet id (#a:Type) (x:a) : Tot a = x\n")],
)
def test_formal_type_uses_respect_lexical_binders(
    tmp_path: Path, language: str, suffix: str, declarations: str
) -> None:
    from trailmark.parse import parse_file

    path = tmp_path / ("Types" + suffix)
    path.write_text(declarations)
    graph = parse_file(str(path), language=language, strict=True)
    assert not any(e.kind == EdgeKind.TYPE_USES for e in graph.edges)
