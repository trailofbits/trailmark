"""Ktor server route blocks are distinct from client lambdas."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_ktor_server_lambda_ownership(tmp_path: Path) -> None:
    (tmp_path / "App.kt").write_text("""
import io.ktor.server.routing.*
fun work() {}
fun Route.pages() {
    get("/") { work() }
    route("/api") { post { work() } }
    client.get("/") { work() }
}
fun Application.server() {
    routing {
        put("/new") { work() }
    }
}
fun ordinary() {
    get("other") { work() }
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="kotlin")
    surface = engine.attack_surface()
    assert len(surface) == 3
    assert {e["description"] for e in surface} == {"Ktor route handler"}
    assert {e["node_id"] for e in surface} == {p[0] for p in engine.entrypoint_paths_to("work")}
    assert all("ordinary" not in e["node_id"] for e in surface)
    sites = [f for f in engine.entrypoint_evidence() if f["rule"] == "ktor.route"]
    assert {s["node_id"] for s in sites} == {e["node_id"] for e in surface}
    assert {(s["location"]["start_line"], dict(s["details"])["method"]) for s in sites} == {
        (5, "GET"),
        (6, "POST"),
        (11, "PUT"),
    }
    assert all(s["binding"] == "resolved" for s in sites)


@pytest.mark.mutation_fast
def test_ktor_explicit_imports_override_wildcards(tmp_path: Path) -> None:
    (tmp_path / "App.kt").write_text("""
import io.ktor.server.routing.*
import io.ktor.server.routing.post as submit
import io.ktor.client.request.get
fun Route.pages() {
    get("/") { helper() }
    submit("/") { helper() }
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="kotlin")
    assert [e["node_id"] for e in engine.attack_surface()] == ["App:pages.$lambda@7_16"]
    (site,) = [f for f in engine.entrypoint_evidence() if f["rule"] == "ktor.route"]
    assert dict(site["details"])["method"] == "POST"
    assert site["location"]["start_col"] == 4


@pytest.mark.mutation_fast
def test_ktor_imported_route_builders_require_their_declarations(tmp_path: Path) -> None:
    (tmp_path / "Routes.kt").write_text("""
import io.ktor.server.routing.*
import io.ktor.server.auth.authenticate as secure
import example.guard as check
fun Routing.pages() {
    check { post<Form>("/save") { save(it) } }
    secure("basic") { get("/") { home() } }
}
""")

    def sites() -> set[tuple[int, str]]:
        engine = QueryEngine.from_directory(str(tmp_path), language="kotlin")
        return {
            (f["location"]["start_line"], dict(f["details"])["method"])
            for f in engine.entrypoint_evidence()
            if f["rule"] == "ktor.route"
        }

    assert sites() == {(7, "GET")}
    file = tmp_path / "Guard.kt"
    code = """package example
import io.ktor.server.routing.Route as ServerRoute
fun ServerRoute.guard(block: ServerRoute.() -> Unit) { block() }
"""
    file.write_text(code)
    assert sites() == {(7, "GET"), (6, "POST")}
    for other in (
        code.replace("ServerRoute.()", "Request.()"),
        code.replace("fun ", "private fun "),
        code.replace("package example", "package other"),
        code.replace("io.ktor.server.routing", "other"),
        code + "fun ServerRoute.guard(block: Request.() -> Unit) { other() }\n",
    ):
        file.write_text(other)
        assert sites() == {(7, "GET")}


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("prefix", "parameter", "expected"),
    [
        ("", "server: Server", True),
        ("", "server: HttpClient", False),
        ("import other.with", "server: Server", False),
        ("fun with(a: Server, f: () -> Unit) { f() }", "server: Server", False),
        ("", "server: Server, get: Any", False),
    ],
)
def test_ktor_with_server_parameter(
    tmp_path: Path, prefix: str, parameter: str, expected: bool
) -> None:
    (tmp_path / "App.kt").write_text(f"""
import io.ktor.server.routing.Routing
import io.ktor.server.routing.get
{prefix}
fun Routing.pages({parameter}) {{
    with(server) {{
        get("/") {{ helper() }}
        client.get("/") {{ helper() }}
    }}
    with(server.client) {{ get("/") {{ helper() }} }}
}}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="kotlin")
    assert [e["node_id"] for e in engine.attack_surface()] == (
        ["App:pages.$lambda@6_17.$lambda@7_17"] if expected else []
    )
