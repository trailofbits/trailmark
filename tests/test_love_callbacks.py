"""LÖVE registers functions on a specific table, including through lexical aliases."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _load(folder: Path, source: str) -> QueryEngine:
    (folder / "main.lua").write_text(source + "\n")
    graph = parse_directory(str(folder), language="lua", strict=True)
    nodes, edges = dict(graph.nodes), list(graph.edges)
    graph.entrypoints.update(detect_entrypoints(graph, str(folder)))
    assert graph.nodes == nodes and graph.edges == edges
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert not restored.parse_diagnostics()
    assert restored.entrypoint_evidence() == engine.entrypoint_evidence()
    return restored


def _tags(engine: QueryEngine) -> set[str]:
    return {tag["node_id"] for tag in engine.attack_surface()}


@pytest.mark.parametrize(
    ("binding", "selected"),
    [
        ("", True),
        ("local love = {}", False),
        ("love = {}", False),
        ("local love = love", True),
        ("local love = _G.love", True),
        ("local love = require('love')", True),
        ("local love = require 'love'", True),
        ("local love = require('other')", False),
        ("local require = require\nlocal love = require('love')", True),
        ("local function require() return {} end\nlocal love = require('love')", False),
        ("package.loaded.love = {}\nlocal love = require('love')", False),
        ("package.loaded.other = {}\nlocal love = require('love')", True),
        ("local love = {}\nlove = require('love')", True),
        ("local love = love\nlove = {}", False),
        ("local x = {}\nlocal love = x", False),
        ("local x = love\nlocal love = (x)", True),
        ("local x, love = love, {}", False),
        ("local x, love = {}, love", True),
        ("do local love = {} end", True),
        ("local love", False),
        ("local _G = {love={}}\nlocal love = _G.love", False),
        ("local _ENV = {love={}}", False),
        ("local love = {update = function() end}", False),
    ],
)
def test_love_receiver_binding(tmp_path: Path, binding: str, selected: bool) -> None:
    engine = _load(tmp_path, binding + "\nfunction love.update(dt) step(dt) end")
    owner = "main:love.update" + (
        "@" + str(len((binding + "\n").encode())) if "update =" in binding else ""
    )
    assert _tags(engine) == ({owner} if selected else set())
    assert [site["syntax"] for site in engine.call_sites(owner)] == ["step(dt)"]


def test_love_replacement_retains_only_the_active_body(tmp_path: Path) -> None:
    head = "function love.update(dt) first(dt) end\n"
    second = "love.update = function(dt) second(dt) end"
    source = head + second
    old = "main:love.update"
    new = old + "@" + str(source.index("function(dt)"))
    engine = _load(tmp_path, source)
    assert _tags(engine) == {new}
    (event,) = engine.entrypoint_evidence()
    assert (event["rule"], event["node_id"], event["reported"]) == ("source_pattern", new, True)
    assert event["unresolved"] == ["runtime_activation"]
    assert event["location"] == {
        "file_path": str(tmp_path / "main.lua"),
        "start_line": 2,
        "end_line": 2,
        "start_col": second.index("function"),
        "end_col": len(second),
    }
    assert [s["syntax"] for s in engine.call_sites(old)] == ["first(dt)"]
    assert [s["syntax"] for s in engine.call_sites(new)] == ["second(dt)"]
    assert _tags(_load(tmp_path, head + "local love = {}\n" + second)) == {old}
    assert _tags(_load(tmp_path, source + "\nlove.update = nil")) == set()
    assert _tags(_load(tmp_path, head + "local game = love\nfunction game.update() end")) == {
        "main:game.update"
    }


@pytest.mark.parametrize(
    ("tail", "retained"),
    [
        ("do local love = {}\n function love.draw() end end", True),
        ("do love.draw = nil end", False),
        ("if enabled then love.draw = nil end", False),
        ("if enabled then function love.draw() end end", False),
        ("if enabled then local love = {}\n love.draw = nil end", True),
        ("for love in pairs({}) do love.draw = nil end", True),
        ("local game = love\ngame[key] = nil", False),
        ("love['draw'] = other", False),
        ("function install() love.draw = nil end", True),
        ("function other.draw() end", True),
        ("love.draw = love.draw", True),
    ],
)
def test_love_ambiguous_or_foreign_writes(tmp_path: Path, tail: str, retained: bool) -> None:
    engine = _load(tmp_path, "function love.draw() end\n" + tail)
    assert _tags(engine) == ({"main:love.draw"} if retained else set())


def test_love_11_5_callback_names_and_source_boundaries(tmp_path: Path) -> None:
    names = [
        "load",
        "run",
        "update",
        "draw",
        "quit",
        "resize",
        "focus",
        "keypressed",
        "keyreleased",
        "textinput",
        "textedited",
        "mousepressed",
        "mousereleased",
        "mousemoved",
        "mousefocus",
        "wheelmoved",
        "touchpressed",
        "touchreleased",
        "touchmoved",
        "gamepadpressed",
        "gamepadreleased",
        "gamepadaxis",
        "joystickpressed",
        "joystickreleased",
        "joystickaxis",
        "joystickhat",
        "joystickadded",
        "joystickremoved",
        "filedropped",
        "directorydropped",
        "visible",
        "threaderror",
        "lowmemory",
        "displayrotated",
    ]
    head = "\n".join(f"function love.{name}() end" for name in names)
    (tmp_path / "helper.lua").write_text(head)
    engine = _load(tmp_path, head + "\nfunction love.click() end\nfunction other.draw() end")
    assert _tags(engine) == {"main:love." + name for name in names}
    for tag in engine.attack_surface():
        assert tag["description"] == "LÖVE application callback"
        assert (tag["kind"], tag["trust_level"], tag["asset_value"]) == (
            "api",
            "untrusted_external",
            "high",
        )


def test_love_direct_field_spellings_and_scope(tmp_path: Path) -> None:
    engine = _load(
        tmp_path,
        """
local game = love
function game:draw() end
love['update'] = function(dt) step(dt) end
do function love.keypressed(key) typed(key) end end
if flag then function love.run() end end
function install() function love.mousepressed() end end
""",
    )
    assert _tags(engine) == {"main:game.draw", "main:love['update']", "main:love.keypressed"}
    assert engine.call_sites("main:love['update']")[0]["syntax"] == "step(dt)"


def test_love_nested_roots_and_incomplete_or_stale_source(tmp_path: Path) -> None:
    paths = [tmp_path / name / "main.lua" for name in ("first", "second")]
    for path in paths:
        path.parent.mkdir()
    paths[0].write_text("function love.draw() end")
    paths[1].write_text("local love = {}\nfunction love.draw() end")
    graph = parse_directory(str(tmp_path), language="lua", strict=True)
    tags = detect_entrypoints(graph, str(tmp_path))
    assert [graph.nodes[key].location.file_path for key in tags] == [str(paths[0])]
    for replacement in ("function love.quit() end", "function love.draw() end\nif"):
        paths[0].write_text(replacement)
        assert not detect_entrypoints(graph, str(tmp_path))


def test_love_ignores_deep_foreign_receivers(tmp_path: Path) -> None:
    source = "local other = base" + ".other" * 1100
    engine = _load(tmp_path, source + "\nfunction love.run() end")
    assert _tags(engine) == {"main:love.run"}
