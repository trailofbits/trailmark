"""Kotlin type parameters belong to the declaration that introduces them."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import Parameter, TypeParameter, TypeRef
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_concrete_receiver_to_shadowing_type_parameter(tmp_path: Path) -> None:
    def snapshot(prefix: str) -> QueryEngine:
        (tmp_path / "app.kt").write_text(
            f"fun {prefix}List<String>.item(): String = this[0]\n"
            "fun <T> List<T>.steady(): T = this[0]\n"
        )
        engine = QueryEngine.from_directory(str(tmp_path), "kotlin", strict=True)
        return QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)

    concrete, generic = snapshot(""), snapshot("<String> ")
    parameter = {"name": "String", "constraints": [], "default": None, "variance": None}
    assert concrete.generic_parameters("app:item") == []
    assert generic.generic_parameters("app:item") == [parameter]
    for engine in (concrete, generic):
        assert engine.generic_parameters("app:steady") == [{**parameter, "name": "T"}]
        assert engine.type_references("app:item") == [
            {"name": "String", "module": None, "generic_args": []}
        ]
    for before, after, old, new in (
        (concrete, generic, [], [parameter]),
        (generic, concrete, [parameter], []),
    ):
        assert after.diff_against(before)["nodes"]["modified"] == [
            {"id": "app:item", "changes": {"type_parameters": {"before": old, "after": new}}}
        ]


def test_member_extensions_do_not_redeclare_owner_parameters(tmp_path: Path) -> None:
    path = tmp_path / "app.kt"
    path.write_text(
        "class Owner<T : CharSequence> {\n"
        "    fun List<T>.use(value: T): List<T> = this\n"
        "    fun <T : Comparable<T>> List<T>.shadow(value: T): T = value\n"
        "    fun <U> List<U>.outer(): U {\n"
        "        fun local(): U = this[0]\n"
        "        return local()\n"
        "    }\n"
        "}\n"
    )
    graph = parse_file(str(path), "kotlin", strict=True)
    owner = graph.nodes["app:Owner"]
    assert owner.type_parameters == (TypeParameter("T", (TypeRef("CharSequence"),)),)
    member = graph.nodes["app:Owner.use"]
    assert member.type_parameters == ()
    assert member.parameters == (Parameter("value", TypeRef("T")),)
    assert member.return_type == TypeRef("List<T>")
    shadow = graph.nodes["app:Owner.shadow"]
    assert shadow.type_parameters == (TypeParameter("T", (TypeRef("Comparable<T>"),)),)
    assert graph.nodes["app:Owner.outer"].type_parameters == (TypeParameter("U"),)
    assert graph.nodes["app:Owner.outer.local"].type_parameters == ()
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        ("app:Owner.outer", "app:Owner.outer.local")
    ]


def test_type_arguments_in_delegation_calls_and_literals_are_not_declarations(
    tmp_path: Path,
) -> None:
    path = tmp_path / "app.kt"
    path.write_text(
        "class User\nopen class Holder<T>(val item: T)\n"
        "class Concrete : Holder<User>(User())\n"
        "fun plain(value: List<User>): List<User> = value\n"
        "fun items(): List<User> = emptyList<User>()\n"
        "fun make() = Holder<User>(User())\n"
        'fun marker() = "template<Ghost>"\n'
        'fun <T> keep(value: T): T { val label = "template<Ghost>"; return value }\n'
    )
    graph = parse_file(str(path), "kotlin", strict=True)
    for name in ("Concrete", "plain", "items", "make", "marker"):
        assert graph.nodes["app:" + name].type_parameters == ()
    for name in ("Holder", "keep"):
        assert graph.nodes["app:" + name].type_parameters == (TypeParameter("T"),)
    assert graph.nodes["app:items"].return_type == TypeRef("List<User>")
    assert [ref["name"] for ref in QueryEngine.from_graph(graph).type_references("app:plain")] == [
        "List<User>",
        "List<User>",
    ]


def test_inline_and_where_bounds_keep_their_owner_and_order(tmp_path: Path) -> None:
    path = tmp_path / "app.kt"
    path.write_text(
        "interface Bound\ninterface Extra\n"
        "@Target(AnnotationTarget.TYPE_PARAMETER) annotation class Tag\n"
        "fun <@Tag V : Any?> annotated(value: V): V = value\n"
        "interface Pair<in A, out B> where B : Extra, A : Bound\n"
        "inline fun <reified R : Any> kind() = R::class\n"
        "fun <T, U> choose(x: T, y: U): U where U : Bound, T : Extra, U : Comparable<U> = y\n"
        "fun <F : (Int) -> Boolean> callback(value: F) = value\n"
    )
    graph = parse_file(str(path), "kotlin", strict=True)
    assert graph.nodes["app:Pair"].type_parameters == (
        TypeParameter("A", (TypeRef("Bound"),), variance="in"),
        TypeParameter("B", (TypeRef("Extra"),), variance="out"),
    )
    assert graph.nodes["app:kind"].type_parameters == (TypeParameter("R", (TypeRef("Any"),)),)
    assert graph.nodes["app:annotated"].type_parameters == (TypeParameter("V", (TypeRef("Any?"),)),)
    assert graph.nodes["app:callback"].type_parameters == (
        TypeParameter("F", (TypeRef("(Int) -> Boolean"),)),
    )
    assert graph.nodes["app:choose"].type_parameters == (
        TypeParameter("T", (TypeRef("Extra"),)),
        TypeParameter("U", (TypeRef("Bound"), TypeRef("Comparable<U>"))),
    )
    engine = QueryEngine.from_graph(graph)
    assert [ref["name"] for ref in engine.type_references("app:choose")] == [
        "T",
        "U",
        "U",
        "Extra",
        "Bound",
        "Comparable<U>",
    ]
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.TYPE_USES} == {
        (owner, bound)
        for owner in ("app:Pair", "app:choose")
        for bound in ("app:Bound", "app:Extra")
    }


def test_only_the_changed_bound_moves_its_type_use(tmp_path: Path) -> None:
    path = tmp_path / "app.kt"
    for bound in ("First", "Second"):
        path.write_text(
            "interface First\ninterface Second\n"
            f"fun <T> select(value: T): T where T : {bound} = value\n"
            "fun <T> steady(value: T): T where T : First = value\n"
        )
        graph = parse_file(str(path), "kotlin", strict=True)
        assert {
            (e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.TYPE_USES
        } == {
            ("app:select", "app:" + bound),
            ("app:steady", "app:First"),
        }
        assert graph.nodes["app:select"].type_parameters == (TypeParameter("T", (TypeRef(bound),)),)
        assert graph.nodes["app:steady"].type_parameters == (
            TypeParameter("T", (TypeRef("First"),)),
        )
