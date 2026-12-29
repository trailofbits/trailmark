"""Constructor receiver calls and source-only evidence for delegated reads."""

from dataclasses import asdict
from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_constructed_member_wins_without_merging_extensions(tmp_path: Path) -> None:
    path = tmp_path / "Case.kt"
    path.write_text("""\
class Box {
    fun work(): Int = 1
}
fun Box.work(): Int = 2
fun Box.work(x: String): Int = 3
fun app(): Int = Box().work()
fun other() = Box().work("extension")
""")
    graph = parse_file(str(path), strict=True)
    assert graph.nodes["Case:Box.work"].kind == NodeKind.METHOD
    assert {
        u.id for u in graph.nodes.values() if u.name == "work" and u.kind == NodeKind.FUNCTION
    } == {"Case:work@4_0", "Case:work@5_0"}
    (edge,) = [
        e for e in graph.edges if e.kind == EdgeKind.CALLS and e.target_id == "Case:Box.work"
    ]
    assert edge.source_id == "Case:app"
    assert edge.confidence == EdgeConfidence.INFERRED
    assert edge.location == SourceLocation(str(path), 6, 6, 17, 29)
    engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    construction, call = engine.call_sites("Case:app")
    assert construction["syntax"] == call["receiver"]["expression"] == "Box()"
    assert call["bindings"] == [{"target_id": "Case:Box.work", "confidence": "inferred"}]
    assert [n["id"] for n in engine.callers_of("Case:Box.work")] == ["Case:app"]
    assert not engine.callers_of("Case:work@4_0")
    assert not engine.callers_of("Case:work@5_0")
    (_, other) = engine.call_sites("Case:other")
    assert graph.nodes[other["bindings"][0]["target_id"]].kind == NodeKind.PROXY


def test_moving_the_class_and_shadowing_its_alias(tmp_path: Path) -> None:
    path = tmp_path / "Use.kt"
    declaration = "class Box {\n fun work() = 1\n}\n"
    path.write_text("package lib\n" + declaration + "fun app() = Box().work()\n")
    local = QueryEngine.from_directory(str(tmp_path), "kotlin", strict=True)
    assert [n["id"] for n in local.callers_of("Use:Box.work")] == ["Use:app"]

    (tmp_path / "Library.kt").write_text("package lib\n" + declaration)
    source = "package client\nimport lib.Box as Item\nfun app() = Item().work()\n"
    path.write_text(source)
    moved = QueryEngine.from_directory(str(tmp_path), "auto", strict=True)
    assert [n["id"] for n in moved.callers_of("Library:Box.work")] == ["Use:app"]
    path.write_text(source.replace("app()", "app(Item: () -> Item)"))
    shadowed = QueryEngine.from_directory(str(tmp_path), "kotlin", strict=True)
    assert shadowed.callers_of("Library:Box.work") == []
    assert any(
        e["source"] == "Use:app" and e["target"] == "Library:Box.work"
        for e in shadowed.diff_against(moved)["edges"]["removed"]
    )


@pytest.mark.parametrize(
    ("declarations", "invocation"),
    [
        ("class Box(val n: Int) { fun work() = 1 }\nfun Box() = Other()", "Box().work()"),
        ("class Box { fun work() = 1 }\nfun Box(s: String) = Other()", 'Box("s").work()'),
        ("class Box { fun work(n: Int) = 1 }\nfun Box.work(s: String) = 2", 'Box().work("s")'),
        (
            "class String\nclass Box { fun work(s: String) = 1 }\n"
            "fun Box.work(s: kotlin.String) = 2",
            'Box().work("s")',
        ),
        (
            "class Box {\n class String\n fun work(s: String) = 1\n}\nfun Box.work(s: String) = 2",
            'Box().work("s")',
        ),
        ("class Box {\n fun work(n: Int) = 1\n fun work(s: String) = 2\n}", "Box().work(1)"),
        ("class Box { fun work(n: Int = 1) = 1 }", "Box().work()"),
        ("class Box { fun work(vararg ns: Int) = 1 }", "Box().work(1)"),
        ("class Box { private fun work() = 1 }\nfun Box.work() = 2", "Box().work()"),
        ("class Box {\n constructor()\n constructor(n: Int)\n fun work() = 1\n}", "Box().work()"),
        ("class Box { fun work(n: Int) = n }", "Box().work(n = 1)"),
        ("class Box { fun work() = 1 }\nfun make() = Box()", "make().work()"),
    ],
)
def test_unproven_receiver_or_member_stays_unresolved(
    tmp_path: Path, declarations: str, invocation: str
) -> None:
    path = tmp_path / "Case.kt"
    path.write_text(
        "class Other { fun work() = 2 }\n" + declarations + f"\nfun app() = {invocation}\n"
    )
    graph = parse_file(str(path), strict=True)
    engine = QueryEngine.from_graph(graph)
    (site,) = [s for s in engine.call_sites("Case:app") if s["syntax"] == invocation]
    (binding,) = site["bindings"]
    assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY


def test_matching_literal_constructor_and_member_arguments(tmp_path: Path) -> None:
    (tmp_path / "Case.kt").write_text("""\
class Box(val name: String) {
    fun work() = 1
    fun work(n: Int) = n
}
fun Box.work(x: String) = 2
fun app() = Box("a").work(4)
""")
    engine = QueryEngine.from_directory(str(tmp_path), "kotlin", strict=True)
    _, call = engine.call_sites("Case:app")
    assert call["bindings"] == [{"target_id": "Case:Box.work@3_4", "confidence": "inferred"}]


_DELEGATE = """\
import kotlin.reflect.KProperty
class D {
    operator fun getValue(ref: Any?, property: KProperty<*>): String = "ok"
    fun direct(p: KProperty<*>) = getValue(null,p)
    operator fun setValue(ref: Any?, property: KProperty<*>, value: String) {}
}
"""


def test_read_is_a_reference_and_written_invocation_is_a_call(tmp_path: Path) -> None:
    path = tmp_path / "Case.kt"
    source = (
        _DELEGATE
        + """\
class Box {
    var label: String by D()
    fun read() = label
}
"""
    )
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    (read,) = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert (read.source_id, read.target_id) == ("Case:Box.read", "Case:D.getValue")
    assert read.location == SourceLocation(str(path), 9, 9, 17, 22)
    assert read.confidence == EdgeConfidence.UNCERTAIN
    assert dict(read.attributes) == {
        "reference_context": "kotlin_delegated_read",
        "property": "label",
    }
    engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    assert engine.call_sites(read.source_id) == []
    assert engine.paths_between(read.source_id, read.target_id) == []
    assert [n["id"] for n in engine.reachable_from(read.source_id, edge_kinds=("references",))] == [
        read.target_id
    ]
    inventory = engine.caller_inventory(read.target_id)
    (candidate,) = inventory["references"]
    assert candidate == {
        "source_id": read.source_id,
        "target_id": read.target_id,
        "kind": "references",
        "confidence": "uncertain",
        "location": asdict(read.location),
        "attributes": [["reference_context", "kotlin_delegated_read"], ["property", "label"]],
    }
    assert [u["id"] for u in engine.callers_of(read.target_id)] == ["Case:D.direct"]
    (direct,) = engine.call_sites("Case:D.direct")
    assert direct["syntax"] == "getValue(null,p)"
    assert direct["location"] == asdict(SourceLocation(str(path), 4, 4, 34, 50))
    assert direct["bindings"] == [{"target_id": read.target_id, "confidence": "certain"}]

    path.write_text(source.replace("fun read() = label", 'fun read() { label = "changed" }'))
    written = QueryEngine.from_directory(str(tmp_path), "kotlin", strict=True)
    assert written.caller_inventory(read.target_id)["references"] == []
    assert written.call_sites(read.source_id) == []
    (removed,) = written.diff_against(engine)["edges"]["removed"]
    assert (removed["kind"], removed["source"], removed["target"]) == (
        "references",
        read.source_id,
        read.target_id,
    )


def test_delegate_read_requires_an_unshadowed_constructor(tmp_path: Path) -> None:
    path = tmp_path / "Case.kt"
    path.write_text(
        _DELEGATE
        + """\
class Alt {
    operator fun getValue(ref: Any?, property: KProperty<*>) = "alt"
}
class Plain {
    val label by D()
    fun read() = label
}
class Parameter(D: () -> Alt) {
    val label by D()
    fun read() = label
}
class Member {
    val D = { Alt() }
    val label by D()
    fun read() = label
}
"""
    )
    graph = parse_file(str(path), strict=True)
    readers = {"Case:Plain.read", "Case:Parameter.read", "Case:Member.read"}
    assert readers <= graph.nodes.keys()
    assert not any(e.kind == EdgeKind.CALLS and e.source_id in readers for e in graph.edges)
    reads = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert [(e.source_id, e.target_id) for e in reads] == [("Case:Plain.read", "Case:D.getValue")]
    assert reads[0].confidence == EdgeConfidence.UNCERTAIN
    assert reads[0].location == SourceLocation(str(path), 12, 12, 17, 22)


def test_read_respects_property_scope_and_syntax(tmp_path: Path) -> None:
    (tmp_path / "Delegate.kt").write_text("package provider\n" + _DELEGATE)
    (tmp_path / "Use.kt").write_text("""\
package client
import provider.D as Delegate
class Box {
    var label by Delegate()
    fun explicit(label: String) = this.label
    fun parameter(label: String) = label
    fun local() { val label = "local"; print(label) }
    fun named() = parameter(label = "argument")
    fun other(instance: Box) = instance.label
    fun callable() = this::label
    fun assign(s: String) { this.label = s }
    fun inside() = listOf(1).map { label -> label }
    fun copies() = label + label
}
""")
    graph = parse_directory(str(tmp_path), "kotlin", strict=True)
    refs = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert all(e.target_id == "Delegate:D.getValue" for e in refs)
    assert [(e.source_id, e.location.start_col) for e in refs if e.location] == [
        ("Use:Box.explicit", 39),
        ("Use:Box.copies", 19),
        ("Use:Box.copies", 27),
    ]


def test_same_named_method_invocations_are_not_property_reads(tmp_path: Path) -> None:
    path = tmp_path / "Case.kt"
    path.write_text(
        _DELEGATE
        + """\
class Box {
    val label by D()
    fun label() = "method"
    fun calls() = this.label() + label()
    fun reads() = this.label + label
}
"""
    )
    graph = parse_file(str(path), strict=True)
    refs = [e for e in graph.edges if e.kind == EdgeKind.REFERENCES]
    assert [(e.source_id, e.target_id, e.location.start_col) for e in refs if e.location] == [
        ("Case:Box.reads", "Case:D.getValue", 23),
        ("Case:Box.reads", "Case:D.getValue", 31),
    ]


@pytest.mark.parametrize(
    "property_source",
    [
        'val label by lazy { "default" }',
        'val label: String get() = "custom"',
        'val label = "direct"',
        'val label by D()\n    fun D() = lazy { "x" }',
        "val label by D()\n"
        '    operator fun D.provideDelegate(o: Any?, p: KProperty<*>) = lazy { "x" }',
    ],
)
def test_other_property_protocols_do_not_imply_a_getter(
    tmp_path: Path, property_source: str
) -> None:
    path = tmp_path / "Case.kt"
    path.write_text(
        _DELEGATE + f"class Box {{\n    {property_source}\n    fun read() = label\n}}\n"
    )
    graph = parse_file(str(path), strict=True)
    assert not [e for e in graph.edges if e.source_id == "Case:Box.read"]


@pytest.mark.parametrize(
    "extra",
    [
        'operator fun provideDelegate(o: Any?, p: KProperty<*>) = lazy { "x" }',
        'operator fun getValue(o: Box, p: KProperty<*>) = "x"',
    ],
)
def test_competing_getter_or_delegate_provider(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "Case.kt"
    path.write_text(
        _DELEGATE.replace("class D {", "class D {\n    " + extra)
        + "class Box {\n    val label by D()\n    fun read() = label\n}\n"
    )
    graph = parse_file(str(path), strict=True)
    assert not [e for e in graph.edges if e.source_id == "Case:Box.read"]
