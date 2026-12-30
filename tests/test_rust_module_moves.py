"""Module layout must preserve ownership, verification clauses and call bindings."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast

_BODY = """use super::gate;
#[cfg_attr(test, gate(x > 0))]
pub fn check(x: i32) -> i32 { x }
"""


@pytest.mark.parametrize("child", ["inline", "inner.rs", "inner/mod.rs"])
@pytest.mark.parametrize("call", ["checked", "inner::check", "crate::inner::check"])
def test_moved_contract_and_alias(tmp_path: Path, child: str, call: str) -> None:
    source = f"""use kani::requires as gate;
use inner::check as checked;
pub fn run(x: i32) -> i32 {{ {call}(x) }}
fn other() {{ steady(); }}
fn steady() {{}}
"""
    if child == "inline":
        source += "mod inner {\n" + _BODY + "}\n"
    else:
        source += "mod inner;\n"
        target = tmp_path / child
        target.parent.mkdir(exist_ok=True)
        target.write_text(_BODY)
    (tmp_path / "lib.rs").write_text(source)
    (tmp_path / "decoy.rs").write_text("pub fn checked() {} pub fn check() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    owner = {"inline": "lib.inner", "inner.rs": "inner", "inner/mod.rs": "inner.mod"}[child]
    key = f"{owner}:check"
    assert graph.nodes[key].name == "check"
    (clause,) = graph.annotations[key]
    assert (clause.source, clause.keyword, clause.description, clause.guards) == (
        "parser:kani",
        "requires",
        "gate(x > 0)",
        ("test",),
    )
    assert clause.location and clause.location.file_path == str(
        tmp_path / ("lib.rs" if child == "inline" else child)
    )
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    (site,) = restored.call_sites("lib:run")
    assert site["location"]["start_line"] == 3
    assert site["syntax"] == f"{call}(x)"
    assert site["bindings"] == [
        {"target_id": key, "confidence": "certain" if call == "checked" else "inferred"}
    ]
    assert restored.call_sites("lib:other")[0]["bindings"] == [
        {"target_id": "lib:steady", "confidence": "certain"}
    ]
    assert restored.annotations_of(key) == engine.annotations_of(key)


@pytest.mark.parametrize(
    "layout", ["missing", "ambiguous", "path", "conditional", "competing", "excluded", "cycle"]
)
def test_unknown_module_binding_cannot_use_a_namesake(tmp_path: Path, layout: str) -> None:
    declaration = {
        "path": '#[path="elsewhere.rs"] mod inner;',
        "conditional": "#[cfg(feature)] mod inner;",
        "competing": "mod inner; mod inner;",
    }.get(layout, "mod inner;")
    imports = (
        "use inner::check as checked;"
        if layout != "cycle"
        else "use a as checked; use checked as a;"
    )
    (tmp_path / "lib.rs").write_text(f"{declaration}\n{imports}\nfn run() {{ checked(); }}")
    (tmp_path / "decoy.rs").write_text("pub fn checked() {}")
    if layout != "missing":
        (tmp_path / "inner.rs").write_text("pub fn check() {}")
    if layout == "ambiguous":
        (tmp_path / "inner").mkdir()
        (tmp_path / "inner/mod.rs").write_text("pub fn check() {}")
    policy = SourcePolicy(
        (SourceRoot(str(tmp_path), "root"),), exclude=("inner.rs",) if layout == "excluded" else ()
    )
    graph, _ = count_work(
        lambda: parse_directory(str(tmp_path), "rust", strict=True, source_policy=policy),
        max_work=120_000,
    )
    (edge,) = [edge for edge in graph.edges if edge.kind.value == "calls"]
    assert (
        graph.nodes[edge.source_id].name == "run"
        and graph.nodes[edge.target_id].kind.value == "proxy"
    )
    assert dict(edge.attributes)["import_binding"] is True
    if layout == "excluded":
        assert graph.source_file_counts == {"rust": 2}


def test_nested_modules_resolve_relative_aliases_without_rebinding_locals(tmp_path: Path) -> None:
    (tmp_path / "lib.rs").write_text("""mod inner;
use kani::requires as gate;
fn root() {}
fn invoke() { use crate::inner::check as chosen; chosen(); }
""")
    (tmp_path / "inner.rs").write_text("""use crate::root as top;
use super::gate as rule;
fn root() {}
#[rule(true)] pub fn check() { top(); self::root(); crate::root(); }
mod child;
""")
    (tmp_path / "inner").mkdir()
    (tmp_path / "inner/child.rs").write_text("""use super::check as local;
fn run() { local(); super::super::root(); }
fn shadow(local: fn()) { local(); }
""")
    engine = QueryEngine.from_directory(str(tmp_path), "rust", strict=True)

    def targets(key: str) -> list[str]:
        return [site["bindings"][0]["target_id"] for site in engine.call_sites(key)]

    assert targets("lib:invoke") == ["inner:check"]
    assert targets("inner:check") == ["lib:root", "inner:root", "lib:root"]
    assert targets("inner.child:run") == ["inner:check", "lib:root"]
    assert targets("inner.child:shadow")[0].startswith("proxy.")
    assert engine.annotations_of("inner:check")[0]["source"] == "parser:kani"


def test_ambiguous_parents_do_not_lend_a_contract_or_a_call(tmp_path: Path) -> None:
    for name, framework in [("lib", "kani"), ("main", "hax_lib")]:
        (tmp_path / f"{name}.rs").write_text(
            f"use {framework}::requires as gate; mod inner; fn go() {{ inner::check(1); }}"
        )
    (tmp_path / "inner.rs").write_text(_BODY)
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert "inner:check" not in graph.annotations
    assert {e.source_id for e in graph.unresolved_calls()} == {"lib:go", "main:go"}


def test_cyclic_module_owners_are_not_containment_edges(tmp_path: Path) -> None:
    (tmp_path / "main.rs").write_text("mod lib; pub fn run() { lib::other(); }")
    (tmp_path / "lib.rs").write_text("mod main; pub fn other() { main::run(); }")
    graph, _ = count_work(
        lambda: parse_directory(str(tmp_path), "rust", strict=True), max_work=120_000
    )
    assert {e.source_id for e in graph.unresolved_calls()} == {"main:run", "lib:other"}
    assert all(e.target_id not in {"lib", "main"} for e in graph.edges)


@pytest.mark.parametrize(
    "definition",
    ["fn check() {}", "#[cfg(test)] pub fn check() {}", "pub fn check() {} pub fn check() {}"],
)
def test_inaccessible_or_competing_body_blocks_namesake(tmp_path: Path, definition: str) -> None:
    (tmp_path / "lib.rs").write_text("mod inner; use inner::check as run; fn caller() { run(); }")
    (tmp_path / "inner.rs").write_text(definition)
    (tmp_path / "other.rs").write_text("pub fn run() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    (edge,) = graph.unresolved_calls()
    assert edge.source_id == "lib:caller" and edge.location and edge.location.start_line == 1


def test_parent_contract_alias_preserves_body_and_guard_only_in_its_scope(tmp_path: Path) -> None:
    (tmp_path / "lib.rs").write_text("""mod inner;
use kani::{requires as gate, assume as expect};
use self::inner as nested;
use nested::check as checked;
fn run() { checked(1); }
""")
    (tmp_path / "inner.rs").write_text("""use super::{gate, expect};
#[gate(x > 0)] pub fn check(x: i32) { expect(x > 1); }
fn shadow(expect: fn(bool)) { expect(true); }
""")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert set(graph.annotations) == {"inner:check"}
    assert [(a.source, a.kind.value, a.description) for a in graph.annotations["inner:check"]] == [
        ("parser:kani", "precondition", "#[gate(x > 0)]"),
        ("parser:kani", "assumption", "expect(x > 1)"),
    ]
    assert [(e.source_id, e.target_id) for e in graph.edges if e.source_id == "lib:run"] == [
        ("lib:run", "inner:check")
    ]
    assert [(e.source_id, e.target_id) for e in graph.edges if e.target_id == "inner"] == [
        ("lib", "inner")
    ]


@pytest.mark.parametrize("exported", [True, False])
def test_local_import_shadows_outer_function_only_in_its_block(
    tmp_path: Path, exported: bool
) -> None:
    (tmp_path / "lib.rs").write_text("""#[allow(dead_code)]
mod inner;
fn chosen() {}
fn call() {
    { use crate::inner::check as chosen; chosen(); }
    chosen();
}
""")
    (tmp_path / "inner.rs").write_text(("pub(super) " if exported else "") + "fn check() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    inner, outer = QueryEngine.from_graph(graph).call_sites("lib:call")
    assert [s["location"]["start_line"] for s in (inner, outer)] == [5, 6]
    assert outer["bindings"] == [{"target_id": "lib:chosen", "confidence": "certain"}]
    if exported:
        assert inner["bindings"] == [{"target_id": "inner:check", "confidence": "certain"}]
    else:
        assert inner["bindings"][0]["target_id"].startswith("proxy.")


@pytest.mark.parametrize(
    ("layout", "target"),
    [
        ("inline", "lib.inner:check"),
        ("inner.rs", "inner:check"),
        ("inner/mod.rs", "inner.mod:check"),
    ],
)
def test_nearest_import_survives_module_move(tmp_path: Path, layout: str, target: str) -> None:
    body = "pub fn check() {}"
    module = "mod inner { " + body + " }" if layout == "inline" else "mod inner;"
    if layout != "inline":
        provider = tmp_path / layout
        provider.parent.mkdir(exist_ok=True)
        provider.write_text(body)
    (tmp_path / "lib.rs").write_text(
        module
        + """
mod outer { pub fn check() {} }
use outer::check as chosen;
pub fn run() {
    { use crate::inner::check as chosen; chosen(); }
    chosen();
}
pub fn reverse() {
    use crate::inner::check as chosen;
    { fn chosen() {} chosen(); }
    chosen();
}
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), "rust", strict=True)
    assert not engine.parse_diagnostics()
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    for caller, expectations in [
        ("lib:run", [(5, 41, target), (6, 4, "lib.outer:check")]),
        ("lib:reverse", [(10, 21, "lib:reverse.chosen"), (11, 4, target)]),
    ]:
        for site, (line, col, expected) in zip(
            restored.call_sites(caller), expectations, strict=True
        ):
            assert site["syntax"] == "chosen()"
            assert (site["location"]["start_line"], site["location"]["start_col"]) == (line, col)
            assert site["bindings"] == [{"target_id": expected, "confidence": "certain"}]


@pytest.mark.parametrize("block_alias", ["service", "r#type"])
def test_block_aliases_resolve_at_the_import_site(tmp_path: Path, block_alias: str) -> None:
    (tmp_path / "lib.rs").write_text(f"""mod inner;
mod service;
pub fn run() {{
    use {block_alias}::check as chosen;
    use crate::inner as {block_alias};
    {{ use crate::service as {block_alias}; chosen(); {block_alias}::check(); }}
    chosen();
    {block_alias}::check();
}}
""")
    for name in ("inner", "service"):
        (tmp_path / f"{name}.rs").write_text("pub fn check() {}")
    engine = QueryEngine.from_directory(str(tmp_path), "rust", strict=True)
    assert not engine.parse_diagnostics()
    sites = engine.call_sites("lib:run")
    assert [s["location"]["start_line"] for s in sites] == [6, 6, 7, 8]
    assert [(s["syntax"], s["bindings"]) for s in sites] == [
        ("chosen()", [{"target_id": "inner:check", "confidence": "certain"}]),
        (f"{block_alias}::check()", [{"target_id": "service:check", "confidence": "inferred"}]),
        ("chosen()", [{"target_id": "inner:check", "confidence": "certain"}]),
        (f"{block_alias}::check()", [{"target_id": "inner:check", "confidence": "inferred"}]),
    ]


@pytest.mark.parametrize(
    ("layout", "target"),
    [("inline", "lib.inner:check"), ("inner.rs", "inner:check"), ("missing", None)],
)
def test_nested_alias_cannot_rebind_an_earlier_import(
    tmp_path: Path, layout: str, target: str | None
) -> None:
    module = "mod inner { pub fn check() {} }" if layout == "inline" else "mod inner;"
    if layout == "inner.rs":
        (tmp_path / layout).write_text("pub fn check() {}")
    (tmp_path / "lib.rs").write_text(
        module
        + """
mod alt { pub fn check() {} }
use inner as service;
pub fn run() {
    use service::check as chosen;
    {
        use crate::alt as service;
        chosen();
        service::check();
    }
    chosen();
}
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), "rust", strict=True)
    assert not engine.parse_diagnostics()
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    inner, direct, outer = restored.call_sites("lib:run")
    assert [site["location"]["start_col"] for site in (inner, direct, outer)] == [8, 8, 4]
    assert direct["syntax"] == "service::check()" and direct["location"]["start_line"] == 9
    assert direct["bindings"] == [{"target_id": "lib.alt:check", "confidence": "inferred"}]
    for site, line in [(inner, 8), (outer, 11)]:
        assert site["syntax"] == "chosen()" and site["location"]["start_line"] == line
        (binding,) = site["bindings"]
        if target:
            assert binding == {"target_id": target, "confidence": "certain"}
        else:
            assert binding == {
                "target_id": "proxy.unresolved:service::check",
                "confidence": "certain",
            }


@pytest.mark.parametrize("inline", [False, True])
@pytest.mark.parametrize("value", ["parameter", "local"])
def test_import_shadows_an_outer_value_but_keeps_nearer_bindings(
    tmp_path: Path, value: str, inline: bool
) -> None:
    module = "mod inner { pub fn check() {} }" if inline else "mod inner;"
    if not inline:
        (tmp_path / "inner.rs").write_text("pub fn check() {}")
    argument = "chosen: fn()" if value == "parameter" else ""
    local = "let chosen = || {};" if value == "local" else ""
    (tmp_path / "lib.rs").write_text(f"""{module}
pub fn run({argument}) {{
    {local}
    chosen();
    {{
        use crate::inner::check as chosen;
        chosen();
        let callback = |chosen: fn()| chosen();
        let chosen = || {{}};
        chosen();
    }}
    chosen();
}}
""")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert not graph.parse_diagnostics
    calls = [
        edge
        for edge in graph.edges
        if edge.kind.value == "calls" and not dict(edge.attributes).get("deferred")
    ]
    assert len(calls) == 5
    by_site = {
        (edge.location.start_line, edge.location.start_col): edge for edge in calls if edge.location
    }
    imported = by_site[7, 8]
    assert imported.source_id == "lib:run"
    assert imported.target_id == ("lib.inner:check" if inline else "inner:check")
    assert imported.confidence.value == "certain" and not imported.attributes
    for site in ((4, 4), (8, 38), (10, 8), (12, 4)):
        edge = by_site[site]
        assert edge.source_id == ("lib:run.$lambda@8_23" if site == (8, 38) else "lib:run")
        assert graph.nodes[edge.target_id].kind.value == "proxy"
        assert edge.confidence.value == "uncertain" and dict(edge.attributes)["binding_blocked"]


@pytest.mark.parametrize(
    ("alias", "local", "call"),
    [
        ("r#type", "r#type", "r#type"),
        ("chosen", "r#chosen", "chosen"),
        ("r#chosen", "chosen", "r#chosen"),
    ],
)
def test_raw_spelling_respects_value_shadowing(
    tmp_path: Path, alias: str, local: str, call: str
) -> None:
    (tmp_path / "inner.rs").write_text("pub fn check() {}")
    (tmp_path / "lib.rs").write_text(f"""mod inner;
pub fn run() {{
    use crate::inner::check as {alias};
    {call}();
    let {local} = || {{}};
    {call}();
}}
""")
    engine = QueryEngine.from_directory(str(tmp_path), "rust", strict=True)
    assert not engine.parse_diagnostics()
    before, after = [site for site in engine.call_sites("lib:run") if site["syntax"]]
    assert before["syntax"] == after["syntax"] == f"{call}()"
    assert [site["location"]["start_line"] for site in (before, after)] == [4, 6]
    assert before["bindings"] == [{"target_id": "inner:check", "confidence": "certain"}]
    (binding,) = after["bindings"]
    assert binding["target_id"].startswith("proxy.") and binding["confidence"] == "uncertain"


@pytest.mark.parametrize(
    "imports",
    [
        "use a::b as chosen; use chosen::c as a;",
        "use crate::a as chosen; use crate::b as chosen;",
        "#[cfg(test)] use crate::missing as chosen;",
    ],
)
def test_unavailable_block_import_blocks_fallback(tmp_path: Path, imports: str) -> None:
    (tmp_path / "lib.rs").write_text(
        f"fn chosen() {{}}\npub fn run() {{\n    {{ {imports} chosen(); }}\n    chosen();\n}}"
    )
    graph, _ = count_work(
        lambda: parse_directory(str(tmp_path), "rust", strict=True), max_work=120_000
    )
    assert not graph.parse_diagnostics
    (edge,) = graph.unresolved_calls()
    assert edge.source_id == "lib:run" and edge.location and edge.location.start_line == 3
    assert dict(edge.attributes)["import_binding"] is True
    _, control = QueryEngine.from_graph(graph).call_sites("lib:run")
    assert control["location"]["start_line"] == 4
    assert control["bindings"] == [{"target_id": "lib:chosen", "confidence": "certain"}]


@pytest.mark.parametrize("present", [True, False])
def test_raw_import_alias_never_selects_namesake(tmp_path: Path, present: bool) -> None:
    (tmp_path / "lib.rs").write_text("""mod inner;
use inner::check as r#type;
pub fn run() { r#type(); }
mod decoy;
""")
    if present:
        (tmp_path / "inner.rs").write_text("pub fn check() {}")
    (tmp_path / "decoy.rs").write_text("pub fn r#type() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    (site,) = QueryEngine.from_graph(graph).call_sites("lib:run")
    assert (site["syntax"], site["location"]["start_line"], site["location"]["start_col"]) == (
        "r#type()",
        3,
        15,
    )
    if present:
        assert site["bindings"] == [{"target_id": "inner:check", "confidence": "certain"}]
    else:
        (edge,) = graph.unresolved_calls()
        assert edge.target_id == site["bindings"][0]["target_id"]
        assert dict(edge.attributes)["import_binding"] is True


@pytest.mark.parametrize("decoy", ["", "use hax_lib::requires as gate;"])
@pytest.mark.parametrize("moved", [False, True])
def test_cfg_module_keeps_its_crate_imports(tmp_path: Path, moved: bool, decoy: str) -> None:
    imports = "use kani::requires as gate;\nmod provider;\nmod decoy;\n"
    body = (
        decoy
        + """
#[cfg(test)]
mod tests {
    use crate::gate;
    use crate::provider::check as chosen;
    #[gate(true)]
    fn nested() { chosen(); }
}
"""
    )
    lib = tmp_path / "lib.rs"
    origin = tmp_path / "inner.rs" if moved else lib
    owner = "inner.tests:nested" if moved else "lib.inner.tests:nested"
    if moved:
        lib.write_text(imports + "mod inner;\n")
        origin.write_text(body)
    else:
        lib.write_text(imports + "mod inner { " + body + "}\n")
    (tmp_path / "provider.rs").write_text("pub fn check() {}")
    (tmp_path / "decoy.rs").write_text("pub fn chosen() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert not graph.parse_diagnostics
    (clause,) = graph.annotations[owner]
    assert (clause.source, clause.kind.value, clause.description, clause.guards) == (
        "parser:kani",
        "precondition",
        "#[gate(true)]",
        ("test",),
    )
    assert clause.location and clause.location.file_path == str(origin)
    assert clause.location.start_line == (6 if moved else 9)
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.annotations_of(owner) == engine.annotations_of(owner)
    (site,) = restored.call_sites(owner)
    assert (site["location"]["start_line"], site["location"]["start_col"]) == (
        7 if moved else 10,
        18,
    )
    assert site["bindings"] == [{"target_id": "provider:check", "confidence": "certain"}]


def test_lexical_methods_and_closer_globs_survive_import_expansion(tmp_path: Path) -> None:
    (tmp_path / "inner.rs").write_text("pub fn check() {}")
    (tmp_path / "lib.rs").write_text("""mod inner;
mod items { pub struct Thing; impl Thing { pub fn work() {} } }
pub fn run() {
    use crate::inner::check as chosen;
    use crate::items::Thing as Local;
    Local::work();
    { mod local { pub fn chosen() {} } use local::*; chosen(); }
    chosen();
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), "rust", strict=True)
    sites = engine.call_sites("lib:run")
    assert [(s["location"]["start_line"], s["bindings"]) for s in sites] == [
        (6, [{"target_id": "lib.items:Thing.work", "confidence": "inferred"}]),
        (7, [{"target_id": "lib:run.local.chosen", "confidence": "certain"}]),
        (8, [{"target_id": "inner:check", "confidence": "certain"}]),
    ]


def test_competing_inline_modules_keep_crate_root_but_block_call_fallback(tmp_path: Path) -> None:
    (tmp_path / "lib.rs").write_text("use kani::requires as gate; mod inner; mod decoy;")
    (tmp_path / "inner.rs").write_text("""use hax_lib::requires as gate;
pub fn check() {}
#[cfg(test)] mod tests {
    use crate::gate;
    use crate::inner::check as chosen;
    #[gate(true)] fn run() { chosen(); }
}
#[cfg(not(test))] mod tests {}
""")
    (tmp_path / "decoy.rs").write_text("pub fn chosen() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    (edge,) = graph.unresolved_calls()
    assert edge.source_id == "inner.tests:run" and edge.location and edge.location.start_line == 6
    assert dict(edge.attributes)["import_binding"] is True
    (clause,) = graph.annotations[edge.source_id]
    assert (clause.source, clause.guards) == ("parser:kani", ("test",))


def test_conditional_inline_module_does_not_select_a_child_file(tmp_path: Path) -> None:
    (tmp_path / "lib.rs").write_text("""#[cfg(test)]
mod tests {
    mod child;
    fn run() { child::check(); }
}
""")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/child.rs").write_text("pub fn check() {}")
    graph = parse_directory(str(tmp_path), "rust", strict=True)
    assert "tests.child:check" in graph.nodes
    (edge,) = graph.unresolved_calls()
    assert edge.source_id == "lib.tests:run" and edge.location and edge.location.start_line == 4
    assert dict(edge.attributes)["import_binding"] is True
    assert all(e.target_id != "tests.child" for e in graph.edges)
