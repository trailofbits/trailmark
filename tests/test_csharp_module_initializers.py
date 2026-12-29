"""C# module initialization evidence follows an eligible, attributed method."""

from dataclasses import asdict
from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import SourceLocation
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_USING = "using System.Runtime.CompilerServices;\n"
_MARKER = "ModuleInitializer"
_FULL = "System.Runtime.CompilerServices.ModuleInitializerAttribute"


def _engine(folder: Path) -> QueryEngine:
    graph = parse_directory(str(folder), language="c_sharp", strict=True)
    nodes, edges = set(graph.nodes), list(graph.edges)
    graph.entrypoints.update(detect_entrypoints(graph, str(folder)))
    evidence = dict(graph.entrypoint_evidence)
    assert detect_entrypoints(graph, str(folder)) == graph.entrypoints
    assert evidence == graph.entrypoint_evidence
    assert set(graph.nodes) == nodes and graph.edges == edges
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.entrypoint_evidence() == engine.entrypoint_evidence()
    return restored


def test_marker_tracks_the_method_and_attribute_site_across_overloads(tmp_path: Path) -> None:
    path = tmp_path / "App.cs"
    for target in ("Start", "Other", ""):
        lines = [
            f"using Clr = global::{_FULL};",
            "namespace Demo;",
            "internal class Host {",
            " [method: System.Obsolete, Clr()] internal static void Start() => Active();",
            " static void Start(string s) {}",
            " [method: System.Obsolete, Clr()] internal static void Other() => Passive();",
            " static void Active() {}",
            " static void Passive() {}",
            " static void Main() {}",
            "}",
        ]
        for i, name in ((3, "Start"), (5, "Other")):
            if name != target:
                lines[i] = lines[i].replace(", Clr()", "")
        path.write_text("\n".join(lines))
        engine = _engine(tmp_path)
        assert [tag["node_id"] for tag in engine.attack_surface()] == ["App:Demo.Host.Main"]
        for member, callee in (("Start@4_1", "Active"), ("Other", "Passive")):
            node = "App:Demo.Host." + member
            assert [u["id"] for u in engine.callees_of(node)] == ["App:Demo.Host." + callee]
            assert engine.callers_of(node) == []
        assert not engine.entrypoint_evidence("App:Demo.Host.Start@5_1")
        if not target:
            assert not engine.entrypoint_candidates()
            continue
        line, suffix = (4, "Start@4_1") if target == "Start" else (6, "Other")
        expected = EntrypointEvidence(
            "App:Demo.Host." + suffix,
            "language",
            "csharp.module_initializer",
            SourceLocation(str(path), line, line, 27, 32),
            source_id="App:Demo.Host",
            symbol=target,
            unresolved=(
                "attribute_binding",
                "project_membership",
                "conditional_compilation",
                "runtime_activation",
            ),
        )
        assert engine.entrypoint_candidates() == [
            {
                **asdict(expected),
                "id": expected.id,
                "arguments": [],
                "details": {},
                "unresolved": list(expected.unresolved),
                "reported": False,
            }
        ]


@pytest.mark.parametrize(
    ("header", "marker"),
    [
        (_USING, _MARKER),
        (_USING, "ModuleInitializerAttribute"),
        (_USING, "@ModuleInitializerAttribute"),
        ("", "System.Runtime.CompilerServices.ModuleInitializer"),
        ("", "global::" + _FULL + "()"),
        ("using Compiler = System.Runtime.CompilerServices;", "Compiler.ModuleInitializer"),
        (
            "using Compiler = System.Runtime.CompilerServices;",
            "Compiler::ModuleInitializerAttribute",
        ),
        ("using Boot = global::" + _FULL + ";", "Boot"),
    ],
)
def test_canonical_attribute_keeps_the_written_spelling(
    tmp_path: Path, header: str, marker: str
) -> None:
    (tmp_path / "App.cs").write_text(
        f"{header.rstrip()}\nclass App {{\n [{marker}] public static void Start() {{}}\n}}"
    )
    engine = _engine(tmp_path)
    [site] = engine.entrypoint_candidates("App:App.Start")
    assert site["rule"] == "csharp.module_initializer"
    assert site["source_id"] == "App:App"
    assert (
        site["location"]["start_line"],
        site["location"]["start_col"],
        site["location"]["end_col"],
    ) == (3, 2, 2 + len(marker))


def test_local_lookalike_does_not_override_explicit_global_qualification(tmp_path: Path) -> None:
    (tmp_path / "App.cs").write_text(
        _USING + "namespace App;\nclass Host {\n"
        " [ModuleInitializer] public static void Short() {}\n"
        "[global::System.Runtime.CompilerServices.ModuleInitializer] public static void Long() {}\n"
        "}\n"
    )
    for namespace in ("App", "Other"):
        (tmp_path / "Names.cs").write_text(
            f"namespace {namespace}; class ModuleInitializerAttribute : System.Attribute {{}}"
        )
        engine = _engine(tmp_path)
        expected = {"App:App.Host.Long"}
        if namespace == "Other":
            expected.add("App:App.Host.Short")
        assert {s["node_id"] for s in engine.entrypoint_candidates()} == expected


def test_global_using_cannot_leak_into_another_project(tmp_path: Path) -> None:
    for name in ("One", "Two"):
        root = tmp_path / name
        (root / "src").mkdir(parents=True)
        (root / "App.csproj").write_text("<Project/>")
        (root / "src/Host.cs").write_text(
            "namespace Demo; class Host { [Boot] internal static void Start() {} }"
        )
    for selected in ("One", "Two"):
        for name in ("One", "Two"):
            target = _FULL if name == selected else "Other.ModuleInitializerAttribute"
            (tmp_path / name / "Global.cs").write_text(
                f"global using Boot = global::{target};\n"
                "namespace Other { class ModuleInitializerAttribute : System.Attribute {} }"
            )
        engine = _engine(tmp_path)
        [site] = engine.entrypoint_candidates()
        assert site["node_id"] == f"{selected}.src.Host:Demo.Host.Start"
        assert site["source_id"] == f"{selected}.src.Host:Demo.Host"


def test_global_import_and_namespace_import_have_different_scopes(tmp_path: Path) -> None:
    (tmp_path / "App.cs").write_text(
        "namespace A { using System.Runtime.CompilerServices; class Host { "
        "[ModuleInitializer] public static void Boot() {} } }\n"
        "namespace B { class Host { [ModuleInitializer] public static void Boot() {} } }\n"
    )
    for prefix in ("", "global "):
        (tmp_path / "Imports.cs").write_text(prefix + _USING)
        engine = _engine(tmp_path)
        expected = {"App:A.Host.Boot"}
        if prefix:
            expected.add("App:B.Host.Boot")
        assert {s["node_id"] for s in engine.entrypoint_candidates()} == expected


@pytest.mark.parametrize(
    ("header", "marker"),
    [
        ("", "ModuleInitializer"),
        (_USING, "Other.ModuleInitializer"),
        (_USING, "moduleinitializer"),
        (_USING, "@ModuleInitializer"),
        (_USING, "return: ModuleInitializer"),
        (_USING, "ModuleInitializer(1)"),
        (_USING, "ModuleInitializer, ModuleInitializer"),
        ("using ModuleInitializer = Other.ModuleInitializerAttribute;", "ModuleInitializer"),
        ("using C = Other;", "C.ModuleInitializerAttribute"),
        ("using Other;", "ModuleInitializer"),
    ],
)
def test_unrelated_or_malformed_attributes_do_not_initialize(
    tmp_path: Path, header: str, marker: str
) -> None:
    (tmp_path / "App.cs").write_text(
        header
        + "namespace Other { class ModuleInitializerAttribute : System.Attribute {} }\n"
        + f"class Host {{ [{marker}] public static void Start() {{}} }}\n"
        "// [ModuleInitializer] public static void Hidden() {}\n"
    )
    assert not _engine(tmp_path).entrypoint_evidence()


def test_multiple_initializers_and_existing_main_keep_distinct_evidence(tmp_path: Path) -> None:
    (tmp_path / "App.cs").write_text(
        _USING + "interface I { [ModuleInitializer] static void Run() {} }\n"
        "internal class Outer { internal struct Inner {\n"
        " [ModuleInitializer] public static void Boot() {}\n"
        "} [ModuleInitializer] protected internal static void Load() {} }\n"
        "class Program { [ModuleInitializer] public static void Main() {} }\n"
    )
    engine = _engine(tmp_path)
    assert {s["node_id"] for s in engine.entrypoint_candidates()} == {
        "App:I.Run",
        "App:Outer.Inner.Boot",
        "App:Outer.Load",
    }
    assert [(s["node_id"], s["kind"]) for s in engine.attack_surface()] == [
        ("App:Program.Main", "user_input")
    ]
    assert {s["rule"] for s in engine.entrypoint_evidence("App:Program.Main")} == {
        "main_name",
        "csharp.module_initializer",
    }


@pytest.mark.parametrize(
    "source",
    [
        "class C { # public void Boot() {} }",
        "class C { # public static int Boot() => 1; }",
        "class C { # public static void Boot(int x = 0) {} }",
        "class C { # public static void Boot<T>() {} }",
        "class C<T> { public class D { # public static void Boot() {} } }",
        "class C { # static void Boot() {} }",
        "struct C { # static void Boot() {} }",
        "class C { # private static void Boot() {} }",
        "class C { # protected static void Boot() {} }",
        "class C { # private protected static void Boot() {} }",
        "class C { class D { # public static void Boot() {} } }",
        "interface I { # static virtual void Boot() {} }",
        "interface I { # static abstract void Boot(); }",
        "class C { public static void Parent() { # static void Boot() {} } }",
        "class C { # static C() {} }",
        "class C { # public static int Value => 3; }",
    ],
)
def test_marker_requires_an_eligible_method_and_owner(tmp_path: Path, source: str) -> None:
    (tmp_path / "App.cs").write_text(_USING + source.replace("#", "[ModuleInitializer]"))
    assert not _engine(tmp_path).entrypoint_evidence()


def test_relative_system_namespace_does_not_capture_a_global_using(tmp_path: Path) -> None:
    (tmp_path / "App.cs").write_text(
        "namespace Local.System.Runtime.CompilerServices {\n"
        " public class ModuleInitializerAttribute : global::System.Attribute {}\n"
        "}\nnamespace Local {\n"
        " using System.Runtime.CompilerServices;\n"
        " using Relative = System.Runtime.CompilerServices.ModuleInitializerAttribute;\n"
        " using Root = global::System.Runtime.CompilerServices.ModuleInitializerAttribute;\n"
        " internal class Host {\n"
        "  [ModuleInitializer] public static void Fake() {}\n"
        "  [Relative] public static void AlsoFake() {}\n"
        "  [System.Runtime.CompilerServices.ModuleInitializer] public static void Relative() {}\n"
        "  [Root] public static void Actual() {}\n"
        " }\n}\n"
    )
    [site] = _engine(tmp_path).entrypoint_candidates()
    assert site["node_id"] == "App:Local.Host.Actual"


def test_nested_type_can_shadow_an_alias_but_not_an_alias_qualifier(tmp_path: Path) -> None:
    (tmp_path / "App.cs").write_text(
        "using Compiler = System.Runtime.CompilerServices;\n"
        "using Boot = System.Runtime.CompilerServices.ModuleInitializerAttribute;\n"
        "class Outer {\n"
        " class Boot : System.Attribute {}\n"
        " class Compiler { public class ModuleInitializerAttribute : System.Attribute {} }\n"
        " public class Host {\n"
        "  [Boot] public static void Nested() {}\n"
        "  [Compiler.ModuleInitializer] public static void AlsoNested() {}\n"
        "  [Compiler::ModuleInitializer] public static void Actual() {}\n"
        " }\n}\n"
    )
    [site] = _engine(tmp_path).entrypoint_candidates()
    assert site["node_id"] == "App:Outer.Host.Actual"


def test_inherited_attribute_is_distinct_from_compiler_attribute(tmp_path: Path) -> None:
    path = tmp_path / "App.cs"
    for base in (" : Parent", ""):
        path.write_text(
            _USING
            + "class Parent { protected class ModuleInitializerAttribute : System.Attribute {} }\n"
            f"class Host{base} {{ [ModuleInitializer] public static void Boot() {{}} }}\n"
        )
        assert [s["node_id"] for s in _engine(tmp_path).entrypoint_candidates()] == (
            [] if base else ["App:Host.Boot"]
        )


def test_conditional_method_retains_activation_uncertainty(tmp_path: Path) -> None:
    path = tmp_path / "App.cs"
    for symbol in ("RELEASE", "OTHER"):
        path.write_text(
            f"#define {symbol}\n"
            + _USING
            + 'class Host { [System.Diagnostics.Conditional("RELEASE"), ModuleInitializer]'
            " public static void Start() {} }"
        )
        engine = _engine(tmp_path)
        [site] = engine.entrypoint_candidates()
        assert site["node_id"] == "App:Host.Start"
        assert "conditional_compilation" in site["unresolved"]
        assert not engine.attack_surface()
