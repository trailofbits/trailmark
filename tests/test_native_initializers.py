"""Native startup markers are source evidence, independent of tags or execution."""

from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark.analysis.entrypoint_candidates import discover_entrypoint_candidates
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import CodeGraph
from trailmark.parse import parse_directory
from trailmark.parsers._evidence import collect_source_evidence
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def test_native_marker_requires_the_original_source_bytes() -> None:
    # A recovery tree can contain a marker that is absent in the original file.
    source = b"__attribute__((constructor)) static void boot(void) {}"
    root = Parser(get_language("c")).parse(source).root_node
    assert not root.has_error
    for original in (None, source.replace(b"constructor", b"other_token"), source):
        graph = CodeGraph(language="c", root_path="App.c")
        collect_source_evidence(root, "App.c", graph, source=original)
        markers = graph._parse_state.native_initializers
        if original == source:
            ((marker,),) = markers.values()
            assert (marker.name, marker.attribute) == ("boot", "constructor")
        else:
            assert not markers


@pytest.mark.parametrize("language", ["c", "cpp"])
def test_constructor_belongs_to_one_body_and_changes_only_evidence(
    tmp_path: Path, language: str
) -> None:
    path = tmp_path / f"App.{language}"
    source = """static void touch(void) {}
static void other(void) {} __attribute__((constructor)) static void boot(void) {touch();}
int main(void) {return 0;}
"""
    path.write_text(source.replace("constructor", "destructor"))
    before = QueryEngine.from_directory(str(tmp_path), language)
    assert not before.entrypoint_candidates()
    path.write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language)
    assert not engine.parse_diagnostics()
    (fact,) = engine.entrypoint_candidates()
    owner = rf"App\.{language}:boot"
    assert fact["node_id"] == owner
    assert fact["basis"] == "declaration"
    assert fact["rule"] == f"{language}.constructor"
    assert fact["symbol"] == "boot"
    assert fact["binding"] == "resolved"
    assert fact["details"] == {"attribute": "constructor"}
    assert fact["unresolved"] == ["runtime_activation"]
    column = source.splitlines()[1].index("constructor")
    assert fact["location"] == {
        "file_path": str(path),
        "start_line": 2,
        "end_line": 2,
        "start_col": column,
        "end_col": column + len("constructor"),
    }
    assert engine.entrypoint_candidates(owner) == [fact]
    assert not engine.entrypoint_evidence("other")
    assert not engine.paths_between("main", owner)
    assert [item["id"] for item in engine.callers_of("touch")] == [owner]
    assert engine.attack_surface() == before.attack_surface()
    assert [entry["node_id"] for entry in engine.attack_surface()] == [rf"App\.{language}:main"]
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.entrypoint_candidates() == [fact]
    diff = restored.diff_against(before)
    assert len(diff["entrypoint_evidence"]["added"]) == 1
    assert not diff["entrypoint_evidence"]["removed"]
    assert not diff["summary_delta"]
    assert not diff["edges"]["added"] and not diff["edges"]["removed"]


@pytest.mark.parametrize("language", ["c", "cpp"])
def test_attribute_syntax_and_position_matter(tmp_path: Path, language: str) -> None:
    (tmp_path / f"App.{language}").write_text("""
static __attribute__((used, __constructor__(202))) void early(void) {}
static void late(void) __attribute__((constructor)) {}
[[gnu::constructor]] static void start(void) {}
[[__gnu__::__constructor__]] static void init(void) {}
static void named [[gnu::constructor]] (void) {}
static void [[gnu::constructor]] on_type(void) {}
static void ignored(void) [[gnu::constructor]] {}
[[clang::constructor]] static void vendor(void) {}
[[constructor]] static void unknown(void) {}
__attribute__((constructor(123, 456))) static void invalid(void) {}
__attribute__((constructor("text"))) static void wrong_type(void) {}
static void constructor(void) {}
__attribute__((annotate("constructor"))) static void annotation(void) {}
static void body(void) { /* __attribute__((constructor)) */ }
#define HOOK __attribute__((constructor))
#define constructor destructor
__attribute__((constructor)) static void shadowed(void) {}
#undef constructor
__attribute__((constructor)) static void restored(int argc, char **argv, char **envp) {}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language)
    assert not engine.parse_diagnostics()
    facts = engine.entrypoint_candidates()
    assert [(f["symbol"], f["details"]["attribute"]) for f in facts] == [
        ("early", "__constructor__(202)"),
        ("late", "constructor"),
        ("start", "gnu::constructor"),
        ("init", "__gnu__::__constructor__"),
        ("named", "gnu::constructor"),
        ("restored", "constructor"),
    ]
    assert not engine.attack_surface()


@pytest.mark.parametrize("language", ["c", "cpp"])
def test_prior_prototype_uses_same_file_and_only_its_own_guard(
    tmp_path: Path, language: str
) -> None:
    path = tmp_path / f"App.{language}"
    path.write_text("""static void boot(void) __attribute__((constructor));
static void boot(void) {}
#if ENABLED
__attribute__((constructor)) static void conditional(void) {}
#endif
static void unrelated(void) {}
""")
    (tmp_path / f"Other.{language}").write_text("static void boot(void) {}")
    engine = QueryEngine.from_directory(str(tmp_path), language)
    assert not engine.parse_diagnostics()
    boot, conditional = engine.entrypoint_candidates()
    assert (boot["node_id"], boot["location"]["start_line"]) == (rf"App\.{language}:boot", 1)
    assert boot["unresolved"] == ["runtime_activation"]
    assert (conditional["node_id"], conditional["location"]["start_line"]) == (
        rf"App\.{language}:conditional",
        4,
    )
    assert conditional["unresolved"] == ["runtime_activation", "build_configuration"]
    policy = SourcePolicy((SourceRoot(str(tmp_path), "app"),), exclude=(path.name,))
    excluded = QueryEngine.from_directory(str(tmp_path), language, source_policy=policy)
    assert not excluded.entrypoint_candidates()


@pytest.mark.parametrize("language, suffix", [("c", "h"), ("cpp", "hpp")])
def test_header_and_repeated_markers_are_distinct(
    tmp_path: Path, language: str, suffix: str
) -> None:
    (
        tmp_path / f"Startup.{suffix}"
    ).write_text("""static void started(void) __attribute__((constructor));
__attribute__((constructor)) static void started(void) {}
static void plain(void) {}
static void plain(void) __attribute__((constructor));
static void external(void) __attribute__((constructor));
""")
    (tmp_path / f"Main.{language}").write_text("static void external(void) {}")
    engine = QueryEngine.from_directory(str(tmp_path), language)
    assert not engine.parse_diagnostics()
    facts = engine.entrypoint_candidates()
    assert len(facts) == 2
    assert {f["location"]["start_line"] for f in facts} == {1, 2}
    assert {f["node_id"] for f in facts} == {rf"Startup\.{suffix}:started"}
    assert all(f["unresolved"] == ["runtime_activation", "build_configuration"] for f in facts)


def test_cpp_prototype_keeps_namespace_and_overload(tmp_path: Path) -> None:
    (tmp_path / "Init.cc").write_text("""namespace N {
static void boot() __attribute__((constructor));
static void boot(int) {}
static void boot() {}
}
namespace M { static void boot() {} }
template<typename T> __attribute__((constructor)) void unused() {}
extern "C" __attribute__((constructor)) void exported() {}
""")
    engine = QueryEngine.from_directory(str(tmp_path), "cpp")
    assert not engine.parse_diagnostics()
    (candidate,) = engine.entrypoint_candidates()
    assert candidate["node_id"] == r"Init\.cc:N.boot@4_0"
    assert candidate["location"]["start_line"] == 2
    assert {fact["rule"] for fact in engine.entrypoint_evidence("exported")} == {
        "source_pattern",
        "cpp.constructor",
    }
    assert [entry["node_id"] for entry in engine.attack_surface()] == [r"Init\.cc:exported"]


def test_explicit_cpp_static_member_and_namespace_attribute(tmp_path: Path) -> None:
    (tmp_path / "Init.cxx").write_text("""struct Ready {
    static void __attribute__((constructor)) start() {}
    void __attribute__((constructor)) ordinary() {}
};
[[using gnu: used, constructor]] static void prepare() {}
""")
    engine = QueryEngine.from_directory(str(tmp_path), "cpp")
    assert not engine.parse_diagnostics()
    assert [(f["node_id"], f["details"]["attribute"]) for f in engine.entrypoint_candidates()] == [
        (r"Init\.cxx:Ready.start", "constructor"),
        (r"Init\.cxx:prepare", "constructor"),
    ]
    assert not engine.attack_surface()


@pytest.mark.parametrize("suffix", ["m", "mm"])
def test_load_requires_implemented_class_selector(tmp_path: Path, suffix: str) -> None:
    path = tmp_path / f"App.{suffix}"
    source = """__attribute__((objc_root_class)) @interface Demo @end
static void touch(void) {}
@implementation Demo
+ (void)load { touch(); }
- (void)load {}
+ (void)initialize {}
+ (void)load:(id)value {}
@end
@interface Declared
+ (void)load;
@end
int main(void) {return 0;}
"""
    path.write_text(source.replace("load { touch", "helper { touch"))
    before = QueryEngine.from_directory(str(tmp_path), "objc")
    assert not before.entrypoint_candidates()
    path.write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), "objc")
    assert not engine.parse_diagnostics()
    (fact,) = engine.entrypoint_candidates()
    owner = rf"App\.{suffix}:Demo.+load"
    assert fact["node_id"] == owner
    assert fact["basis"] == "language"
    assert fact["rule"] == "objc.load"
    assert fact["symbol"] == "+load"
    assert fact["details"] == {}
    assert fact["unresolved"] == ["runtime_activation"]
    assert fact["location"] == {
        "file_path": str(path),
        "start_line": 4,
        "end_line": 4,
        "start_col": 8,
        "end_col": 12,
    }
    assert [item["id"] for item in engine.callers_of("touch")] == [owner]
    assert not engine.paths_between("main", owner)
    assert engine.attack_surface() == before.attack_surface()
    assert [entry["node_id"] for entry in engine.attack_surface()] == [rf"App\.{suffix}:main"]


def test_load_preserves_unique_category_and_rejects_merged_implementations(tmp_path: Path) -> None:
    (tmp_path / "Demo.m").write_text("""__attribute__((objc_root_class)) @interface Demo @end
@implementation Demo
@end
@implementation Demo (Extra)
#if ENABLED
+ (void)load {}
#endif
@end
""")
    (tmp_path / "Merged.m").write_text("""__attribute__((objc_root_class)) @interface M @end
@implementation M
+ (void)load {}
@end
@implementation M (Extra)
+ (void)load {}
@end
""")
    engine = QueryEngine.from_directory(str(tmp_path), "objc")
    assert not engine.parse_diagnostics()
    (fact,) = engine.entrypoint_candidates()
    assert fact["node_id"] == r"Demo\.m:Demo.+load"
    assert fact["location"]["start_line"] == 6
    assert fact["details"] == {"category": "Extra"}
    assert fact["unresolved"] == ["runtime_activation", "build_configuration"]


def test_preprocessor_can_hide_load_but_a_later_undef_restores_it(tmp_path: Path) -> None:
    (tmp_path / "Hooks.m").write_text("""#define load helper
@implementation Hidden
+ (void)load {}
@end
#undef load
@implementation Active
+ (void)load {}
@end
""")
    engine = QueryEngine.from_directory(str(tmp_path), "objc")
    assert not engine.parse_diagnostics()
    (fact,) = engine.entrypoint_candidates()
    assert fact["node_id"] == r"Hooks\.m:Active.+load"
    assert fact["location"]["start_line"] == 7


def test_discovery_preserves_selected_owner_and_is_idempotent(tmp_path: Path) -> None:
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        marker = "__attribute__((constructor))" if name == "one" else ""
        (root / "App.c").write_text(f"{marker} static void boot(void) {{}}")
    policy = SourcePolicy(tuple(SourceRoot(str(tmp_path / name), name) for name in ("one", "two")))
    graph = parse_directory(str(tmp_path), "c", source_policy=policy)
    assert not graph.entrypoint_evidence
    assert not detect_entrypoints(graph, str(tmp_path))
    (fact,) = graph.entrypoint_evidence.values()
    assert fact.node_id == r"one::App\.c:boot"
    discover_entrypoint_candidates(graph)
    assert list(graph.entrypoint_evidence.values()) == [fact]
    fresh = parse_directory(str(tmp_path), "c", source_policy=policy)
    discover_entrypoint_candidates(fresh)
    assert fresh.entrypoint_evidence == graph.entrypoint_evidence
    disabled = QueryEngine.from_directory(str(tmp_path), "c", detect_entrypoints_=False)
    assert not disabled.entrypoint_evidence()
