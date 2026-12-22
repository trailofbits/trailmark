"""Package and receiver evidence for Java static and Kotlin object calls."""

from pathlib import Path

import pytest

from trailmark.models import EdgeKind, NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(
    ("suffix", "library", "caller", "source", "owner", "syntax"),
    [
        (
            "java",
            "public class Helper { public static void use(int x) {}\n"
            " public static void use(int x, int y) {} }",
            "import lib.Helper; class Run { void run() { Helper.use(1); Helper.use(1, 2); } }",
            "Caller:Run.run",
            "Helper",
            "Helper.use",
        ),
        (
            "kt",
            "class Helper {\n companion object Factory {\n fun use(x: Int) {}\n"
            " fun use(x: Int, y: Int) {}\n }\n}",
            "import lib.Helper as H\nfun run() { H.use(1); H.use(1, 2) }",
            "Caller:run",
            "Helper.Factory",
            "H.use",
        ),
    ],
)
def test_explicit_type_import_keeps_arity_and_each_site(
    tmp_path: Path, suffix: str, library: str, caller: str, source: str, owner: str, syntax: str
) -> None:
    separator = ";\n" if suffix == "java" else "\n"
    for package in ("lib", "other"):
        directory = tmp_path / package
        directory.mkdir()
        (directory / f"Helper.{suffix}").write_text(f"package {package}{separator}{library}\n")
    (tmp_path / f"Caller.{suffix}").write_text(f"package app{separator}{caller}\n")
    graph = parse_directory(str(tmp_path), "auto", strict=True)
    overloads = {
        len(unit.parameters): unit.id
        for unit in graph.nodes.values()
        if unit.id.startswith(f"lib.Helper:{owner}.use@")
    }
    assert set(overloads) == {1, 2}
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites(source)
    assert [site["syntax"] for site in sites] == [f"{syntax}(1)", f"{syntax}(1, 2)"]
    assert [site["bindings"] for site in sites] == [
        [{"target_id": overloads[n], "confidence": "inferred"}] for n in (1, 2)
    ]
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.call_sites(source) == sites
    assert restored.paths_between(source, overloads[2])


@pytest.mark.parametrize(
    ("suffix", "source", "target"),
    [
        (
            "java",
            "class Util { static int get() { return 1; } }\n"
            "class Caller { int use() { return Util.get(); } }",
            "Util.get",
        ),
        ("kt", "object Util {\n fun get() = 1\n}\nfun use() = Util.get()", "Util.get"),
        (
            "kt",
            "class Util {\n companion object {\n fun get() = 1\n }\n}\nfun use() = Util.get()",
            "Util.Companion.get",
        ),
    ],
)
def test_type_in_same_file(tmp_path: Path, suffix: str, source: str, target: str) -> None:
    path = tmp_path / f"Example.{suffix}"
    path.write_text(source + "\n")
    graph = parse_file(str(path), strict=True)
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.CALLS] == [f"Example:{target}"]


def _expect_proxies(
    tmp_path: Path, language: str, count: int, *, resolved: dict[str, str] | None = None
) -> None:
    graph = parse_directory(str(tmp_path), language, strict=True)
    calls = [
        edge
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and not dict(edge.attributes).get("deferred")
    ]
    assert len(calls) == count + len(resolved or {})
    assert {
        e.source_id: e.target_id
        for e in calls
        if graph.nodes[e.target_id].origin != NodeOrigin.PROXY
    } == (resolved or {})


def test_java_modifiers_exclude_annotation_arguments_and_comments(tmp_path: Path) -> None:
    (tmp_path / "Helper.java").write_text(
        'package lib; @Info("private") public final class Helper {\n'
        '  @Info("private") public /* private */ static void visible() {}\n'
        '  @Info("static") public /* static */ void instance() {}\n'
        '  @Info("public") private static void hidden() {}\n'
        "}\n"
    )
    (tmp_path / "Caller.java").write_text(
        "package app; import lib.Helper; class Caller { void run() {\n"
        "  Helper.visible(); Helper.instance(); Helper.hidden();\n"
        "} }"
    )
    _expect_proxies(tmp_path, "java", 2, resolved={"Caller:Caller.run": "Helper:Helper.visible"})


def test_java_ambiguous_inaccessible_and_nonstatic_members(tmp_path: Path) -> None:
    (tmp_path / "Tools.java").write_text(
        "package lib; public class Tools {\n"
        " public static void choose(String x) {} public static void choose(int x) {}\n"
        " public static void many(int... xs) {} public void instance() {}\n"
        " private static void hidden() {} protected static void inherited() {}\n"
        " static void local() {} public static void needs(int x) {} }\n"
        "class Hidden { public static void run() {} }"
    )
    (tmp_path / "Caller.java").write_text(
        "package app; import lib.Tools; import lib.Hidden; class Caller { void run() {\n"
        " Tools.choose(1); Tools.many(); Tools.instance(); Tools.hidden();\n"
        " Tools.inherited(); Tools.local(); Tools.needs(); Hidden.run(); } }\n"
    )
    _expect_proxies(tmp_path, "java", 8)


def test_kotlin_incomplete_or_ambiguous_member_families(tmp_path: Path) -> None:
    (tmp_path / "Tools.kt").write_text(
        "package lib\nobject Tools {\n fun choose(x: String) {}\n fun choose(x: Int) {}\n"
        " fun many(vararg x: Int) {}\n fun option(x: Int = 0) {}\n"
        " private fun hidden() {}\n fun needs(x: Int) {}\n fun String.extra() {}\n}\n"
        "class Instance {\n fun run() {}\n}\nprivate object Hidden {\n fun run() {}\n}\n"
    )
    (tmp_path / "Caller.kt").write_text(
        "package lib\nfun run() {\n Tools.choose(1); Tools.many(); Tools.option(); Tools.hidden()\n"
        " Tools.needs(); Tools.needs(x = 1); Tools.extra(); Instance.run(); Hidden.run()\n}\n"
    )
    _expect_proxies(tmp_path, "kotlin", 9)


def test_java_variables_shadow_a_type_receiver(tmp_path: Path) -> None:
    (tmp_path / "Tools.java").write_text("class Tools { static void act() {} }\n")
    (tmp_path / "Caller.java").write_text(
        "class Caller {\n void parameter(Other Tools) { Tools.act(); }\n"
        " void local() { Other Tools = null; Tools.act(); }\n"
        " void lambda() { Consumer<Other> f = Tools -> Tools.act(); }\n"
        " void pattern(Object o) { if (o instanceof Other Tools) Tools.act(); }\n"
        " void visible() { Tools.act(); }\n"
        " class Nested { void field() { Tools.act(); } Other Tools; } }\n"
    )
    _expect_proxies(tmp_path, "java", 5, resolved={"Caller:Caller.visible": "Tools:Tools.act"})


def test_kotlin_variables_shadow_a_type_receiver(tmp_path: Path) -> None:
    (tmp_path / "Tools.kt").write_text("object Tools {\n fun act() {}\n}\n")
    (tmp_path / "Caller.kt").write_text(
        "fun parameter(Tools: Other) = Tools.act()\n"
        "fun local(other: Other) { val Tools = other; Tools.act() }\n"
        "fun lambda() { val f = { Tools: Other -> Tools.act() } }\n"
        "class Caller(private val Tools: Other) {\n fun member() = Tools.act()\n}\n"
        "fun visible() = Tools.act()\n"
    )
    _expect_proxies(tmp_path, "kotlin", 4, resolved={"Caller:visible": "Tools:Tools.act"})


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        (
            "java",
            "class Caller { void run(Other[] xs) {"
            " for (Other Tools : xs) Tools.act(); Tools.act(); } }",
        ),
        (
            "java",
            "class Caller { void run(Object x) { switch (x) {"
            " case Other Tools -> Tools.act(); default -> {} } Tools.act(); } }",
        ),
        (
            "java",
            "class Caller { void run(Other x) {"
            " try (Other Tools = x) { Tools.act(); } Tools.act(); } }",
        ),
        ("kt", "fun run() { try { } catch (Tools: Other) { Tools.act() }; Tools.act() }"),
    ],
)
def test_block_shadowing_stops_at_the_end_of_the_body(
    tmp_path: Path, suffix: str, source: str
) -> None:
    library = (
        "class Tools { static void act() {} }"
        if suffix == "java"
        else "object Tools {\n fun act() {}\n}"
    )
    (tmp_path / f"Tools.{suffix}").write_text(library + "\n")
    (tmp_path / f"Caller.{suffix}").write_text(source + "\n")
    graph = parse_directory(str(tmp_path), "auto", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [e.target_id for e in calls] == ["proxy.unresolved:Tools.act", "Tools:Tools.act"]


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        ("java", "enum Caller { Tools; void act() {} void run() { Tools.act(); } }"),
        ("java", "interface Caller { default void run() { Tools.act(); } Other Tools = null; }"),
        (
            "java",
            "class Base { Other Tools; } class Caller extends Base { void run() { Tools.act(); } }",
        ),
        (
            "java",
            "class Base { static class Tools { static void act() {} } } "
            "class Caller extends Base { void run() { Tools.act(); } }",
        ),
        ("kt", "fun run() = Tools.act()\nval Tools: Other = other"),
        ("kt", "class Caller {\n fun run() = Tools.act()\n object Tools\n}"),
    ],
)
def test_member_and_file_names_shadow_explicit_imports(
    tmp_path: Path, suffix: str, source: str
) -> None:
    if suffix == "java":
        (tmp_path / "Tools.java").write_text(
            "package lib; public class Tools { public static void act() {} }"
        )
        (tmp_path / "Caller.java").write_text(f"package app; import lib.Tools; {source}\n")
        _expect_proxies(tmp_path, "java", 1)
    else:
        (tmp_path / "Tools.kt").write_text("package lib\nobject Tools {\n fun act() {}\n}\n")
        (tmp_path / "Caller.kt").write_text(f"package app\nimport lib.Tools\n{source}\n")
        _expect_proxies(tmp_path, "kotlin", 1)


@pytest.mark.parametrize(
    "member",
    [
        "interface Tools { static void act() {} }",
        "enum Tools { ITEM; static void act() {} }",
        "static class Tools { static void act() {} }",
        "record Tools() { static void act() {} }",
    ],
)
def test_java_nested_types_hide_imports_in_their_owner_and_subclasses(
    tmp_path: Path, member: str
) -> None:
    (tmp_path / "Tools.java").write_text(
        "package lib; public class Tools { public static void act() {} }"
    )
    (tmp_path / "Parent.java").write_text(
        "package app; import lib.Tools; class Parent<T> { void own() { Tools.act(); } "
        + member
        + " }"
    )
    (tmp_path / "Caller.java").write_text(
        "package app; import lib.Tools; "
        "class Caller extends Parent<String> { void run() { Tools.act(); } } "
        "class Unrelated { void run() { Tools.act(); } }"
    )
    _expect_proxies(tmp_path, "java", 2, resolved={"Caller:Unrelated.run": "Tools:Tools.act"})


def test_java_inherited_interface_member_hides_import(tmp_path: Path) -> None:
    (tmp_path / "Tools.java").write_text(
        "package lib; public class Tools { public static void act() {} }"
    )
    (tmp_path / "Caller.java").write_text(
        "package app; import lib.Tools; "
        "interface Parent { class Tools { static void act() {} } } "
        "interface Child extends Parent {} "
        "class Caller implements Runnable, Child { public void run() { Tools.act(); } }"
    )
    _expect_proxies(tmp_path, "java", 1)


@pytest.mark.parametrize(
    ("suffix", "library", "source"),
    [
        (
            "java",
            "class Tools { static void act() {} }",
            "class Parent { private static class Tools { static void act() {} } "
            "void own() { Tools.act(); } } class Caller extends Parent { "
            "void run() { Tools.act(); } }",
        ),
        (
            "kt",
            "object Tools {\n fun act() {}\n}",
            "class Other {\n fun act() {}\n}\nopen class Parent(private val Tools: Other) {\n"
            " fun own() = Tools.act()\n}\nclass Caller(o: Other): Parent(o) {\n"
            " fun run() = Tools.act()\n}",
        ),
    ],
)
def test_private_members_only_hide_the_receiver_in_the_declaring_class(
    tmp_path: Path, suffix: str, library: str, source: str
) -> None:
    (tmp_path / f"Tools.{suffix}").write_text(library + "\n")
    (tmp_path / f"Caller.{suffix}").write_text(source + "\n")
    _expect_proxies(tmp_path, "auto", 1, resolved={"Caller:Caller.run": "Tools:Tools.act"})


@pytest.mark.parametrize(
    "parent",
    [
        "open class Parent(val Tools: Other)",
        "open class Parent(o: Other) {\n val Tools = o\n}",
    ],
)
def test_kotlin_inherited_properties_hide_imported_objects(tmp_path: Path, parent: str) -> None:
    (tmp_path / "Tools.kt").write_text("package lib\nobject Tools {\n fun act() {}\n}\n")
    (tmp_path / "Caller.kt").write_text(
        "package app\nimport lib.Tools\nclass Other {\n fun act() {}\n}\n"
        f"{parent}\nclass Caller(o: Other): Parent(o) {{\n fun run() = Tools.act()\n}}\n"
        "fun visible() = Tools.act()\n"
    )
    _expect_proxies(tmp_path, "kotlin", 1, resolved={"Caller:visible": "Tools:Tools.act"})


def test_kotlin_inherited_shadowing_uses_the_receiver_alias(tmp_path: Path) -> None:
    (tmp_path / "Tools.kt").write_text("package lib\nobject Tools {\n fun act() {}\n}\n")
    (tmp_path / "Parent.kt").write_text(
        "package base\nclass Other {\n fun act() {}\n}\n"
        "open class Parent(var H: Other)\n"
        "open class Sibling(H: Other, val Tools: Other)\n"
    )
    (tmp_path / "Caller.kt").write_text(
        "package app\nimport lib.Tools as H\nimport base.Other\nimport base.Parent as P\n"
        "class Caller(o: Other): P(o) {\n fun run() = H.act()\n}\n"
        "class Visible(o: Other): base.Sibling(o, o) {\n fun run() = H.act()\n}\n"
    )
    _expect_proxies(tmp_path, "kotlin", 1, resolved={"Caller:Visible.run": "Tools:Tools.act"})


@pytest.mark.parametrize(
    ("suffix", "library", "caller"),
    [
        (
            "java",
            "public class Tools { public static void act() {} }",
            "class Caller { void run() { Tools.act(); } }",
        ),
        ("kt", "object Tools {\n fun act() {}\n}", "fun run() = Tools.act()"),
    ],
)
@pytest.mark.parametrize(
    ("package", "imports"),
    [
        ("app", ["other.*"]),
        ("lib", ["external.Tools"]),
        ("app", ["lib.Tools", "other.Tools"]),
        ("app", ["lib.Tools"]),
    ],
)
def test_no_fallback_to_an_unrelated_or_ambiguous_type(
    tmp_path: Path, suffix: str, library: str, caller: str, package: str, imports: list[str]
) -> None:
    separator = ";\n" if suffix == "java" else "\n"
    for directory in ("lib", "other"):
        folder = tmp_path / directory
        folder.mkdir()
        declared_package = "lib" if imports == ["lib.Tools"] else directory
        (folder / f"Tools.{suffix}").write_text(f"package {declared_package}{separator}{library}\n")
    headers = separator.join(f"import {path}" for path in imports)
    (tmp_path / f"Caller.{suffix}").write_text(
        f"package {package}{separator}{headers}{separator}{caller}\n"
    )
    _expect_proxies(tmp_path, "java" if suffix == "java" else "kotlin", 1)
