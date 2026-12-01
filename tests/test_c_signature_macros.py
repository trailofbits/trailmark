"""Object signature recovery preserves identity, parameters, evidence, and parser limits."""

import importlib
import pickle
from dataclasses import FrozenInstanceError
from inspect import Parameter as SignatureParameter
from inspect import signature
from pathlib import Path

import pytest
from tree_sitter import Parser, Tree
from tree_sitter_language_pack import get_language

from trailmark.models import EdgeKind
from trailmark.parse import parse_file
from trailmark.parsers._c_signature_macros import (
    recover_signature_macros,
    signature_for,
    signature_scope,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast
_LANGUAGES = (("c", "c"), ("cpp", "cpp"), ("objc", "m"))
_REPRO = (
    "#define APP_MAIN int main(int argc, char* argv[])\n"
    "void Init() {}\nAPP_MAIN\n{\n    Init();\n    return 0;\n}\n"
)


def _path(tmp_path: Path, language: str, source: str) -> Path:
    extension = dict(_LANGUAGES)[language]
    path = tmp_path / f"app.{extension}"
    path.write_text(source)
    return path


@pytest.mark.parametrize(("language", "extension"), _LANGUAGES)
def test_macro_defined_main_keeps_identity_arguments_body_and_entrypoint(
    tmp_path: Path, language: str, extension: str
) -> None:
    path = _path(tmp_path, language, _REPRO)
    graph = parse_file(str(path), language)
    main = graph.nodes["app:main"]
    assert [parameter.name for parameter in main.parameters] == ["argc", "argv"]
    assert main.return_type is not None and main.return_type.name == "int"
    assert (main.location.start_line, main.location.end_line) == (3, 7)
    attributes = dict(main.attributes)
    assert attributes["signature_macro"] == "APP_MAIN"
    assert attributes["expansion_alias"] == "main"
    assert attributes["syntax_recovered"] and attributes["parse_incomplete"]
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert [(edge.source_id, edge.target_id) for edge in calls] == [("app:main", "app:Init")]
    (site,) = graph.call_sites.values()
    assert site.caller_id == "app:main" and site.syntax == "Init()"
    assert site.location.start_line == 5
    assert graph.parse_diagnostics
    assert pickle.loads(pickle.dumps(graph)) == graph  # noqa: S301 - Locally constructed graph.
    engine = QueryEngine.from_directory(str(tmp_path), language=language)
    assert any(node_id.endswith(":main") for node_id in engine._store._graph.entrypoints)
    assert not any(node.name == "_" for node in graph.nodes.values())
    assert path.suffix == f".{extension}"


def _unchanged(parser: Parser, source: bytes, tree: Tree, **kwargs: object) -> tuple[Tree, tuple]:
    return tree, ()


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize(
    "source",
    [
        "#define APP_MAIN int main(void)\n#undef APP_MAIN\nAPP_MAIN\n{}\n",
        "#define APP_MAIN int main(void)\n#define APP_MAIN int main(void)\nAPP_MAIN\n{}\n",
        "#ifdef FLAG\n#define APP_MAIN int main(void)\n#endif\nAPP_MAIN\n{}\n",
        "APP_MAIN\n{}\n#define APP_MAIN int main(void)\n",
        "#define APP_MAIN(x) int main(void)\nAPP_MAIN\n{}\n",
        "#define APP_MAIN int main(void);\nAPP_MAIN\n{}\n",
        '#define APP_MAIN int main(void) __asm__("main")\nAPP_MAIN\n{}\n',
        "#define APP_MAIN int main(void)\nvoid outer(void) { APP_MAIN\n{} }\n",
        "#define APP_MAIN int main(void)\nvoid outer(void) {\n APP_MAIN\n{} }\n",
        "#define APP_MAIN int main(void)\nint ignored; APP_MAIN\n{}\n",
        "#define TINY int main(void)\nTINY\n{}\n",
        "#define APP_MAIN APP_MAIN\nAPP_MAIN\n{}\n",
        "#define APP_MAIN OTHER\n#define OTHER APP_MAIN\nAPP_MAIN\n{}\n",
        "[[nodiscard]] int ordinary() { return 1; }\n",
        "int ordinary() noexcept { return 1; }\n",
    ],
)
def test_negative_controls_match_the_pipeline_without_signature_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str, source: str
) -> None:
    path = _path(tmp_path, language, source)
    actual = QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()
    module = importlib.import_module(f"trailmark.parsers.{language}.parser")
    monkeypatch.setattr(module, "recover_signature_macros", _unchanged)
    expected = QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()
    assert actual == expected


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("depth", [1, 16, 17])
def test_signature_alias_expansion_stops_after_sixteen_rounds(
    tmp_path: Path, language: str, depth: int
) -> None:
    definitions = [f"#define SIG{i:02} SIG{i + 1:02}" for i in range(depth - 1)]
    definitions.append(f"#define SIG{depth - 1:02} int main(void)")
    path = _path(tmp_path, language, "\n".join(definitions) + "\nSIG00\n{}\n")
    graph = parse_file(str(path), language)
    assert ("app:main" in graph.nodes) == (depth <= 16)


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("size", [16_384, 16_385])
def test_signature_expansion_byte_limit_is_exact(tmp_path: Path, language: str, size: int) -> None:
    expansion = "int main(int " + "value" + "x" * (size - len("int main(int value)")) + ")"
    assert len(expansion.encode()) == size
    path = _path(tmp_path, language, f"#define ENTRY {expansion}\nENTRY\n{{}}\n")
    graph = parse_file(str(path), language)
    assert ("app:main" in graph.nodes) == (size == 16_384)


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_expanded_callback_parameter_shadows_a_global(tmp_path: Path, language: str) -> None:
    source = (
        "#define APP_MAIN int main(void (*Init)(void))\n"
        "void Init(void) {}\nAPP_MAIN\n{ Init(); return 0; }\n"
    )
    path = _path(tmp_path, language, source)
    graph = parse_file(str(path), language)
    assert [parameter.name for parameter in graph.nodes["app:main"].parameters] == ["Init"]
    (edge,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert edge.target_id != "app:Init"
    assert dict(edge.attributes)["binding_blocked"]
    assert edge.confidence.value == "uncertain"


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_only_c_reads_signature_definitions_from_in_root_headers(
    tmp_path: Path, language: str
) -> None:
    (tmp_path / "signature.h").write_text("#define APP_MAIN int main(void)\n")
    path = _path(tmp_path, language, '#include "signature.h"\nAPP_MAIN\n{}\n')
    graph = parse_file(str(path), language)
    assert ("app:main" in graph.nodes) == (language == "c")


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_recovery_keeps_original_diagnostics_and_strict_failure(
    tmp_path: Path, language: str
) -> None:
    path = _path(tmp_path, language, _REPRO)
    graph = parse_file(str(path), language)
    assert "app:main" in graph.nodes and graph.parse_diagnostics
    with pytest.raises(ValueError):
        parse_file(str(path), language, strict=True)


def test_signature_scope_is_nested_immutable_and_reset_after_errors(tmp_path: Path) -> None:
    source = _REPRO.encode()
    path = _path(tmp_path, "cpp", _REPRO)
    parser = Parser(get_language("cpp"))
    tree, facts = recover_signature_macros(
        parser, source, parser.parse(source), path=str(path), language="cpp"
    )
    (fact,) = facts
    assert all(
        parameter.kind == SignatureParameter.KEYWORD_ONLY
        for parameter in signature(type(fact)).parameters.values()
    )
    node = next(
        child for child in tree.root_node.named_children if child.start_byte == fact.start_byte
    )
    assert signature_for(node) is None
    with pytest.raises(RuntimeError), signature_scope(facts):
        assert signature_for(node) is fact
        with signature_scope(()):
            assert signature_for(node) is None
        assert signature_for(node) is fact
        with pytest.raises(FrozenInstanceError):
            fact.name = "changed"  # ty: ignore[invalid-assignment]
        raise RuntimeError("leave the source scope")
    assert signature_for(node) is None
    assert pickle.loads(pickle.dumps(facts)) == facts  # noqa: S301 - Locally constructed facts.


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("nesting", [122, 123])
def test_expanded_signature_ast_depth_has_an_explicit_boundary(
    tmp_path: Path, language: str, nesting: int
) -> None:
    declaration = "int main(int " + "(" * nesting + "value" + ")" * nesting + ")"
    path = _path(tmp_path, language, f"#define ENTRY {declaration}\nENTRY\n{{}}\n")
    graph = parse_file(str(path), language)
    assert ("app:main" in graph.nodes) == (nesting == 122)


@pytest.mark.parametrize(
    ("source", "node_id", "name"),
    [
        (
            "#define METHOD_SIG void App::run(int value)\n"
            "class App { public: void run(int value); };\nMETHOD_SIG\n{}\n",
            "app:App.run",
            "run",
        ),
        (
            "#define CTOR_SIG App(int value)\nclass App { public:\nCTOR_SIG\n{}\n};\n",
            "app:App.App",
            "App",
        ),
        (
            "#define METHOD_SIG static void run(int value)\n"
            "class App { public:\nMETHOD_SIG\n{}\n};\n",
            "app:App.run",
            "run",
        ),
    ],
)
def test_cpp_signature_methods_keep_their_class_owner(
    tmp_path: Path, source: str, node_id: str, name: str
) -> None:
    path = _path(tmp_path, "cpp", source)
    graph = parse_file(str(path), "cpp")
    unit = graph.nodes[node_id]
    assert unit.kind.value == "method" and unit.name == name
    assert [parameter.name for parameter in unit.parameters] == ["value"]
    assert not dict(unit.attributes)["internal_linkage"]
    assert any(
        edge.source_id == "app:App" and edge.target_id == node_id and edge.kind == EdgeKind.CONTAINS
        for edge in graph.edges
    )


def test_signature_view_preserves_previously_excluded_annotation_ranges(tmp_path: Path) -> None:
    path = _path(
        tmp_path,
        "cpp",
        "#define ENTRY int main(void)\n"
        "class App { public: void run() REQUIRES(mu) {} };\nENTRY\n{}\n",
    )
    graph = parse_file(str(path), "cpp")
    assert {"app:App", "app:App.run", "app:main"} <= graph.nodes.keys()
    assert dict(graph.nodes["app:main"].attributes)["signature_macro"] == "ENTRY"
    assert graph.parse_diagnostics


@pytest.mark.parametrize(
    ("language", "body"),
    [
        ("cpp", "auto callback = [&Init]() { Init(); };"),
        ("objc", "void (^callback)(void) = ^{ Init(); };"),
    ],
)
def test_expanded_parameters_also_shadow_globals_in_nested_callbacks(
    tmp_path: Path, language: str, body: str
) -> None:
    path = _path(
        tmp_path,
        language,
        "#define APP_MAIN int main(void (*Init)(void))\n"
        f"void Init(void) {{}}\nAPP_MAIN\n{{ {body} return 0; }}\n",
    )
    graph = parse_file(str(path), language)
    assert "app:main" in graph.nodes
    assert not any(
        edge.kind == EdgeKind.CALLS and edge.target_id == "app:Init" for edge in graph.edges
    )
    assert any(
        edge.kind == EdgeKind.CALLS and dict(edge.attributes).get("binding_blocked")
        for edge in graph.edges
    )


def test_clean_source_and_edited_trees_fail_closed_without_expansion(tmp_path: Path) -> None:
    path = _path(tmp_path, "cpp", _REPRO)
    parser = Parser(get_language("cpp"))
    clean = b"void ordinary() {}"
    original = parser.parse(clean)

    def unexpected_expansion(name: str, position: int) -> str | None:
        raise AssertionError("No expansion should be attempted")

    tree, facts = recover_signature_macros(
        parser, clean, original, path=str(path), language="cpp", expand=unexpected_expansion
    )
    assert tree is original and facts == ()
    source = _REPRO.encode()
    edited = parser.parse(source)
    edited.edit(
        start_byte=0,
        old_end_byte=0,
        new_end_byte=0,
        start_point=(0, 0),
        old_end_point=(0, 0),
        new_end_point=(0, 0),
    )
    assert edited.root_node.text is None
    tree, facts = recover_signature_macros(
        parser, source, edited, path=str(path), language="cpp", expand=unexpected_expansion
    )
    assert tree is edited and facts == ()


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("prefix", ["  ", "\n\n  "])
def test_leading_source_bytes_and_repeated_macro_uses_survive(
    tmp_path: Path, language: str, prefix: str
) -> None:
    source = (
        prefix
        + "#define FIRST int first(void)\n#define SECOND int second(void)\nFIRST\n{}\nSECOND\n{}\n"
    )
    graph = parse_file(str(_path(tmp_path, language, source)), language)
    assert {"app:first", "app:second"} <= graph.nodes.keys()


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("extra", ["}\n", "%:define OTHER ignored\n", "??=define OTHER ignored\n"])
def test_opaque_directives_and_unmatched_closers_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str, extra: str
) -> None:
    source = "#define ENTRY int main(void)\n" + extra + "ENTRY\n{}\n"
    path = _path(tmp_path, language, source)
    actual = QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()
    module = importlib.import_module(f"trailmark.parsers.{language}.parser")
    monkeypatch.setattr(module, "recover_signature_macros", _unchanged)
    assert actual == QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_one_invalid_body_rejects_the_entire_placeholder_reparse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str
) -> None:
    source = (
        "#define FIRST int first(void)\n#define SECOND int second(void)\n"
        "FIRST\n{}\nSECOND\n{ return ( ; }\n"
    )
    path = _path(tmp_path, language, source)
    actual = QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()
    module = importlib.import_module(f"trailmark.parsers.{language}.parser")
    monkeypatch.setattr(module, "recover_signature_macros", _unchanged)
    assert actual == QueryEngine.from_graph(parse_file(str(path), language)).to_snapshot()


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_static_object_signatures_retain_the_linkage_fact(tmp_path: Path, language: str) -> None:
    path = _path(tmp_path, language, "#define ENTRY static int main(void)\nENTRY\n{}\n")
    parser = Parser(get_language(language))
    source = path.read_bytes()
    _, (fact,) = recover_signature_macros(
        parser, source, parser.parse(source), path=str(path), language=language
    )
    assert fact.internal_linkage is True


def test_cpp_macro_parameters_keep_native_unnamed_parameter_policy(tmp_path: Path) -> None:
    path = _path(tmp_path, "cpp", "#define ENTRY int main(int)\nENTRY\n{}\n")
    assert parse_file(str(path), "cpp").nodes["app:main"].parameters == ()


def test_object_expansion_bounds_apply_before_parsing_the_result(tmp_path: Path) -> None:
    from trailmark.parsers._c_headers import HeaderSources
    from trailmark.parsers.c._macros import DeclarationMacros

    parser = Parser(get_language("c"))
    body = "x" * 16_385
    assert len(body.encode()) == 16_385
    for definitions in (
        f"#define ENTRY {body}\n",
        "#define WORD " + "x" * 8192 + "\n#define ENTRY WORD WORD\n",
    ):
        path = _path(tmp_path, "c", definitions + "ENTRY\n{}\n")
        source = path.read_bytes()
        macros = DeclarationMacros(
            parser.parse(source).root_node, str(path), HeaderSources(tmp_path, parser)
        )
        assert macros.expand_object("ENTRY", len(definitions)) is None
        if definitions.startswith("#define ENTRY"):
            assert macros._object_body("ENTRY", len(definitions)) is None
    path = _path(tmp_path, "c", "#define ENTRY int main(void)\nENTRY\n{}\n")
    macros = DeclarationMacros(
        parser.parse(path.read_bytes()).root_node, str(path), HeaderSources(tmp_path, parser)
    )
    assert macros.expand_object("ENTRY", 0) is None
    assert macros.expand_object("ENTRY", 28) == "int main(void)"
    assert macros.expand_object("ENTRY", 28) == "int main(void)"


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_function_macro_alias_is_not_an_object_signature(tmp_path: Path, language: str) -> None:
    path = _path(
        tmp_path, language, "#define CALL(x) int main(void)\n#define ENTRY CALL\nENTRY\n{}\n"
    )
    assert "app:main" not in parse_file(str(path), language).nodes


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
def test_extern_object_signatures_do_not_gain_internal_linkage(
    tmp_path: Path, language: str
) -> None:
    path = _path(tmp_path, language, "#define ENTRY extern int main(void)\nENTRY\n{}\n")
    parser = Parser(get_language(language))
    source = path.read_bytes()
    _, (fact,) = recover_signature_macros(
        parser, source, parser.parse(source), path=str(path), language=language
    )
    assert fact.internal_linkage is False


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("alias", [False, True])
def test_a_definition_swallowed_by_an_error_cannot_be_proved_unconditional(
    tmp_path: Path, language: str, alias: bool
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
    graph = parse_file(str(_path(tmp_path, language, source)), language)
    assert "app:main" not in graph.nodes


def test_c_header_errors_cannot_make_conditional_definitions_unconditional(tmp_path: Path) -> None:
    (tmp_path / "guards.h").write_text(
        "#ifdef FLAG\n#define ENTRY int main(void)\nENTRY\n{ if(1) {\n"
        "#else\nvoid other(void) { if(0) {\n#endif\n} }\n"
    )
    graph = parse_file(str(_path(tmp_path, "c", '#include "guards.h"\nENTRY\n{}\n')), "c")
    assert "app:main" not in graph.nodes


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("expansion", ["struct Thing main(void)", "unsigned long main(void)"])
def test_macro_signature_types_follow_the_native_frontend_boundary(
    tmp_path: Path, language: str, expansion: str
) -> None:
    macro = parse_file(
        str(_path(tmp_path, language, f"#define ENTRY {expansion}\nENTRY\n{{}}\n")), language
    )
    native = parse_file(str(_path(tmp_path, language, expansion + " {}\n")), language)
    assert macro.nodes["app:main"].return_type == native.nodes["app:main"].return_type
    assert macro.nodes["app:main"].parameters == native.nodes["app:main"].parameters


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("expansion", ["int main", "int *main"])
def test_a_variable_shaped_expansion_does_not_establish_a_function(
    tmp_path: Path, language: str, expansion: str
) -> None:
    graph = parse_file(
        str(_path(tmp_path, language, f"#define ENTRY {expansion}\nENTRY\n{{}}\n")), language
    )
    assert "app:main" not in graph.nodes


@pytest.mark.parametrize("language", [language for language, _ in _LANGUAGES])
@pytest.mark.parametrize("marker", ["%:", "??="])
def test_alternative_directive_spellings_remain_a_fail_closed_source_boundary(
    tmp_path: Path, language: str, marker: str
) -> None:
    source = f'const char *marker = "{marker}";\n#define ENTRY int main(void)\nENTRY\n{{}}\n'
    graph = parse_file(str(_path(tmp_path, language, source)), language)
    assert "app:main" not in graph.nodes


@pytest.mark.parametrize("depth", [16, 17, 18])
def test_object_signature_header_depth_has_an_exact_boundary(tmp_path: Path, depth: int) -> None:
    for index in range(1, depth + 1):
        text = f'#include "h{index + 1}.h"\n' if index < depth else "#define ENTRY int main(void)\n"
        (tmp_path / f"h{index}.h").write_text(text)
    path = _path(tmp_path, "c", '#include "h1.h"\nENTRY\n{}\n')
    assert ("app:main" in parse_file(str(path), "c").nodes) == (depth == 16)


@pytest.mark.parametrize("target", [125, 126, 127])
def test_object_signature_header_file_budget_includes_the_main_file(
    tmp_path: Path, target: int
) -> None:
    for index in range(128):
        (tmp_path / f"h{index}.h").write_text(
            "#define ENTRY int main(void)\n" if index == target else "// empty\n"
        )
    source = "".join(f'#include "h{index}.h"\n' for index in range(128)) + "ENTRY\n{}\n"
    assert ("app:main" in parse_file(str(_path(tmp_path, "c", source)), "c").nodes) == (
        target <= 126
    )


def test_identical_redefinitions_keep_the_existing_function_macro_behavior(tmp_path: Path) -> None:
    source = (
        "#define DECL(n) int n(int value)\n#define DECL(n) int n(int value)\n"
        "DECL(run) { return value; }\n"
    )
    graph = parse_file(str(_path(tmp_path, "c", source)), "c")
    unit = graph.nodes["app:run"]
    assert [parameter.name for parameter in unit.parameters] == ["value"]
    assert dict(unit.attributes)["expansion_alias"] == "run"


@pytest.mark.parametrize("before", [False, True])
def test_header_position_still_controls_existing_function_macro_expansion(
    tmp_path: Path, before: bool
) -> None:
    (tmp_path / "guards.h").write_text("#define DECL(n) int pre_##n(int value)\n")
    include = '#include "guards.h"\n'
    body = "void helper(void) {}\nDECL(run) { return value; }\n"
    graph = parse_file(str(_path(tmp_path, "c", include + body if before else body + include)), "c")
    ident = "app:pre_run" if before else "app:DECL(run)"
    unit = graph.nodes[ident]
    assert [parameter.name for parameter in unit.parameters] == (["value"] if before else [])
    assert bool(dict(unit.attributes).get("macro_signature_unresolved")) is (not before)
