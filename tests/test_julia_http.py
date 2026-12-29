"""HTTP.jl handler ownership follows Julia imports and positional argument binding."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _query(tmp_path: Path, text: str) -> QueryEngine:
    (tmp_path / "app.jl").write_text(text + "\n")
    graph = parse_directory(str(tmp_path), language="julia", strict=True)
    nodes, edges = dict(graph.nodes), list(graph.edges)
    graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
    assert graph.nodes == nodes and graph.edges == edges
    engine = QueryEngine.from_graph(graph)
    assert not engine.parse_diagnostics()
    return engine


def _expect(engine: QueryEngine, owner: str | None) -> None:
    expected = [] if owner is None else [owner]
    tags = engine.attack_surface()
    assert [row["node_id"] for row in tags] == expected
    sites = [f for f in engine.entrypoint_evidence() if f["rule"] == "script.handler"]
    assert [s["node_id"] for s in sites] == expected
    if owner:
        assert tags[0]["description"] == "HTTP.jl HTTP handler"
        assert (tags[0]["kind"], tags[0]["asset_value"], tags[0]["trust_level"]) == (
            "api",
            "high",
            "untrusted_external",
        )
        assert sites[0]["details"] == {"framework": "HTTP.jl"}
        assert sites[0]["reported"] and sites[0]["unresolved"] == ["runtime_activation"]


def test_julia_http_nested_shadow_does_not_hide_sibling(tmp_path: Path) -> None:
    source = """module Service
import HTTP as H
function run()
    let H = foreign
        H.listen(8080) do x
            ignore(x)
        end
    end
    H.listen!(8081) do stream
        consume(stream)
    end
end
end"""
    # Process each scope once, even when a nested binding shadows the import.
    engine, _ = count_work(lambda: _query(tmp_path, source), max_work=50_000)
    owner = f"app:Service.run.<lambda>@{source.index('do stream')}"
    _expect(engine, owner)
    assert engine.call_sites(owner)[0]["syntax"] == "consume(stream)"


@pytest.mark.parametrize("method", ["serve", "serve!", "listen", "listen!"])
@pytest.mark.parametrize(
    ("binding", "callee"),
    [
        ("import HTTP", "HTTP.{method}"),
        ("import HTTP as H", "H.{method}"),
        ("using HTTP: HTTP", "HTTP.{method}"),
        ("import HTTP: HTTP as Web", "Web.{method}"),
        ("using HTTP: {method}", "{method}"),
        ("import HTTP: {method} as open_server", "open_server"),
        ("import HTTP.{method} as start", "start"),
    ],
)
def test_julia_http_named_or_do_site(
    tmp_path: Path, method: str, binding: str, callee: str
) -> None:
    prefix = binding.format(method=method) + "\nrespond(req) = send(req)\n"
    name = callee.format(method=method)
    named = name + "(respond, 8080; verbose=false)"
    block = name + "(8080) do stream\n  accept(stream)\nend"
    for call, expected, nested in (
        (named, "app:respond", "send(req)"),
        (block, "app:<lambda>@" + str(len((prefix + name + "(8080) ").encode())), "accept(stream)"),
    ):
        engine = _query(tmp_path, prefix + call)
        _expect(engine, expected)
        site = next(s for s in engine.entrypoint_evidence() if s["rule"] == "script.handler")
        assert site["location"] == {
            "file_path": str(tmp_path / "app.jl"),
            "start_line": 3,
            "end_line": 3 + call.count("\n"),
            "start_col": 0,
            "end_col": len(call.splitlines()[-1]),
        }
        assert [s["syntax"] for s in engine.call_sites(expected)] == [nested]
        assert (
            QueryEngine.from_snapshot(engine.to_snapshot()).entrypoint_evidence()
            == engine.entrypoint_evidence()
        )


@pytest.mark.parametrize(
    ("parameters", "selected"),
    [
        ("", False),
        ("x,y", False),
        ("x", True),
        ("x,optional=false", True),
        ("x,y,z=0", False),
        ("args...", True),
        ("x,args...", True),
        ("x,y,args...", False),
        ("req; verbose=false", True),
        ("req; kwargs...", True),
        ("req; required", False),
        ("; debug=false", False),
        ("xs::Vararg{Any,2}", False),
        ("xs::Vararg{Any,0}", False),
        ("xs::Vararg{Any,1}", True),
        ("req,xs::Vararg{Any,1}", False),
        ("req,xs::Vararg{Any}", True),
        ("req::HTTP.Request", True),
        ("::HTTP.Request", True),
    ],
)
def test_julia_http_single_argument(tmp_path: Path, parameters: str, selected: bool) -> None:
    source = f"using HTTP\nrespond({parameters}) = 1\nHTTP.serve!(respond)"
    engine = _query(tmp_path, source)
    _expect(engine, "app:respond" if selected else None)


@pytest.mark.parametrize(
    ("args", "selected"),
    [
        ("", False),
        (" req, next", False),
        (" req # comment", True),
        (" args...", True),
        (" req, options...", True),
        (" req, next, options...", False),
    ],
)
def test_julia_http_do_arity(tmp_path: Path, args: str, selected: bool) -> None:
    before = "using HTTP\nHTTP.listen!(8080) "
    engine = _query(tmp_path, before + "do" + args + "\n  idle()\nend")
    _expect(engine, "app:<lambda>@" + str(len(before)) if selected else None)


@pytest.mark.parametrize(
    "source",
    [
        "using HTTP\nrespond(req)=1\nHTTP.serve!(;respond)",
        "using HTTP\nrespond(req)=1\nHTTP.serve!(; handler=respond)",
        "import HTTP as H\nrespond(req)=1\nHTTP.serve(respond)",
        "import HTTP: Request\nrespond(req)=1\nHTTP.serve(respond)",
        "import Other as H\nrespond(req)=1\nH.serve(respond)",
        "import .HTTP\nrespond(req)=1\nHTTP.serve(respond)",
        "using Other.HTTP\nrespond(req)=1\nHTTP.serve(respond)",
        "import HTTP as H\nimport Other as H\nrespond(req)=1\nH.serve(respond)",
        "import HTTP: serve! as start\nimport Other: start\nrespond(req)=1\nstart(respond)",
        "import HTTP: listen\nrespond(req)=1\nserve(respond)",
        "import HTTP: HTTP as H\nrespond(req)=1\nH.request(respond)",
        "import HTTP as H\nrespond(req)=1\nH.WebSockets.listen(respond)",
        "import HTTP as H\nrespond(x)=1\nrespond(x,y)=2\nH.listen(respond)",
        "import HTTP as H\nH.listen(respond)\nrespond(x)=1",
        "respond(x)=1\nH.listen(respond)\nimport HTTP as H",
        "import HTTP as H\nH.listen(8080) do x, y\n x\nend",
        "import HTTP as H\nfunction f(H)\n H.serve!() do x\n x\n end\nend",
        "import HTTP as H\nfunction f()\n H.serve!() do x\n x\n end\n H=other\nend",
        "import HTTP as H\nlet H=other\n H.serve!() do x\n x\n end\nend",
        "import HTTP as H\nfor H in providers\n H.serve!() do x\n x\n end\nend",
        "import HTTP: listen! as start\nfunction f(start)\n start() do x\n x\n end\nend",
        "import HTTP as H\nquote\n H.serve!(8080) do x\n x\n end\nend",
        "import HTTP as H\nmodule Child\nrespond(x)=1\nH.serve(respond)\nend",
    ],
)
def test_julia_http_requires_unambiguous_visible_binding(tmp_path: Path, source: str) -> None:
    _expect(_query(tmp_path, source), None)


@pytest.mark.parametrize(
    ("declaration", "selected"),
    [
        ("function respond(x; debug=false)\n 1\nend", True),
        ("function respond(req, args...; required)\n 1\nend", False),
        ("const respond = req -> 1", True),
        ("respond = (req, extra) -> 1", False),
        ("const respond = function(req)\n 1\nend", True),
    ],
)
def test_julia_http_other_declaration_forms(
    tmp_path: Path, declaration: str, selected: bool
) -> None:
    engine = _query(tmp_path, "import HTTP as H\n" + declaration + "\nH.listen!(respond,8080)")
    _expect(engine, "app:respond" if selected else None)
