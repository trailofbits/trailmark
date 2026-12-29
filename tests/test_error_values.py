"""Traces from failure values to their distinct call-site uses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(root: Path, language: str, source: str) -> QueryEngine:
    suffix = {"aiken": "ak", "rust": "rs", "sway": "sw"}.get(language, language)
    path = root / f"app.{suffix}"
    path.write_text(source)
    return QueryEngine.from_graph(parse_file(str(path), language, strict=True))


def _routes(trace: dict[str, Any]) -> dict[str, tuple[list[str], str]]:
    return {
        path["steps"][1]["node_id"].split(":")[-1]: (
            [s["action"] for s in path["steps"][2:]],
            path["outcome"],
        )
        for path in trace["paths"]
    }


@pytest.mark.parametrize(
    ("language", "source", "expression"),
    [
        (
            "rust",
            "fn fail() -> Result<u8, E> { return Err(E::Bad); } "
            "fn relay() -> Result<u8, E> { fail() }",
            "Err(E::Bad)",
        ),
        (
            "zig",
            "fn fail() !u8 { return error.Bad; } fn relay() !u8 { return fail(); }",
            "error.Bad",
        ),
        (
            "swift",
            "func fail() -> Result<Int, Failure> { return .failure(.bad) }\n"
            "func relay() -> Result<Int, Failure> { fail() }",
            ".failure(.bad)",
        ),
        (
            "cairo",
            "fn fail() -> Result<felt252, felt252> { Result::Err(2) } "
            "fn relay() -> Result<felt252, felt252> { let x = fail()?; Result::Ok(x) }",
            "Result::Err(2)",
        ),
        (
            "sway",
            "script; fn fail() -> Result<u64, E> { Result::Err(E::Bad) } "
            "fn relay() -> Result<u64, E> { let x = fail()?; Result::Ok(x) }",
            "Result::Err(E::Bad)",
        ),
        (
            "move",
            "module foo::bar { fun fail(): Result<u64, E> { Result::Err(1) } "
            "fun relay(): Result<u64, E> { fail() } }",
            "Result::Err(1)",
        ),
        (
            "aiken",
            'fn fail_it() -> Result<Int, String> { Error("bad") } '
            "fn relay() -> Result<Int, String> { fail_it() }",
            'Error("bad")',
        ),
    ],
)
def test_result_forwarding(tmp_path: Path, language: str, source: str, expression: str) -> None:
    engine = _engine(tmp_path, language, source)
    trace = engine.error_trace("fail_it" if language == "aiken" else "fail")
    assert [(s["action"], s["expression"], s["result_index"]) for s in trace["origins"]] == [
        ("return_error", expression, 0)
    ]
    assert _routes(trace) == {"relay": (["forward"], "graph_boundary")}
    if language in {"cairo", "sway"}:
        assert [s["expression"] for s in engine.error_trace("relay")["origins"]] == ["fail()?"]


def test_rust_transfers_stops_and_unknown_use(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "rust",
        """
fn fail() -> Result<u8, E> { Err(E::Bad) }
fn relay() -> Result<u8, E> { let value = fail()?; Ok(value) }
fn ignore() { let _ = relay(); }
fn recover() -> u8 { fail().unwrap_or(5) }
fn checked() -> bool { fail().is_err() }
fn trap() { fail().expect("failed"); }
fn convert() -> Result<u8, Other> { fail().map_err(Other::from) }
fn inspect() { report(fail()); }
""",
    )
    trace = engine.error_trace("fail")
    assert _routes(trace) == {
        "relay": (["forward", "caller", "discard"], "discarded"),
        "recover": (["consume"], "consumed"),
        "checked": (["tested"], "tested"),
        "trap": (["panic"], "panic"),
        "convert": (["wrap"], "graph_boundary"),
        "inspect": ([], "unknown_result_use"),
    }
    assert "unknown_result_use" in trace["gaps"]
    assert [s["expression"] for s in engine.error_trace("relay")["origins"]] == ["fail()?"]


def test_rust_local_and_match_arms(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "rust",
        """
fn fail() -> Result<u8, E> { Err(E::Bad) }
fn relay() -> Result<u8, E> { let r = fail(); return r; }
fn trap() { let r = fail(); r.unwrap(); }
fn recover() -> u8 { match fail() { Ok(n) => n, Err(_) => 0 } }
fn same() -> Result<u8, E> { match fail() { Ok(n) => Ok(n), Err(e) => return Err(e) } }
fn guarded() -> u8 { match fail() { Err(e) if transient(e) => 0, _ => 1 } }
fn changed() -> Result<u8, E> { let mut r = fail(); r = Ok(1); r }
fn unused() { let _result = fail(); return; }
""",
    )
    assert _routes(engine.error_trace("fail")) == {
        "relay": (["forward"], "graph_boundary"),
        "trap": (["panic"], "panic"),
        "recover": (["check", "consume"], "consumed"),
        "same": (["check", "forward"], "graph_boundary"),
        "guarded": ([], "unknown_result_use"),
        "changed": ([], "unknown_result_use"),
        "unused": ([], "unknown_result_use"),
    }


def test_rust_origins_require_escaping_values_and_constructor_syntax(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "rust",
        """
fn branch(x: bool) -> Result<u8, E> {
    if x { Result::Err(E::Bad) } else { Ok(1) }
}
fn bound() -> Result<u8, E> { let value = Result::Err(E::Bound); value }
fn nested() -> Result<Result<u8, E>, E> {
    let _ = || -> Result<u8, E> { return Result::Err(E::Closure); };
    let _ = "Err(E::String)";
    Ok(Result::Err(E::Inner))
}
fn unrelated() -> Other { Other::Err(E::Other) }
fn shadowed() -> Result<u8, E> { Err(E::Shadowed) }
fn Err(e: E) -> Result<u8, E> { Ok(1) }
fn optional() -> Option<u8> { Some(read()?) }
""",
    )
    origins = engine.error_trace("branch")["origins"]
    assert [s["expression"] for s in origins] == ["Result::Err(E::Bad)"]
    assert [s["expression"] for s in engine.error_trace("bound")["origins"]] == [
        "Result::Err(E::Bound)"
    ]
    for name in ("nested", "unrelated", "shadowed", "optional"):
        assert engine.error_trace(name)["origins"] == []


@pytest.mark.parametrize(
    ("origin", "caller", "start"),
    [
        ("", "", (1, 0)),
        ("pub ", "", (1, 4)),
        ("", "pub ", (1, 0)),
        ("pub ", "pub ", (1, 4)),
        ("pub\n", "pub\n", (2, 0)),
        ("pub inline ", "pub inline ", (1, 4)),
    ],
)
def test_zig_visibility_preserves_return_and_use_owners(
    tmp_path: Path, origin: str, caller: str, start: tuple[int, int]
) -> None:
    source = (
        f"{origin}fn toss() !u8 {{ return error.Bad; }}\n"
        f"{caller}fn route() !u8 {{ return try toss(); }}\n"
        f"{caller}fn consume() u8 {{ return toss() catch 9; }}\n"
    )
    path = tmp_path / "app.zig"
    path.write_text(source)
    graph = parse_file(str(path), "zig", strict=True)
    engine = QueryEngine.from_graph(graph)
    location = graph.nodes["app:toss"].location
    assert (location.start_line, location.start_col) == start
    trace = engine.error_trace("toss")
    (error,) = trace["origins"]
    assert (error["node_id"], error["action"], error["expression"]) == (
        "app:toss",
        "return_error",
        "error.Bad",
    )
    assert _routes(trace) == {
        "route": (["forward"], "graph_boundary"),
        "consume": (["consume"], "consumed"),
    }
    assert len(trace["paths"]) == 2
    for route in trace["paths"]:
        _, call, result = route["steps"]
        assert call["node_id"] == result["node_id"]
        (site,) = engine.call_sites(call["node_id"])
        assert site["id"] == call["call_site_id"]
        assert site["syntax"] == "toss()"
        line = source.splitlines()[call["location"]["start_line"] - 1]
        assert f"fn {call['node_id'].split(':')[-1]}(" in line
        assert call["location"]["start_col"] == line.index("toss(") + len("toss")
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.error_trace("app:toss") == trace


def test_zig_public_container_methods_do_not_share_result_evidence(tmp_path: Path) -> None:
    source = """const Box = struct {
    pub fn toss() !u8 { return error.Bad; }
    pub fn run() u8 { return toss() catch 9; }
};
pub fn toss() !u8 { return 0; }
"""
    path = tmp_path / "app.zig"
    path.write_text(source)
    graph = parse_directory(str(tmp_path), "zig", strict=True)
    engine = QueryEngine.from_graph(graph)
    assert not engine.error_trace("app:toss")["origins"]
    trace = engine.error_trace("app:Box.toss")
    (failure,) = trace["paths"]
    assert failure["outcome"] == "consumed"
    assert [(s["node_id"], s["action"]) for s in failure["steps"]] == [
        ("app:Box.toss", "return_error"),
        ("app:Box.run", "caller"),
        ("app:Box.run", "consume"),
    ]
    assert graph.nodes["app:Box.toss"].location.start_col == 8
    assert graph.nodes["app:toss"].location.start_col == 4


def test_zig_catch_fallback_and_payload(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "zig",
        """
fn fail() !u8 { return error.Broken; }
fn recover() void { _ = fail() catch 0; }
fn forced() u8 { return fail() catch unreachable; }
fn relay() !u8 { return try fail(); }
fn local() !u8 { const value = fail(); return try value; }
fn same() !u8 { return fail() catch |err| { return err; }; }
fn replace() !u8 { return fail() catch return error.Replaced; }
""",
    )
    trace = engine.error_trace("fail")
    assert _routes(trace) == {
        "recover": (["consume"], "consumed"),
        "forced": (["panic"], "panic"),
        "relay": (["forward"], "graph_boundary"),
        "local": (["forward"], "graph_boundary"),
        "same": (["forward"], "graph_boundary"),
        "replace": (["replace"], "graph_boundary"),
    }
    replacement = next(
        p["steps"][-1] for p in trace["paths"] if p["steps"][-1]["action"] == "replace"
    )
    assert replacement["expression"] == "error.Replaced"
    assert [s["expression"] for s in engine.error_trace("relay")["origins"]] == ["try fail()"]


def test_swift_try_operator_is_local_to_the_call(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "swift",
        """
enum Failure: Error { case bad }
func fail() throws { throw Failure.bad }
func optional() { _ = try? fail() }
func forced() { try! fail() }
func plain() throws { try fail() }
func caught() { do { try fail() } catch { print(error) } }
class Runner {
    init() { try? fail() }
    deinit { try! fail() }
}
""",
    )
    assert _routes(engine.error_trace("fail")) == {
        "optional": (["optional"], "optional"),
        "forced": (["forced"], "panic"),
        "plain": ([], "graph_boundary"),
        "caught": (["catch"], "caught"),
        "Runner.init": (["optional"], "optional"),
        "Runner.deinit": (["forced"], "panic"),
    }


def test_swift_throws_and_result_use_different_paths(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "swift",
        """
func mixed() throws -> Result<Int, Failure> {
    if forbidden { throw Failure.denied }
    return .failure(.bad)
}
func optional() { _ = try? mixed() }
func forced() { _ = try! mixed() }
""",
    )
    trace = engine.error_trace("mixed")
    assert sorted((p["steps"][0]["action"], p["outcome"]) for p in trace["paths"]) == [
        ("return_error", "discarded"),
        ("return_error", "discarded"),
        ("throw", "optional"),
        ("throw", "panic"),
    ]


def test_swift_extension_preserves_try_operator_across_snapshot(tmp_path: Path) -> None:
    (tmp_path / "Types.swift").write_text(
        "struct Client { func fail() throws { throw Failure.bad } }"
    )
    (tmp_path / "Calls.swift").write_text(
        "extension Client { func run() { _ = try? self.fail() } }"
    )
    engine = QueryEngine.from_graph(parse_directory(str(tmp_path), "swift", strict=True))
    trace = engine.error_trace("Types:Client.fail")
    assert _routes(trace) == {"Client.run": (["optional"], "optional")}
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.error_trace("Types:Client.fail") == trace
