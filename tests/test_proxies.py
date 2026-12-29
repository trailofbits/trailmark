"""Identity and type resolution regressions for graph normalization."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import Mock, call

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from trailmark.analysis.proxies import (
    _callable_owner,
    _DescendingProxyEscape,
    _escape_proxy_symbol,
    _escaped_prefix_lengths,
    ensure_proxy_nodes,
)
from trailmark.models.edges import CodeEdge, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    CodeUnit,
    NodeKind,
    NodeOrigin,
    SourceLocation,
    TypeParameter,
    TypeRef,
)
from trailmark.parse import parse_directory

_LOCATION = SourceLocation("app.py", 1, 3)


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "symbol",
    [
        "",
        " \t\n ",
        "a! b",
        "!a!!b!",
        "!!!",
        "λx",
        "a\x00b\x1fc",
        "a\u00a0b\u2003c",
        'call("x").value(1)',
        "".join(chr(code) for code in range(128)),
    ],
)
def test_proxy_symbol_escaping_preserves_existing_ids(symbol: str) -> None:
    original = symbol.strip() or "unknown"
    expected = re.sub(r"[^0-9A-Za-z_.@$:-]+", "_", re.sub(r"\s+", "_", original))
    assert _escape_proxy_symbol(symbol) == expected


@pytest.mark.mutation_fast
@settings(max_examples=150)
@given(st.text(alphabet="aB_:+!() \t\n\u00a0\u2003\x00", max_size=80))
def test_descending_proxy_escape_matches_full_escape(symbol: str) -> None:
    escape = _DescendingProxyEscape()
    lengths = _escaped_prefix_lengths(symbol)
    for end in range(len(symbol), -1, -1):
        prefix = symbol[:end]
        expected = re.sub(r"[^0-9A-Za-z_.@$:-]+", "_", re.sub(r"\s+", "_", prefix.strip()))
        assert escape(prefix) == (expected or "unknown")
        assert lengths[end] == len(expected)
    assert escape("unrelated!") == _escape_proxy_symbol("unrelated!")


@pytest.mark.mutation_fast
@pytest.mark.parametrize("prefix", ["", "proxy:external:"])
def test_descending_proxy_escape_reuses_long_prefixes(prefix: str) -> None:
    symbol = "call(" + ("a! \u00a0()" * 250)
    escape = _DescendingProxyEscape(prefix)
    for end in range(len(symbol), 1024, -11):
        assert escape(symbol[:end]) == prefix + _escape_proxy_symbol(symbol[:end])
    assert escape.prefix_lengths is not None


def _unit(node_id: str, name: str, kind: NodeKind = NodeKind.FUNCTION) -> CodeUnit:
    return CodeUnit(node_id, name, kind, _LOCATION)


@pytest.mark.mutation_fast
def test_callable_owner_stops_before_revisiting_a_container() -> None:
    graph = CodeGraph(nodes={name: _unit(name, name, NodeKind.CLASS) for name in ("A", "B")})
    owners = Mock(spec=dict)
    # The path is work -> A -> B -> A. Revisiting A must not consume another lookup.
    owners.get.side_effect = ["A", "B", "A"]
    assert _callable_owner("work", graph, owners, {NodeKind.FUNCTION}) is None
    assert owners.get.call_args_list == [call("work"), call("A"), call("B")]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("outer", "inner", "expected"),
    [
        (False, True, False),
        (True, False, False),
        (False, False, False),
        (True, True, True),
        (None, None, True),
    ],
)
def test_deferred_calls_respect_explicit_non_executable_declarations(
    outer: bool | None, inner: bool | None, expected: bool
) -> None:
    parent = CodeUnit(
        "app:outer",
        "outer",
        NodeKind.FUNCTION,
        _LOCATION,
        attributes=() if outer is None else (("executable", outer),),
    )
    child = CodeUnit(
        "app:outer.inner",
        "inner",
        NodeKind.FUNCTION,
        _LOCATION,
        attributes=() if inner is None else (("executable", inner),),
    )
    graph = CodeGraph(
        nodes={parent.id: parent, child.id: child},
        edges=[CodeEdge(parent.id, child.id, EdgeKind.CONTAINS)],
    )
    ensure_proxy_nodes(graph)
    ensure_proxy_nodes(graph)
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert len(calls) == int(expected)
    assert all(dict(edge.attributes).get("deferred") is True for edge in calls)


@pytest.mark.mutation_fast
def test_unresolved_proxy_cannot_alias_concrete_source_namespace(tmp_path: Path) -> None:
    (tmp_path / "proxy").mkdir()
    (tmp_path / "proxy" / "unresolved.py").write_text(
        "class obj:\n    def foo(self):\n        pass\n"
    )
    (tmp_path / "caller.py").write_text("def invoke():\n    obj.foo()\n")

    graph = parse_directory(str(tmp_path))

    concrete = graph.nodes["proxy.unresolved:obj.foo"]
    assert concrete.origin == NodeOrigin.SOURCE
    call = next(edge for edge in graph.edges if edge.source_id == "caller:invoke")
    assert call.target_id != concrete.id
    assert graph.nodes[call.target_id].origin == NodeOrigin.PROXY
    assert dict(graph.nodes[call.target_id].attributes)["raw_symbol"] == "obj.foo"


@pytest.mark.mutation_fast
def test_distinct_raw_symbols_do_not_collapse_after_escaping() -> None:
    graph = CodeGraph(
        nodes={"app:f": _unit("app:f", "f")},
        edges=[
            CodeEdge("app:f", "operator<", EdgeKind.CALLS),
            CodeEdge("app:f", "operator>", EdgeKind.CALLS),
        ],
    )
    ensure_proxy_nodes(graph)
    before_nodes = graph.nodes.copy()
    before_edges = graph.edges.copy()
    ensure_proxy_nodes(graph)

    assert len(graph.nodes) == 3
    assert len({edge.target_id for edge in graph.edges}) == 2
    assert {dict(graph.nodes[edge.target_id].attributes)["raw_symbol"] for edge in graph.edges} == {
        "operator<",
        "operator>",
    }
    assert graph.nodes == before_nodes
    assert graph.edges == before_edges


@pytest.mark.mutation_fast
def test_same_proxy_identity_reuses_node_and_retains_call_sites() -> None:
    graph = CodeGraph(
        nodes={"app:f": _unit("app:f", "f")},
        edges=[
            CodeEdge("app:f", "obj.foo", EdgeKind.CALLS, location=SourceLocation("app.py", 2, 2)),
            CodeEdge("app:f", "obj.foo", EdgeKind.CALLS, location=SourceLocation("app.py", 3, 3)),
        ],
    )

    ensure_proxy_nodes(graph)
    ensure_proxy_nodes(graph)

    assert len(graph.nodes) == 2
    assert graph.nodes["proxy.unresolved:obj.foo"].origin == NodeOrigin.PROXY
    assert len(graph.edges) == 2
    assert {edge.location.start_line for edge in graph.edges if edge.location} == {2, 3}


@pytest.mark.mutation_fast
def test_owner_type_parameter_shadows_a_concrete_type_only_inside_its_methods() -> None:
    owner = CodeUnit(
        "m:Box", "Box", NodeKind.CLASS, _LOCATION, type_parameters=(TypeParameter("T"),)
    )
    method = CodeUnit(
        "m:Box.get",
        "get",
        NodeKind.METHOD,
        SourceLocation("app.py", 2, 2),
        return_type=TypeRef("T"),
    )
    free = CodeUnit(
        "m:get", "get", NodeKind.FUNCTION, SourceLocation("app.py", 4, 4), return_type=TypeRef("T")
    )
    graph = CodeGraph(
        nodes={u.id: u for u in (owner, method, free, _unit("m:T", "T", NodeKind.CLASS))},
        edges=[CodeEdge(owner.id, method.id, EdgeKind.CONTAINS)],
    )

    ensure_proxy_nodes(graph)

    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.TYPE_USES] == [
        (free.id, "m:T")
    ]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("non_type_kind", [NodeKind.MODULE, NodeKind.FUNCTION, NodeKind.PROXY])
def test_non_types_do_not_make_a_real_type_ambiguous(non_type_kind: NodeKind) -> None:
    graph = CodeGraph(
        nodes={
            "Token": _unit("Token", "Token", non_type_kind),
            "Token:Token": _unit("Token:Token", "Token", NodeKind.CONTRACT),
            "Vault:balance": CodeUnit(
                "Vault:balance", "balance", NodeKind.METHOD, _LOCATION, return_type=TypeRef("Token")
            ),
        }
    )

    ensure_proxy_nodes(graph)

    assert [(edge.source_id, edge.target_id) for edge in graph.edges] == [
        ("Vault:balance", "Token:Token")
    ]


@pytest.mark.parametrize(
    "kind", [NodeKind.FUNCTION, NodeKind.MODULE, NodeKind.NAMESPACE, NodeKind.STATE_VARIABLE]
)
def test_non_type_targets_do_not_get_type_use_edges(kind: NodeKind) -> None:
    graph = CodeGraph(
        nodes={
            "m:Token": _unit("m:Token", "Token", kind),
            "m:f": CodeUnit("m:f", "f", NodeKind.FUNCTION, _LOCATION, return_type=TypeRef("Token")),
        }
    )

    ensure_proxy_nodes(graph)

    assert graph.edges == []


@pytest.mark.mutation_fast
def test_two_real_types_with_same_name_remain_ambiguous() -> None:
    graph = CodeGraph(
        nodes={
            "a:Token": _unit("a:Token", "Token", NodeKind.CLASS),
            "b:Token": _unit("b:Token", "Token", NodeKind.STRUCT),
            "m:f": CodeUnit("m:f", "f", NodeKind.FUNCTION, _LOCATION, return_type=TypeRef("Token")),
        }
    )

    ensure_proxy_nodes(graph)

    assert graph.edges == []
