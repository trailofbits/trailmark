"""OpenAPIHono registers a route definition, its request handler and an optional hook."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_APP = """import { OpenAPIHono as App, createRoute as describe } from '@hono/zod-openapi';
const app = new App();
function serve(c) {return c.text('serve');}
function other(c) {return c.text('other');}
function validate(result, c) {}
"""
_CONFIG = "{method: 'get', path: '/users/{id}', responses: {200: {description: 'OK'}}}"


def _engine(root: Path, source: str, suffix: str = "ts") -> QueryEngine:
    (root / f"app.{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(root), language="auto")
    assert engine.parse_diagnostics() == []
    return engine


def _sites(engine: QueryEngine, handler: str) -> list[dict]:
    return [fact for fact in engine.entrypoint_evidence(handler) if fact["rule"] == "hono.route"]


@pytest.mark.parametrize("suffix", ["js", "jsx", "mjs", "ts", "tsx"])
@pytest.mark.parametrize("handler", ["serve", "other"])
def test_openapi_handler_identity_and_registration_site(
    tmp_path: Path, suffix: str, handler: str
) -> None:
    call = f"app.openapi(spec, {handler}, validate)"
    src = _APP + f"const spec = describe({_CONFIG});\nfunction install() {{\n  {call};\n}}\n"
    engine = _engine(tmp_path, src, suffix)
    owner = "app:" + handler
    [entry] = engine.attack_surface()
    assert entry["node_id"] == owner
    assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "api",
        "untrusted_external",
        "high",
    )
    assert entry["description"] == "Hono HTTP route handler"
    [fact] = _sites(engine, owner)
    assert (fact["node_id"], fact["symbol"], fact["binding"]) == (owner, handler, "resolved")
    assert fact["reported"] is True
    assert fact["location"] == {
        "file_path": str(tmp_path / f"app.{suffix}"),
        "start_line": 8,
        "start_col": 2,
        "end_line": 8,
        "end_col": 2 + len(call),
    }
    assert fact["details"] == {"framework": "hono", "method": "GET", "path": "/users/{id}"}
    assert fact["arguments"] == ["'/users/{id}'"]
    assert fact["unresolved"] == ["registrar_semantics", "runtime_activation"]
    assert engine.entrypoint_candidates() == []
    for fn in ("serve", "other", "validate"):
        assert engine._store.find_node_id(fn) == "app:" + fn
        assert engine.paths_between("install", fn) == []
        if fn != handler:
            assert _sites(engine, fn) == []
    replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert _sites(replay, owner) == [fact]


@pytest.mark.parametrize(
    ("setup", "definition", "suffix"),
    [
        (
            "import * as web from '@hono/zod-openapi'; const app = new web.OpenAPIHono();",
            f"web.createRoute({_CONFIG})",
            "ts",
        ),
        (
            "const { OpenAPIHono, createRoute } = require('@hono/zod-openapi');"
            "const app = new OpenAPIHono();",
            f"createRoute({_CONFIG})",
            "cjs",
        ),
        (_APP, _CONFIG, "js"),
        (_APP + f"const config = {_CONFIG} as const;", "config", "ts"),
        (_APP + f"const config = {_CONFIG}; const spec = describe(config);", "spec", "ts"),
    ],
)
def test_openapi_configs_and_chains_keep_existing_verbs(
    tmp_path: Path, setup: str, definition: str, suffix: str
) -> None:
    source = (
        setup + "\nfunction respond(c) {return c.text('ok');}\n"
        f"app.basePath('/api').openapi({definition}, respond).post('/write', respond);\n"
    )
    engine = _engine(tmp_path, source, suffix)
    assert [item["node_id"] for item in engine.attack_surface()] == ["app:respond"]
    facts = _sites(engine, "respond")
    assert len(facts) == 2
    assert {(e["details"]["method"], e["details"]["path"]) for e in facts} == {
        ("GET", "/users/{id}"),
        ("POST", "/write"),
    }


def test_typed_openapi_receiver_with_moved_callback_and_dynamic_schema(tmp_path: Path) -> None:
    (tmp_path / "lib.ts").write_text("export function serve(c) { return c.text('ok'); }")
    engine = _engine(
        tmp_path,
        """
import type { OpenAPIHono as Router } from '@hono/zod-openapi';
import { serve as selected } from './lib.js';
function install(app: Router, method: string, path: string) {
  app.openapi({method, path, responses: {}}, selected);
}
""",
    )
    assert [item["node_id"] for item in engine.attack_surface()] == ["lib:serve"]
    [fact] = _sites(engine, "lib:serve")
    assert fact["details"] == {"framework": "hono", "method": "dynamic", "path": None}
    assert fact["arguments"] == ["path"]
    assert fact["symbol"] == "selected"
    assert fact["location"]["file_path"] == str(tmp_path / "app.ts")
    assert fact["unresolved"] == [
        "route_path",
        "route_method",
        "registrar_semantics",
        "runtime_activation",
    ]


def test_openapi_unknown_handler_retains_only_one_candidate(tmp_path: Path) -> None:
    engine = _engine(tmp_path, _APP + f"app.openapi(describe({_CONFIG}), unknown, validate);")
    assert engine.attack_surface() == []
    [site] = engine.entrypoint_candidates()
    assert (site["rule"], site["node_id"], site["symbol"]) == ("hono.route", None, "unknown")
    assert site["binding"] == "unresolved"
    assert site["unresolved"] == [
        "handler_binding",
        "registrar_semantics",
        "runtime_activation",
    ]


@pytest.mark.parametrize(
    "setup",
    [
        "import { Hono } from 'hono'; const app = new Hono();",
        "import { OpenAPIHono as App } from 'other'; const app = new App();",
        "import type { OpenAPIHono as App } from '@hono/zod-openapi'; const app = new App();",
        "class OpenAPIHono {} const app = new OpenAPIHono();",
        _APP + "app.openapi = local;",
        _APP + "const alias = app; alias.openapi = local;",
    ],
)
def test_openapi_requires_a_matching_receiver(tmp_path: Path, setup: str) -> None:
    source = setup + f"\nfunction respond() {{}}\napp.openapi({_CONFIG}, respond);"
    engine = _engine(tmp_path, source)
    assert engine._store.find_node_id("respond") == "app:respond"
    assert engine.attack_surface() == []
    assert engine.entrypoint_candidates() == []


@pytest.mark.parametrize(
    "statement",
    [
        f"app.openapi(fake({_CONFIG}), serve);",
        f"function register(describe) {{ app.openapi(describe({_CONFIG}), serve); }}",
        f"const spec = describe({_CONFIG}); spec.path='/other'; app.openapi(spec, serve);",
        f"const spec = describe({_CONFIG}); const alias=spec;"
        "alias.method='post'; app.openapi(spec, serve);",
        f"let spec = describe({_CONFIG}); app.openapi(spec, serve);",
        f"app.openapi(spec, serve); const spec = describe({_CONFIG});",
        f"app.openapi(describe({_CONFIG}));",
        f"app.openapi(describe({_CONFIG}), serve, other, validate);",
        f"app.openapi(...[{_CONFIG}, serve]);",
        "app.openapi({method:'get', path:'/ok', ...rest}, serve);",
        "app.openapi({method:'get', path:'/ok', path:'/other'}, serve);",
        "app.openapi({method:'get'}, serve);",
        "app.openapi({path:'/ok'}, serve);",
        f"app.route('/prefix', describe({_CONFIG}));",
    ],
)
def test_openapi_unsupported_configurations_do_not_guess_a_handler(
    tmp_path: Path, statement: str
) -> None:
    engine = _engine(tmp_path, _APP + statement)
    assert engine._store.find_node_id("serve") == "app:serve"
    assert engine.attack_surface() == []
    assert engine.entrypoint_candidates() == []


def test_openapi_distinct_sites_include_hidden_routes_and_inline_handlers(tmp_path: Path) -> None:
    src = (
        _APP
        + """app.openapi(describe({method:'post', path:'/first', responses:{}}), serve)
   .openapi({method:'put', path:'/second', responses:{}, hide:true}, serve);
app.openapi({method:'patch', path:'/third', responses:{}}, c => c.text('inline'), validate);
"""
    )
    engine = _engine(tmp_path, src)
    surface = {item["node_id"] for item in engine.attack_surface()}
    [inline] = surface - {"app:serve"}
    assert inline.startswith("app:$lambda@8_")
    assert _sites(engine, inline)[0]["symbol"] == "c => c.text('inline')"
    sites = _sites(engine, "serve")
    assert len(sites) == 2
    assert {
        (site["details"]["method"], site["details"]["path"], site["location"]["end_line"])
        for site in sites
    } == {("POST", "/first", 6), ("PUT", "/second", 7)}


def test_openapi_replaced_method_breaks_fluent_chain(tmp_path: Path) -> None:
    source = (
        _APP + f"app['openapi'] = replacement;\napp.openapi({_CONFIG}, serve).get('/no', other);"
    )
    assert _engine(tmp_path, source).attack_surface() == []
