"""Exercise HTTP registrations through the JS/TS parser and public query API."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(tmp_path: Path, source: str, suffix: str = ".ts") -> QueryEngine:
    (tmp_path / f"app{suffix}").write_text(source)
    return QueryEngine.from_directory(str(tmp_path), language="auto")


@pytest.mark.parametrize("suffix", [".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"])
def test_express_middleware_routes_and_getter(tmp_path: Path, suffix: str) -> None:
    engine = _engine(
        tmp_path,
        """
const express = require('express');
const app = express();
const router = express.Router();
function log() {}
function work() {}
function handler() { work(); }
function register() {
    const alias = router;
    alias.route('/users').get(log, handler).post(() => work());
    app.use('/v1', router);
    app.get('/health', handler);
    app.get('setting').post('/not-a-route', work);
}
""",
        suffix,
    )
    surface = engine.attack_surface()
    assert len(surface) == 3
    assert all(entry["description"] == "Express HTTP route handler" for entry in surface)
    assert {entry["node_id"] for entry in surface} >= {"app:handler", "app:log"}
    assert len(engine.entrypoint_paths_to("work")) == 2
    assert not engine.paths_between("register", "handler")
    facts = [e for e in engine.entrypoint_evidence() if e["rule"] == "express.route"]
    assert len(facts) == 4
    assert {(fact["details"]["method"], fact["details"]["path"]) for fact in facts} == {
        ("GET", "/users"),
        ("POST", "/users"),
        ("GET", "/health"),
    }


@pytest.mark.parametrize(
    ("source", "framework", "method", "path"),
    [
        (
            "import web from 'express'; web().use('/logs', handler);",
            "express",
            "ALL",
            "/logs",
        ),
        (
            "import { Router as R } from 'express'; R().patch('/a', handler);",
            "express",
            "PATCH",
            "/a",
        ),
        (
            "const {Router: R} = require('express'); new R().put('/a', handler);",
            "express",
            "PUT",
            "/a",
        ),
        (
            "const {Router} = require('express'); Router().post('/a', handler);",
            "express",
            "POST",
            "/a",
        ),
        (
            "import * as web from 'fastify'; web.fastify().get('/a', { handler });",
            "fastify",
            "GET",
            "/a",
        ),
        (
            "import Koa from 'koa'; new Koa().use(handler);",
            "koa",
            "ALL",
            None,
        ),
        (
            "import Router from '@koa/router'; new Router().del('name', '/a', handler);",
            "koa",
            "DELETE",
            "/a",
        ),
        (
            "const Router = require('koa-router'); new Router().prefix('/v1').get('/a', handler);",
            "koa",
            "GET",
            "/a",
        ),
        (
            "import { Hono as Web } from 'hono'; new Web().basePath('/v1').get('/a', handler);",
            "hono",
            "GET",
            "/a",
        ),
        ("Deno.serve({ port: 8000 }, handler);", "deno", "ALL", None),
        ("Bun.serve({ fetch: handler, error: other });", "bun", "ALL", None),
        ("import http from 'node:http'; http.createServer(handler);", "node", "ALL", None),
        ("import * as s from 'https'; s.createServer(opts, handler);", "node", "ALL", None),
        ("import {createServer as make} from 'http'; make(handler);", "node", "ALL", None),
        ("var tls = require('https'); tls.createServer(opts, handler);", "node", "ALL", None),
        (
            "const {createServer} = require('node:http'); createServer(handler);",
            "node",
            "ALL",
            None,
        ),
    ],
)
def test_framework_receiver(
    tmp_path: Path, source: str, framework: str, method: str, path: str | None
) -> None:
    engine = _engine(tmp_path, "function handler() {} function other() {}\n" + source)
    (entry,) = engine.attack_surface()
    assert entry["node_id"] == "app:handler"
    assert entry["kind"] == "api"
    assert entry["trust_level"] == "untrusted_external"
    assert entry["asset_value"] == "high"
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == f"{framework}.route"]
    assert fact["details"] == {"framework": framework, "method": method, "path": path}
    assert "runtime_activation" in fact["unresolved"]
    assert "route_path" not in fact["unresolved"]


def test_fastify_options_and_object_methods(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
const app = require('fastify')();
function handler() {}
function hook() {}
app.post('/one', {preHandler: hook}, handler)
   .route({method: 'GET', url: '/two', handler})
   .route({method: methods, url: path, async handler(req, res) {}});
Bun.serve({ async fetch(req) {}, error: hook });
""",
    )
    surface = engine.attack_surface()
    assert len(surface) == 3
    assert {e["node_id"].split(".")[-1] for e in surface} == {"app:handler", "handler", "fetch"}
    facts = [e for e in engine.entrypoint_evidence() if e["rule"] == "fastify.route"]
    assert len(facts) == 3
    assert {e["details"]["path"] for e in facts if e["node_id"] == "app:handler"} == {
        "/one",
        "/two",
    }
    dynamic = next(e for e in facts if e["details"]["method"] == "dynamic")
    assert {"route_method", "route_path"} <= set(dynamic["unresolved"])


@pytest.mark.parametrize(
    "source",
    [
        "import express from 'fake'; express().get('/', handler);",
        "import type { Router } from 'express'; Router().get('/', handler);",
        "import express from 'express'; express().unknown().get('/', handler);",
        "import express from 'express'; client.get('/', handler);",
        "import express from 'express'; const app = express(); "
        "function setup(app) { app.post('/', handler); }",
        "import express from 'express'; const app = express(); app = fake; app.use(handler);",
        "function setup(require) { require('express')().use(handler); }",
        "const require = loader; require('fastify')().get('/', handler);",
        "import require from 'fake'; require('express')().use(handler);",
        "import Koa from 'koa'; new Koa().get('/', handler);",
        "import { Hono } from 'hono'; new Hono().route('/', handler);",
        "import web from 'fastify'; web().get('/', { preHandler: handler });",
        "import web from 'fastify'; web().route({method:'GET', url:'/', handler, ...other});",
        "const Deno = client; Deno.serve(handler);",
        "function setup(Bun) { Bun.serve({fetch: handler}); }",
        "Bun.serve({ fetch: handler, fetch: other });",
        "Bun.serve({ fetch: handler, [key]: other });",
        "Bun.serve({ get fetch() { return handler; } });",
        "const Elysia = require('elysia'); new Elysia().get('/', handler);",
        "import server from 'node:net'; server.createServer(handler);",
        "import s from 'http'; function f(s){s.createServer(handler);}",
        "var s = require('http'); s = other; s.createServer(handler);",
        "import s from 'http'; s.createServer(...args, handler);",
        "import s from 'http'; s.createServer({ handler });",
        "export default { fetch(url) {}, trace(message) {}, email(address) {} };",
        "export const worker = { fetch(request) {} }; export default another;",
        "export default { get fetch() { return handler; } };",
        "export default { fetch(request) {}, ...other };",
        "export default { fetch(request) {}, fetch: handler };",
        "const worker = { fetch(request) {} }; worker.fetch = other; export default worker;",
    ],
)
def test_unrecognized_receivers_and_nonhandlers(tmp_path: Path, source: str) -> None:
    assert not _engine(tmp_path, "function handler() {}\n" + source).attack_surface()


def test_unresolved_handler_is_a_candidate(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
import { remote } from './other';
import express from 'express';
express().get('/a', remote).post('/b', handlers.local);
function local() {}
""",
    )
    assert not engine.attack_surface()
    facts = [e for e in engine.entrypoint_candidates() if e["rule"] == "express.route"]
    assert {e["symbol"] for e in facts} == {"remote", "handlers.local"}
    assert all(e["binding"] == "unresolved" and "handler_binding" in e["unresolved"] for e in facts)


def test_lambda_convention_uses_named_export_binding(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
function one() {}
export { one as handler };
function two() {}
module.exports.lambdaHandler = two;
export function parent() { function handler() {} }
function lambdaHandler() {} // export function lambdaHandler() {}
""",
    )
    assert {entry["node_id"] for entry in engine.attack_surface()} == {"app:one", "app:two"}


def test_nestjs_decorators_are_specific_to_the_handler_method(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
class Service {
    @Sse('events') stream() {}
    @SubscribeMessage('text') text() {}
    @MessagePattern({ cmd: 'sum' }) sum() {}
    @EventPattern('created') created() {}
    @MessagePatternOther('unrelated') helper() {}
    idle() {}
}
""",
    )
    assert {
        entry["node_id"]: (entry["kind"], entry["trust_level"], entry["asset_value"])
        for entry in engine.attack_surface()
    } == {
        "app:Service.stream": ("api", "untrusted_external", "high"),
        "app:Service.text": ("api", "untrusted_external", "high"),
        "app:Service.sum": ("third_party", "semi_trusted_external", "medium"),
        "app:Service.created": ("third_party", "semi_trusted_external", "medium"),
    }


@pytest.mark.parametrize(
    ("setup", "expected"),
    [
        ("let web = require('express'); let app = web.Router();", "express"),
        ("import { OpenAPIHono } from '@hono/zod-openapi'; const app = new OpenAPIHono();", "hono"),
        (
            "const {OpenAPIHono} = require('@hono/zod-openapi'); const app = new OpenAPIHono();",
            "hono",
        ),
    ],
)
def test_unwritten_router_bindings(tmp_path: Path, setup: str, expected: str) -> None:
    engine = _engine(tmp_path, setup + " app.get('/', handler); function handler() {}")
    (entry,) = engine.attack_surface()
    assert entry["node_id"] == "app:handler"
    assert any(e["rule"] == f"{expected}.route" for e in engine.entrypoint_evidence())


@pytest.mark.parametrize(
    ("setup", "typ", "expected"),
    [
        ("import type {FastifyInstance as Server} from 'fastify';", "Server", "fastify"),
        ("import {FastifyInstance} from 'fastify';", "FastifyInstance", "fastify"),
        ("import {type Hono} from 'hono';", "Hono<Env>", "hono"),
        ("import type {OpenAPIHono} from '@hono/zod-openapi';", "OpenAPIHono<Env>", "hono"),
    ],
)
def test_framework_typed_parameters(tmp_path: Path, setup: str, typ: str, expected: str) -> None:
    engine = _engine(
        tmp_path,
        f"""{setup}
function register(app: {typ}) {{ app.get('/a', () => 1); }}
function unrelated(app: Client) {{ app.get('/b', () => 2); }}
""",
    )
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == f"{expected}.route"]
    assert fact["details"]["path"] == "/a"
    assert fact["reported"]


@pytest.mark.parametrize(
    "source",
    [
        "let web = require('express'); let app = web.Router(); app = client; app.get('/', h);",
        "let web = require('express'); web = other; let app = web.Router(); app.get('/', h);",
        "import type {OpenAPIHono} from '@hono/zod-openapi'; new OpenAPIHono().get('/', h);",
        "import {FastifyInstance} from 'other'; function f(r: FastifyInstance){r.get('/', h);}",
        "import type {Hono} from 'hono'; function f<Hono>(r: Hono){ r.get('/', h); }",
        "import type {Hono} from 'hono'; function f({r}: Hono){ r.get('/', h); }",
        "import type {Hono} from 'hono'; function f(r: Hono | Client){ r.get('/', h); }",
        "import {serve} from './fake.ts'; serve(h);",
        "import {serve} from 'https://deno.land/std/http/server.ts'; function f(serve){serve(h);}",
    ],
)
def test_modified_bindings_and_lookalike_imports(tmp_path: Path, source: str) -> None:
    assert not _engine(tmp_path, source + " function h() {}").attack_surface()


@pytest.mark.parametrize(("source", "specifier"), [("ts", "ts"), ("ts", "js"), ("tsx", "js")])
def test_direct_relative_imports_use_the_selected_module(
    tmp_path: Path, source: str, specifier: str
) -> None:
    (tmp_path / f"handlers.{source}").write_text(
        "export default async (request) => 'ok'; export function status() {}"
    )
    engine = _engine(
        tmp_path,
        """
import {serve as listen} from 'https://deno.land/std@0.224.0/http/server.ts';
import request, {status as show} from './handlers.ts';
import web from 'express';
function status() {}
function requestLocal() {}
listen(request, { onListen: requestLocal });
web().get('/', show);
""".replace("handlers.ts", f"handlers.{specifier}"),
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "handlers:default",
        "handlers:status",
    }
    assert {
        (e["rule"], e["node_id"], e["location"]["start_line"])
        for e in engine.entrypoint_evidence()
        if e["rule"].endswith(".route")
    } == {("deno.route", "handlers:default", 7), ("express.route", "handlers:status", 8)}


def test_exact_js_handler_module_takes_precedence_even_for_missing_exports(tmp_path: Path) -> None:
    (tmp_path / "handlers.js").write_text("export function exact() {}")
    (tmp_path / "handlers.ts").write_text("export function other() {}")
    engine = _engine(
        tmp_path,
        "import {exact, other} from './handlers.js'; Deno.serve(exact); Deno.serve(other);",
    )
    assert [e["node_id"] for e in engine.attack_surface()] == [r"handlers\.js:exact"]
    assert [e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "deno.route"] == [
        "other"
    ]


@pytest.mark.parametrize(
    ("suffix", "clause", "target", "ambiguous"),
    [
        (".js", "{worker}", "export function worker() {}", False),
        (".ts", "type {worker}", "export function worker() {}", False),
        (".ts", "{worker}", "export {worker} from './other.js';", False),
        (".ts", "{worker}", "export function worker() {}", True),
    ],
)
def test_emitted_path_requires_a_unique_direct_runtime_import(
    tmp_path: Path, suffix: str, clause: str, target: str, ambiguous: bool
) -> None:
    (tmp_path / "handlers.ts").write_text(target)
    (tmp_path / "other.ts").write_text("export function worker() {}")
    if ambiguous:
        (tmp_path / "handlers.tsx").write_text("export function alternate() {}")
    engine = _engine(tmp_path, f"import {clause} from './handlers.js'; Deno.serve(worker);", suffix)
    assert not engine.attack_surface()
    assert any(e["rule"] == "deno.route" for e in engine.entrypoint_candidates())


@pytest.mark.parametrize(
    "source",
    [
        "function worker() {}",
        "export function worker() {} worker = other;",
        "export let worker = () => 'ok';",
        "export const worker = wrap(() => 'ok');",
        "export {worker} from './other.ts';",
        "exports.worker = () => 'ok';",
    ],
)
def test_indirect_or_mutable_imports_are_candidates(tmp_path: Path, source: str) -> None:
    (tmp_path / "handlers.ts").write_text(source)
    engine = _engine(tmp_path, "import {worker} from './handlers.ts'; Deno.serve(worker);")
    assert not engine.attack_surface()
    assert any(
        e["rule"] == "deno.route" and e["binding"] == "unresolved"
        for e in engine.entrypoint_candidates()
    )


def test_named_http_wrapper_retains_uncertainty(tmp_path: Path) -> None:
    (tmp_path / "route.ts").write_text(
        """
async function handler() {}
async function helper() {}
export const GET = wrap(handler);
export const POST = create(helper, handler);
export const metadata = compute(helper);
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert [e["node_id"] for e in engine.attack_surface()] == ["route:handler"]
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == "module_export"]
    assert fact["details"]["indirect"] and fact["symbol"] == "GET"
    assert "export_value" in fact["unresolved"]


def test_file_route_prefers_a_local_factory_return_to_its_arguments(tmp_path: Path) -> None:
    (tmp_path / "route.js").write_text("""
function log(event) { console.log(event); }
function build(logger) { return req => logger(req.method); }
export const GET = build(log);
export const POST = build(() => 2);
const update = req => req;
export const PUT = wrap(update);
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="javascript")
    facts = [e for e in engine.entrypoint_evidence() if e["rule"] == "module_export"]
    assert {e["symbol"]: e["location"]["start_line"] for e in facts} == {
        "GET": 4,
        "POST": 5,
        "PUT": 7,
    }
    assert all("export_value" in e["unresolved"] for e in facts)
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "route:build.$lambda@3_32",
        "route:update",
    }


@pytest.mark.parametrize(
    "source",
    [
        "let h = req => 1; h = req => 2; export const GET = wrap(h);",
        "function h() {} h = other; export const GET = wrap(h);",
        "const h = create(validate => 1, req => 2); export const GET = wrap(h);",
        "export const GET = wrap(h); const h = req => 1;",
        "export const GET = wrap(validate => 1, req => 2);",
        "function wrap() { if (ok) return () => 1; return () => 2; } "
        "function h() {} export const GET = wrap(h);",
    ],
)
def test_file_route_skips_stale_and_ambiguous_wrapper_inputs(tmp_path: Path, source: str) -> None:
    (tmp_path / "route.ts").write_text(source)
    assert not QueryEngine.from_directory(str(tmp_path), language="typescript").attack_surface()


def test_node_listeners_retain_both_registration_sites(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
var tls = require('https');
var http = require('http');
function start(opts) {
    function listener(req, res) {}
    return opts ? tls.createServer(opts, listener) : http.createServer(listener);
}
""",
        ".js",
    )
    (entry,) = engine.attack_surface()
    facts = [e for e in engine.entrypoint_evidence() if e["rule"] == "node.route"]
    assert {e["node_id"] for e in facts} == {entry["node_id"]}
    assert len({e["location"]["start_col"] for e in facts}) == 2
    baseline = QueryEngine.from_directory(str(tmp_path), language="auto", detect_entrypoints_=False)
    assert engine.callees_of("start") == baseline.callees_of("start")


@pytest.mark.parametrize(
    "source",
    [
        "export default { async fetch(req, env, ctx) {}, scheduled, helper() {} };",
        "const worker = {fetch: request => 1, scheduled}; export default worker;",
        "const worker = { fetch() {}, scheduled } satisfies ExportedHandler<Env>;"
        " export default worker;",
        "const worker: ExportedHandler = {fetch() {}, scheduled}; export default worker;",
        "export default {fetch(r: Request) {}, scheduled};",
    ],
)
def test_worker_events_require_a_default_object(tmp_path: Path, source: str) -> None:
    engine = _engine(tmp_path, "function scheduled() {}\n" + source)
    facts = [e for e in engine.entrypoint_evidence() if e["rule"] == "cloudflare.route"]
    assert {e["details"]["method"] for e in facts} == {"fetch", "scheduled"}
    assert all(e["reported"] and "runtime_activation" in e["unresolved"] for e in facts)
    assert len(engine.attack_surface()) == 2


@pytest.mark.parametrize("suffix", [".js", ".ts"])
def test_sveltekit_http_exports(tmp_path: Path, suffix: str) -> None:
    for module in ["+server", "+page.server", "+server.test"]:
        (tmp_path / f"{module}{suffix}").write_text(
            "export const GET = async () => 1; function show() {} export {show as POST}; "
            "function DELETE() {} export default function PUT() {} export function helper() {}"
        )
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert {e["node_id"] for e in engine.attack_surface()} == {"+server:GET", "+server:show"}


def test_file_route_wrapped_options_only_export_the_inline_handler(tmp_path: Path) -> None:
    (tmp_path / "route.ts").write_text(
        """
export const GET = create({ validate: () => 1, handler: async req => req });
export const POST = create({ nested: { handler: () => 2 } });
export const PUT = create({ handler: () => 3, ...other });
export const PATCH = create({ handler: () => 4, handler: () => 5 });
export const DELETE = create({ handler: () => 6 }, extra);
export const metadata = create({ handler: () => 7 });
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="typescript")
    (entry,) = engine.attack_surface()
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == "module_export"]
    assert fact["node_id"] == entry["node_id"]
    assert fact["symbol"] == "GET" and fact["details"]["indirect"]
    assert "export_value" in fact["unresolved"]


@pytest.mark.parametrize(
    "factory",
    [
        "function make() { const x = load(); return async req => x(req); }",
        "const make = () => (function(req) { return req; });",
    ],
)
def test_local_factory_binds_the_returned_listener(tmp_path: Path, factory: str) -> None:
    engine = _engine(tmp_path, factory + "\nBun.serve({fetch: make()});")
    (entry,) = engine.attack_surface()
    assert entry["node_id"] != "app:make"
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == "bun.route"]
    assert fact["node_id"] == entry["node_id"] and fact["location"]["start_line"] == 2


@pytest.mark.parametrize(
    "factory",
    [
        "async function make() { return () => 1; }",
        "function* make() { return () => 1; }",
        "function make() { if (ok) return () => 1; return () => 2; }",
        "function make() { return adapt(() => 1); }",
        "const make = () => (ok ? () => 1 : () => 2);",
        "let make = () => () => 1; make = changed;",
    ],
)
def test_uncertain_factory_keeps_a_candidate(tmp_path: Path, factory: str) -> None:
    engine = _engine(tmp_path, factory + "\nBun.serve({fetch: make()});")
    assert not engine.attack_surface()
    assert any(e["rule"] == "bun.route" for e in engine.entrypoint_candidates())


def test_fastify_plugin_registers_selected_named_route_options(tmp_path: Path) -> None:
    (tmp_path / "routes.ts").write_text("export { options as health } from './checks.js';")
    (tmp_path / "checks.ts").write_text(
        "export const options = {method:'GET', url:'/health', async handler() {}};"
    )
    engine = _engine(
        tmp_path,
        """import type {FastifyInstance} from 'fastify';
import {health as options} from './routes.js';
function install(app: FastifyInstance) {
    app.register(async (child) => {
        child.route(options);
    });
}
function handler() {}
""",
    )
    (entry,) = engine.attack_surface()
    assert entry["node_id"] == "checks:options.handler"
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == "fastify.route"]
    assert fact["location"]["start_line"] == 5 and fact["location"]["file_path"].endswith("app.ts")
    assert fact["details"] == {"framework": "fastify", "method": "GET", "path": "/health"}


@pytest.mark.parametrize(
    "registration",
    [
        "app.register(child => child.get('/', h));",
        "app.register(async (child, options) => child.route(route));",
        "app.register(function(child) { child.route(route); });",
    ],
)
def test_fastify_inline_plugin_first_parameter(tmp_path: Path, registration: str) -> None:
    engine = _engine(
        tmp_path,
        "const app = require('fastify')(); function h() {} "
        "const route = {method:'POST', url:'/x', handler:h}; " + registration,
        ".js",
    )
    assert [e["node_id"] for e in engine.attack_surface()] == ["app:h"]


@pytest.mark.parametrize(
    "registration",
    [
        "client.register(child => child.get('/', h));",
        "app.register((child, opts) => opts.get('/', h));",
        "app.register(plugin, child => child.get('/', h));",
        "app.register((child: Client) => child.get('/', h));",
        "app.register(({child}) => child.get('/', h));",
        "app.register(child => { child = client; child.get('/', h); });",
    ],
)
def test_plugin_receiver_must_be_an_unambiguous_first_parameter(
    tmp_path: Path, registration: str
) -> None:
    engine = _engine(tmp_path, "const app = require('fastify')(); function h() {} " + registration)
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    "barrel",
    [
        "export * from './checks.js';",
        "export type {route} from './checks.js';",
        "export {type route} from './checks.js';",
        "export {route} from './routes.js';",
        "export {route} from './other.js';",
        "export {route} from './checks.js'; export {route} from './other.js';",
        "export const route = {method:'GET', url:'/x', handler:h};",
        "export const route = {method:'GET', url:'/x', handler(){}}; route.handler = other;",
        "export const route = {method:'GET', url:'/x', handler(){}}; "
        "const alias = route; alias.handler = other;",
    ],
)
def test_fastify_options_do_not_guess_exports(tmp_path: Path, barrel: str) -> None:
    (tmp_path / "routes.ts").write_text(barrel)
    (tmp_path / "checks.ts").write_text(
        "export const route = {method:'GET', url:'/x', handler(){}};"
    )
    engine = _engine(
        tmp_path,
        "import {route} from './routes.js'; function h() {} require('fastify')().route(route);",
    )
    assert not engine.attack_surface()


def test_fastify_emitted_extension_must_identify_one_source(tmp_path: Path) -> None:
    for name in ["options.ts", "options.tsx"]:
        (tmp_path / name).write_text("export const route = {method:'GET', url:'/x', handler(){}};")
    engine = _engine(
        tmp_path, "import {route} from './options.js'; require('fastify')().route(route);"
    )
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    "update",
    [
        "copy.handler = other; app.route(route);",
        "route.handler = other; app.route(copy);",
    ],
)
def test_fastify_imported_options_written_through_an_alias(tmp_path: Path, update: str) -> None:
    (tmp_path / "routes.ts").write_text(
        "export const route = {method:'GET', url:'/x', handler(){}};"
    )
    engine = _engine(
        tmp_path,
        "import {route} from './routes.js'; const app = require('fastify')(); "
        "const copy = route; " + update,
    )
    assert not engine.attack_surface()


def test_exported_custom_router_with_api_route_type(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "import Router from './local'; import {RouteType as Type} from './types';"
        "const app = new Router(Type.Api); app.get('api/info', () => 1); export default app;",
    )
    (fact,) = [e for e in engine.entrypoint_evidence() if e["rule"] == "router.route"]
    assert fact["reported"] and "registrar_semantics" in fact["unresolved"]
    assert fact["details"]["framework"] == "router"


@pytest.mark.parametrize(
    "setup",
    [
        "const app = new Router(RouteType.View); export default app;",
        "const app = new Router(RouteType.Api); export default other;",
        "const app = new Router(RouteType.Api); app.get = other; export default app;",
        "const app = new Router(RouteType.Api); const api = app; const copy = api; "
        "copy.get = other; export default app;",
        "const app = new Router(RouteType.Api); function replace(){ alias.get = other; } "
        "const alias = app; replace(); export default app;",
        "const app = new Router(RouteType.Api); app = other; export default app;",
        "const app = new Client(RouteType.Api); export default app;",
        "const app = new Router(local.Api); export default app;",
    ],
)
def test_custom_router_requires_api_constructor_and_export(tmp_path: Path, setup: str) -> None:
    engine = _engine(
        tmp_path,
        "import Router from './local'; import {RouteType} from './types'; "
        + setup
        + " app.get('api/info', () => 1);",
    )
    assert not engine.attack_surface()


def test_injected_commonjs_controller_keeps_wrapper_uncertainty(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
const tools = require('./wrappers');
function local(app, handlers) { app.get('/local', tools.wrap(handlers.one)); }
module.exports = function(app, handlers) {
    app.get('/status', tools.wrap(handlers.checks.status));
    app.get('/other', other.wrap(handlers.checks.status));
    app.get('/empty', tools.wrap());
    app.get('/multiple', tools.wrap(handlers.status, handlers.other));
    app.get('/object', tools.wrap(handlers));
    app.get('/local', tools.wrap(local.status));
};
""",
        ".js",
    )
    assert not engine.attack_surface()
    (fact,) = [e for e in engine.entrypoint_candidates() if e["rule"] == "router.route"]
    assert fact["details"]["path"] == "/status"
    assert fact["binding"] == "unresolved" and fact["node_id"] is None
    assert {"receiver_binding", "handler_binding", "wrapper_result"} <= set(fact["unresolved"])


@pytest.mark.parametrize(
    "statement",
    ["export {show as GET} from './other';", "export type {show as GET};"],
)
def test_file_route_export_cannot_capture_an_unrelated_local(
    tmp_path: Path, statement: str
) -> None:
    (tmp_path / "route.ts").write_text(f"function show() {{}}\n{statement}\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="typescript")
    assert not engine.attack_surface()
    assert not [e for e in engine.entrypoint_evidence() if e["rule"] == "module_export"]
