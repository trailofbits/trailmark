"""Explicit ECMAScript imports select a module even when exports share a name."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
@pytest.mark.parametrize(
    "declaration,target",
    [
        ("export default function work() {}", "work"),
        ("const work = () => {}; export default work;", "work"),
        ("function work() {} export { work as default };", "work"),
        ("export default work; function work() {}", "work"),
        ("export { work as default }; const work = () => {};", "work"),
        ("function work() {} for (const work of values) {} export default work;", "work"),
        ("function work() {} export default work; work = other;", "work"),
        ("export default (value => value);", "default"),
        ("export default function () {};", "default"),
    ],
)
def test_default_import_selects_the_exported_body(
    tmp_path: Path, language: str, extension: str, declaration: str, target: str
) -> None:
    (tmp_path / f"selected{extension}").write_text(declaration)
    (tmp_path / f"decoy{extension}").write_text("export function invoke() {}")
    (tmp_path / f"entry{extension}").write_text(
        "import invoke, { default as alias } from './selected';\n"
        "function entry() { invoke(1); alias(2); }\n"
        "function shadow(invoke) { invoke(3); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites("entry:entry")
    assert [site["syntax"] for site in sites] == ["invoke(1)", "alias(2)"]
    expected = [{"target_id": f"selected:{target}", "confidence": "inferred"}]
    assert [site["bindings"] for site in sites] == [expected, expected]
    (shadow,) = graph.unresolved_calls()
    assert shadow.source_id == "entry:shadow"
    assert dict(shadow.attributes)["binding_blocked"]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
@pytest.mark.parametrize(
    "block",
    [
        "for (const invoke of values) { invoke(1); }",
        "for (let {invoke} of values) { invoke(1); }",
        "for (let invoke = local; keep; ) { invoke(1); }",
        "try {} catch (invoke) { invoke(1); }",
        "try {} catch ({callback: invoke}) { invoke(1); }",
        "switch (values) { case 1: let invoke = local; invoke(1); break; }",
        "class Widget { static { var invoke = local; invoke(1); } }",
    ],
)
def test_local_binding_hides_import_only_within_its_block(
    tmp_path: Path, language: str, extension: str, block: str
) -> None:
    (tmp_path / f"selected{extension}").write_text("export default (x => x);")
    (tmp_path / f"entry{extension}").write_text(
        f"import invoke from './selected';\nfunction entry(values) {{ {block} invoke(2); }}\n"
    )
    graph = parse_directory(str(tmp_path), language, strict=True)
    (shadow,) = graph.unresolved_calls()
    assert dict(shadow.attributes)["binding_blocked"]
    sites = QueryEngine.from_graph(graph).call_sites("entry:entry")
    assert [site["syntax"] for site in sites] == ["invoke(1)", "invoke(2)"]
    assert [site["bindings"][0]["target_id"] for site in sites] == [
        shadow.target_id,
        "selected:default",
    ]


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_var_loop_target_shadows_named_import_throughout_function(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"selected{extension}").write_text("export function invoke() {}")
    (tmp_path / f"entry{extension}").write_text(
        "import {invoke} from './selected';\n"
        "function entry(values) { for (var invoke of values) { invoke(1); } invoke(2); }\n"
    )
    graph = parse_directory(str(tmp_path), language, strict=True)
    assert [e.source_id for e in graph.unresolved_calls()] == ["entry:entry"] * 2


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
@pytest.mark.parametrize(
    "later",
    ["var work = () => 1;", "const work = () => 1;", "export class work { constructor() {} }"],
)
def test_default_expression_cannot_capture_later_initializer(
    tmp_path: Path, language: str, extension: str, later: str
) -> None:
    (tmp_path / f"selected{extension}").write_text(f"export default work; {later}")
    call = "new invoke()" if "class" in later else "invoke()"
    (tmp_path / f"entry{extension}").write_text(
        f"import invoke from './selected'; function entry() {{ {call}; }}"
    )
    graph = parse_directory(str(tmp_path), language, strict=True)
    (unresolved,) = graph.unresolved_calls()
    assert unresolved.source_id == "entry:entry"
    assert dict(unresolved.attributes)["import_binding"]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_default_class_import_selects_constructor_without_exporting_class_name(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"selected{extension}").write_text(
        "export default class Client { constructor(config) {} }"
    )
    (tmp_path / f"entry{extension}").write_text(
        "import Local, { Client } from './selected';\n"
        "function entry() { new Local(1); new Client(2); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    local, named = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert local.target_id == "selected:Client.constructor"
    assert dict(local.attributes)["constructor_call"]
    assert graph.nodes[named.target_id].origin == NodeOrigin.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "declaration",
    [
        "export function $default() {}",
        "function work() {} export default enabled && work;",
        "function work() {} if (enabled) work = other; export default work;",
        "function work() {} (work) = other; export default work;",
        "function work() {} for (work of others) {} export default work;",
        "function work() {} work++; export default work;",
        "function work() {} (() => {work = other;})(); export default work;",
        "function work() {} (function(){work = other;}).call(null); export default work;",
        "function work() {} new (function(){work = other;})(); export default work;",
        "function work() {} class C { static { work = other; } } export default work;",
        "var work = () => 0; var work = other; export default work;",
        "function work() {} function alt() {} export default work; export {alt as default};",
        "export default function work() {} export { alt as default } from './other';",
        "function work() {} export { work as default }; work = other;",
        "function work() {} export { work as default } from './other';",
    ],
)
def test_unproven_default_import_does_not_bind_to_a_local_decoy(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / "selected.js").write_text(declaration)
    (tmp_path / "entry.js").write_text(
        "import work from './selected'; function entry() { work(); }"
    )
    graph = parse_directory(str(tmp_path), "javascript")
    (call,) = graph.unresolved_calls()
    assert call.source_id == "entry:entry"
    assert dict(call.attributes)["import_binding"]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_anonymous_default_class_reaches_its_own_constructor(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"selected{extension}").write_text("export default class { constructor() {} }")
    (tmp_path / f"entry{extension}").write_text(
        "import Widget from './selected'; function entry() { new Widget(); }"
    )
    graph = parse_directory(str(tmp_path), language)
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        "selected:$class@1_15.constructor"
    ]


def test_typescript_default_export_rejects_wrapped_reassignment(tmp_path: Path) -> None:
    (tmp_path / "selected.ts").write_text(
        "function work() {} (work as any) = other; export default work;"
    )
    (tmp_path / "entry.ts").write_text(
        "import invoke from './selected'; function entry() { invoke(); }"
    )
    graph = parse_directory(str(tmp_path), "typescript")
    assert [e.source_id for e in graph.unresolved_calls()] == ["entry:entry"]


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
@pytest.mark.parametrize("alias", [False, True])
def test_named_import_selects_its_explicit_module(
    tmp_path: Path, language: str, extension: str, alias: bool
) -> None:
    (tmp_path / f"selected{extension}").write_text("export function work() {}\n")
    (tmp_path / f"unrelated{extension}").write_text("export function work() {}\n")
    local = "renamed" if alias else "work"
    binding = f"work as {local}" if alias else "work"
    (tmp_path / f"entry{extension}").write_text(
        f"import {{ {binding} }} from './selected';\nexport function entry() {{ {local}(); }}\n"
    )
    graph = parse_directory(str(tmp_path), language)
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == 1
    assert calls[0].source_id == "entry:entry"
    assert calls[0].target_id == "selected:work"
    assert calls[0].location is not None and calls[0].location.start_line == 2


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_missing_import_does_not_bind_to_unrelated_unique_export(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"unrelated{extension}").write_text("export function work() {}\n")
    (tmp_path / f"entry{extension}").write_text(
        "import { work } from './absent';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert call.target_id != "unrelated:work"
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(call.attributes)["import_binding"]


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_local_parameter_shadows_an_import(tmp_path: Path, language: str, extension: str) -> None:
    (tmp_path / f"selected{extension}").write_text("export function work() {}\n")
    (tmp_path / f"entry{extension}").write_text(
        "import { work } from './selected';\nexport function entry(work) { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert call.target_id != "selected:work"
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(call.attributes)["binding_blocked"]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_export_alias_selects_the_underlying_declaration(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"selected{extension}").write_text(
        "function actual() {}\nfunction work() {}\nexport { actual as work };\n"
    )
    (tmp_path / f"entry{extension}").write_text(
        "import { work as invoke } from './selected';\nexport function entry() { invoke(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert call.target_id == "selected:actual"


@pytest.mark.parametrize("declaration", ["import type { work }", "import { type work }"])
def test_typescript_type_only_import_does_not_create_a_runtime_binding(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / "selected.ts").write_text("export function work() {}\n")
    (tmp_path / "entry.ts").write_text(
        f"{declaration} from './selected';\nexport function entry() {{ work(); }}\n"
    )
    graph = parse_directory(str(tmp_path), "typescript")
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(call.attributes)["binding_blocked"]


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
@pytest.mark.parametrize("exports", ["function work() {}", "export { work } from './other';"])
def test_unexported_or_reexported_names_do_not_bind_to_local_decoys(
    tmp_path: Path, language: str, extension: str, exports: str
) -> None:
    (tmp_path / f"selected{extension}").write_text(exports + "\n")
    (tmp_path / f"other{extension}").write_text("export function work() {}\n")
    (tmp_path / f"entry{extension}").write_text(
        "import { work } from './selected';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(call.attributes)["import_binding"]


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_nested_function_binding_takes_precedence_over_import(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"selected{extension}").write_text("export function work() {}\n")
    (tmp_path / f"entry{extension}").write_text(
        "import { work } from './selected';\n"
        "export function entry() { function work() {} work(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert call.target_id == "entry:entry.work"


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_named_import_resolves_a_directory_index(
    tmp_path: Path, language: str, extension: str
) -> None:
    selected = tmp_path / "selected"
    selected.mkdir()
    (selected / f"index{extension}").write_text("export const work = () => {};\n")
    (tmp_path / f"entry{extension}").write_text(
        "import { work } from './selected';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert call.target_id == "selected.index:work"


@pytest.mark.mutation_fast
def test_typescript_javascript_import_suffix_resolves_its_source(tmp_path: Path) -> None:
    (tmp_path / "selected.ts").write_text("export function work() {}\n")
    (tmp_path / "entry.ts").write_text(
        "import { work } from './selected.js';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), "typescript")
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert call.target_id == "selected:work"


@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
def test_dotted_source_basename_does_not_select_a_shorter_decoy(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"selected.v1{extension}").write_text("export function work() {}\n")
    (tmp_path / f"selected{extension}").write_text("export function work() {}\n")
    (tmp_path / f"entry{extension}").write_text(
        "import { work } from './selected.v1';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    target = graph.nodes[call.target_id]
    assert target.location.file_path == str(tmp_path / f"selected.v1{extension}")


@pytest.mark.mutation_fast
@pytest.mark.parametrize("language,extension", [("javascript", ".js"), ("typescript", ".ts")])
@pytest.mark.parametrize("hidden", ["outside", "vendor", "directory_symlink"])
def test_unselected_import_target_does_not_bind_to_an_inspected_same_stem(
    tmp_path: Path, language: str, extension: str, hidden: str
) -> None:
    selected = tmp_path / "inspected"
    selected.mkdir()
    (selected / f"base{extension}").write_text("export function work() {}\n")
    if hidden == "vendor":
        omitted = selected / "vendor"
        specifier = "./vendor/base"
    else:
        omitted = tmp_path / "outside"
        specifier = "../outside/base"
    omitted.mkdir()
    (omitted / f"base{extension}").write_text("export function work() {}\n")
    if hidden == "directory_symlink":
        (selected / "linked").symlink_to(omitted, target_is_directory=True)
        specifier = "./linked/base"
    (selected / f"entry{extension}").write_text(
        f"import {{ work }} from '{specifier}';\nexport function entry() {{ work(); }}\n"
    )
    graph = parse_directory(str(selected), language)
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert call.target_id != "base:work"


def test_typescript_selection_does_not_bind_an_excluded_javascript_import(tmp_path: Path) -> None:
    hidden = tmp_path / "hidden"
    hidden.mkdir()
    (hidden / "base.js").write_text("export function work() {}\n")
    (tmp_path / "base.ts").write_text("export function work() {}\n")
    (tmp_path / "entry.ts").write_text(
        "import { work } from './hidden/base.js';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), "typescript")
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert call.target_id != "base:work"


def test_single_file_import_has_no_selected_target_context(tmp_path: Path) -> None:
    (tmp_path / "base.js").write_text("export function work() {}\n")
    entry = tmp_path / "entry.js"
    entry.write_text("import { work } from './base';\nexport function entry() { work(); }\n")
    graph = parse_file(str(entry), "javascript")
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(call.attributes)["import_binding"]


def test_mixed_selection_uses_the_targets_planned_language_and_identity(tmp_path: Path) -> None:
    (tmp_path / "base.js").write_text("export function work() {}\n")
    (tmp_path / "base.ts").write_text("export function work() {}\n")
    (tmp_path / "entry.ts").write_text(
        "import { work } from './base.js';\nexport function entry() { work(); }\n"
    )
    graph = parse_directory(str(tmp_path), "typescript,javascript")
    call = next(edge for edge in graph.edges if edge.kind == EdgeKind.CALLS)
    target = graph.nodes[call.target_id]
    assert target.location.file_path == str(tmp_path / "base.js")
    assert target.origin == NodeOrigin.SOURCE
