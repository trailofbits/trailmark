"""Grouping a router type or method preserves its binding and registration site."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(root: Path, source: str, suffix: str = ".ts") -> QueryEngine:
    (root / f"app{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(root), language="auto", strict=True)
    assert engine.parse_diagnostics() == []
    return engine


def _check_route(
    engine: QueryEngine, path: Path, framework: str, handler: str, expression: str
) -> None:
    [entry] = engine.attack_surface()
    assert entry["node_id"] == f"app:{handler}"
    assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "api",
        "untrusted_external",
        "high",
    )
    evidence = engine.entrypoint_evidence()
    [declaration] = [e for e in evidence if e["rule"] == "source_pattern"]
    [registration] = [e for e in evidence if e["rule"] != "source_pattern"]
    assert declaration["node_id"] == registration["node_id"] == entry["node_id"]
    text = path.read_text()
    before = text[: text.index(f"function {handler}(")]
    assert declaration["location"]["start_line"] == before.count("\n") + 1
    assert registration["rule"] == f"{framework}.route"
    assert registration["symbol"] == handler
    assert registration["binding"] == "resolved"
    assert registration["reported"] is True
    assert registration["unresolved"] == ["registrar_semantics", "runtime_activation"]
    assert registration["details"] == {
        "framework": framework,
        "method": "GET",
        "path": "/ok",
    }
    assert registration["arguments"] == ["'/ok'"]
    prefix = text[: text.index(expression)]
    line = prefix.count("\n") + 1
    column = len(prefix.rsplit("\n", 1)[-1])
    assert registration["location"] == {
        "file_path": str(path),
        "start_line": line,
        "end_line": line,
        "start_col": column,
        "end_col": column + len(expression),
    }
    assert engine.entrypoint_candidates() == []


@pytest.mark.parametrize(
    ("package", "receiver", "framework"),
    [
        ("fastify", "FastifyInstance", "fastify"),
        ("hono", "Hono", "hono"),
        ("@hono/zod-openapi", "OpenAPIHono", "hono"),
    ],
)
@pytest.mark.parametrize("suffix", [".ts", ".tsx"])
def test_grouped_imported_router_type(
    tmp_path: Path, package: str, receiver: str, framework: str, suffix: str
) -> None:
    for typ, handler in (
        ("Server", "serve"),
        ("(Server)", "serve"),
        ("((/* type */ Server))", "other"),
    ):
        call = f"router.get('/ok', {handler})"
        engine = _engine(
            tmp_path,
            f"""import type {{ {receiver} as Server }} from '{package}';
function serve() {{}}
function other() {{}}
function setup(router: {typ}) {{
  {call};
}}
""",
            suffix,
        )
        _check_route(engine, tmp_path / f"app{suffix}", framework, handler, call)
        assert engine.paths_between("setup", handler) == []


@pytest.mark.parametrize(
    "callee",
    [
        "router.get",
        "(router.get)",
        "router.get!",
        "(router.get as typeof router.get)",
        "(router.get satisfies typeof router.get)",
        "(<typeof router.get>router.get)",
        "((/* method */ router.get!) as typeof router.get)",
    ],
)
def test_grouped_generic_type_and_registration(tmp_path: Path, callee: str) -> None:
    call = f"{callee}('/ok', serve)"
    engine = _engine(
        tmp_path,
        f"""import {{ type Hono }} from 'hono';
function serve() {{ return new Response(); }}
function setup(router: (Hono<{{}}>)) {{
  {call};
}}
""",
    )
    _check_route(engine, tmp_path / "app.ts", "hono", "serve", call)
    replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert replay.entrypoint_evidence() == engine.entrypoint_evidence()


@pytest.mark.parametrize("suffix", [".js", ".jsx", ".ts", ".tsx"])
def test_grouped_member_keeps_the_local_receiver(tmp_path: Path, suffix: str) -> None:
    call = "((app.get))('/ok', serve)"
    engine = _engine(
        tmp_path,
        f"""import create from 'fastify';
const app = create();
function serve() {{}}
{call};
""",
        suffix,
    )
    _check_route(engine, tmp_path / f"app{suffix}", "fastify", "serve", call)


def test_grouped_fastify_registration_passes_the_plugin_receiver(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """import create from 'fastify';
const app = create();
function serve() {}
(app.register)(async router => {
  (router.get)('/ok', serve);
});
""",
        ".js",
    )
    _check_route(engine, tmp_path / "app.js", "fastify", "serve", "(router.get)('/ok', serve)")


@pytest.mark.parametrize("callee", ["(http.createServer)", "(createServer)"])
def test_grouped_node_server_registration(tmp_path: Path, callee: str) -> None:
    engine = _engine(
        tmp_path,
        f"""import http, {{ createServer }} from 'node:http';
function serve() {{}}
{callee}(serve);
""",
        ".js",
    )
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "app:serve"
    [site] = [e for e in engine.entrypoint_evidence() if e["rule"] == "node.route"]
    assert site["node_id"] == entry["node_id"]
    assert site["location"]["start_line"] == 3
    assert site["details"] == {"framework": "node", "method": "ALL", "path": None}


@pytest.mark.parametrize(
    "setup",
    [
        "function setup(r) { (r.get)('/ok', serve); }",
        "function setup(r) { (r as Hono).get('/ok', serve); }",
        "function setup(r: (Hono | Client)) { (r.get)('/ok', serve); }",
        "function setup(r: (Hono & Client)) { (r.get)('/ok', serve); }",
        "function setup<Hono>(r: (Hono)) { (r.get)('/ok', serve); }",
        "function setup(r: (Client)) { (r.get as any)('/ok', serve); }",
        "function setup(r: (Hono)) { r = other; (r.get)('/ok', serve); }",
        "function setup(r: (Hono)) { if (change) { r = other; } (r.get)('/ok', serve); }",
        "function setup(r: (Hono)) { (r['get'])('/ok', serve); }",
        "function setup(r: (Hono)) { (r[method])('/ok', serve); }",
        "function setup(r: (Hono)) { (0, r.get)('/ok', serve); }",
        "function setup(r: (Hono)) { (test ? r.get : other.get)('/ok', serve); }",
        "function setup(r: (Hono)) { (wrap(r.get))('/ok', serve); }",
        "function setup(r: (Hono)) { const get = r.get; (get)('/ok', serve); }",
        "const r = new Hono(); (r.get)('/ok', serve);",
    ],
)
def test_grouping_does_not_supply_a_missing_binding(tmp_path: Path, setup: str) -> None:
    engine = _engine(
        tmp_path,
        "import type { Hono } from 'hono';\nfunction serve() {}\n" + setup,
    )
    assert engine._store.find_node_id("serve") == "app:serve"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []
    assert engine.entrypoint_candidates() == []


def test_incomplete_callee_assertion_does_not_create_a_route(tmp_path: Path) -> None:
    (tmp_path / "app.ts").write_text(
        """import { Hono } from 'hono';
const app = new Hono();
function serve() {}
(app.get as )('/ok', serve);
"""
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert engine.parse_diagnostics()
    assert engine._store.find_node_id("serve") == "app:serve"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []
