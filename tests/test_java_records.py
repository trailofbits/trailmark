"""Java records retain source members without inventing generated bodies."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import (
    CodeGraph,
    EdgeConfidence,
    EdgeKind,
    NodeKind,
    Parameter,
    SourceLocation,
    TypeRef,
)
from trailmark.models.constraints import ParameterBinding
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(folder: Path, source: str) -> CodeGraph:
    path = folder / "App.java"
    path.write_text(source)
    return parse_file(str(path), strict=True)


def _calls(graph: CodeGraph, caller: str) -> list[str]:
    return [
        e.target_id
        for e in graph.edges
        if e.kind == EdgeKind.CALLS
        and e.source_id == caller
        and not dict(e.attributes).get("deferred")
    ]


def test_retarget_interface_preserves_record_components_and_compact_body(tmp_path: Path) -> None:
    path = tmp_path / "App.java"
    engines = []
    for target in ("Alpha", "Bravo"):
        source = (
            "interface Alpha {}\ninterface Bravo {}\nclass Payload {}\n"
            f"record Route(Payload item, String label) implements {target} {{\n"
            "    Route { if (item == null) throw new IllegalArgumentException();"
            " validate(label); }\n"
            "    public Payload item() { return item; }\n"
            "    static void validate(String text) {}\n"
            '    static Route create(Payload p) { return new Route(p, "ok"); }\n'
            "}\nrecord Steady(Payload item) implements Alpha {}\n"
        )
        graph = _parse(tmp_path, source)
        owner = graph.nodes["App:Route"]
        assert owner.kind == NodeKind.CLASS
        assert dict(owner.attributes)["java_record"] is True
        assert owner.location == SourceLocation(str(path), 4, 9, 0, 1)
        assert owner.parameters == (
            Parameter("item", TypeRef("Payload")),
            Parameter("label", TypeRef("String")),
        )
        assert not owner.exception_events
        assert "App:Route" not in graph.parameter_bindings
        assert {
            e.target_id
            for e in graph.edges
            if e.source_id == owner.id and e.kind == EdgeKind.CONTAINS
        } == {"App:Route.Route", "App:Route.validate", "App:Route.item", "App:Route.create"}
        assert not any(
            e.source_id == "App:Steady" and e.kind == EdgeKind.CONTAINS for e in graph.edges
        )
        assert {
            (e.source_id, e.kind, e.target_id, e.confidence, e.location)
            for e in graph.edges
            if e.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}
        } == {
            (
                "App:Route",
                EdgeKind.IMPLEMENTS,
                f"App:{target}",
                EdgeConfidence.INFERRED,
                SourceLocation(str(path), 4, 4, 52, 57),
            ),
            (
                "App:Steady",
                EdgeKind.IMPLEMENTS,
                "App:Alpha",
                EdgeConfidence.INFERRED,
                SourceLocation(str(path), 10, 10, 39, 44),
            ),
        }
        ctor = graph.nodes["App:Route.Route"]
        assert ctor.kind == NodeKind.METHOD and ctor.return_type is None
        assert dict(ctor.attributes)["java_compact_constructor"] is True
        assert ctor.parameters == owner.parameters
        assert graph.parameter_bindings[ctor.id] == (
            ParameterBinding("item", "positional_only", False),
            ParameterBinding("label", "positional_only", True),
        )
        assert ctor.location == SourceLocation(str(path), 5, 5, 4, len(source.splitlines()[4]))
        assert [b.location.start_line for b in ctor.branches] == [5]
        assert ctor.cyclomatic_complexity == 2
        assert graph.nodes["App:Route.item"].return_type == TypeRef("Payload")
        assert {(site.caller_id, site.syntax) for site in graph.call_sites.values()} == {
            (ctor.id, "new IllegalArgumentException()"),
            (ctor.id, "validate(label)"),
            ("App:Route.create", 'new Route(p, "ok")'),
        }
        assert _calls(graph, "App:Route.create") == [ctor.id]
        assert _calls(graph, ctor.id)[1:] == ["App:Route.validate"]
        engine = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
        assert [r["name"] for r in engine.type_references(owner.id)] == ["Payload", "String"]
        assert [r["kind"] for r in engine.exception_events(ctor.id)] == ["raise"]
        assert [
            (step["node_id"], step["action"])
            for step in engine.error_trace(ctor.id)["paths"][0]["steps"]
        ] == [(ctor.id, "throw"), ("App:Route.create", "caller")]
        engines.append(engine)

    before, after = engines
    for old, new, removed, added in (
        (before, after, "Alpha", "Bravo"),
        (after, before, "Bravo", "Alpha"),
    ):
        edges = new.diff_against(old)["edges"]
        for change, name in (("removed", removed), ("added", added)):
            assert [(e["source"], e["kind"], e["target"]) for e in edges[change]] == [
                ("App:Route", "implements", f"App:{name}")
            ]


def test_generic_components_and_varargs_are_not_additional_type_parameters(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "interface Marker<T> {}\ninterface Extra {}\nclass Payload {}\n"
        "record Packet<T extends Payload>(T item, java.util.List<T> history, String... tags)\n"
        "    implements Marker<T>, Extra {\n"
        "    Packet { if (tags.length == 0) throw new IllegalArgumentException(); }\n"
        "}\n",
    )
    packet = graph.nodes["App:Packet"]
    ctor = graph.nodes["App:Packet.Packet"]
    assert [(p.name, p.constraints) for p in packet.type_parameters] == [
        ("T", (TypeRef("Payload"),))
    ]
    assert (
        packet.parameters
        == ctor.parameters
        == (
            Parameter("item", TypeRef("T")),
            Parameter("history", TypeRef("java.util.List", generic_args=(TypeRef("T"),))),
            Parameter("tags", TypeRef("String[]")),
        )
    )
    assert ctor.id not in graph.parameter_bindings
    assert {
        (e.target_id, e.location.start_col, e.location.end_col)
        for e in graph.edges
        if e.kind == EdgeKind.IMPLEMENTS and e.location is not None
    } == {("App:Marker", 15, 24), ("App:Extra", 26, 31)}
    assert any(
        e.source_id == packet.id and e.target_id == "App:Payload" and e.kind == EdgeKind.TYPE_USES
        for e in graph.edges
    )


def test_ordinary_constructor_and_implicit_canonical_overload(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "class Payload {}\n"
        "record Named(Payload item) {\n"
        "    Named(Payload item) { this.item = item; validate(); }\n"
        "    static void validate() {}\n"
        "    static Named create(Payload p) { return new Named(p); }\n"
        "}\n"
        "record Extra(int value) {\n"
        "    Extra() { this(0); }\n"
        "    static Extra create() { return new Extra(1); }\n"
        "}\n"
        "record Plain(int value) { static Plain create() { return new Plain(1); } }\n"
        "record Spelling(int value) { int Spelling() { return 1; }\n"
        "    static Spelling create() { return new Spelling(1); }\n"
        "}\n",
    )
    named = graph.nodes["App:Named.Named"]
    assert (
        named.parameters
        == graph.nodes["App:Named"].parameters
        == (Parameter("item", TypeRef("Payload")),)
    )
    assert "java_compact_constructor" not in dict(named.attributes)
    assert _calls(graph, "App:Named.create") == [named.id]
    assert _calls(graph, named.id) == ["App:Named.validate"]
    assert "App:Plain.Plain" not in graph.nodes
    assert graph.nodes["App:Extra.Extra"].parameters == ()
    assert graph.nodes["App:Spelling.Spelling"].return_type == TypeRef("int")
    for caller in (
        "App:Extra.Extra",
        "App:Extra.create",
        "App:Plain.create",
        "App:Spelling.create",
    ):
        [target] = _calls(graph, caller)
        assert graph.nodes[target].kind == NodeKind.PROXY


def test_local_and_member_records_retain_their_own_calls_and_failures(tmp_path: Path) -> None:
    source = (
        "class Host {\n"
        "    record Nested(int n) { Nested { ready(); } static void ready() {} }\n"
        "    void enclosing() {\n"
        "        record Local(int n) {\n"
        "            Local { if (n == 0) throw new IllegalArgumentException(); mark(); }\n"
        "            static void mark() {}\n"
        "        }\n"
        "        new Local(1);\n"
        "    }\n"
        "}\n"
    )
    # Constructor lookup must stop at the method that declares the local record.
    single, _ = count_work(lambda: _parse(tmp_path, source), max_work=50_000)
    graph = parse_directory(str(tmp_path), language="java", strict=True)
    local = "App:Host.enclosing.Local"
    nested = "App:Host.Nested"
    assert _calls(single, "App:Host.enclosing") == [local + ".Local"]
    assert not dict(graph.nodes[nested].attributes).get("java_inner")
    assert not dict(graph.nodes[local].attributes).get("java_inner")
    assert _calls(graph, nested + ".Nested") == [nested + ".ready"]
    assert _calls(graph, "App:Host.enclosing") == [local + ".Local"]
    assert _calls(graph, local + ".Local")[1:] == [local + ".mark"]
    assert [b.location.start_line for b in graph.nodes[local + ".Local"].branches] == [5]
    assert [e.location.start_line for e in graph.nodes[local + ".Local"].exception_events] == [5]
    assert not graph.nodes["App:Host.enclosing"].branches
    assert not graph.nodes["App:Host.enclosing"].exception_events
    assert {
        (s.caller_id, s.location.start_line, s.syntax)
        for s in graph.call_sites.values()
        if s.syntax
    } == {
        (nested + ".Nested", 2, "ready()"),
        (local + ".Local", 5, "mark()"),
        (local + ".Local", 5, "new IllegalArgumentException()"),
        ("App:Host.enclosing", 8, "new Local(1)"),
    }


@pytest.mark.parametrize("explicit", [True, False])
def test_accessor_never_falls_through_to_an_outer_method(tmp_path: Path, *, explicit: bool) -> None:
    graph = _parse(
        tmp_path,
        "class Outer {\n"
        "    static int value() { return 100; }\n"
        "    record R(int value) {\n"
        "        int read() { return value(); }\n"
        "        int lazy() { java.util.function.IntSupplier get = () -> value();"
        " return get.getAsInt(); }\n"
        "        class Nested { int run() { return value(); } }\n"
        "        class Own { int value() { return 4; } int run() { return value(); } }\n"
        + ("        public int value() { return value; }\n" if explicit else "")
        + "    }\n}\n",
    )
    accessor = "App:Outer.R.value"
    assert (accessor in graph.nodes) == explicit
    [deferred] = [n for n in graph.nodes if n.startswith("App:Outer.R.lazy.$lambda")]
    assert _calls(graph, "App:Outer.R.Own.run") == ["App:Outer.R.Own.value"]
    for caller in ("App:Outer.R.read", deferred, "App:Outer.R.Nested.run"):
        [edge] = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == caller]
        if explicit:
            assert edge.target_id == accessor
            assert edge.confidence == EdgeConfidence.CERTAIN
        else:
            assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
            assert edge.confidence == EdgeConfidence.UNCERTAIN
            assert dict(edge.attributes)["binding_reason"] == "implicit_record_method"
    assert QueryEngine.from_graph(graph).callers_of("App:Outer.value") == []


@pytest.mark.parametrize("explicit", [False, True])
def test_equals_accessor_is_distinct_from_generated_equality(
    tmp_path: Path, *, explicit: bool
) -> None:
    (tmp_path / "R.java").write_text(
        "record R(int equals) {\n"
        + ("    public int equals() { return equals; }\n" if explicit else "")
        + "    int read() { return equals(); }\n"
        "    boolean same(Object other) { return equals(other); }\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    (read,) = _calls(graph, "R:R.read")
    (same,) = _calls(graph, "R:R.same")
    assert graph.nodes[same].kind == NodeKind.PROXY
    if explicit:
        assert read == "R:R.equals"
        assert graph.nodes[read].parameters == ()
        assert graph.nodes[read].return_type == TypeRef("int")
    else:
        assert "R:R.equals" not in graph.nodes
        assert graph.nodes[read].kind == NodeKind.PROXY


def test_implicit_methods_are_distinct_from_declared_overloads(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "record Data(int value) {\n"
        "    int value(int x) { return x; }\n"
        "    int read() { return value(); }\n"
        "    int explicit(int x) { return value(x); }\n"
        "    String show() { return toString(); }\n"
        "    public int hashCode() { return 1; }\n"
        "    int hashed() { return hashCode(); }\n"
        "    boolean equals(String text) { return true; }\n"
        "    boolean same(Object other) { return equals(other); }\n"
        "}\nrecord Custom(int value) {\n"
        "    public boolean equals(java.lang.Object obj) { return obj == this; }\n"
        "    boolean same(Object other) { return equals(other); }\n"
        "}\n",
    )
    assert _calls(graph, "App:Data.explicit") == ["App:Data.value"]
    assert _calls(graph, "App:Data.hashed") == ["App:Data.hashCode"]
    assert _calls(graph, "App:Custom.same") == ["App:Custom.equals"]
    for caller in ("App:Data.read", "App:Data.show", "App:Data.same"):
        [target] = _calls(graph, caller)
        assert graph.nodes[target].kind == NodeKind.PROXY


def test_component_shadows_type_only_in_the_record(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "class Tools { static int work(){ return 100; } }\n"
        "class Val { int work(){ return 12; } }\n"
        "record Box(Val Tools) {\n"
        "    Box { Tools.work(); }\n"
        "    int run(){ return Tools.work(); }\n"
        "}\n"
        "class Outside { int run(){ return Tools.work(); } }\n",
    )
    for caller in ("App:Box.Box", "App:Box.run"):
        [target] = _calls(graph, caller)
        assert graph.nodes[target].kind == NodeKind.PROXY
    assert _calls(graph, "App:Outside.run") == ["App:Tools.work"]


def test_instance_startup_needs_an_accessible_zero_argument_constructor(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "record Required(int value) { void main() {} }\n"
        "record Compact(int value) { Compact {} void main() {} }\n"
        "record Empty() { void main() {} }\n"
        "record Alternate(int value) { Alternate() { this(1); } void main() {} }\n"
        "record Private(int value) { private Private() { this(1); } void main() {} }\n"
        "record NoArgs() { NoArgs(int ignored) { this(); } void main() {} }\n"
        "record Classic(int value) { public static void main(String[] args) {} }\n",
    )
    assert set(detect_entrypoints(graph, str(tmp_path))) == {
        "App:Empty.main",
        "App:Alternate.main",
        "App:NoArgs.main",
        "App:Classic.main",
    }


def test_default_main_has_to_be_inherited_by_a_constructible_record(tmp_path: Path) -> None:
    for params in ("int n", ""):
        graph = _parse(
            tmp_path,
            "interface Launch { default void main() {} }\n"
            f"record App({params}) implements Launch {{}}\n",
        )
        assert list(detect_entrypoints(graph, str(tmp_path))) == (
            [] if params else ["App:Launch.main"]
        )


def test_compact_syntax_requires_the_correct_record_owner(tmp_path: Path) -> None:
    graph = _parse(tmp_path, "class Wrong { Wrong {} }\nrecord Right(int n) { Wrong {} }\n")
    assert "App:Wrong.Wrong" not in graph.nodes
    assert "App:Right.Wrong" not in graph.nodes
    assert not graph.parameter_bindings


def test_compact_binding_requires_an_intact_record_header(tmp_path: Path) -> None:
    path = tmp_path / "App.java"
    source = (
        "interface Tag {}\n"
        "record Good(String label) { Good {} }\n"
        "record Route(String item) implements Tag { Route {} }\n"
    )
    intact = _parse(tmp_path, source)
    assert intact.parameter_bindings["App:Route.Route"] == (
        ParameterBinding("item", "positional_only", True),
    )

    # Both the component list and the constructor still parse in isolation.
    path.write_text(source.replace("implements Tag", "implements"))
    recovered = parse_file(str(path))
    assert [(d.kind, d.location.start_line) for d in recovered.parse_diagnostics] == [
        ("syntax_error", 3)
    ]
    assert recovered.nodes["App:Route.Route"].parameters == (Parameter("item", TypeRef("String")),)
    assert recovered.parameter_bindings == {
        "App:Good.Good": (ParameterBinding("label", "positional_only", True),)
    }


def test_import_selects_only_a_visible_record_and_interface(tmp_path: Path) -> None:
    (tmp_path / "Item.java").write_text(
        "package api; public record Item(String label) { public Item {} }"
    )
    (tmp_path / "Marker.java").write_text("package api; public interface Marker {}")
    use = tmp_path / "Use.java"
    for package in ("api", "other"):
        use.write_text(
            f"package app;\nimport {package}.Item;\nimport {package}.Marker;\n"
            "record Use(String id) implements Marker {\n"
            "    void run(){ new Item(id); }\n}"
        )
        graph = parse_directory(str(tmp_path), language="java", strict=True)
        [base] = [edge for edge in graph.edges if edge.kind == EdgeKind.IMPLEMENTS]
        [call] = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
        assert base.source_id == "Use:Use"
        assert base.location == SourceLocation(str(use), 4, 4, 33, 39)
        assert call.source_id == "Use:Use.run"
        assert call.location == SourceLocation(str(use), 5, 5, 16, 28)
        if package == "api":
            assert base.target_id == "Marker:Marker"
            assert call.target_id == "Item:Item.Item"
            assert call.confidence == EdgeConfidence.INFERRED
        else:
            assert base.target_id == "Use:Marker" and base.target_id not in graph.nodes
            assert graph.nodes[call.target_id].kind == NodeKind.PROXY
            assert call.confidence == EdgeConfidence.UNCERTAIN


@pytest.mark.parametrize(
    ("imports", "expected"),
    [
        ("import model.Point;", "model"),
        ("import model.*;", "model"),
        ("import model.*; import util.*;", "model"),
        ("import model.*; import other.*;", None),
        ("import other.*; import model.Point;", "model"),
        ("import model.*; import other.Point;", "other"),
        ("import model.*; import unavailable.Point;", None),
        ("import util.*;", None),
        ("", None),
    ],
)
def test_record_constructor_uses_only_visible_packages(
    tmp_path: Path, imports: str, expected: str | None
) -> None:
    for package in ("model", "other", "util"):
        folder = tmp_path / package
        folder.mkdir()
        visibility = "" if package == "util" else "public "
        (folder / "Point.java").write_text(
            f"package {package}; {visibility}record Point(int x) {{ public Point {{}} }}"
        )
    (tmp_path / "Main.java").write_text(
        f"package app; {imports} class Main {{ void run() {{ new Point(1); }} }}"
    )
    q = QueryEngine.from_directory(str(tmp_path), "java", strict=True)
    (site,) = q.call_sites("Main:Main.run")
    (binding,) = site["bindings"]
    if expected:
        assert binding == {"target_id": f"{expected}.Point:Point.Point", "confidence": "inferred"}
    else:
        assert binding["confidence"] == "uncertain"
        assert binding["target_id"].startswith("proxy.unresolved:")


def test_wildcard_record_import_yields_to_current_package_and_single_import(tmp_path: Path) -> None:
    for package in ("app", "model"):
        (tmp_path / package).mkdir()
        (tmp_path / package / "Point.java").write_text(
            f"package {package}; public record Point(int x) {{ public Point {{}} }}"
        )
    for name, imported in (("Wild", "*"), ("Single", "Point")):
        (tmp_path / f"{name}.java").write_text(
            f"package app; import model.{imported}; "
            f"class {name} {{ void run() {{ new Point(1); }} }}"
        )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    assert _calls(graph, "Wild:Wild.run") == ["app.Point:Point.Point"]
    assert _calls(graph, "Single:Single.run") == ["model.Point:Point.Point"]


def test_distant_block_record_cannot_hide_an_imported_record(tmp_path: Path) -> None:
    (tmp_path / "Point.java").write_text(
        "package model; public record Point(int x) { public Point {} }"
    )
    (tmp_path / "Main.java").write_text(
        "package app; import model.*; class Main { void run() { new Point(1); } }"
    )
    (tmp_path / "Other.java").write_text(
        "package app; class Other { void work() { record Point(int x) { Point {} } } }"
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    assert _calls(graph, "Main:Main.run") == ["Point:Point.Point"]


def test_conflicting_wildcard_package_cannot_select_another_record(tmp_path: Path) -> None:
    for folder, package in (("first", "model"), ("second", "model"), ("other", "other")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "Point.java").write_text(
            f"package {package}; public record Point(int x) {{ public Point {{}} }}"
        )
    (tmp_path / "Main.java").write_text(
        "import model.*; import other.*; class Main { void run() { new Point(1); } }"
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    (target,) = _calls(graph, "Main:Main.run")
    assert graph.nodes[target].kind == NodeKind.PROXY


def test_wildcard_import_distinguishes_record_interfaces_from_namesakes(tmp_path: Path) -> None:
    for package in ("model", "other"):
        folder = tmp_path / package
        folder.mkdir()
        (folder / "Mark.java").write_text(f"package {package}; public interface Mark {{}}")
    (tmp_path / "Used.java").write_text(
        "package app; import model.*; record Used() implements Mark {}"
    )
    (tmp_path / "Ambiguous.java").write_text(
        "package app; import model.*; import other.*; record Ambiguous() implements Mark {}"
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    bases = {e.source_id: e.target_id for e in graph.edges if e.kind == EdgeKind.IMPLEMENTS}
    assert bases == {"Used:Used": "model.Mark:Mark", "Ambiguous:Ambiguous": "Ambiguous:Mark"}
    assert bases["Ambiguous:Ambiguous"] not in graph.nodes


def test_local_record_constructor_stops_at_the_end_of_its_block(tmp_path: Path) -> None:
    (tmp_path / "Host.java").write_text(
        "import other.Ticket;\nclass Host { void make(boolean flag) {\n"
        "    new Ticket(0);\n"
        "    if (flag) { record Ticket(int n) { Ticket {} } new Ticket(1); }\n"
        "    new Ticket(2);\n} }\n"
    )
    (tmp_path / "Client.java").write_text(
        "import other.Ticket; class Client { void run() { new Ticket(3); } }"
    )
    graph = parse_directory(str(tmp_path), language="java", strict=True)
    before, within, after = _calls(graph, "Host:Host.make")
    [elsewhere] = _calls(graph, "Client:Client.run")
    assert within == "Host:Host.make.Ticket@4_16.Ticket"
    for target in (before, after, elsewhere):
        assert graph.nodes[target].kind == NodeKind.PROXY


def test_disjoint_records_keep_both_constructors_and_their_bodies(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "class H { void make(boolean f){\n"
        "    if (f){ record Ticket(int n) { Ticket { first(); } } new Ticket(1); }\n"
        "    else { record Ticket(int n) { Ticket { second(); } } new Ticket(2); }\n"
        "} static void first() {} static void second() {} }",
    )
    assert _calls(graph, "App:H.make.Ticket@2_12.Ticket") == ["App:H.first"]
    assert _calls(graph, "App:H.make.Ticket@3_11.Ticket") == ["App:H.second"]
    calls = _calls(graph, "App:H.make")
    assert len(calls) == 2
    assert all(graph.nodes[target].kind == NodeKind.PROXY for target in calls)
