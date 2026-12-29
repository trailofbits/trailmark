"""Rust HTTP registration expressions retain their source site and lexical target."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_BUILDERS = [
    ("axum", "use axum::{Router,routing::get};", 'Router::new().route("/run", get(H))', "GET"),
    ("actix-web", "use actix_web::web;", "web::get().to(H)", "GET"),
    ("warp", "use warp::Filter;", 'warp::path("run").map(H)', "map"),
]


def _parse(tmp_path: Path, source: str) -> QueryEngine:
    (tmp_path / "routes.rs").write_text(source)
    query = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert query.parse_diagnostics() == []
    return query


def _registrations(query: QueryEngine) -> list[dict]:
    return [m for m in query.entrypoint_evidence() if m["rule"].endswith(".route")]


@pytest.mark.parametrize(("family", "imports", "action", "method"), _BUILDERS)
@pytest.mark.parametrize(
    ("initializer", "handler"),
    [
        ("", "serve"),
        ("", "((/* real */ serve))"),
        ("let local = serve;", "local"),
        ("let serve = serve;", "serve"),
        ("let local = (serve); let serve = spare;", "(local)"),
    ],
)
def test_written_handler_and_target_are_independent(
    tmp_path: Path,
    family: str,
    imports: str,
    action: str,
    method: str,
    initializer: str,
    handler: str,
) -> None:
    prefix = "" if family == "warp" else "async "
    site = action.replace("H", handler)
    statement = "let _: Router = " if family == "axum" else ""
    engine = _parse(
        tmp_path,
        f"""{imports}
{prefix}fn serve() -> &'static str {{ "serve" }}
{prefix}fn spare() -> &'static str {{ "spare" }}
fn setup() {{
    {initializer}
    {statement}{site};
}}
""",
    )
    for q in (engine, QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)):
        assert [s["node_id"] for s in q.attack_surface()] == ["routes:serve"]
        (marker,) = _registrations(q)
        assert (marker["rule"], marker["binding"], marker["reported"]) == (
            family + ".route",
            "resolved",
            True,
        )
        assert marker["symbol"] == handler
        assert marker["node_id"] == "routes:serve"
        assert marker["details"] == {"framework": family, "method": method}
        assert marker["arguments"] == (['"/run"'] if family == "axum" else [])
        assert marker["unresolved"] == ["registrar_semantics", "runtime_activation"]
        start = 4 + len(statement)
        assert marker["location"] == {
            "file_path": str(tmp_path / "routes.rs"),
            "start_line": 6,
            "start_col": start,
            "end_line": 6,
            "end_col": start + len(site),
        }
        assert q.callers_of("serve") == []


@pytest.mark.parametrize(("family", "imports", "action", "method"), _BUILDERS)
def test_alias_of_imported_function_tracks_the_selected_module(
    tmp_path: Path, family: str, imports: str, action: str, method: str
) -> None:
    prefix = "" if family == "warp" else "async "
    for name in ("left", "right"):
        (tmp_path / f"{name}.rs").write_text(
            f"""pub {prefix}fn show() -> &'static str {{ "{name}" }}"""
        )
    statement = "let _: Router = " if family == "axum" else ""
    for name in ("left", "right"):
        query = _parse(
            tmp_path,
            f"""{imports}
use crate::{name} as page;
fn setup() {{
    let handler = (page::show);
    {statement}{action.replace("H", "(handler)")};
}}
""",
        )
        assert [row["node_id"] for row in query.attack_surface()] == [name + ":show"]
        (reg,) = _registrations(query)
        assert (reg["node_id"], reg["symbol"], reg["details"]["method"]) == (
            name + ":show",
            "(handler)",
            method,
        )
        assert reg["location"]["start_line"] == 5


@pytest.mark.parametrize(
    ("imports", "action", "method"),
    [
        (
            "use axum::{Router,routing::get};",
            'Router::new().route("/run", ((get(serve))).post(spare))',
            "GET",
        ),
        ("use axum::{Router,routing::get};", 'Router::new().route("/run", (get)(serve))', "GET"),
        ("use axum::Router;", "((Router::new())).fallback(serve)", "FALLBACK"),
        ("use actix_web::web;", "((web::get())).to(serve)", "GET"),
        ("use actix_web::web;", "(web::get)().to(serve)", "GET"),
        ("use warp::Filter;", '((warp::path("run"))).map(serve)', "map"),
        ("use warp::Filter;", '(warp::path)("run").map(serve)', "map"),
    ],
)
def test_grouped_builders_do_not_lose_the_outer_route(
    tmp_path: Path, imports: str, action: str, method: str
) -> None:
    prefix = "" if method == "map" else "async "
    statement = "let _: Router = " if "Router" in imports else ""
    engine = _parse(
        tmp_path,
        f"""{imports}
{prefix}fn serve() -> &'static str {{ "serve" }}
{prefix}fn spare() -> &'static str {{ "spare" }}
fn setup() {{ {statement}{action}; }}
""",
    )
    expected = {("routes:serve", method)}
    if "post(spare)" in action:
        expected.add(("routes:spare", "POST"))
    assert {(r["node_id"], r["details"]["method"]) for r in _registrations(engine)} == expected


@pytest.mark.parametrize(
    "binding",
    [
        "let mut selected = serve; selected = serve;",
        "let alias = serve; let selected = alias;",
        "let r#serve = serve; let selected = serve;",
        "let selected = if cfg!(unix) { serve } else { serve };",
        "let selected = choose();",
        "let (selected,) = (serve,);",
    ],
)
def test_handler_values_requiring_more_than_one_immutable_binding_stay_unresolved(
    tmp_path: Path, binding: str
) -> None:
    q = _parse(
        tmp_path,
        f"""use warp::Filter;
fn serve() -> &'static str {{ "serve" }}
fn choose() -> fn() -> &'static str {{ serve }}
fn setup() {{
    {binding}
    warp::get().map((selected));
}}
""",
    )
    assert not q.attack_surface()
    (mark,) = _registrations(q)
    assert (mark["node_id"], mark["binding"], mark["symbol"]) == (None, "unresolved", "(selected)")


@pytest.mark.parametrize(
    "pattern",
    [
        "if let Some(selected) = Some(other)",
        "if let Some(r#selected) = Some(other)",
        "for selected in [other]",
        "while let Some(selected) = Some(other)",
    ],
)
def test_inner_pattern_cannot_capture_the_outer_handler(tmp_path: Path, pattern: str) -> None:
    q = _parse(
        tmp_path,
        f"""use warp::Filter;
fn serve() -> &'static str {{ "serve" }}
fn other() -> &'static str {{ "other" }}
fn setup() {{
    let selected = serve;
    {pattern} {{
        warp::path("inner").map(selected);
        return;
    }}
    warp::path("outer").map(selected);
}}
""",
    )
    assert [
        (m["node_id"], m["binding"], m["location"]["start_line"]) for m in _registrations(q)
    ] == [(None, "unresolved", 7), ("routes:serve", "resolved", 10)]


def test_imported_alias_retains_duplicate_source_candidates(tmp_path: Path) -> None:
    (tmp_path / "pages").mkdir()
    callback = 'pub async fn serve() -> &\'static str { "hello" }'
    for file in (tmp_path / "pages.rs", tmp_path / "pages/mod.rs"):
        file.write_text(callback)
    q = _parse(
        tmp_path,
        """use actix_web::web;
use crate::pages;
fn setup() {
    let handler = pages::serve;
    web::get().to(handler);
}
""",
    )
    assert not q.attack_surface()
    assert {(r["symbol"], r["binding"], r["node_id"]) for r in _registrations(q)} == {
        ("handler", "ambiguous", "pages:serve"),
        ("handler", "ambiguous", "pages.mod:serve"),
    }


def test_nested_item_and_parameter_do_not_inherit_a_local_handler(tmp_path: Path) -> None:
    q = _parse(
        tmp_path,
        """use warp::Filter;
fn serve() -> &'static str { "serve" }
fn other() -> &'static str { "other" }
fn setup() {
    let picked = serve;
    {
        warp::get().map(picked);
        fn picked() -> &'static str { "block" }
    }
    let register = |picked: fn() -> &'static str| { warp::get().map(picked); };
    register(other);
    warp::get().map(picked);
}
""",
    )
    assert [
        (m["node_id"], m["binding"], m["location"]["start_line"]) for m in _registrations(q)
    ] == [(None, "unresolved", 7), (None, "unresolved", 10), ("routes:serve", "resolved", 12)]


def test_grouped_closure_keeps_its_body_and_ignores_iterator_maps(tmp_path: Path) -> None:
    q = _parse(
        tmp_path,
        """use warp::Filter;
fn render() -> &'static str { "render" }
fn setup() {
    ((warp::get())).map((|| render()));
    let _ = [()].iter().map((|_| render())).next();
}
""",
    )
    (registration,) = _registrations(q)
    owner = "routes:setup.$lambda@4_25"
    assert registration["symbol"] == "(|| render())"
    assert registration["node_id"] == owner
    assert q.entrypoint_paths_to("render") == [[owner, "routes:render"]]
    assert not q.paths_between("routes:setup", "routes:render", max_depth=1)


def test_raw_identifier_rebinds_the_same_local_name(tmp_path: Path) -> None:
    q = _parse(
        tmp_path,
        """use warp::Filter;
fn serve() -> &'static str { "serve" }
fn spare() -> &'static str { "spare" }
fn setup() {
    let selected = serve;
    warp::get().map(r#selected);
    let r#selected = spare;
    warp::get().map(selected);
}
""",
    )
    assert [
        (m["node_id"], m["symbol"], m["location"]["start_line"]) for m in _registrations(q)
    ] == [("routes:serve", "r#selected", 6), ("routes:spare", "selected", 8)]
