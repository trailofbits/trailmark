"""Cross-language trace invariants and execution boundaries."""

import json
from pathlib import Path
from typing import Any

import pytest

from tests.exception_cases import EXCEPTION_CASES
from trailmark.models import CodeGraph, EdgeConfidence, ErrorTrace, NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast
_FIXTURES = Path(__file__).parent / "fixtures" / "exceptions"


@pytest.mark.parametrize(("language", "filename"), [(c[0], c[1]) for c in EXCEPTION_CASES])
def test_frontend_trace_and_snapshot(language: str, filename: str) -> None:
    graph = parse_file(str(_FIXTURES / filename), language)
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    origins = []
    for unit in graph.nodes.values():
        if unit.origin != NodeOrigin.SOURCE:
            continue
        trace = engine.error_trace(unit.id)
        assert trace["node_id"] == unit.id
        assert "unsupported_or_missing_error_evidence" not in trace["gaps"]
        assert restored.error_trace(unit.id) == json.loads(json.dumps(trace))
        origins.extend(trace["origins"])
        assert {p["origin"] for p in trace["paths"]} == set(range(len(trace["origins"])))
        for path in trace["paths"]:
            assert trace["origins"][path["origin"]] == path["steps"][0]
            for step in path["steps"]:
                assert step["node_id"] in graph.nodes
                if step["call_site_id"]:
                    assert step["call_site_id"] in graph.call_sites
    # No failure, contract or verification goal in these particular inputs.
    if language in {"rocq", "tlaplus", "tamarin", "proverif", "proto"}:
        assert not origins
    else:
        assert origins


def _trace(tmp_path: Path, suffix: str, src: str, name: str = "fail") -> ErrorTrace:
    path = tmp_path / f"app.{suffix}"
    path.write_text(src)
    graph = parse_file(str(path), strict=True)
    key = next(unit.id for unit in graph.nodes.values() if unit.name == name)
    result = graph.error_trace(key)
    assert result is not None
    assert CodeGraph.from_snapshot(graph.to_snapshot()).error_trace(key) == result
    return result


@pytest.mark.parametrize(
    ("suffix", "src"),
    [
        (
            "py",
            """async def fail(): raise ValueError
async def run():
    try:
        await fail()
        fail()
    except Exception:
        pass
""",
        ),
        (
            "js",
            "async function fail(){throw 1} async function f(){try{await fail();fail()}catch(e){}}",
        ),
        (
            "ts",
            "async function fail(){throw 1} async function f(){try{await fail();fail()}catch(e){}}",
        ),
        (
            "cs",
            """class C {
            async Task fail() { throw new Exception(); }
            async Task Run() { try { await fail(); fail(); } catch {} }
        }""",
        ),
        (
            "dart",
            """Future<void> fail() async { throw Error(); }
            Future<void> run() async { try { await fail(); fail(); } catch(e) {} }""",
        ),
    ],
)
def test_direct_await_and_unawaited_call(tmp_path: Path, suffix: str, src: str) -> None:
    trace = _trace(tmp_path, suffix, src)
    assert [p.outcome for p in trace.paths] == ["caught", "async_boundary"]
    assert "async_boundary" in trace.gaps
    assert trace.paths[0].steps[1].call_site_id != trace.paths[1].steps[1].call_site_id


def test_suspended_execution_and_optional_results(tmp_path: Path) -> None:
    trace = _trace(
        tmp_path,
        "py",
        """def fail():
    yield 0
    raise ValueError
def run():
    try: fail()
    except: pass
""",
    )
    assert trace.paths[0].outcome == "generator_boundary"
    trace = _trace(
        tmp_path, "rs", 'async fn fail(){panic!("bad");} async fn f(){fail().await; fail();}'
    )
    assert [p.outcome for p in trace.paths] == ["panic", "async_boundary"]
    assert "panic_strategy_unknown" in trace.gaps
    assert not _trace(tmp_path, "rs", "fn fail() -> Option<i32> {Some(other()?)}").origins


def test_lua_protected_operand_and_eager_argument(tmp_path: Path) -> None:
    trace = _trace(
        tmp_path,
        "lua",
        """local function fail() error("x") end
function run() pcall(fail) xpcall(fail, print) pcall(fail()) end
function shadow(pcall) pcall(fail) end""",
    )
    assert [p.outcome for p in trace.paths] == ["caught", "caught", "graph_boundary"]
    assert [p.steps[-1].action for p in trace.paths] == ["protected_call"] * 2 + ["caller"]
    assert trace.paths[0].steps[-1].confidence == EdgeConfidence.UNCERTAIN
    assert trace.paths[0].steps[-1].call_site_id != trace.paths[1].steps[-1].call_site_id
    assert "protected_call_binding_unknown" in trace.gaps


@pytest.mark.parametrize(
    ("suffix", "src"),
    [
        (
            "r",
            'fail <- function() stop("bad")\nf <- function() tryCatch(fail(), error=function(e) 1)',
        ),
        (
            "hs",
            'module App where\nfail x = throwIO (userError x)\nf = catch (fail "bad") handler\n',
        ),
    ],
)
def test_uncertain_wrappers_retain_bypass(tmp_path: Path, suffix: str, src: str) -> None:
    trace = _trace(tmp_path, suffix, src)
    assert [p.outcome for p in trace.paths] == ["caught", "graph_boundary"]
    assert [p.steps[-1].action for p in trace.paths] == ["catch", "possible_bypass"]
    assert "handler_effects_unknown" in trace.gaps


@pytest.mark.parametrize(
    ("suffix", "src", "action"),
    [
        (
            "c",
            """void fail(){longjmp(env,1);}
        int run(){if(setjmp(env)) return 0; fail(); return 0;}""",
            "possible_jump_target",
        ),
        ("rb", "def fail\n throw :key\nend\ndef run\n catch(:key) { fail() }\nend", "catch_tag"),
    ],
)
def test_nonlocal_transfer_candidates(tmp_path: Path, suffix: str, src: str, action: str) -> None:
    trace = _trace(tmp_path, suffix, src)
    assert [p.outcome for p in trace.paths] == ["nonlocal_jump", "graph_boundary"]
    assert [p.steps[-1].action for p in trace.paths] == [action, "possible_bypass"]
    assert "nonlocal_target_unknown" in trace.gaps


def test_c_status_and_cpp_noexcept(tmp_path: Path) -> None:
    trace = _trace(
        tmp_path,
        "c",
        """int fail(){return -1;}
    int pass(){return fail();}
    int app(){if(pass() < 0) return 0; fail(); return 1;}""",
    )
    assert [p.outcome for p in trace.paths] == ["discarded", "tested"]
    assert trace.paths[1].steps[2].action == "forward"
    assert "status_convention_unknown" in trace.gaps
    trace = _trace(tmp_path, "cpp", "void fail(){throw 1;} void run() noexcept {fail();}")
    assert trace.paths[0].outcome == "terminated"
    assert trace.paths[0].steps[-1].action == "noexcept"
    assert not _trace(tmp_path, "c", "void fail(){exit(EXIT_SUCCESS);}").origins


def test_shell_status_and_go_panic(tmp_path: Path) -> None:
    trace = _trace(tmp_path, "sh", "fail() { return 1; }\nrun() { fail || echo bad; }\n")
    assert [p.outcome for p in trace.paths] == ["tested"]
    assert not _trace(tmp_path, "sh", "fail() { return 0; exit 0; }").origins
    trace = _trace(
        tmp_path,
        "go",
        """package p
func fail(){panic("bad")}
func app(){go fail(); defer fail(); fail()}
""",
    )
    assert [p.outcome for p in trace.paths] == ["goroutine", "deferred", "panic"]
    assert "panic_recovery_unknown" in trace.gaps
    assert trace.paths[-1].steps[-1].action == "possible_cleanup"


@pytest.mark.parametrize(
    ("suffix", "src"),
    [
        ("masm", "proc fail\n  push.0\n  assert\nend\nbegin\n  exec.fail\nend\n"),
        ("move", "module 0x1::M { fun fail() { abort 2 } fun caller(){ fail() } }"),
    ],
)
def test_termination_reaches_observed_vm_callers(tmp_path: Path, suffix: str, src: str) -> None:
    trace = _trace(tmp_path, suffix, src)
    assert [p.outcome for p in trace.paths] == ["terminated"]
    assert [s.action for s in trace.paths[0].steps] == ["terminate", "caller"]


def test_schema_extension_identity(tmp_path: Path) -> None:
    (tmp_path / "a.graphql").write_text("type Query { id: ID }")
    (tmp_path / "b.graphql").write_text("extend type Query { value: Int! }")
    graph = parse_directory(str(tmp_path), "graphql", strict=True)
    restored = CodeGraph.from_snapshot(graph.to_snapshot())
    key = next(unit.id for unit in restored.nodes.values() if unit.name == "value")
    trace = restored.error_trace(key)
    assert trace and [p.outcome for p in trace.paths] == ["schema_contract"]
    assert trace.origins[0].location.file_path.endswith("b.graphql")


def test_deferred_recovery_is_possible_only_after_registration(tmp_path: Path) -> None:
    trace = _trace(
        tmp_path,
        "go",
        """package p
func fail() { panic(1) }
func run() {
    fail()
    defer func() { if x := recover(); x != nil { log(x) } }()
    fail()
}
""",
    )
    assert [p.outcome for p in trace.paths] == ["panic", "recovered", "panic"]
    assert trace.paths[1].steps[-1].location.start_line == 5
    assert trace.paths[2].steps[-1].action == "possible_bypass"


def test_promise_rejection_requires_await_at_the_handler(tmp_path: Path) -> None:
    trace = _trace(
        tmp_path,
        "js",
        """function fail() {
    try { return Promise.reject(new Error()); } catch(e) {}
}
async function run() { try { await fail(); fail(); } catch(e) {} }
""",
    )
    assert [p.outcome for p in trace.paths] == ["caught", "async_boundary"]
    assert [s.action for s in trace.paths[0].steps] == ["reject", "caller", "catch"]
    assert "promise_binding_unknown" in trace.gaps


@pytest.mark.parametrize(
    ("suffix", "src", "outcome"),
    [
        ("py", "def fail(x):\n try: assert x\n except AssertionError: pass\n", "caught"),
        ("java", "class A {void fail(){try {assert x;} catch(Error e){}}}", "caught"),
        ("php", "<?php function fail() { exit(1); }", "terminated"),
        ("php", "<?php function fail() { die('bad'); }", "terminated"),
        ("zig", 'fn fail() void { @panic("bad"); }', "terminated"),
    ],
)
def test_runtime_signals(tmp_path: Path, suffix: str, src: str, outcome: str) -> None:
    trace = _trace(tmp_path, suffix, src)
    assert [p.outcome for p in trace.paths] == [outcome]
    if outcome == "caught":
        assert trace.origins[0].error_type == "AssertionError"
        assert "assertion_settings_unknown" in trace.gaps


def _early_trace_snapshot(tmp_path: Path) -> tuple[CodeGraph, dict[str, Any]]:
    path = tmp_path / "app.java"
    path.write_text("class A {void fail(){try {throw new Error();} catch(Error e){}}}")
    graph = parse_file(str(path), strict=True)
    data = json.loads(QueryEngine.from_graph(graph).to_snapshot())
    for facts in data["graph"]["error_evidence"].values():
        for key in ("execution", "signals", "awaited", "protected_calls"):
            del facts[key]
        for end in facts["exits"]:
            for key in ("body", "match", "protected_region"):
                del end[key]
    return graph, data


def test_early_trace_snapshot_loads_without_mutating_input(tmp_path: Path) -> None:
    graph, data = _early_trace_snapshot(tmp_path)
    before = json.dumps(data)
    restored = CodeGraph.from_snapshot(data)
    assert restored.error_trace("app:A.fail") == graph.error_trace("app:A.fail")
    assert json.dumps(data) == before


@pytest.mark.parametrize(
    "change",
    [
        {"execution": "call"},
        {"signals": []},
        {"language": "python"},
        {"exits": {}},
        {"exits": [None]},
    ],
)
def test_snapshot_rejects_nonlegacy_error_records(tmp_path: Path, change: dict[str, Any]) -> None:
    _, data = _early_trace_snapshot(tmp_path)
    data["graph"]["error_evidence"]["app:A.fail"].update(change)
    with pytest.raises(ValueError):
        CodeGraph.from_snapshot(data)


def test_snapshot_rejects_mixed_handler_exit_fields(tmp_path: Path) -> None:
    _, data = _early_trace_snapshot(tmp_path)
    end = data["graph"]["error_evidence"]["app:A.fail"]["exits"][0]
    end["match"] = "typed"
    with pytest.raises(ValueError):
        CodeGraph.from_snapshot(data)


@pytest.mark.parametrize(
    ("suffix", "source", "key"),
    [
        ("masm", "begin\n push.0\n assert\nend\n", "app:begin"),
        ("circom", "pragma circom 2.0.0; template C(){} component main = C();", "app:main"),
        ("rego", "package app\nf if { 1 / 0 == 1 }\n", "app:f"),
    ],
)
def test_synthetic_owners_are_language_specific(
    tmp_path: Path, suffix: str, source: str, key: str
) -> None:
    path = tmp_path / f"app.{suffix}"
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    assert graph.nodes[key].origin == NodeOrigin.SYNTHETIC
    data = json.loads(QueryEngine.from_graph(graph).to_snapshot())
    assert CodeGraph.from_snapshot(data).error_trace(key) == graph.error_trace(key)
    data["graph"]["error_evidence"][key]["language"] = "python"
    with pytest.raises(ValueError, match="Unknown source owner"):
        CodeGraph.from_snapshot(data)


@pytest.mark.parametrize(
    ("suffix", "source", "field"),
    [
        ("py", "async def f(): await other()", "awaited"),
        ("py", "def f(): assert x", "signals"),
        ("lua", "function f() pcall(function() error('x') end) end", "protected_calls"),
    ],
)
def test_snapshot_rejects_foreign_trace_spans(
    tmp_path: Path, suffix: str, source: str, field: str
) -> None:
    path = tmp_path / f"app.{suffix}"
    path.write_text(source)
    graph = parse_file(str(path), strict=True)
    data = json.loads(QueryEngine.from_graph(graph).to_snapshot())
    location = data["graph"]["error_evidence"]["app:f"][field][0]
    if field == "signals":
        location = location["location"]
    elif field == "protected_calls":
        location = location[1]
    location["file_path"] = "foreign"
    with pytest.raises(ValueError, match="outside its source file"):
        CodeGraph.from_snapshot(data)
