"""Redundant Erlang atom quotes must not change dispatch, visibility or ownership."""

from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, TypeRef
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(
    ("behaviour", "callback", "args", "description"),
    [
        ("gen_server", "handle_call", "X,Y,Z", "OTP gen_server"),
        ("gen_server", "handle_cast", "X,Y", "OTP gen_server"),
        ("gen_server", "handle_info", "X,Y", "OTP gen_server"),
        ("cowboy_handler", "init", "X,Y", "Cowboy request"),
        ("cowboy_websocket", "init", "X,Y", "Cowboy WebSocket"),
        ("cowboy_websocket", "websocket_handle", "X,Y", "Cowboy WebSocket"),
    ],
)
def test_erlang_callback_identity(
    tmp_path: Path,
    behaviour: str,
    callback: str,
    args: str,
    description: str,
) -> None:
    path = tmp_path / "app.erl"
    arity = args.count(",") + 1
    target = f"app:{callback}/{arity}"
    kind, trust = (
        ("third_party", "semi_trusted_external")
        if behaviour == "gen_server"
        else ("api", "untrusted_external")
    )
    for variant in ("plain", "behaviour", "export", "definition", "all", "without"):

        def atom(name: str, role: str, variant: str = variant) -> str:
            return f"'{name}'" if variant in {role, "all"} else name

        attribute = "" if variant == "without" else f"-behaviour({atom(behaviour, 'behaviour')})."
        call = f"?MODULE:{atom(callback, 'call')}({args})"
        path.write_text(
            f"-module({atom('app', 'module')}).\n{attribute}\n"
            f"-export([{atom(callback, 'export')}/{arity}]).\n"
            f"{atom(callback, 'definition')}({args}) -> X.\n"
            f"{callback}(X) -> X.\n"
            f"run({args}) -> {call}.\n"
        )
        engine = QueryEngine.from_directory(str(tmp_path), language="erlang")
        assert not engine.parse_diagnostics()
        tags = engine.attack_surface()
        assert [tag["node_id"] for tag in tags] == [target]
        tag = tags[0]
        if variant == "without":
            assert tag["description"] == "Erlang -export declaration"
        else:
            assert tag["description"].startswith(description)
            assert (tag["kind"], tag["trust_level"]) == (kind, trust)
        (fact,) = engine.entrypoint_evidence()
        assert fact["node_id"] == target and fact["reported"] and fact["rule"] == "source_pattern"
        assert fact["location"]["start_line"] == fact["location"]["end_line"] == 4
        call_id = f"app:run/{arity}"
        (site,) = engine.call_sites(call_id)
        assert site["syntax"] == call and site["location"]["start_line"] == 6
        assert site["bindings"] == [{"target_id": target, "confidence": "certain"}]
        restored = QueryEngine.from_snapshot(engine.to_snapshot())
        assert restored.entrypoint_evidence() == [fact]
        assert restored.call_sites(call_id) == [site]


@pytest.mark.parametrize("arity", ["1", " 1", "01", "2#1", "0_1", " % count\n1"])
def test_erlang_quoted_imports_calls_and_specs(tmp_path: Path, arity: str) -> None:
    (tmp_path / "worker.erl").write_text(
        f"-module('worker').\n-export(['pick'/{arity}]).\n"
        "-spec 'pick'(atom()) -> atom().\n"
        "pick(left) -> 'first'();\n'pick'(right) -> last().\n"
        "first() -> left.\n'last'() -> right.\n"
    )
    (tmp_path / "app.erl").write_text(
        f"-module(app).\n-import('worker', ['pick'/{arity}]).\n"
        "run() -> pick(left), 'pick'(right), 'worker':pick(left), worker:'pick'(right), pick().\n"
        "pick() -> local.\n"
    )
    graph = parse_directory(str(tmp_path), language="erlang", strict=True)
    unit = graph.nodes["worker:pick/1"]
    assert unit.name == "pick" and "worker:'pick'/1" not in graph.nodes
    assert dict(unit.attributes)["erlang_exported"] is True
    assert unit.parameters[0].type_ref == unit.return_type == TypeRef("atom")
    assert (unit.location.start_line, unit.location.end_line) == (
        4 + arity.count("\n"),
        5 + arity.count("\n"),
    )
    assert graph.dependencies == ["worker"]
    query = QueryEngine.from_graph(graph)
    for owner, targets in (
        ("worker:pick/1", ["worker:first/0", "worker:last/0"]),
        ("app:run/0", ["worker:pick/1"] * 4 + ["app:pick/0"]),
    ):
        assert [site["bindings"] for site in query.call_sites(owner)] == [
            [{"target_id": target, "confidence": "certain"}] for target in targets
        ]


@pytest.mark.parametrize(
    "atom",
    [
        "'IF'",
        "'Init'",
        "'if'",
        "'end'",
        "'else'",
        "'a-b'",
        "'with space'",
        "'?MODULE'",
        "'a/b'",
        "'λ'",
        r"'a\x62'",
    ],
)
def test_erlang_required_quotes_are_preserved(tmp_path: Path, atom: str) -> None:
    (tmp_path / "app.erl").write_text(
        f"-module(app).\n-behaviour('GEN_SERVER').\n-export([{atom}/0,handle_info/2]).\n"
        f"{atom}() -> ok.\nhandle_info(_,_) -> {atom}().\n"
    )
    query = QueryEngine.from_directory(str(tmp_path), language="erlang")
    assert not query.parse_diagnostics()
    assert {tag["node_id"]: tag["description"] for tag in query.attack_surface()} == {
        f"app:{atom}/0": "Erlang -export declaration",
        "app:handle_info/2": "Erlang -export declaration",
    }
    (site,) = query.call_sites("app:handle_info/2")
    assert site["bindings"] == [{"target_id": f"app:{atom}/0", "confidence": "certain"}]


@pytest.mark.parametrize("call", ["throw(ok)", "'throw'(ok)", "'erlang':'throw'(ok)"])
def test_erlang_quoted_failure_keeps_handler_and_expression(tmp_path: Path, call: str) -> None:
    (tmp_path / "app.erl").write_text(
        f"-module(app).\n'run'() -> try {call} catch 'error':_ -> bad; 'throw':_ -> good end.\n"
    )
    graph = parse_directory(str(tmp_path), language="erlang", strict=True)
    trace = graph.error_trace("app:run/0")
    assert trace
    assert len(trace.paths) == 1
    path = trace.paths[0]
    assert path.outcome == "caught"
    assert len(path.steps) == 2
    first, caught = path.steps
    assert first.expression == call.split(":")[-1]
    assert first.error_type == caught.error_type == "throw"
    assert caught.expression == "'throw':_" and caught.confidence == EdgeConfidence.INFERRED


def test_erlang_quoted_local_and_imported_functions_outrank_failure_heuristics(
    tmp_path: Path,
) -> None:
    (tmp_path / "app.erl").write_text(
        "-module(app).\n-compile({no_auto_import,[throw/1,error/1]}).\n"
        "-import('worker', ['error'/1]).\n"
        "run() -> {'throw'(ok), 'error'(ok), error(), 'exit'()}.\n"
        "throw(X) -> X.\n'error'() -> happy.\nexit() -> fine.\n"
    )
    (tmp_path / "worker.erl").write_text(
        "-module(worker).\n-export([error/1]).\n'error'(X) -> X.\n"
    )
    graph = parse_directory(str(tmp_path), language="erlang", strict=True)
    run = graph.nodes["app:run/0"]
    assert not run.exception_events and not run.exception_types
    assert [site["bindings"] for site in QueryEngine.from_graph(graph).call_sites(run.id)] == [
        [{"target_id": target, "confidence": "certain"}]
        for target in ("app:throw/1", "worker:error/1", "app:error/0", "app:exit/0")
    ]


def test_erlang_quoted_arities_keep_incompatible_exports_unresolved(tmp_path: Path) -> None:
    (tmp_path / "app.erl").write_text(
        "-module(app).\n-export(['work'/2#10, 'send'/256, 'other'/1234567890]).\n"
        "work(X) -> X.\nwork(X, Y) -> {X, Y}.\n"
        "run() -> ?MODULE:'work'(1), ?MODULE:work(1,2).\n"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="erlang")
    assert [tag["node_id"] for tag in engine.attack_surface()] == ["app:work/2"]
    wrong, right = engine.call_sites("app:run/0")
    assert wrong["bindings"][0]["confidence"] == "uncertain"
    assert wrong["bindings"][0]["target_id"].startswith("proxy.unresolved:")
    assert right["bindings"] == [{"target_id": "app:work/2", "confidence": "certain"}]


def test_erlang_quoted_builtin_requires_matching_arity(tmp_path: Path) -> None:
    (tmp_path / "app.erl").write_text(
        "-module(app).\nrun(P) -> 'erlang':'exit'(P, stop), 'error'(bad, [P]).\n"
    )
    graph = parse_directory(str(tmp_path), language="erlang", strict=True)
    (event,) = graph.nodes["app:run/1"].exception_events
    assert event.expression == "'error'(bad, [P])"
    assert graph.nodes["app:run/1"].exception_types == (TypeRef("error"),)
