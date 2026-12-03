"""Trailing annotation recovery preserves literal declarations and original diagnostics."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from tree_sitter import Parser, Tree
from tree_sitter_language_pack import get_language

from trailmark.models import EdgeKind, NodeKind
from trailmark.parse import parse_file
from trailmark.parsers import cpp
from trailmark.parsers._c_trailing_annotations import (
    _annotation_tokens,
    _candidates,
    recover_trailing_annotations,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def test_objc_parser_can_load_and_recover_before_cpp_is_imported(tmp_path: Path) -> None:
    path = _path(tmp_path, "objc", "int run() ANNOTATION(mu) { return 1; }\n")
    result = subprocess.run(  # noqa: S603 — fixed script and the current test interpreter
        [
            sys.executable,
            "-c",
            "from trailmark.parsers.objc import ObjCParser; import sys; "
            "assert 'app:run' in ObjCParser().parse_file(sys.argv[1]).nodes",
            str(path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _path(tmp_path: Path, language: str, source: str) -> Path:
    suffix = {"c": "c", "cpp": "cpp", "objc": "m"}[language]
    path = tmp_path / f"app.{suffix}"
    path.write_text(source)
    return path


@pytest.mark.parametrize("language", ["c", "cpp", "objc"])
@pytest.mark.parametrize(
    "annotation", ["REQUIRES(!mu)", "NO_THREAD_SAFETY_ANALYSIS", "REQUIRES(mu) EXCLUDES(other)"]
)
def test_c_family_functions_keep_names_parameters_calls_and_source_spans(
    tmp_path: Path, language: str, annotation: str
) -> None:
    source = "// π preserves byte coordinates\nvoid helper() {}\n"
    source += f"int run(int n) {annotation} {{ helper(); return n; }}\n"
    path = _path(tmp_path, language, source)
    graph = parse_file(str(path), language)
    unit = graph.nodes["app:run"]
    assert unit.kind == NodeKind.FUNCTION and [parameter.name for parameter in unit.parameters] == [
        "n"
    ]
    assert unit.location.start_line == 3 and unit.location.start_col == 0
    assert any(
        edge.source_id == unit.id and edge.target_id == "app:helper"
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS
    )
    site = QueryEngine.from_graph(graph).call_sites("run")[0]
    assert site["syntax"] == "helper()" and site["location"]["start_line"] == 3
    if language != "c":
        assert graph.parse_diagnostics
        with pytest.raises(ValueError, match="Incomplete source analysis"):
            parse_file(str(path), language, strict=True)
        encoded = dict(graph.nodes["app"].attributes)[f"{language}_declaration_markers"]
        assert isinstance(encoded, str)
        markers = json.loads(encoded)
        assert markers[0]["role"] == "trailing_annotation"
        assert markers[0]["start_byte"] == source.encode().index(
            annotation.split("(")[0].split()[0].encode()
        )
    else:
        assert not graph.parse_diagnostics
        assert parse_file(str(path), language, strict=True).nodes.keys() == graph.nodes.keys()


@pytest.mark.parametrize("out_of_line", [False, True])
def test_issue_222_inline_and_out_of_line_methods_have_their_declared_owner(
    tmp_path: Path, out_of_line: bool
) -> None:
    source = "#define REQUIRES(...) __attribute__((requires_capability(__VA_ARGS__)))\n"
    source += "struct Mutex {}; void helper();\n"
    if out_of_line:
        source += "class Widget { Mutex m_mu; public: bool Read(int n); };\n"
        source += "bool Widget::Read(int n) REQUIRES(!m_mu) { helper(); return n > 0; }\n"
    else:
        source += (
            "class Widget { Mutex m_mu; public: bool Read(int n) REQUIRES(!m_mu) "
            "{ helper(); return n > 0; } };\n"
        )
    graph = parse_file(str(_path(tmp_path, "cpp", source)), "cpp")
    unit = graph.nodes["app:Widget.Read"]
    assert unit.kind == NodeKind.METHOD and [parameter.name for parameter in unit.parameters] == [
        "n"
    ]
    assert "app:Widget.m_mu" not in graph.nodes and "app:REQUIRES" not in graph.nodes
    calls = [
        edge for edge in graph.edges if edge.source_id == unit.id and edge.kind == EdgeKind.CALLS
    ]
    assert len(calls) == 1 and calls[0].target_id.endswith(":helper")
    assert QueryEngine.from_graph(graph).call_sites(unit.id)[0]["syntax"] == "helper()"
    assert graph.parse_diagnostics


@pytest.mark.parametrize(
    "qualifier", ["const", "volatile", "noexcept", "noexcept(true)", "override", "final", "&", "&&"]
)
def test_cpp_annotations_follow_supported_method_qualifiers(tmp_path: Path, qualifier: str) -> None:
    path = _path(
        tmp_path,
        "cpp",
        f"class Widget {{ public: int Read() {qualifier} ANNOTATION(mu) {{ return 1; }} }};\n",
    )
    graph = parse_file(str(path), "cpp")
    assert graph.nodes["app:Widget.Read"].kind == NodeKind.METHOD


@pytest.mark.parametrize(
    "source",
    [
        "class Widget { public: Widget() ANNOTATION(mu) : value(1) {} int value; };",
        "auto run() ANNOTATION(mu) -> int { return 1; }",
    ],
)
def test_constructor_initializers_and_trailing_return_types_survive(
    tmp_path: Path, source: str
) -> None:
    graph = parse_file(str(_path(tmp_path, "cpp", source)), "cpp")
    assert any(
        unit.name in {"Widget", "run"} and unit.kind in {NodeKind.FUNCTION, NodeKind.METHOD}
        for unit in graph.nodes.values()
    )
    encoded = dict(graph.nodes["app"].attributes)["cpp_declaration_markers"]
    assert isinstance(encoded, str) and "trailing_annotation" in encoded


@pytest.mark.parametrize(
    "definition",
    [
        "#define ANNOTATION(...)\n",
        "#define ANNOTATION(...) __declspec(deprecated)\n",
        '#define ANNOTATION(...) __attribute__((annotate("label")))\n',
        "#define ANNOTATION(...) [[deprecated]]\n",
        "#define ANNOTATION(...) __attribute__((unused)) [[maybe_unused]]\n",
    ],
)
@pytest.mark.parametrize("language", ["cpp", "objc"])
def test_only_attribute_definitions_can_confirm_positional_annotations(
    tmp_path: Path, language: str, definition: str
) -> None:
    path = _path(tmp_path, language, definition + "int run() ANNOTATION(mu) { return 1; }\n")
    assert "app:run" in parse_file(str(path), language).nodes


def _unchanged(parser: Parser, source: bytes, original: Tree) -> tuple[Tree, tuple]:
    return original, ()


@pytest.mark.parametrize(
    "source",
    [
        "[[nodiscard]] int run() noexcept { return 1; }\n",
        "int run() { if (ready) LOCK(mu); return 1; }\nint broken = ;\n",
        "int run() { { nested(); } if (ready) LOCK(mu); return 1; }\nint broken = ;\n",
        "#define ANNOTATION(...) int\nint run() ANNOTATION(mu) { return 1; }\n",
        "#define ANNOTATION(...) __attribute__((unused)) int\n"
        "int run() ANNOTATION(mu) { return 1; }\n",
        "#undef ANNOTATION\nint run() ANNOTATION(mu) { return 1; }\n",
        "#/**/define ANNOTATION(...) int\nint run() ANNOTATION(mu) { return 1; }\n",
        "#def\\\nine ANNOTATION(...) int\nint run() ANNOTATION(mu) { return 1; }\n",
        "int run() annotation(mu) { return 1; }\n",
        "int run() ANNOTATION(mu { return 1; }\n",
        "int run() ANNOTATION\n",
        "int run() ANNOTATION(mu)\n",
        "int run() ANNOTATION-\n",
        "int value = other() ANNOTATION(mu);\n",
        "class Widget { int Read() ANNOTATION(mu) const { return 1; } };\n",
        "#define ANNOTATION(...) __attribute__((unused)\nint run() ANNOTATION(mu) { return 1; }\n",
        "int before;\n%:define ANNOTATION(...) int\nint run() ANNOTATION(mu) { return 1; }\n",
        "int before;\n??=define ANNOTATION(...) int\nint run() ANNOTATION(mu) { return 1; }\n",
        'int run() { return 1; }\nconst char *value = R"tag(#define ANNOTATION int)tag";\n',
    ],
)
def test_negative_controls_are_byte_identical_to_the_original_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    path = _path(tmp_path, "cpp", source)
    with monkeypatch.context() as context:
        context.setattr(cpp.parser, "recover_trailing_annotations", _unchanged)
        before = QueryEngine.from_graph(parse_file(str(path), "cpp")).to_snapshot()
    assert QueryEngine.from_graph(parse_file(str(path), "cpp")).to_snapshot() == before


@pytest.mark.parametrize("language", ["cpp", "objc"])
@pytest.mark.parametrize("nesting", [32, 33])
def test_annotation_argument_depth_is_bounded(language: str, nesting: int) -> None:
    source = b"int run() ANNOTATION" + b"(" * nesting + b"mu" + b")" * nesting + b" { return 1; }"
    parser = Parser(get_language(language))
    original = parser.parse(source)
    recovered, markers = recover_trailing_annotations(parser, source, original)
    assert bool(markers) == (nesting == 32)
    assert (recovered is original) == (nesting == 33)


@pytest.mark.parametrize("language", ["cpp", "objc"])
@pytest.mark.parametrize("argument", ['")))"', '"escaped\\"(text)"'])
def test_annotation_literals_do_not_change_parenthesis_balance(
    tmp_path: Path, language: str, argument: str
) -> None:
    path = _path(tmp_path, language, f"int run() ANNOTATION({argument}) {{ return 1; }}\n")
    assert "app:run" in parse_file(str(path), language).nodes


@pytest.mark.parametrize("language", ["cpp", "objc"])
@pytest.mark.parametrize("length", [4096, 4097])
def test_annotation_invocation_byte_budget_includes_name_and_parentheses(
    language: str, length: int
) -> None:
    annotation = b"ANNOTATION(" + b"x" * (length - len(b"ANNOTATION()")) + b")"
    source = b"int run() " + annotation + b" { return 1; }"
    parser = Parser(get_language(language))
    original = parser.parse(source)
    recovered, markers = recover_trailing_annotations(parser, source, original)
    assert bool(markers) == (length == 4096)
    assert (recovered is original) == (length == 4097)


@pytest.mark.parametrize("depth", [32, 33])
def test_attribute_definitions_have_their_own_balanced_depth_budget(depth: int) -> None:
    body = b"__attribute__((aligned(" + b"(" * (depth - 3) + b"16" + b")" * (depth - 3) + b")))"
    source = b"#define ANNOTATION(...) " + body + b"\nint run() ANNOTATION(mu) { return 1; }"
    parser = Parser(get_language("cpp"))
    original = parser.parse(source)
    _, markers = recover_trailing_annotations(parser, source, original)
    assert bool(markers) == (depth == 32)


@pytest.mark.parametrize("length", [16_384, 16_385])
def test_attribute_definition_budget_applies_to_the_complete_expansion(length: int) -> None:
    prefix, suffix = b'__attribute__((annotate("', b'")))'
    sizes = [4095, 4095, 4095, length - 3 - 3 * 4095]
    body = b" ".join(prefix + b"x" * (size - len(prefix) - len(suffix)) + suffix for size in sizes)
    assert len(body) == length
    source = b"#define ANNOTATION(...) " + body + b"\nint run() ANNOTATION(mu) { return 1; }"
    parser = Parser(get_language("cpp"))
    original = parser.parse(source)
    _, markers = recover_trailing_annotations(parser, source, original)
    assert bool(markers) == (length == 16_384)


def test_pure_virtual_declaration_is_recovered_without_inventing_a_body() -> None:
    source = b"class Widget { public: virtual int Read() ANNOTATION(mu) = 0; };"
    parser = Parser(get_language("cpp"))
    recovered, markers = recover_trailing_annotations(parser, source, parser.parse(source))
    assert markers and not recovered.root_node.has_error
    assert "function_definition" not in str(recovered.root_node)


@pytest.mark.parametrize(
    "source",
    [
        "int run()ANNOTATION(mu){return 1;}",
        "int run()ANNOTATION;",
        "int run(int x) ANNOTATION(mu) { return x ? 1 : 2; }",
    ],
)
def test_adjacent_marker_boundaries_and_ordinary_ternaries_are_not_ambiguous(source: str) -> None:
    parser = Parser(get_language("cpp"))
    original = parser.parse(source.encode())
    recovered, markers = recover_trailing_annotations(parser, source.encode(), original)
    assert markers and not recovered.root_node.has_error


@pytest.mark.parametrize("length", [4096, 4097])
def test_attribute_group_budget_counts_from_its_opening_parenthesis(length: int) -> None:
    prefix, suffix = b'((annotate("', b'")))'
    body = b"__attribute__" + prefix + b"x" * (length - len(prefix) - len(suffix)) + suffix
    source = b"#define ANNOTATION(...) " + body + b"\nint run() ANNOTATION(mu) { return 1; }"
    parser = Parser(get_language("cpp"))
    _, markers = recover_trailing_annotations(parser, source, parser.parse(source))
    assert bool(markers) == (length == 4096)


def test_objc_module_span_retains_outer_nullability_annotations(tmp_path: Path) -> None:
    source = (
        "NS_ASSUME_NONNULL_BEGIN\nint run() ANNOTATION(mu) { return 1; }\nNS_ASSUME_NONNULL_END\n"
    )
    graph = parse_file(str(_path(tmp_path, "objc", source)), "objc")
    assert graph.nodes["app"].location.start_line == 1
    assert graph.nodes["app"].location.end_line == 4
    assert "app:run" in graph.nodes


def test_revealed_template_class_gets_a_final_body_recovery_pass(tmp_path: Path) -> None:
    source = (
        "#define API\n#define TRY try\n#define CATCH(...) catch(__VA_ARGS__)\n"
        "void a() {} void b() {} void c() {}\n"
        "API\ntemplate<class T> class API Box { public: Box() { "
        "TRY { a(); } CATCH(...) { b(); } c(); } };\n"
    )
    graph = parse_file(str(_path(tmp_path, "cpp", source)), "cpp")
    assert dict(graph.nodes["app:Box"].attributes)["cpp_export_marker"] == "API"
    constructor = graph.nodes["app:Box.Box"]
    assert dict(constructor.attributes)["cpp_body_recovered"] is True
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert {edge.source_id for edge in calls} == {constructor.id}
    assert {graph.nodes[edge.target_id].name for edge in calls} == {"a", "b", "c"}


@pytest.mark.parametrize(
    ("source", "bodies", "expected"),
    [
        (b"{x}", [(0, 3)], [(b"{", 0, 1), (b"", 1, 2), (b"}", 2, 3)]),
        (b"f{}", [(1, 3)], [(b"f", 0, 1), (b"{", 1, 2), (b"}", 2, 3)]),
        (b"(x}", [(0, 3)], [(b"(", 0, 1), (b"x", 1, 2), (b"}", 2, 3)]),
        (b"{x;", [(0, 3)], [(b"{", 0, 1), (b"x", 1, 2), (b";", 2, 3)]),
        (b"{{x}}", [(0, 5), (1, 4)], [(b"{", 0, 1), (b"", 1, 4), (b"}", 4, 5)]),
    ],
)
def test_annotation_scan_preserves_braces_and_elides_only_complete_nonempty_interiors(
    source: bytes, bodies: list[tuple[int, int]], expected: list[tuple[bytes, int, int]]
) -> None:
    assert _annotation_tokens(bytearray(source), bodies) == expected


def test_annotation_inside_function_body_is_ignored() -> None:
    parser = Parser(get_language("cpp"))
    source = b"void f(){ g() INNER; }"
    assert _candidates(source, parser.parse(source), parser) == []


def test_annotation_accepts_lambda_argument_without_losing_its_source_span() -> None:
    parser = Parser(get_language("cpp"))
    source = b"int f() MARK([]{return 1;}()); void g() NEXT;"
    markers = _candidates(source, parser.parse(source), parser)
    assert [source[m.start_byte : m.end_byte] for m in markers] == [
        b"MARK([]{return 1;}())",
        b"NEXT",
    ]


@pytest.mark.parametrize("source", [b"int f() MARK", b"int f() MARK(x)"])
def test_annotation_at_eof_needs_a_following_declaration_token(source: bytes) -> None:
    parser = Parser(get_language("cpp"))
    assert _candidates(source, parser.parse(source), parser) == []


@pytest.mark.parametrize("annotation", [b"", b" MARK(mu)"])
def test_cpp_reindexes_only_a_recovered_syntax_tree(annotation: bytes) -> None:
    from trailmark.parsers.cpp import parser as cpp_parser

    parser = Parser(get_language("cpp"))
    source = b"int f()" + annotation + b" { return 1; }"
    original = parser.parse(source)
    with patch.object(cpp_parser, "index_tree", wraps=cpp_parser.index_tree) as index_tree:
        recovered, *_ = cpp_parser._recover_syntax(parser, source, original)
    if annotation:
        assert recovered is not original
        assert index_tree.call_count == 1
        assert index_tree.call_args.args[0] == recovered.root_node
    else:
        assert recovered is original
        index_tree.assert_not_called()
