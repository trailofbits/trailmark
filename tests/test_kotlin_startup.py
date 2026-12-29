"""Kotlin/JVM source launchers, independent of Java's instance launch rules."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _source(root: Path, text: str) -> QueryEngine:
    (root / "app.kt").write_text(text + "\n")
    engine = QueryEngine.from_directory(str(root), "kotlin", strict=True)
    return QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)


@pytest.mark.parametrize(
    ("original", "changed", "owner"),
    [
        ("fun main()", "class Tool { fun main()", "app:Tool.main"),
        ("fun main(args: Array<String>)", "fun main(args: Int)", "app:main"),
    ],
)
def test_launcher_changes_keep_the_declaration_and_call(
    tmp_path: Path, original: str, changed: str, owner: str
) -> None:
    (tmp_path / "steady.kt").write_text("package steady\nfun main() {}\n")
    body = " { ping() }"
    before = _source(tmp_path, "fun ping() {}\n" + original + body)
    after = _source(
        tmp_path, "fun ping() {}\n" + changed + body + (" }" if changed.startswith("class") else "")
    )
    assert {r["node_id"] for r in before.attack_surface()} == {"app:main", "steady:main"}
    (evidence,) = before.entrypoint_evidence("app:main")
    assert (evidence["rule"], evidence["basis"]) == ("main_name", "heuristic")
    assert evidence["location"]["start_line"] == 2
    assert evidence["location"]["start_col"] == 0
    assert before.entrypoint_paths_to("ping") == [["app:main", "app:ping"]]
    assert [r["node_id"] for r in after.attack_surface()] == ["steady:main"]
    assert [r["id"] for r in after.callers_of("ping")] == [owner]
    assert after.entrypoint_paths_to("ping") == []
    assert after.entrypoint_evidence(owner) == []


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("private fun main() {}", "app:main"),
        ("suspend fun main() {}", "app:main"),
        ("suspend fun main(args: Array<String>) {}", "app:main"),
        ("fun main(args: kotlin.Array<out kotlin.String?>?) {}", "app:main"),
        ("fun main(vararg args: String) {}", "app:main"),
        ("fun Array<String>.main() {}", "app:main"),
        ("suspend fun Array<String>.main() {}", "app:main"),
        ("typealias Args = Array<String>\nfun main(args: Args) {}", "app:main"),
        ("fun <T : String> main(args: Array<T>) {}", "app:main"),
        ("fun main() = println(7)", "app:main"),
        ('@JvmName("main") fun main(args: Array<String>) {}', "app:main"),
        (
            "@JvmOverloads fun main(initial: Int = 0, args: Array<String>, n: Int = 0) {}",
            "app:main",
        ),
        (
            'object Tool { @JvmName("main") @JvmStatic internal fun main(args: Array<String>) {} }',
            "app:Tool.main",
        ),
        ("class String\nfun main(args: Array<kotlin.String>) {}", "app:main"),
        ("object Tool { @JvmStatic fun main(args: Array<String>) {} }", "app:Tool.main"),
        (
            "class Tool { private companion object { "
            "@JvmStatic fun main(args: Array<String>) {} } }",
            "app:Tool.Companion.main",
        ),
        (
            "import kotlin.jvm.JvmStatic as Static\n"
            "class Tool { companion object { @Static fun main(vararg args: String) {} } }",
            "app:Tool.Companion.main",
        ),
    ],
)
def test_kotlin_jvm_launchers(tmp_path: Path, source: str, target: str) -> None:
    engine = _source(tmp_path, source)
    (entry,) = engine.attack_surface()
    assert (entry["node_id"], entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        target,
        "user_input",
        "trusted_internal",
        "low",
    )


@pytest.mark.parametrize(
    "source",
    [
        "fun main(args: Array<Int>) {}",
        "fun main(args: Array<in String>) {}",
        "fun main(args: Array<String>, extra: Int) {}",
        "class String\nfun main(args: Array<String>) {}",
        "typealias Args = Array<String>\nclass String\nfun main(args: Args) {}",
        "fun <String> main(args: Array<String>) {}",
        "fun main() = 7",
        "fun main(args: Array<String>, extra: Int = 7) {}",
        "private fun main(args: Array<String>) {}",
        "fun main(): Int = 7",
        "fun <T> main() {}",
        "fun Int.main() {}",
        "fun start() { fun main() {} }",
        "object Tool { fun main(args: Array<String>) {} }",
        "object Tool { @JvmStatic fun main() {} }",
        "private object Tool { @JvmStatic fun main(args: Array<String>) {} }",
        "private class Tool { companion object { @JvmStatic fun main(args: Array<String>) {} } }",
        "class Tool { companion object { fun main(args: Array<String>) {} } }",
        "annotation class JvmStatic\nobject Tool { @JvmStatic fun main(args: Array<String>) {} }",
        '@JvmName("other") fun main(args: Array<String>) {}',
        '@Deprecated("main") @JvmName("other") fun main(args: Array<String>) {}',
    ],
)
def test_nonlaunchers_remain_inspectable(tmp_path: Path, source: str) -> None:
    file = tmp_path / "app.kt"
    file.write_text(source + "\n")
    graph = parse_file(str(file), "kotlin", strict=True)
    assert any(unit.name == "main" for unit in graph.nodes.values())
    assert not detect_entrypoints(graph, str(tmp_path))
    assert not graph.entrypoint_evidence


@pytest.mark.parametrize("array_first", [True, False])
@pytest.mark.parametrize("modifier", ["", "suspend "])
def test_array_main_owns_startup_in_either_order(
    tmp_path: Path, array_first: bool, modifier: str
) -> None:
    signatures = [
        modifier + "fun main(args: Array<String>) { direct() }",
        "fun main() { bridge() }",
    ]
    if not array_first:
        signatures.reverse()
    engine = _source(tmp_path, "\n".join(signatures + ["fun direct() {}", "fun bridge() {}"]))
    launcher, sibling = ("app:main@1_0", "app:main@2_0")
    if not array_first:
        launcher, sibling = sibling, launcher
    assert [r["node_id"] for r in engine.attack_surface()] == [launcher]
    assert [r["id"] for r in engine.callers_of("direct")] == [launcher]
    assert [r["id"] for r in engine.callers_of("bridge")] == [sibling]


def test_script_declarations_are_not_automatically_called(tmp_path: Path) -> None:
    file = tmp_path / "app.kts"
    file.write_text('fun main() {}\nprintln("script")\n')
    graph = parse_file(str(file), "kotlin", strict=True)
    assert "app:main" in graph.nodes
    assert not detect_entrypoints(graph, str(tmp_path))
