"""Named Java subclasses use their inspected, source-visible class chain."""

from pathlib import Path

import pytest

from trailmark.models import CodeEdge, CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_BASE = """class Base {
    int alpha(int n) { return n; }
}
"""
_PAIR = """class Pair extends Base {
    int beta(int n) { return n + 1; }
    int route() { return alpha(7); }
    int steady() { return beta(8); }
}
"""
_PUBLIC = """public class Base {
    public Base() {}
    protected int alpha(int n) { return n; }
}
"""


def _edges(graph: CodeGraph, source: str, kind: EdgeKind = EdgeKind.CALLS) -> list[CodeEdge]:
    assert not graph.parse_diagnostics
    return [e for e in graph.edges if e.kind == kind and e.source_id == source]


def _target(graph: CodeGraph, source: str, target: str | None, *, local: bool = False) -> None:
    (edge,) = _edges(graph, source)
    if target is None:
        assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
        assert edge.confidence == EdgeConfidence.UNCERTAIN
    else:
        assert edge.target_id == target
        assert edge.confidence == (EdgeConfidence.CERTAIN if local else EdgeConfidence.INFERRED)
        assert graph.nodes[target].kind == NodeKind.METHOD
        assert QueryEngine.from_graph(graph).paths_between(source, target) == [[source, target]]


def _write(folder: Path, filename: str, code: str) -> Path:
    path = folder / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code)
    return path


def test_move_superclass_preserves_inherited_and_local_ownership(tmp_path: Path) -> None:
    path = _write(tmp_path, "Pair.java", _BASE + _PAIR)
    standalone = parse_file(str(path), "java", strict=True)
    original = parse_directory(str(tmp_path), "java", strict=True)
    path.write_text(_PAIR + _BASE)
    reordered = parse_file(str(path), "java", strict=True)
    path.write_text(_PAIR)
    _write(tmp_path, "Base.java", _BASE)
    moved = parse_directory(str(tmp_path), "auto", strict=True)
    for graph, owner, line in (
        (standalone, "Pair:Base", 6),
        (original, "Pair:Base", 6),
        (reordered, "Pair:Base", 3),
        (moved, "Base:Base", 3),
    ):
        target = owner + ".alpha"
        (inheritance,) = _edges(graph, "Pair:Pair", EdgeKind.INHERITS)
        assert inheritance.target_id == owner
        assert inheritance.confidence == EdgeConfidence.INFERRED
        _target(graph, "Pair:Pair.route", target)
        _target(graph, "Pair:Pair.steady", "Pair:Pair.beta", local=True)
        query = QueryEngine.from_graph(graph)
        (site,) = query.call_sites("Pair:Pair.route")
        assert site["syntax"] == "alpha(7)"
        assert site["arguments"][0]["expression"] == "7"
        assert site["location"]["start_line"] == line
        assert site["bindings"] == [{"target_id": target, "confidence": "inferred"}]
        restored = QueryEngine.from_snapshot(query.to_snapshot())
        assert restored.call_sites("Pair:Pair.route") == [site]
    diff = QueryEngine.from_graph(moved).diff_against(QueryEngine.from_graph(original))
    for change, module in (("removed", "Pair"), ("added", "Base")):
        assert {e["target"] for e in diff["edges"][change] if e["source"] == "Pair:Pair.route"} == {
            f"{module}:Base.alpha"
        }


@pytest.mark.parametrize(
    ("header", "name", "owner"),
    [
        ("", "Base", "app.Base:Base"),
        ("import lib.*;", "Base", "app.Base:Base"),
        ("import lib.Base;", "Base", "lib.Base:Base"),
        ("", "lib.Base", "lib.Base:Base"),
        ("import missing.Base;", "Base", None),
        ("import lib.Base; import app.Base;", "Base", None),
    ],
)
def test_package_and_import_choose_the_base_method_and_super_constructor(
    tmp_path: Path, header: str, name: str, owner: str | None
) -> None:
    for package, offset in (("lib", 0), ("app", 1), ("unused", 2)):
        _write(
            tmp_path,
            f"{package}/Base.java",
            f"package {package};\n" + _PUBLIC.replace("return n;", f"return n+{offset};"),
        )
    caller = _PAIR.replace("extends Base {", f"extends {name} {{\n    Pair() {{ super(); }}")
    _write(tmp_path, "app/Pair.java", f"package app;\n{header}\n" + caller)
    graph = parse_directory(str(tmp_path), "java", strict=True)
    (inheritance,) = _edges(graph, "app.Pair:Pair", EdgeKind.INHERITS)
    if owner:
        assert inheritance.target_id == owner
    else:
        assert inheritance.target_id == "app.Pair:Base"
        assert inheritance.target_id not in graph.nodes
    _target(graph, "app.Pair:Pair.route", f"{owner}.alpha" if owner else None)
    _target(graph, "app.Pair:Pair.Pair", f"{owner}.Base" if owner else None)
    _target(graph, "app.Pair:Pair.steady", "app.Pair:Pair.beta", local=True)


@pytest.mark.parametrize(
    "header", ["", "import other.Base;", "import lib.Base.Extra;", "import static lib.Base;"]
)
def test_a_unique_unrelated_base_is_not_a_visible_superclass(tmp_path: Path, header: str) -> None:
    _write(tmp_path, "lib/Base.java", "package lib;\n" + _PUBLIC)
    _write(
        tmp_path,
        "Pair.java",
        f"package app;\n{header}\n"
        + _PAIR.replace("extends Base {", "extends Base {\n    Pair() { super(); }"),
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    (inheritance,) = _edges(graph, "Pair:Pair", EdgeKind.INHERITS)
    assert inheritance.target_id == "Pair:Base"
    assert inheritance.target_id not in graph.nodes
    _target(graph, "Pair:Pair.route", None)
    _target(graph, "Pair:Pair.Pair", None)
    _target(graph, "Pair:Pair.steady", "Pair:Pair.beta", local=True)


@pytest.mark.parametrize("ambiguous", [False, True])
def test_wildcard_superclass_does_not_enable_direct_static_links(
    tmp_path: Path, ambiguous: bool
) -> None:
    for package in ("lib", "other"):
        code = _PUBLIC.replace(
            "public Base()", "public static int pick() { return 5; } public Base()"
        )
        _write(tmp_path, f"{package}/Base.java", f"package {package};\n" + code)
    header = "package app; import lib.*;" + (" import other.*;" if ambiguous else "")
    caller = _PAIR.replace(
        "extends Base {", "extends Base { Pair(){ super(); } int pickOne(){return Base.pick();}"
    )
    _write(tmp_path, "Pair.java", header + "\n" + caller)
    graph = parse_directory(str(tmp_path), "java", strict=True)
    _target(graph, "Pair:Pair.route", None if ambiguous else "lib.Base:Base.alpha")
    _target(graph, "Pair:Pair.Pair", None if ambiguous else "lib.Base:Base.Base")
    (pick,) = _edges(graph, "Pair:Pair.pickOne")
    assert graph.nodes[pick.target_id].kind == NodeKind.PROXY


@pytest.mark.parametrize("issue", ["hidden", "duplicate", "recovery"])
def test_base_must_be_accessible_unique_and_well_formed(tmp_path: Path, issue: str) -> None:
    base = _PUBLIC.replace("public class", "class") if issue == "hidden" else _PUBLIC
    if issue == "recovery":
        base += "class Broken { int value = ; }\n"
    _write(tmp_path, "lib/Base.java", "package lib;\n" + base)
    if issue == "duplicate":
        _write(tmp_path, "other/Base.java", "package lib;\n" + base)
    _write(tmp_path, "Pair.java", "package app; import lib.Base;\n" + _PAIR)
    graph = parse_directory(str(tmp_path), "java")
    assert bool(graph.parse_diagnostics) == (issue == "recovery")
    (call,) = [
        e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == "Pair:Pair.route"
    ]
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
    assert call.confidence == EdgeConfidence.UNCERTAIN


@pytest.mark.parametrize(
    ("modifier", "cross_package", "allowed"),
    [
        ("public", True, True),
        ("protected", True, True),
        ("", True, False),
        ("", False, True),
        ("private", False, False),
        ("private", True, False),
    ],
)
def test_access_depends_on_declaring_package_and_receiver(
    tmp_path: Path, modifier: str, cross_package: bool, allowed: bool
) -> None:
    _write(tmp_path, "Base.java", "package lib;\n" + _PUBLIC.replace("protected", modifier))
    prefix = "package app; import lib.Base;" if cross_package else "package lib;"
    _write(tmp_path, "Pair.java", prefix + "\n" + _PAIR)
    graph = parse_directory(str(tmp_path), "java", strict=True)
    _target(graph, "Pair:Pair.route", "Base:Base.alpha" if allowed else None)
    _target(graph, "Pair:Pair.steady", "Pair:Pair.beta", local=True)


def test_package_private_method_does_not_return_after_crossing_packages(tmp_path: Path) -> None:
    _write(tmp_path, "app/Base.java", "package app;\n" + _PUBLIC.replace("protected", ""))
    _write(tmp_path, "lib/Mid.java", "package lib; public class Mid extends app.Base {}")
    _write(tmp_path, "app/Pair.java", "package app;\n" + _PAIR.replace("Base", "lib.Mid"))
    graph = parse_directory(str(tmp_path), "java", strict=True)
    _target(graph, "app.Pair:Pair.route", None)
    _target(graph, "app.Pair:Pair.steady", "app.Pair:Pair.beta", local=True)


def test_nested_superclass_beats_import_and_enclosing_method(tmp_path: Path) -> None:
    _write(tmp_path, "lib/Base.java", "package lib;\n" + _PUBLIC)
    _write(
        tmp_path,
        "Outer.java",
        "package app; import lib.Base;\n"
        "class Outer {\n"
        "    int alpha(int n) { return n + 100; }\n"
        + _PAIR
        + _BASE.replace("return n;", "return n + 90;")
        + "}\n",
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    (inheritance,) = _edges(graph, "Outer:Outer.Pair", EdgeKind.INHERITS)
    assert inheritance.target_id == "Outer:Outer.Base"
    _target(graph, "Outer:Outer.Pair.route", "Outer:Outer.Base.alpha")
    _target(graph, "Outer:Outer.Pair.steady", "Outer:Outer.Pair.beta", local=True)
    query = QueryEngine.from_graph(graph)
    assert not query.paths_between("Outer:Outer.Pair.route", "Outer:Outer.alpha")
    assert not query.paths_between("Outer:Outer.Pair.route", "lib.Base:Base.alpha")


def test_nested_class_without_an_inherited_match_keeps_lexical_method(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        "Outer.java",
        "class Base {}\nclass Outer {\n    int alpha(int n) { return n + 100; }\n" + _PAIR + "}\n",
    )
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Outer:Outer.Pair.route", "Outer:Outer.alpha", local=True)


def test_private_member_type_is_visible_in_the_same_top_level_class(tmp_path: Path) -> None:
    path = _write(tmp_path, "Outer.java", "class Outer {\nprivate static " + _BASE + _PAIR + "}\n")
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Outer:Outer.Pair.route", "Outer:Outer.Base.alpha")


@pytest.mark.parametrize("visibility", ["private", "protected", ""])
def test_nonpublic_member_type_is_unavailable_to_an_unrelated_package(
    tmp_path: Path, visibility: str
) -> None:
    declaration = _BASE.replace("int alpha", "public int alpha")
    _write(
        tmp_path,
        "lib/Box.java",
        f"package lib; public class Box {{ {visibility} static " + declaration + "}",
    )
    _write(tmp_path, "Pair.java", "package app; import lib.Box.Base;\n" + _PAIR)
    graph = parse_directory(str(tmp_path), "java", strict=True)
    _target(graph, "Pair:Pair.route", None)


def test_inherited_enclosing_type_does_not_select_the_imported_namesake(tmp_path: Path) -> None:
    _write(tmp_path, "lib/Base.java", "package lib;\n" + _PUBLIC)
    _write(
        tmp_path,
        "Outer.java",
        "package app; import lib.Base;\n"
        "class Parent { static class Base { int alpha(int n){return n+90;} } }\n"
        "class Outer extends Parent {\n" + _PAIR + "}\n",
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    _target(graph, "Outer:Outer.Pair.route", None)
    assert not QueryEngine.from_graph(graph).paths_between(
        "Outer:Outer.Pair.route", "lib.Base:Base.alpha"
    )


@pytest.mark.parametrize(
    ("header", "name"),
    [("import lib.Box;", "Box.Base"), ("import lib.Box.Base;", "Base"), ("", "lib.Box.Base")],
)
def test_nested_public_superclass_uses_the_declaring_container(
    tmp_path: Path, header: str, name: str
) -> None:
    _write(
        tmp_path,
        "lib/Box.java",
        "package lib; public class Box { public static "
        + _BASE.replace("int alpha", "protected int alpha")
        + "}",
    )
    _write(
        tmp_path,
        "Pair.java",
        "package app;" + header + "\n" + _PAIR.replace("extends Base", f"extends {name}"),
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    _target(graph, "Pair:Pair.route", "lib.Box:Box.Base.alpha")


@pytest.mark.parametrize("override", ["none", "mid", "local"])
def test_nearest_class_override_keeps_a_single_body(tmp_path: Path, override: str) -> None:
    _write(tmp_path, "Base.java", _BASE)
    method = "int alpha(int n) {return n + 90;}"
    _write(
        tmp_path,
        "Mid.java",
        "class Mid extends Base {" + (method if override == "mid" else "") + "}",
    )
    _write(
        tmp_path,
        "Pair.java",
        _PAIR.replace("extends Base {", "extends Mid {" + (method if override == "local" else "")),
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    owner = {"none": "Base:Base", "mid": "Mid:Mid", "local": "Pair:Pair"}[override]
    _target(graph, "Pair:Pair.route", owner + ".alpha", local=override == "local")


def test_arity_separates_inherited_methods_from_local_overloads(tmp_path: Path) -> None:
    original = _BASE.replace(
        "class Base {", "class Base {\n    int alpha(int n,int x) {return n+x;}"
    )
    src = _PAIR.replace("int beta", "int alpha() { return 0; }\n    int beta").replace(
        "alpha(7)", "alpha(7)+alpha()+alpha(1,2)"
    )
    path = _write(tmp_path, "Pair.java", original + src)
    graph = parse_file(str(path), "java", strict=True)
    overloads = {
        len(u.parameters): u.id for u in graph.nodes.values() if u.id.startswith("Pair:Base.alpha@")
    }
    assert set(overloads) == {1, 2}
    (one, zero, two) = QueryEngine.from_graph(graph).call_sites("Pair:Pair.route")
    for site, target, confidence in (
        (one, overloads[1], "inferred"),
        (zero, "Pair:Pair.alpha", "certain"),
        (two, overloads[2], "inferred"),
    ):
        assert site["bindings"] == [{"target_id": target, "confidence": confidence}]


@pytest.mark.parametrize(
    ("base", "change"),
    [
        ("class Base { int alpha() {return 1;} }", ""),
        ("class Base { int alpha(int... n) {return n[0];} }", ""),
        ("abstract class Base {abstract int alpha(int n);}", ""),
        (_BASE.replace("class Base {", "class Base { int alpha(String s){return 1;}"), ""),
        (_BASE, "int alpha(String s) {return 1;}"),
        (_BASE + "class Mid extends Base {int alpha(long n){return 1;}}", "mid"),
        (_BASE.replace("class Base", "class Base extends Missing"), ""),
        (_BASE.replace("class Base", "class Base extends Pair"), ""),
        ("interface Base {default int alpha(int n){return n;}}", ""),
        ("interface I {default int alpha(int n){return n;}} class Base implements I {}", ""),
        ("class Base { Base() {} Base(int n) {} }", "constructor"),
    ],
)
def test_unsupported_or_competing_declarations_remain_uncertain(
    tmp_path: Path, base: str, change: str
) -> None:
    caller = _PAIR
    if change == "mid":
        caller = caller.replace("extends Base", "extends Mid")
    elif change == "constructor":
        caller = caller.replace("alpha(7)", "Base(7)")
    else:
        caller = caller.replace("int beta", change + "\n    int beta")
    path = _write(tmp_path, "Pair.java", base + caller)
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Pair:Pair.route", None)
    _target(graph, "Pair:Pair.steady", "Pair:Pair.beta", local=True)


@pytest.mark.parametrize(("static", "allowed"), [(True, True), (False, False)])
def test_static_context_requires_an_inherited_static_method(
    tmp_path: Path, static: bool, allowed: bool
) -> None:
    base = _BASE.replace("int alpha", "static int alpha") if static else _BASE
    path = _write(tmp_path, "Pair.java", base + _PAIR.replace("int route", "static int route"))
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Pair:Pair.route", "Pair:Base.alpha" if allowed else None)


def test_generic_superclass_lambda_body_retains_its_own_invocation(tmp_path: Path) -> None:
    _write(tmp_path, "Base.java", "class Base<T> { T alpha(T n) {return n;} }")
    _write(
        tmp_path,
        "Pair.java",
        _PAIR.replace("extends Base", "extends Base<Integer>").replace(
            "return alpha(7);",
            "java.util.function.IntSupplier f = () -> alpha(7); return f.getAsInt();",
        ),
    )
    graph = parse_directory(str(tmp_path), "java", strict=True)
    (nested,) = [u.id for u in graph.nodes.values() if u.id.startswith("Pair:Pair.route.$lambda")]
    _target(graph, nested, "Base:Base.alpha")
    assert all(e.target_id != "Base:Base.alpha" for e in _edges(graph, "Pair:Pair.route"))


def test_receiver_and_anonymous_class_sites_do_not_cross_into_the_named_class(
    tmp_path: Path,
) -> None:
    path = _write(
        tmp_path,
        "Pair.java",
        _BASE
        + _PAIR.replace(
            "return alpha(7);",
            "Base x = new Base() {int helper(){return alpha(9);}}; return x.alpha(7);",
        ),
    )
    graph = parse_file(str(path), "java", strict=True)
    (nested,) = [u.id for u in graph.nodes.values() if u.id.endswith(".helper")]
    _target(graph, nested, "Pair:Base.alpha")
    query = QueryEngine.from_graph(graph)
    sites = {site["syntax"]: site for site in query.call_sites("Pair:Pair.route")}
    assert graph.nodes[sites["x.alpha(7)"]["bindings"][0]["target_id"]].kind == NodeKind.PROXY


def test_different_member_types_do_not_merge_as_an_override(tmp_path: Path) -> None:
    parent = "class Base { static class Token {} int alpha(Token t) {return 7;} }"
    caller = _PAIR.replace(
        "int beta", "static class Token {} int alpha(Token t){return 9;} int beta"
    )
    caller = caller.replace("alpha(7)", "alpha((Base.Token)null)")
    path = _write(tmp_path, "Pair.java", parent + caller)
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Pair:Pair.route", None)


def test_value_names_do_not_hide_methods_or_superclass_types(tmp_path: Path) -> None:
    caller = _PAIR.replace("int route()", "int Base; int route(int alpha)")
    path = _write(tmp_path, "Pair.java", _BASE + caller)
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Pair:Pair.route", "Pair:Base.alpha")


def test_unrelated_local_varargs_call_keeps_its_existing_target(tmp_path: Path) -> None:
    caller = _PAIR.replace("int beta(int n) { return n", "int beta(int... n) { return n[0]")
    path = _write(tmp_path, "Pair.java", _BASE + caller)
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Pair:Pair.route", "Pair:Base.alpha")
    _target(graph, "Pair:Pair.steady", "Pair:Pair.beta", local=True)


def test_base_named_method_is_not_a_super_constructor(tmp_path: Path) -> None:
    parent = "class Base { int Base(int n) {return n;} }"
    caller = _PAIR.replace("extends Base {", "extends Base { Pair(){super();}").replace(
        "alpha(7)", "Base(7)"
    )
    path = _write(tmp_path, "Pair.java", parent + caller)
    graph = parse_file(str(path), "java", strict=True)
    _target(graph, "Pair:Pair.route", "Pair:Base.Base")
    _target(graph, "Pair:Pair.Pair", None)
