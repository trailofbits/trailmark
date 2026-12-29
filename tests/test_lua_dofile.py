"""A literal dofile can identify a source chunk without establishing execution."""

from pathlib import Path
from typing import Any

import pytest

from trailmark.analysis.entrypoint_candidates import discover_entrypoint_candidates
from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def _sites(engine: QueryEngine) -> list[dict[str, Any]]:
    return [e for e in engine.entrypoint_candidates() if e["rule"] == "lua.dofile"]


def _inspect(root: Path, source: str) -> QueryEngine:
    (root / "app.lua").write_text(source)
    (root / "lib.lua").write_text("print('selected')")
    return QueryEngine.from_directory(str(root), language="auto")


@pytest.mark.parametrize(
    ("source", "symbol"),
    [
        ("dofile('lib.lua')", "lib.lua"),
        ('dofile "./lib.lua"', "./lib.lua"),
        ("dofile [[lib.lua]]", "lib.lua"),
        ("dofile([==[lib.lua]==])", "lib.lua"),
        ("local dofile = dofile\ndofile('lib.lua')", "lib.lua"),
        ("local dofile = dofile('lib.lua')", "lib.lua"),
        ("package.path = 'unrelated'\ndofile('lib.lua')", "lib.lua"),
        ("dofile(-- only literal\n 'lib.lua')", "lib.lua"),
    ],
)
def test_literal_loader_keeps_its_call_and_records_the_chunk_separately(
    tmp_path: Path, source: str, symbol: str
) -> None:
    engine = _inspect(tmp_path, source)
    assert engine.parse_diagnostics() == []
    [site] = _sites(engine)
    assert (site["node_id"], site["source_id"]) == ("lib:<chunk>", "app:<chunk>")
    assert site["symbol"] == symbol
    assert site["binding"] == "resolved" and site["basis"] == "reference"
    assert site["details"] == {"path_base": "source_root"}
    assert site["unresolved"] == ["working_directory", "builtin_binding", "runtime_activation"]
    assert not site["reported"] and not engine.attack_surface()
    assert not engine.callers_of("lib:<chunk>")
    assert _sites(QueryEngine.from_snapshot(engine.to_snapshot())) == [site]


@pytest.mark.parametrize(
    "source",
    [
        "local function dofile(x) return x end\ndofile('lib.lua')",
        "function dofile(file) return file end\ndofile('lib.lua')",
        "function run(dofile) dofile('lib.lua') end",
        "do local dofile = fake; dofile('lib.lua') end",
        "for dofile in iter do dofile('lib.lua') end",
        "local dofile = dofile; dofile = fake; dofile('lib.lua')",
        "local _ENV = env\ndofile('lib.lua')",
        "_ENV = env\ndofile('lib.lua')",
        "_G.dofile = fake\ndofile('lib.lua')",
        "function _G.dofile() end\ndofile('lib.lua')",
        "_G['dofile'] = fake\ndofile('lib.lua')",
        "rawset(_G, 'dofile', fake)\ndofile('lib.lua')",
        "setfenv(1, env)\ndofile('lib.lua')",
        "setmetatable(_G, env)\ndofile('lib.lua')",
        "other.dofile('lib.lua')",
        "local path = 'lib.lua'; dofile(path)",
        "dofile('lib' .. '.lua')",
        r"dofile('lib\046lua')",
        "dofile('../lib.lua')",
        "dofile('/lib.lua')",
        "dofile()",
        "loadfile('lib.lua')",
        "require('lib')",
    ],
)
def test_shadowing_dynamic_paths_and_other_loaders_do_not_select_a_chunk(
    tmp_path: Path, source: str
) -> None:
    assert not _sites(_inspect(tmp_path, source))


def test_retargeting_a_nested_load_preserves_the_other_site(tmp_path: Path) -> None:
    engines = []
    (tmp_path / "alt.lua").write_text("print('changed')")
    for target in ("lib", "alt"):
        body = (
            f"function launch() dofile('{target}.lua') end\n"
            "do local dofile = fake; dofile('lib.lua') end\n"
            "dofile('lib.lua')\n"
        )
        engine = _inspect(tmp_path, body)
        assert [
            (f["source_id"], f["node_id"], f["location"]["start_line"]) for f in _sites(engine)
        ] == [("app:launch", f"{target}:<chunk>", 1), ("app:<chunk>", "lib:<chunk>", 3)]
        engines.append(engine)
    diff = engines[1].diff_against(engines[0])["entrypoint_evidence"]
    [added] = diff["added"]
    [removed] = diff["removed"]
    assert added["node"]["source"]["relative"] == "alt.lua"
    assert removed["node"]["source"]["relative"] == "lib.lua"
    assert added["source_node"]["name"] == removed["source_node"]["name"] == "launch"


def test_source_root_owns_the_path_and_excluded_files_stay_unresolved(tmp_path: Path) -> None:
    app = tmp_path / "app"
    vendor = tmp_path / "vendor"
    (app / "src").mkdir(parents=True)
    vendor.mkdir()
    (app / "src/main.lua").write_text("dofile('lib.lua')")
    (app / "src/lib.lua").write_text("print('sibling')")
    (vendor / "lib.lua").write_text("print('other root')")
    roots = (SourceRoot(str(app), "app"), SourceRoot(str(vendor), "vendor"))
    for selection in ("absent", "local", "excluded"):
        if selection == "local":
            (app / "lib.lua").write_text("print('selected')")
        policy = SourcePolicy(roots, exclude=("lib.lua",) if selection == "excluded" else ())
        engine = QueryEngine.from_directory(str(app), language="lua", source_policy=policy)
        [site] = _sites(engine)
        assert site["source_id"] == "app::src.main:<chunk>"
        assert site["node_id"] == ("app::lib:<chunk>" if selection == "local" else None)
        if selection != "local":
            assert site["binding"] == "unresolved"
            assert "target_not_in_selected_sources" in site["unresolved"]


def test_repeated_detection_preserves_call_owners_and_avoids_tags(tmp_path: Path) -> None:
    (tmp_path / "app.lua").write_text("dofile('lib.lua')\ndofile('lib.lua')\n")
    (tmp_path / "lib.lua").write_text("return 17, 23")
    graph = parse_directory(str(tmp_path), language="lua")
    assert not graph.entrypoint_evidence
    before = list(graph.edges)
    for _ in range(2):
        discover_entrypoint_candidates(graph)
    assert graph.edges == before
    assert not graph.entrypoints
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert all(c.source_id == "app:<chunk>" and c.target_id != "lib:<chunk>" for c in calls)
    assert [f["location"]["start_line"] for f in _sites(QueryEngine.from_graph(graph))] == [1, 2]
