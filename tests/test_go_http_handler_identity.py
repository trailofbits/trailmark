"""Go HTTP callback binding follows the written expression and its lexical owner."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_HANDLERS = """\
package api
import web "net/http"
func serve(w web.ResponseWriter, r *web.Request) { finish() }
func spare(w web.ResponseWriter, r *web.Request) {}
func finish() {}
"""


def _parse(path: Path, source: str) -> QueryEngine:
    (path / "routes.go").write_text(source)
    engine = QueryEngine.from_directory(str(path), language="go")
    assert not engine.parse_diagnostics()
    return engine


def _routes(engine: QueryEngine) -> list[dict]:
    return [e for e in engine.entrypoint_evidence() if e["rule"] == "go.route"]


@pytest.mark.parametrize(
    ("declaration", "receiver", "handler"),
    [
        ("", "router", "serve"),
        ("", "((router))", "((serve))"),
        ("", "router", "( /* keep */ serve )"),
        ("h := serve", "router", "h"),
        ("h := (serve)", "router", "(h)"),
        ("var h = serve", "router", "h"),
        ("var h web.HandlerFunc = ((serve))", "router", "h"),
        ("var h func(web.ResponseWriter,*web.Request) = serve", "router", "h"),
    ],
)
def test_grouping_and_local_alias_preserve_the_handler_and_registration(
    tmp_path: Path, declaration: str, receiver: str, handler: str
) -> None:
    site = f'{receiver}.HandleFunc("/run", {handler})'
    source = (
        _HANDLERS
        + f"""func setup() {{
    router := web.NewServeMux()
    {declaration}
    {site}
}}
"""
    )
    query = _parse(tmp_path, source)
    for engine in (query, QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)):
        assert [r["node_id"] for r in engine.attack_surface()] == ["routes:serve"]
        (route,) = _routes(engine)
        assert route["symbol"] == handler
        assert route["location"] == {
            "file_path": str(tmp_path / "routes.go"),
            "start_line": 9,
            "end_line": 9,
            "start_col": 4,
            "end_col": 4 + len(site),
        }
        assert route["arguments"] == ['"/run"']
        assert route["node_id"] == "routes:serve"
        assert route["binding"] == "resolved" and route["reported"] is True
        assert route["unresolved"] == ["registrar_semantics", "runtime_activation"]
        assert engine.entrypoint_paths_to("finish") == [["routes:serve", "routes:finish"]]
        assert not engine.callers_of("serve")


def test_handler_initializers_keep_their_own_lexical_scope(tmp_path: Path) -> None:
    source = (
        _HANDLERS
        + """func setup(router *web.ServeMux) {
    h := serve
    {
        serve := spare
        router.HandleFunc("/first", h)
        router.HandleFunc("/other", serve)
    }
    {
        h := spare
        router.HandleFunc("/inner", h)
    }
    router.HandleFunc("/last", h)
}
"""
    )
    engine = _parse(tmp_path, source)
    assert [(e["arguments"], e["symbol"], e["node_id"]) for e in _routes(engine)] == [
        (['"/first"'], "h", "routes:serve"),
        (['"/other"'], "serve", "routes:spare"),
        (['"/inner"'], "h", "routes:spare"),
        (['"/last"'], "h", "routes:serve"),
    ]


@pytest.mark.parametrize(
    "change",
    [
        "h = spare",
        "if ok { h = spare }",
        "if ok { (h), _ = spare, 0 }",
        "for _, h = range candidates {}",
        "select { case h = <-updates: default: }",
        "p := &((h)); *p = spare",
        "func() { h = spare }()",
        "h, other := spare, 0; _ = other",
    ],
)
def test_aliased_handler_writes_do_not_promote_the_initializer(tmp_path: Path, change: str) -> None:
    source = (
        _HANDLERS
        + f"""func setup(router *web.ServeMux, ok bool,
            candidates []web.HandlerFunc, updates chan web.HandlerFunc) {{
    h := serve
    {change}
    router.HandleFunc("/run", (h))
}}
"""
    )
    engine = _parse(tmp_path, source)
    assert not engine.attack_surface()
    (candidate,) = _routes(engine)
    assert (candidate["symbol"], candidate["node_id"], candidate["binding"]) == (
        "(h)",
        None,
        "unresolved",
    )


def test_alias_shadowed_by_type_switch_and_parameter(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        _HANDLERS
        + """var global = serve
func setup(router *web.ServeMux, value any) {
    h := serve
    switch h := value.(type) {
    case web.HandlerFunc: router.HandleFunc("/switch", h)
    }
    func(h web.HandlerFunc) { router.HandleFunc("/parameter", h) }(spare)
    router.HandleFunc("/package", global)
    router.HandleFunc("/outer", h)
}
""",
    )
    assert [(r["arguments"][0], r["node_id"]) for r in _routes(engine)] == [
        ('"/switch"', None),
        ('"/parameter"', None),
        ('"/package"', None),
        ('"/outer"', "routes:serve"),
    ]


def test_ambiguous_target_after_a_file_move_keeps_both_candidates(tmp_path: Path) -> None:
    source = """package api
import "net/http"
func attach() {
    h := serve
    http.HandleFunc("/run", h)
}
"""
    (tmp_path / "handlers.go").write_text(_HANDLERS)
    single = _parse(tmp_path, source)
    assert [s["node_id"] for s in single.attack_surface()] == ["handlers:serve"]
    (tmp_path / "duplicate.go").write_text(_HANDLERS)
    ambiguous = _parse(tmp_path, source)
    assert not ambiguous.attack_surface()
    assert {(r["symbol"], r["node_id"], r["binding"]) for r in _routes(ambiguous)} == {
        ("h", "handlers:serve", "ambiguous"),
        ("h", "duplicate:serve", "ambiguous"),
    }


def test_local_receiver_type_cannot_borrow_a_package_method_or_router(tmp_path: Path) -> None:
    source = (
        _HANDLERS
        + """type View struct{}
type Other struct{}
func (View) Show(w web.ResponseWriter, r *web.Request) {}
func (Other) Show(w web.ResponseWriter, r *web.Request) {}
type Holder struct { Router *web.ServeMux }
type Local struct{}
func (Local) HandleFunc(path string, callback web.HandlerFunc) {}
func setup(router *web.ServeMux) {
    v := View{}
    {
        type View = Other
        router.HandleFunc("/real", ((v).Show))
        inner := View{}
        router.HandleFunc("/local", inner.Show)
    }
    holder := Holder{router}
    holder.Router.HandleFunc("/before", serve)
    {
        type Holder struct { Router Local }
        shadow := Holder{}
        shadow.Router.HandleFunc("/fake", spare)
    }
}
"""
    )
    engine = _parse(tmp_path, source)
    assert {(r["arguments"][0], r["symbol"], r["node_id"]) for r in _routes(engine)} == {
        ('"/real"', "((v).Show)", "routes:View.Show"),
        ('"/local"', "inner.Show", None),
        ('"/before"', "serve", "routes:serve"),
    }
    assert {row["node_id"] for row in engine.attack_surface()} == {
        "routes:serve",
        "routes:View.Show",
    }


def test_alias_can_change_between_closure_definition_and_registration(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        _HANDLERS
        + """func setup() {
    h := serve
    install := func() { web.HandleFunc("/run", h) }
    h, n := spare, 1
    _ = n
    install()
}
""",
    )
    assert not engine.attack_surface()
    (route,) = _routes(engine)
    assert route["symbol"] == "h" and route["binding"] == "unresolved"


def test_receiver_shadowing_inside_a_type_switch(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        _HANDLERS
        + """type View struct{}
type Other struct{}
func (View) Show(w web.ResponseWriter, r *web.Request) {}
func (Other) Show(w web.ResponseWriter, r *web.Request) {}
type OtherRouter struct{}
func (OtherRouter) HandleFunc(path string, h web.HandlerFunc) {}
func setup(r *web.ServeMux, x any) {
    v := View{}
    switch v := x.(type) {
    case Other: r.HandleFunc("/shadow", v.Show)
    }
    switch r := x.(type) {
    case OtherRouter: r.HandleFunc("/fake", spare)
    }
    switch web := x.(type) {
    case OtherRouter: web.HandleFunc("/not-http", spare)
    }
    r.HandleFunc("/actual", v.Show)
}
""",
    )
    assert {(r["arguments"][0], r["node_id"]) for r in _routes(engine)} == {
        ('"/shadow"', None),
        ('"/actual"', "routes:View.Show"),
    }


def test_custom_function_types_and_chained_initializers_remain_unresolved(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        _HANDLERS
        + """type Callback func(web.ResponseWriter,*web.Request)
func (c *Callback) change() { *c = spare }
func setup() {
    var mutable Callback = serve
    mutable.change()
    one := serve
    two := one
    web.HandleFunc("/dynamic", mutable)
    web.HandleFunc("/chain", two)
}
""",
    )
    assert not engine.attack_surface()
    assert [(e["symbol"], e["binding"]) for e in _routes(engine)] == [
        ("mutable", "unresolved"),
        ("two", "unresolved"),
    ]


def test_method_alias_and_type_parameter_do_not_share_a_package_receiver(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        _HANDLERS
        + """type View struct{}
func (View) Show(w web.ResponseWriter, r *web.Request) {}
func setup(v View) {
    handler := v.Show
    web.Handle("/method", web.HandlerFunc(handler))
}
func setupGeneric[View interface{ Show(web.ResponseWriter, *web.Request) }](v View) {
    handler := v.Show
    web.HandleFunc("/generic", handler)
}
""",
    )
    assert [(r["symbol"], r["node_id"], r["binding"]) for r in _routes(engine)] == [
        ("handler", "routes:View.Show", "resolved"),
        ("handler", None, "unresolved"),
    ]
