"""Brace-changing alternatives retain physical calls and syntactic ownership."""

import json
import pickle
from pathlib import Path

import pytest
from tree_sitter import Parser, Tree
from tree_sitter_language_pack import get_language

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.parsers import _c_conditional_recovery as recovery
from trailmark.parsers._c_conditional_profiles import SourceProfile, condition
from trailmark.parsers.c._conditional import conditional_views
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast
_LANGUAGES = (("cpp", "cpp"), ("objc", "m"))
_REPRO = """void a() {}
void b() {}
void Setup(int x) {
#ifdef FLAG
 if (x) {
  a();
#else
 if (!x) {
  b();
#endif
  a();
 }
 b();
}
void After() { a(); }
"""


def _write(tmp_path: Path, language: str, source: str) -> Path:
    path = tmp_path / ("app." + dict(_LANGUAGES)[language])
    path.write_text(source)
    return path


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_issue_224_keeps_both_arms_and_the_independent_after_function(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = _write(tmp_path, language, _REPRO)
    graph = parse_file(str(path), language)
    setup = graph.nodes["app:Setup"]
    assert (setup.location.start_line, setup.location.end_line) == (3, 14)
    assert {key for key, value in setup.attributes if value is True} >= {
        "conditional_source",
        "parse_incomplete",
        "syntax_recovered",
    }
    calls = [
        edge for edge in graph.edges if edge.kind == EdgeKind.CALLS and edge.source_id == setup.id
    ]
    assert {
        (edge.target_id, edge.location.start_line if edge.location else None) for edge in calls
    } == {("app:a", 6), ("app:b", 9), ("app:a", 11), ("app:b", 13)}
    assert len(calls) == 4
    assert all(edge.confidence == EdgeConfidence.UNCERTAIN for edge in calls)
    profiles = {
        edge.location.start_line: json.loads(str(dict(edge.attributes)["conditional_profiles"]))
        for edge in calls
        if edge.location
    }
    assert profiles[6] == ["defined(FLAG)=true"]
    assert profiles[9] == ["defined(FLAG)=false"]
    assert profiles[11] == ["defined(FLAG)=false", "defined(FLAG)=true"]
    after = [
        edge
        for edge in graph.edges
        if edge.source_id == "app:After" and edge.kind == EdgeKind.CALLS
    ]
    assert len(after) == 1 and after[0].confidence == EdgeConfidence.CERTAIN
    assert {item.kind for item in graph.parse_diagnostics} >= {"syntax_error", "syntax_recovery"}
    assert all("source_parse_errors" in site.gaps for site in graph.call_sites.values())
    assert {
        site.location.start_line for site in graph.call_sites.values() if site.caller_id == setup.id
    } == {6, 9, 11, 13}
    assert all(
        "conditional_operands_unknown" not in site.gaps
        for site in graph.call_sites.values()
        if site.caller_id == setup.id
    )
    assert all(
        "conditional_source" in site.gaps
        for site in graph.call_sites.values()
        if site.caller_id == setup.id
    )
    assert path.suffix == "." + extension
    assert pickle.loads(pickle.dumps(graph)) == graph  # noqa: S301 - Local graph only.


@pytest.mark.parametrize("owner", ["namespace", "class"])
def test_owner_alternatives_at_the_same_physical_function_are_distinct(
    tmp_path: Path, owner: str
) -> None:
    ending = ";" if owner == "class" else ""
    source = (
        "void a() {}\n#ifdef FLAG\n" + owner + " n {\n#else\n" + owner + " m {\n#endif\n"
        "void run() { a(); }\n}" + ending + "\nvoid After() { a(); }\n"
    )
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    assert {
        key
        for key, unit in graph.nodes.items()
        if unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
    } == {"app:a", "app:n.run", "app:m.run", "app:After"}
    assert graph.nodes["app:n.run"].location == graph.nodes["app:m.run"].location
    for owner_name in ("n", "m"):
        ident = "app:" + owner_name + ".run"
        assert dict(graph.nodes[ident].attributes)["conditional_source"] is True
        assert any(
            edge.source_id == "app:" + owner_name
            and edge.target_id == ident
            and edge.kind == EdgeKind.CONTAINS
            for edge in graph.edges
        )
        assert any(
            edge.source_id == ident
            and edge.target_id == "app:a"
            and edge.confidence == EdgeConfidence.UNCERTAIN
            for edge in graph.edges
        )


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_declarations_inside_the_alternative_arm_are_retained(
    tmp_path: Path, language: str, extension: str
) -> None:
    source = """void a() {}
#ifdef FLAG
void first() { if (1) {
#else
void second() { if (0) {
#endif
 a();
} }
void After() { a(); }
"""
    graph = parse_file(str(_write(tmp_path, language, source)), language)
    assert {"app:first", "app:second", "app:After"} <= graph.nodes.keys()
    assert all(
        dict(graph.nodes[key].attributes)["conditional_source"]
        for key in ("app:first", "app:second")
    )


def test_objc_method_keeps_its_class_and_message_ownership(tmp_path: Path) -> None:
    source = """void a() {}
@implementation App
- (void)run:(int)x {
#ifdef FLAG
 if (x) {
#else
 if (!x) {
#endif
 a();
 }
 [self finish];
}
- (void)finish {}
@end
"""
    graph = parse_file(str(_write(tmp_path, "objc", source)), "objc")
    unit = next(unit for unit in graph.nodes.values() if unit.name == "run:")
    assert unit.kind == NodeKind.METHOD
    assert dict(unit.attributes)["conditional_source"] is True
    assert any(
        edge.target_id == unit.id and edge.source_id == "app:App" and edge.kind == EdgeKind.CONTAINS
        for edge in graph.edges
    )
    assert any(
        edge.source_id == unit.id
        and graph.nodes[edge.target_id].name == "finish"
        and edge.confidence == EdgeConfidence.UNCERTAIN
        for edge in graph.edges
        if edge.target_id in graph.nodes
    )


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
@pytest.mark.parametrize(
    "source",
    [
        "#ifdef FLAG\nvoid a() {}\n#else\nvoid b() {}\n#endif\n",
        'const char *s = R"tag(\n#if FLAG\n{\n#else\n{\n#endif\n)tag";\nvoid a() {}\n',
        "void a() noexcept {}\n",
        "void broken( ;\n#if FLAG\nvoid a() {}\n#else\nvoid b() {}\n#endif\n",
    ],
)
def test_balanced_and_opaque_source_matches_the_pipeline_without_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str, extension: str, source: str
) -> None:
    path = _write(tmp_path, language, source)
    actual = QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()
    module = __import__(f"trailmark.parsers.{language}.parser", fromlist=["parser"])
    monkeypatch.setattr(
        module,
        "recover_conditional_profiles",
        lambda parser, source, original, parse_view: parse_view(original, source)[0],
    )
    expected = QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()
    assert actual == expected


def test_c_wrapper_retains_legacy_profile_bytes_and_offsets() -> None:
    source = b"#if A\na\n#else\nb\n#endif\n"
    expected = (b"     \n \n     \nb\n      \n", b"     \na\n     \n \n      \n")
    parser = Parser(get_language("c"))
    views = list(conditional_views(source, parser))
    assert len(views) == 2
    for (tree, _evidence, complete), masked in zip(views, expected, strict=True):
        reference = parser.parse(masked)
        assert tree.root_node.text == reference.root_node.text
        assert tree.root_node.start_byte == reference.root_node.start_byte
        assert tree.root_node.end_byte == reference.root_node.end_byte
        assert complete is True
    assert [evidence for _, evidence, _ in views] == ["A=false", "A=true"]


def test_profile_predicates_correlate_defined_and_its_negation() -> None:
    assert condition(b"#if !defined(X)", b"if") == ("defined(X)", False)
    assert condition(b"#elifdef X", b"elifdef") == ("defined(X)", True)
    assert condition(b"#ifndef X", b"ifndef") == ("defined(X)", False)
    assert condition(b"#if X && Y", b"if") == ("X && Y", True)


def test_recovery_parse_counter_never_exceeds_sixty_four_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _REPRO + "".join(f"#if F{i}\nvoid f{i}() {{}}\n#endif\n" for i in range(40))
    original = recovery._profile_tree
    counter = []

    def count(parser: Parser, source: bytes, profile: SourceProfile) -> Tree:
        counter.append(1)
        return original(parser, source, profile)

    monkeypatch.setattr(recovery, "_profile_tree", count)
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    assert len(counter) == 64
    assert any(
        item.kind == "unsupported_syntax" and "64" in item.message
        for item in graph.parse_diagnostics
    )
    assert "app:Setup" in graph.nodes


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_profiles_keep_original_diagnostics_in_strict_mode(
    tmp_path: Path, language: str, extension: str
) -> None:
    _write(tmp_path, language, _REPRO)
    with pytest.raises(ValueError, match="Incomplete source analysis"):
        parse_directory(str(tmp_path), language, strict=True)


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_conditional_source_file_counts_and_real_workers_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str, extension: str
) -> None:
    _write(tmp_path, language, _REPRO)
    (tmp_path / ("other." + extension)).write_text("void other() {}\n")
    monkeypatch.setenv("TRAILMARK_JOBS", "1")
    serial = parse_directory(str(tmp_path), language)
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    parallel = parse_directory(str(tmp_path), language)
    assert serial.source_file_counts == parallel.source_file_counts == {language: 2}
    assert (
        QueryEngine.from_graph(serial).to_snapshot()
        == QueryEngine.from_graph(parallel).to_snapshot()
    )


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_directory_linking_keeps_conditional_cross_file_calls_uncertain(
    tmp_path: Path, language: str, extension: str
) -> None:
    _write(tmp_path, language, _REPRO.replace("void a() {}", "void a();"))
    (tmp_path / ("helper." + extension)).write_text("void a() {}\n")
    graph = parse_directory(str(tmp_path), language)
    calls = [
        edge
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and edge.source_id.endswith(":Setup")
    ]
    assert len(calls) == 4
    assert all(edge.confidence == EdgeConfidence.UNCERTAIN for edge in calls)
    assert any(edge.target_id == f"helper\\.{extension}:a" for edge in calls)
    assert all("conditional_profiles" in dict(edge.attributes) for edge in calls)


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_zero_net_brace_arms_with_a_negative_prefix_still_need_profiles(
    tmp_path: Path, language: str, extension: str
) -> None:
    source = """void a() {}
void run(int x) { if (x) { a();
#if FLAG
} else {
#else
} else {
#endif
a(); } }
"""
    graph = parse_file(str(_write(tmp_path, language, source)), language)
    assert dict(graph.nodes["app:run"].attributes)["conditional_source"] is True
    assert len([edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]) == 2


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
@pytest.mark.parametrize("alias", [False, True])
def test_profile_selection_does_not_admit_conditional_signature_definitions(
    tmp_path: Path, language: str, extension: str, alias: bool
) -> None:
    source = """void a() {}
#ifdef FLAG
#define ENTRY int main(void)
ENTRY
{
 if(1) {
#else
void other(void) {
 if(0) {
#endif
a(); } }
void After() {}
"""
    if alias:
        source = "#define ENTRY INNER\n" + source.replace("#define ENTRY int", "#define INNER int")
    graph = parse_file(str(_write(tmp_path, language, source)), language)
    assert "app:main" not in graph.nodes
    assert dict(graph.nodes["app:other"].attributes)["conditional_source"] is True
    assert "app:After" in graph.nodes


def test_profiles_compose_with_trailing_annotations_and_unconditional_signatures(
    tmp_path: Path,
) -> None:
    source = """#define ENTRY int main(void)
void a() {}
namespace n {
void run(int x) REQUIRES(mu) {
#if FLAG
if (x) {
#else
if (!x) {
#endif
a(); } }
}
ENTRY
{ a(); }
"""
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    assert "app:n.run" in graph.nodes and "app:main" in graph.nodes
    assert "app:n.After" not in graph.nodes
    assert dict(graph.nodes["app:n.run"].attributes)["conditional_source"] is True
    assert dict(graph.nodes["app:main"].attributes)["signature_macro"] == "ENTRY"
    assert "trailing_annotation" in str(
        dict(graph.nodes["app"].attributes)["cpp_declaration_markers"]
    )
    assert {(site.caller_id, site.location.start_line) for site in graph.call_sites.values()} == {
        ("app:n.run", 10),
        ("app:main", 13),
    }


def test_balanced_groups_do_not_consume_profile_parses_for_other_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(parser: Parser, source: bytes, profile: SourceProfile) -> Tree:
        pytest.fail("Balanced arms must not trigger conditional profile parsing")

    monkeypatch.setattr(recovery, "_profile_tree", unexpected)
    path = _write(
        tmp_path, "cpp", "void broken( ;\n#if FLAG\nvoid a() {}\n#else\nvoid b() {}\n#endif\n"
    )
    graph = parse_file(str(path), "cpp")
    assert graph.parse_diagnostics


def test_alternative_profiles_do_not_import_unaffected_balanced_arm_declarations(
    tmp_path: Path,
) -> None:
    source = (
        _REPRO
        + """namespace untouched {
#ifdef OTHER
void first() { a(); }
#else
void second() { b(); }
#endif
}
"""
    )
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    assert "app:untouched.second" in graph.nodes
    assert "app:untouched.first" not in graph.nodes
    assert all(
        edge.source_id in graph.nodes and edge.target_id in graph.nodes for edge in graph.edges
    )
    assert "conditional_source" not in dict(graph.nodes["app:untouched.second"].attributes)
    assert (
        len(
            [
                edge
                for edge in graph.edges
                if edge.source_id == "app:untouched.second" and edge.kind == EdgeKind.CALLS
            ]
        )
        == 1
    )


@pytest.mark.parametrize("trailing_newline", [False, True])
def test_profile_ranges_keep_their_physical_byte_and_point_receipts(trailing_newline: bool) -> None:
    parser = Parser(get_language("cpp"))
    source = b"void a() {}\n#if A\nvoid b() {}\n#else\nvoid c() {}\n#endif\n"
    directives = [
        (12, 17, b"if", ("A", True)),
        (30, 35, b"else", ("", True)),
        (48, 54, b"endif", ("", True)),
    ]
    if not trailing_newline:
        source = source.rstrip(b"\n")
    # Derive directive spans from physical lines, independently of the profile lexer.
    directives = []
    offset = 0
    for line in source.splitlines(keepends=True):
        if line.startswith(b"#"):
            kind = line.split()[0][1:]
            directives.append(
                (offset, offset + len(line.rstrip(b"\n")), kind, condition(line, kind))
            )
        offset += len(line)
    from trailmark.parsers._c_conditional_profiles import profile_views

    for profile in profile_views(source, directives):
        tree = recovery._profile_tree(parser, source, profile)
        for span in tree.included_ranges:
            for byte, point in (
                (span.start_byte, span.start_point),
                (span.end_byte, span.end_point),
            ):
                assert point.row == source[:byte].count(b"\n")
                assert point.column == len(source[:byte].rsplit(b"\n", 1)[-1])
        assert all(span.start_byte < span.end_byte for span in tree.included_ranges)


def test_alternative_operand_interpretations_stay_unknown(tmp_path: Path) -> None:
    source = "void target(const char *s) {}\n" + _REPRO.replace(
        " b();\n}", ' target(\n#if OTHER\n"first"\n#else\n"second"\n#endif\n );\n}'
    )
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    (site,) = [
        site
        for site in graph.call_sites.values()
        if site.caller_id == "app:Setup" and site.syntax.startswith("target(")
    ]
    assert site.arguments == ()
    assert {"conditional_source", "conditional_operands_unknown"} <= set(site.gaps)
    assert site.execution == "unknown"


def test_diagnostic_points_to_the_whole_module(tmp_path: Path) -> None:
    graph = parse_file(str(_write(tmp_path, "cpp", _REPRO)), "cpp")
    (diagnostic,) = [item for item in graph.parse_diagnostics if item.kind == "syntax_recovery"]
    assert diagnostic.location == graph.nodes["app"].location


def test_nested_callable_inherits_conditional_context_and_alternative_calls(tmp_path: Path) -> None:
    source = _REPRO.replace(
        " }\n b();",
        """ }
 auto thunk = []() {
#if OTHER
 a();
#else
 b();
#endif
 };
 thunk();
 b();""",
    )
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    (unit,) = [unit for unit in graph.nodes.values() if ".$lambda@" in unit.id]
    assert dict(unit.attributes)["conditional_source"] is True
    calls = [
        edge for edge in graph.edges if edge.source_id == unit.id and edge.kind == EdgeKind.CALLS
    ]
    assert {edge.target_id for edge in calls} == {"app:a", "app:b"}
    assert all(edge.confidence == EdgeConfidence.UNCERTAIN for edge in calls)
    assert all("conditional_profiles" in dict(edge.attributes) for edge in calls)


def test_no_improving_profile_keeps_the_original_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _REPRO + "UNKNOWN\n{}\n"
    path = _write(tmp_path, "cpp", source)
    original = recovery._profile_tree
    parses = []

    def count(parser: Parser, source: bytes, profile: SourceProfile) -> Tree:
        parses.append(1)
        return original(parser, source, profile)

    monkeypatch.setattr(recovery, "_profile_tree", count)
    actual = QueryEngine.from_graph(parse_file(str(path), "cpp")).to_snapshot()
    assert len(parses) == 2
    from trailmark.parsers.cpp import parser as cpp

    monkeypatch.setattr(
        cpp,
        "recover_conditional_profiles",
        lambda parser, source, original, parse_view: parse_view(original, source)[0],
    )
    assert actual == QueryEngine.from_graph(parse_file(str(path), "cpp")).to_snapshot()


def test_profile_collisions_keep_descendant_owners_and_nonzero_columns(tmp_path: Path) -> None:
    source = (
        _REPRO
        + """#ifdef OTHER
    void duplicate() { if (1) {
#else
    void duplicate() { if (0) {
#endif
 auto thunk = []() { a(); };
 thunk(); } }
"""
    )
    graph = parse_file(str(_write(tmp_path, "cpp", source)), "cpp")
    functions = [unit for unit in graph.nodes.values() if unit.name == "duplicate"]
    assert len(functions) == 2
    assert {unit.location.start_col for unit in functions} == {4}
    assert {unit.id for unit in functions} == {"app:duplicate", "app:duplicate@17_4"}
    lambdas = [unit for unit in graph.nodes.values() if ".$lambda@" in unit.id]
    assert len(lambdas) == 2
    for unit in functions:
        assert any(child.id.startswith(unit.id + ".") for child in lambdas)
    assert all(
        edge.source_id in graph.nodes and edge.target_id in graph.nodes for edge in graph.edges
    )
    assert len([site for site in graph.call_sites.values() if ".$lambda@" in site.caller_id]) == 2


def test_callable_overlap_uses_half_open_byte_intervals() -> None:
    source = b"\n void action() {}\n"
    root = Parser(get_language("cpp")).parse(source).root_node
    (function,) = root.named_children
    # Tree-sitter spans and recovery exclusions share half-open byte boundaries.
    assert recovery._intersects(function, ((0, function.start_byte),)) is False
    assert recovery._intersects(function, ((function.end_byte, len(source)),)) is False
    assert recovery._intersects(function, ((function.start_byte, function.end_byte),)) is True
