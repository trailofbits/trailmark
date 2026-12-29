"""Protected calls and source fidelity for FunC wildcard catches."""

from hashlib import sha256
from pathlib import Path

import pytest

from tests.contract_helpers import source_slice
from trailmark.models import ExceptionEventKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _source(header: str, body: str = "toss();") -> str:
    return (
        "() toss() impure { throw(129); }\n"
        f"() route() impure {{ {{- é -}} try {{ toss(); }} {header} {{ {body} }} toss(); }}\n"
        "() anchor() impure { toss(); }\n"
        "() recv_internal() { route(); anchor(); }\n"
    )


@pytest.mark.parametrize(
    "header",
    [
        "catch (arg, code)",
        "catch (_name, code)",
        "catch (_, code)",
        "catch (arg, _)",
        "catch(_, _)",
        "catch (_)",
        "catch _",
        "catch\t_",
        "catch (\n  _,\n  code\n)",
    ],
)
def test_catch_changes_only_the_protected_call(tmp_path: Path, header: str) -> None:
    source = tmp_path / "pair.fc"
    data = _source(header).encode()
    source.write_bytes(data)
    graph = parse_directory(str(tmp_path), "func", strict=True)
    assert source.read_bytes() == data
    digest = sha256(data).hexdigest()
    assert graph.source_digests[str(source)] == digest
    (handler,) = graph.nodes["pair:route"].exception_events
    assert handler.kind == ExceptionEventKind.HANDLER
    assert handler.expression == header
    assert source_slice(data, handler.location) == header + " { toss(); }"
    assert handler.protected_region
    assert source_slice(data, handler.protected_region) == "{ toss(); }"

    query = QueryEngine.from_graph(graph)
    trace = query.error_trace("pair:toss")
    assert "source_parse_errors" not in trace["gaps"]
    assert [(o["node_id"], o["expression"], o["confidence"]) for o in trace["origins"]] == [
        ("pair:toss", "throw(129)", "uncertain")
    ]
    protected, inside, after = query.call_sites("pair:route")
    (anchor,) = query.call_sites("pair:anchor")
    for site in (protected, inside, after, anchor):
        assert site["syntax"] == "toss()"
        assert site["source_sha256"] == digest
        assert site["bindings"] == [{"target_id": "pair:toss", "confidence": "certain"}]
    paths = trace["paths"]
    assert len(paths) == 4
    by_site = {p["steps"][1]["call_site_id"]: p for p in paths}
    for site in (protected, inside, after, anchor):
        path = by_site[site["id"]]
        call, final = path["steps"][1:]
        assert call["action"] == "caller"
        assert call["node_id"] == site["caller_id"]
        assert call["location"] == site["location"]
        if site is protected:
            assert path["outcome"] == "caught"
            assert (final["node_id"], final["action"], final["expression"]) == (
                "pair:route",
                "catch",
                header,
            )
        else:
            assert path["outcome"] == "graph_boundary"
            assert (final["node_id"], final["action"]) == ("pair:recv_internal", "caller")
    restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
    assert restored.error_trace("pair:toss") == trace
    assert restored.call_sites("pair:route") == query.call_sites("pair:route")
    assert restored.exception_events("pair:route")[0]["expression"] == header


def test_wildcard_handler_can_replace_the_failure(tmp_path: Path) -> None:
    path = tmp_path / "pair.func"
    path.write_text(_source("catch _", "throw(130);"))
    graph = parse_file(str(path), strict=True)
    query = QueryEngine.from_graph(graph)
    trace = query.error_trace("pair:toss")
    (replaced,) = [p for p in trace["paths"] if any(s["action"] == "replace" for s in p["steps"])]
    assert [(s["node_id"], s["action"], s["expression"]) for s in replaced["steps"]] == [
        ("pair:toss", "throw", "throw(129)"),
        ("pair:route", "caller", None),
        ("pair:route", "catch", "catch _"),
        ("pair:route", "replace", "throw(130)"),
        ("pair:recv_internal", "caller", None),
    ]
    (origin,) = query.error_trace("pair:route")["origins"]
    assert origin["location"] == replaced["steps"][3]["location"]


def test_nested_catches_keep_their_own_headers_and_regions(tmp_path: Path) -> None:
    source = tmp_path / "pair.fc"
    body = """() route() impure {
  ;; catch (_, fake) { ghost(); }
  try {
    try { throw(129); } catch (_, inner) { }
    throw(130);
  } catch (outer, _) { }
  try { throw(131); } catch (arg, code) { }
}
slice text() { return "catch (_, _) { ghost(); }"; }
() recv_internal() { route(); }
"""
    source.write_text(body)
    graph = parse_file(str(source), strict=True)
    query = QueryEngine.from_graph(graph)
    trace = query.error_trace("pair:route")
    assert [o["expression"] for o in trace["origins"]] == ["throw(129)", "throw(130)", "throw(131)"]
    assert [(p["origin"], p["outcome"], p["steps"][-1]["expression"]) for p in trace["paths"]] == [
        (0, "caught", "catch (_, inner)"),
        (1, "caught", "catch (outer, _)"),
        (2, "caught", "catch (arg, code)"),
    ]
    assert [s["syntax"] for s in query.call_sites("pair:route")] == [
        "throw(129)",
        "throw(130)",
        "throw(131)",
    ]
    assert query.call_sites("pair:text") == []
    assert source.read_text() == body


@pytest.mark.parametrize(
    "header",
    [
        "catch (_, code, extra)",
        "catch (_ code)",
        "catch (_, if)",
        "catch (_, 3)",
        "catch _\n",
        "catch\n_",
        "catch (_ {- hi -}, code)",
    ],
)
def test_unrecognized_catch_shapes_retain_diagnostics(tmp_path: Path, header: str) -> None:
    source = tmp_path / "pair.fc"
    data = _source(header).encode()
    source.write_bytes(data)
    graph = parse_file(str(source))
    assert graph.parse_diagnostics
    assert graph.source_digests[str(source)] == sha256(data).hexdigest()
    assert source.read_bytes() == data


@pytest.mark.parametrize("body", ["toss( ;", "toss();"])
def test_other_parse_errors_prevent_partial_recovery(tmp_path: Path, body: str) -> None:
    path = tmp_path / "pair.fc"
    text = _source("catch (_, code)", body)
    if body == "toss();":
        text += "() broken() { toss( }\n"
    path.write_text(text)
    graph = parse_file(str(path))
    assert any(d.location.start_line == 2 for d in graph.parse_diagnostics)
    trace = QueryEngine.from_graph(graph).error_trace("pair:toss")
    assert "source_parse_errors" in trace["gaps"]
    assert not any(p["outcome"] == "caught" for p in trace["paths"])


@pytest.mark.parametrize(
    "bad", ["catch (if, _)", "catch (var, _)", "catch (int, _)", "catch (_, then)"]
)
def test_keywords_cannot_become_catch_identifiers(tmp_path: Path, bad: str) -> None:
    source = tmp_path / "pair.fc"
    source.write_text(_source(bad))
    assert parse_file(str(source)).parse_diagnostics


@pytest.mark.parametrize("bad", ["catch ()", "catch (a, b, c)", "catch (return)"])
def test_unsupported_neighbor_keeps_the_original_tree(tmp_path: Path, bad: str) -> None:
    source = tmp_path / "pair.fc"
    data = _source("catch (_, code)").replace(
        "() anchor() impure { toss(); }", f"() anchor() impure {{ try {{ toss(); }} {bad} {{ }} }}"
    )
    source.write_text(data)
    graph = parse_file(str(source))
    assert any(d.location.start_line == 2 for d in graph.parse_diagnostics)
    assert graph.nodes["pair:route"].exception_events[0].expression == "catch (_, code)"
    assert "source_parse_errors" in graph.error_evidence["pair:route"].gaps


def test_moved_thrower_keeps_the_protected_caller_and_inferred_binding(tmp_path: Path) -> None:
    declaration, body = _source("catch (_, code)").split("\n", 1)
    (tmp_path / "helper.fc").write_text(declaration + "\n")
    (tmp_path / "entry.fc").write_text('#include "helper.fc";\n' + body)
    query = QueryEngine.from_directory(str(tmp_path), language="func", strict=True)
    protected, *others = query.call_sites("entry:route")
    paths = query.error_trace("helper:toss")["paths"]
    assert len(paths) == 4
    (caught,) = [path for path in paths if path["outcome"] == "caught"]
    raised, caller, handler = caught["steps"]
    assert raised["node_id"] == "helper:toss"
    assert (caller["node_id"], caller["confidence"], caller["call_site_id"]) == (
        "entry:route",
        "inferred",
        protected["id"],
    )
    assert (handler["node_id"], handler["expression"]) == ("entry:route", "catch (_, code)")
    assert {p["steps"][1]["call_site_id"] for p in paths if p["outcome"] == "graph_boundary"} == {
        site["id"] for site in [*others, *query.call_sites("entry:anchor")]
    }
