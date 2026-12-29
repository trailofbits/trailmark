"""A literal export_all compile option changes both exports and remote calls."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import EdgeConfidence, EdgeKind
from trailmark.parse import parse_directory

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize(
    ("options", "implicit"),
    [
        ("-compile(export_all).", True),
        ("-compile('export_all').", True),
        ("-compile((export_all)).", True),
        ("-compile([debug_info, export_all, nowarn_export_all]).", True),
        ("-compile([nowarn_export_all, 'export_all']).", True),
        ("-compile([[export_all]]).", True),
        ("-compile([debug_info | [export_all]]).", True),
        ("-compile(export_all).\n-compile(no_export_all).", True),
        ("", False),
        ("-compile({export_all,true}).", False),
        ("-compile(nowarn_export_all).", False),
        ("-compile(no_export_all).", False),
        ("% -compile(export_all).", False),
        ("-example(export_all).", False),
        ("-ifdef(EXPORT).\n-compile(export_all).\n-endif.", False),
        ("-define(OPT, export_all).\n-compile(?OPT).", False),
    ],
)
def test_module_exports_and_self_calls(tmp_path: Path, options: str, implicit: bool) -> None:
    source = f"""-module(app).
-behaviour(gen_server).
-export([run/0]).
{options}
'handle_call'(X, _From, S) -> {{reply, X, S}}.
handle_call(X) -> X.
local() -> ok.
run() -> ?MODULE:handle_call(message, from, ok).
"""
    (tmp_path / "app.erl").write_text(source)
    (tmp_path / "other.erl").write_text("-module(other).\nlocal() -> ok.\n")
    graph = parse_directory(str(tmp_path), "erlang", strict=True)
    tags = detect_entrypoints(graph, str(tmp_path))
    extra = {"app:handle_call/1", "app:handle_call/3", "app:local/0"} if implicit else set()
    assert set(tags) == {"app:run/0"} | extra
    assert tags["app:run/0"].description == "Erlang -export declaration"
    for key, node in graph.nodes.items():
        attributes = dict(node.attributes)
        if "erlang_arity" in attributes:
            assert attributes["erlang_exported"] is (key in tags)
            assert attributes.get("erlang_export_all", False) is (key in extra)
    if implicit:
        assert tags["app:handle_call/3"].description == "OTP gen_server message callback"
        for key in ("app:handle_call/1", "app:local/0"):
            assert tags[key].description == "Erlang -compile(export_all)"
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert edge.source_id == "app:run/0"
    assert (edge.target_id == "app:handle_call/3") is implicit
    assert (edge.confidence == EdgeConfidence.CERTAIN) is implicit


def test_export_all_does_not_supply_a_missing_or_conditional_definition(tmp_path: Path) -> None:
    (tmp_path / "app.erl").write_text(
        "-module(app).\n-compile(export_all).\n-ifdef(ENABLE).\nchoose() -> ok.\n-endif.\n"
        "choose(X) -> X.\nrun() -> ?MODULE:choose(), ?MODULE:choose(a,b).\n"
    )
    graph = parse_directory(str(tmp_path), "erlang", strict=True)
    assert set(detect_entrypoints(graph, str(tmp_path))) == {"app:choose/1", "app:run/0"}
    edges = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(edges) == 2
    assert all(edge.confidence == EdgeConfidence.UNCERTAIN for edge in edges)
