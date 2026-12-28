"""Language-level Java launcher candidates, independent of source order."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import Parameter, TypeRef
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _launchers(root: Path, source: str) -> set[str]:
    (root / "App.java").write_text(source)
    engine = QueryEngine.from_directory(str(root), "auto", strict=True)
    return {e["node_id"] for e in engine.attack_surface()}


def test_java_launch_signatures(tmp_path: Path) -> None:
    assert _launchers(
        tmp_path,
        """
class App { void main() {} }
class Classic { public static void main(String[] args) {} }
class Also { protected static void main(java.lang.String args[]) throws Exception {} }
class Instance { public void main(final String... args) {} }
class Hidden { private static void main(String[] args) {} }
class Wrong { public static int main() { return 1; } }
class Invalid { public static void main(int n) {} }
class Scalar { static void main(String s) {} }
class Grid { static void main(String[][] a) {} }
class Mixed { static void main(String[] a[]) {} }
class Many { static void main(String[] first, String... more) {} }
class Annotated { static void main(java.lang.@A String[] args) {} }
class Comment { static void main(java./* note */lang.String... args) {} }
class main { public main() {} }
@java.lang.annotation.Target(java.lang.annotation.ElementType.TYPE_USE) @interface A {}
""",
    ) == {
        "App:App.main",
        "App:Classic.main",
        "App:Also.main",
        "App:Instance.main",
        "App:Annotated.main",
        "App:Comment.main",
    }


@pytest.mark.parametrize("array_first", [False, True])
def test_java_prefers_array_on_the_same_owner(tmp_path: Path, array_first: bool) -> None:
    zero = "    void main() { zero(); }"
    array = "    public static void main(String... args) { array(); }"
    methods = [array, zero] if array_first else [zero, array]
    target = tmp_path / "Start.java"
    target.write_text(
        "class Start {\n" + "\n".join(methods) + "\n"
        "    void zero() {} static void array() {}\n"
        "}\nclass Other { void main() {} private static void main(String[] args) {} }\n"
    )
    graph = parse_file(str(target), strict=True)
    array_id, zero_id = (
        f"Start:Start.main@{line}_4" for line in ((2, 3) if array_first else (3, 2))
    )
    tags = detect_entrypoints(graph, str(tmp_path))
    assert set(tags) == {array_id, "Start:Other.main@6_14"}
    assert graph.nodes[zero_id].parameters == ()
    assert graph.nodes[array_id].parameters == (Parameter("args", TypeRef("String[]")),)
    engine = QueryEngine.from_graph(graph)
    assert [u["id"] for u in engine.callers_of("Start.array")] == [array_id]
    assert [u["id"] for u in engine.callers_of("Start.zero")] == [zero_id]


def test_java_resolves_string_in_the_declaring_scope(tmp_path: Path) -> None:
    source = """
package demo;
class App { static void main(String[] args) {} }
class Local { class String {} public static void main(String... args) {} }
class Parent { static class String {} }
class Child extends Parent { static void main(String[] args) {} }
class Qualified { static void main(java.lang.String[] args) {} }
class Generic<String> { void main(String[] args) {} }
class Method { <String> void main(String... args) {} }
"""
    assert _launchers(tmp_path, source) == {"App:App.main", "App:Qualified.main"}
    (tmp_path / "String.java").write_text("package demo; class String {}")
    assert _launchers(tmp_path, source) == {"App:Qualified.main"}
    assert _launchers(
        tmp_path, source.replace("package demo;", "package demo; import java.lang.String;")
    ) == {"App:App.main", "App:Qualified.main"}
    (tmp_path / "String.java").write_text("package other; public class String {}")
    assert _launchers(
        tmp_path, source.replace("package demo;", "package demo; import other.String;")
    ) == {"App:Qualified.main"}


def test_java_rejects_incomplete_and_non_launcher_declarations(tmp_path: Path) -> None:
    assert _launchers(
        tmp_path,
        "class Foreign { static void main(String<Foo>... args) {} }"
        "abstract class Base { public abstract void main(); }"
        "class Concrete extends Base { public void main() {} }",
    ) == {"App:Concrete.main"}
    source = tmp_path / "App.java"
    source.write_text("class Bad { void main(int) {} }")
    graph = parse_file(str(source))
    assert graph.parse_diagnostics
    assert graph.nodes["App:Bad.main"].parameters == ()
    assert not detect_entrypoints(graph, str(tmp_path))
    source.write_text("class App { static void main() {} }")
    graph = parse_file(str(source), strict=True)
    source.write_text("class App {}")
    assert not detect_entrypoints(graph, str(tmp_path))


def test_java_native_array_main_takes_precedence_over_source_body(tmp_path: Path) -> None:
    source = (
        "class App {\n public static native void main(String[] args);\n"
        " public static void main() {}\n}"
    )
    (tmp_path / "App.java").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), "java", strict=True)
    (entry,) = engine.attack_surface()
    assert entry["node_id"] == "App:App.main@2_1"
    (evidence,) = engine.entrypoint_evidence(entry["node_id"])
    assert "native_implementation" in evidence["unresolved"]
    # Without native or a body the declaration is incomplete, even if it parses.
    assert _launchers(tmp_path, source.replace("native ", "")) == {"App:App.main@3_1"}


def test_java_startup_evidence_reports_runtime_dependencies(tmp_path: Path) -> None:
    (tmp_path / "App.java").write_text(
        "class App { void main() {} }class Classic { public static void main(String[] args) {} }"
    )
    engine = QueryEngine.from_directory(str(tmp_path), "java", strict=True)
    assert {
        (e["node_id"], e["rule"]): set(e["unresolved"]) for e in engine.entrypoint_evidence()
    } == {
        ("App:App.main", "java.main"): {
            "launcher_version",
            "classpath",
            "instance_construction",
            "runtime_activation",
        },
        ("App:Classic.main", "java.main"): {"classpath", "runtime_activation"},
    }


def test_java_inherited_array_and_constructor_precedence(tmp_path: Path) -> None:
    assert _launchers(
        tmp_path,
        """
class Parent<T> { public static void main(String[] args) {} }
class Child extends Parent<String> { void main() {} }
class NoCtor { NoCtor(int n) {} void main() {} }
class Secret { private Secret() {} void main(String... args) {} static void main() {} }
class Open { protected Open() {} void main() {} }
class Outer { class Inner { void main() {} } static class Nested { void main() {} } }
class Owner {
    private static class Hidden { void main() {} }
    private static class Visible { public Visible() {} void main() {} }
}
abstract class Base { public void main() {} }
class Concrete extends Base {}
interface Task { default void main(String... args) {} }
interface More extends Task {}
interface First {}
class Implementation implements First, More { void main() {} }
interface Utility { static void main(String[] args) {} }
class Uses implements Utility { void main() {} }
""",
    ) == {
        "App:Parent.main",
        "App:Open.main",
        "App:Outer.Nested.main",
        "App:Owner.Visible.main",
        "App:Base.main",
        "App:Task.main",
        "App:Utility.main",
        "App:Uses.main",
    }


@pytest.mark.parametrize("interface_first", [False, True])
def test_java_inherits_concrete_class_method_before_default(
    tmp_path: Path, interface_first: bool
) -> None:
    interface = "interface I { default void main() {} }"
    base = "abstract class Base { public void main() {} }"
    source = (interface + base if interface_first else base + interface) + (
        "abstract class Parent extends Base {} class Child extends Parent implements I {}"
    )
    assert _launchers(tmp_path, source) == {"App:Base.main"}


@pytest.mark.parametrize("base_first", [False, True])
def test_java_prefers_more_specific_interface_default(tmp_path: Path, base_first: bool) -> None:
    base = "interface Base { default void main() {} }"
    child = "interface Child extends Base { default void main() {} }"
    source = (base + child if base_first else child + base) + "class Tool implements Base, Child {}"
    assert _launchers(tmp_path, source) == {"App:Child.main"}


def test_java_uses_the_lexical_base_and_ignores_unrelated_classes(tmp_path: Path) -> None:
    (tmp_path / "other.py").write_text("class Parent: pass\nclass String: pass\n")
    source = """
package demo;
class Outer {
    static class Parent { public static void main(String[] args) {} }
    static class Child extends Parent { void main() {} }
}
class Child extends Parent { void main() {} }
"""
    (tmp_path / "Parent.java").write_text(
        "package other; public class Parent { public static void main(String[] args) {} }"
    )
    assert _launchers(tmp_path, source) == {
        "App:Outer.Parent.main",
        "App:Child.main",
        "Parent:Parent.main",
    }


@pytest.mark.parametrize("imported", ["Base", "*"])
def test_java_keeps_inherited_launchers_in_the_declaring_package(
    tmp_path: Path, imported: str
) -> None:
    (tmp_path / "Base.java").write_text(
        "package base; public class Base { public static void main(String[] args) {} }"
    )
    (tmp_path / "Hidden.java").write_text(
        "package base; public class Hidden { static void main(String[] args) {} }"
    )
    assert _launchers(
        tmp_path,
        f"package example; import base.{imported};\n"
        """
class Child extends Base { void main() {} }
class Qualified extends base.Base { void main() {} }
class Other extends base.Hidden { void main() {} }
""",
    ) == {"Base:Base.main", "Hidden:Hidden.main", "App:Other.main"}


def test_java_partial_classpath_does_not_block_independent_startup(tmp_path: Path) -> None:
    for package in ("first", "second"):
        (tmp_path / package).mkdir()
        (tmp_path / package / "Base.java").write_text(
            f"package {package}; "
            + "public class Base { public static void main(String[] args) {} }"
        )
    assert _launchers(
        tmp_path,
        """
package app;
import first.*;
import second.*;
class Tool extends Base { void main() {} }
class Broken extends Loop {}
class Loop extends Broken {}
class Child extends first.Base { void main() {} }
""",
    ) == {"App:Tool.main", "first.Base:Base.main", "second.Base:Base.main"}


def test_java_inherits_only_visible_string_types(tmp_path: Path) -> None:
    base = tmp_path / "Base.java"
    source = "package app; class App extends base.Base { static void main(String[] args) {} }"
    for visibility in ("public", "protected", "", "private"):
        base.write_text(
            f"package base; public class Base {{ {visibility} static class String {{}} }}"
        )
        expected = set() if visibility in {"public", "protected"} else {"App:App.main"}
        assert _launchers(tmp_path, source) == expected


def test_compact_java_main_and_other_languages(tmp_path: Path) -> None:
    (tmp_path / "tool.py").write_text("def main(value): return value\n")
    # A partial Go package can have a contains edge with no known receiver.
    (tmp_path / "server.go").write_text("package tool\nfunc (s Server) Start() {}\n")
    assert _launchers(tmp_path, "void main() {}") == {"App:main", "tool:main"}
    assert _launchers(tmp_path, "void main(int n) {}") == {"tool:main"}
    # A method called String does not introduce a type.
    assert _launchers(tmp_path, "void String() {} void main(String[] args) {}") == {
        "App:main",
        "tool:main",
    }
