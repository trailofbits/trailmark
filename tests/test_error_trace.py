"""Source-to-caller error traces, including ambiguous and incomplete routes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from trailmark.cli import main
from trailmark.models import CodeEdge, CodeGraph, EdgeKind, ErrorTrace
from trailmark.parse import parse_directory, parse_roots
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot
from trailmark.storage.graph_store import GraphStore

pytestmark = pytest.mark.mutation_fast


def _graph(root: Path, language: str, source: str) -> CodeGraph:
    (root / f"app.{language}").write_text(source)
    return parse_directory(str(root), language=language, strict=True)


def _actions(trace: dict[str, Any]) -> list[list[str]]:
    return [[s["action"] for s in p["steps"]] for p in trace["paths"]]


def _outcomes(trace: dict[str, Any]) -> list[str]:
    return [p["outcome"] for p in trace["paths"]]


def test_caller_occurrences_remain_distinct_in_all_layers(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "java",
        """
class Problem extends RuntimeException {}
class App {
    void fail() throws Exception {throw new Problem();}
    void run(){try{fail();}catch(IllegalArgumentException | Problem e){log();} fail();}
}
""",
    )
    store = GraphStore(graph)
    engine = QueryEngine.from_graph(graph)
    before = engine.to_json()
    result = graph.error_trace("app:App.fail")
    assert isinstance(result, ErrorTrace)
    assert store.error_trace("app:App.fail") == result
    trace = engine.error_trace("fail")
    assert _outcomes(trace) == ["caught", "graph_boundary"]
    assert _actions(trace) == [["throw", "caller", "catch"], ["throw", "caller"]]
    assert len(trace["origins"]) == 1
    assert trace["origins"][0]["error_type"] == "Problem"
    assert {p["steps"][1]["call_site_id"] for p in trace["paths"]} == {
        s["id"] for s in engine.call_sites("run") if s["syntax"] == "fail()"
    }
    assert engine.to_json() == before
    assert engine.error_trace("app:App.fail") == json.loads(json.dumps(trace))
    assert engine.error_trace("missing") == {}
    assert store.error_trace("missing") is graph.error_trace("missing") is None
    assert _outcomes(engine.error_trace("fail", max_depth=0)) == ["depth_limit"]
    one = engine.error_trace("fail", max_paths=1)
    assert one["truncated"] and "path_limit" in one["gaps"]
    assert one["paths"] == trace["paths"][:1]
    assert not engine.error_trace("fail", max_paths=2)["truncated"]
    for depth in (-1, 33, True):
        with pytest.raises(ValueError, match="max_depth"):
            engine.error_trace("fail", max_depth=depth)
    with pytest.raises(ValueError, match="max_paths"):
        engine.error_trace("fail", max_paths=0)


def test_unwind_rethrow_skips_siblings_and_cleanup_replaces(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "java",
            """
class App {
    void fail(){throw new IllegalStateException();}
    void wrap(){try{fail();}catch(RuntimeException e){throw e;}catch(Throwable t){}finally{log();}}
    void run(){try{try{wrap();}finally{throw new AssertionError();}}
               catch(Exception e){}catch(Error e){}}
}
""",
        )
    )
    trace = engine.error_trace("fail")
    assert _actions(trace) == [
        ["throw", "caller", "catch", "rethrow", "finally", "caller", "finally", "replace", "catch"]
    ]
    steps = trace["paths"][0]["steps"]
    assert steps[-1]["error_type"] == "AssertionError"
    assert steps[-1]["expression"] == "catch(Error e)"
    assert _outcomes(trace) == ["caught"]


def test_ambiguous_dispatch_and_suppression(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "java",
            """
class App {
    void fail(Exception problem) throws Exception {throw problem;}
    void run(Exception e) {try{fail(e);}catch(IllegalArgumentException x){}}
    void parent(Exception e) {try{run(e);}finally{return;}}
}
""",
        )
    )
    trace = engine.error_trace("fail")
    assert _outcomes(trace) == ["caught", "suppressed"]
    assert _actions(trace)[1] == [
        "throw",
        "caller",
        "possible_bypass",
        "caller",
        "finally",
        "return",
    ]
    assert trace["paths"][0]["steps"][2]["confidence"] == "uncertain"
    assert "uncertain_handler_match" in trace["gaps"]


def test_go_result_slots_and_handling(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "go",
            """
package p
import ("errors"; "fmt")
func fail()(int,error) {return 0,errors.New("failed")}
func forward()(int,error) {return fail()}
func wrap() error {
    _, err := forward(); if err != nil {return fmt.Errorf("failed: %w",err)};return nil
}
func run(){if err:=wrap();err!=nil{return}}
func discard(){_,_=fail(); fail()}
func later(){defer fail(); go fail()}
func replaceErr() error {_,err:=fail(); if err!=nil{return errors.New("other")};return nil}
func lost()error{_,e:=fail();e=nil;return e}
func success()error{return nil}
""",
        )
    )
    trace = engine.error_trace("fail")
    assert trace["origins"][0]["result_index"] == 1
    assert _outcomes(trace) == [
        "discarded",
        "discarded",
        "consumed",
        "deferred",
        "goroutine",
        "unknown_result_use",
        "graph_boundary",
    ]
    assert _actions(trace)[2] == [
        "return_error",
        "caller",
        "forward",
        "caller",
        "check",
        "wrap",
        "caller",
        "check",
        "consume",
    ]
    assert trace["paths"][2]["steps"][5]["result_index"] == 0
    assert _actions(trace)[-1][-1] == "replace"
    assert "unknown_result_use" in trace["gaps"]
    assert not engine.error_trace("success")["origins"]


def test_go_named_results_and_cycles(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "go",
            """
package p
func fail()(first,second error){return nil,other}
func recur()(first,second error){if again {return recur()};first,second=fail();return}
""",
        )
    )
    trace = engine.error_trace("fail", max_depth=32)
    assert _outcomes(trace) == ["cycle"]
    assert trace["truncated"]
    assert trace["origins"][0]["result_index"] == 1
    assert _actions(trace)[0].count("forward") == 2


def test_go_unresolved_receiver_is_a_candidate_only() -> None:
    engine = QueryEngine.from_directory("tests/fixtures/kat/go", language="go")
    trace = engine.error_trace("Dog.Bark")
    assert _outcomes(trace) == ["graph_boundary"]
    assert trace["candidates"][0]["caller_id"] == "taxonomy:UseAnimal"
    assert "unresolved_callers" in trace["gaps"]


def test_php_local_handlers_and_default_behavior(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "php",
            r"""<?php
function convert($code,$message){throw new \ErrorException($message);}
function emit(){
    trigger_error("no handler");
    set_error_handler(function(){error_log("logged");return true;},E_USER_WARNING);
    user_error("logged",E_USER_WARNING);
    trigger_error("other",E_USER_NOTICE);
    set_error_handler("convert");
    trigger_error("converted",E_USER_WARNING);
    restore_error_handler();
    trigger_error("logged again",E_USER_WARNING);
    restore_error_handler();
    set_error_handler(function(){return false;});
    user_error("fatal",E_USER_ERROR);
    trigger_error("dynamic",$level);
}
function run(){try{emit();}catch(\Exception $e){}}
""",
        )
    )
    trace = engine.error_trace("emit")
    assert _outcomes(trace) == [
        "continued",
        "continued",
        "continued",
        "caught",
        "continued",
        "terminated",
        "unknown_diagnostic",
    ]
    assert trace["origins"][0]["severity"] == "E_USER_NOTICE"
    assert trace["origins"][0]["expression"] == 'trigger_error("no handler")'
    actions = _actions(trace)
    assert actions[1] == actions[4] == ["diagnostic", "registration", "callback", "return"]
    assert "callback" not in actions[2]
    assert actions[3] == ["diagnostic", "registration", "callback", "throw", "caller", "catch"]
    assert "ambient_error_handler_unknown" in trace["gaps"]
    assert all(o["call_site_id"] for o in trace["origins"])


def test_php_script_callback_and_cleanup() -> None:
    engine = QueryEngine.from_directory("tests/fixtures/exceptions", language="php")
    trace = engine.error_trace("php_runtime:<script>")
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.error_trace("php_runtime:<script>") == trace
    assert _actions(trace)[0] == [
        "diagnostic",
        "registration",
        "callback",
        "throw",
        "catch",
        "finally",
    ]
    assert trace["paths"][0]["steps"][3]["error_type"] == "ErrorException"
    assert _actions(trace)[1][:3] == ["throw", "finally", "replace"]


def test_php_error_bypasses_exception_and_namespaced_shadows(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "php",
            r"""<?php
namespace App;
use Throwable as AnyFailure;
function trigger_error($message){}
function fail(){trigger_error("local"); throw new \Error();}
function run(){try{fail();}catch(\Exception $e){}catch(AnyFailure $t){}}
""",
        )
    )
    trace = engine.error_trace("fail")
    assert _actions(trace) == [["throw", "caller", "catch"]]
    assert trace["paths"][0]["steps"][-1]["expression"] == "catch(AnyFailure $t)"


def test_snapshot_and_root_identity(tmp_path: Path) -> None:
    roots = []
    for name in ["left", "right"]:
        path = tmp_path / name
        path.mkdir()
        (path / "app.go").write_text(
            "package p\nfunc fail() error{return err}\nfunc run(){fail()}\n"
        )
        roots.append(SourceRoot(str(path), name))
    graph = parse_roots(SourcePolicy(tuple(roots)), language="go")
    query = QueryEngine.from_graph(graph)
    trace = query.error_trace("left::app:fail")
    assert _outcomes(trace) == ["discarded"]
    assert trace["paths"][0]["steps"][1]["node_id"] == "left::app:run"
    snapshot = json.loads(query.to_snapshot())
    restored = QueryEngine.from_graph(CodeGraph.from_snapshot(snapshot))
    assert restored.error_trace("left::app:fail") == trace
    evidence = snapshot["graph"].pop("error_evidence")
    legacy = QueryEngine.from_graph(CodeGraph.from_snapshot(snapshot))
    assert legacy.error_trace("left::app:fail")["gaps"] == ["unsupported_or_missing_error_evidence"]
    snapshot["graph"]["error_evidence"] = {"missing": evidence["left::app:fail"]}
    with pytest.raises(ValueError, match="owner"):
        CodeGraph.from_snapshot(snapshot)


def test_synthetic_error_owner_requires_php_execution_metadata(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "php", '<?php trigger_error("message");')
    snapshot = json.loads(QueryEngine.from_graph(graph).to_snapshot())
    owner = snapshot["graph"]["nodes"]["app:<script>"]
    assert owner["origin"] == "synthetic"
    owner["attributes"] = []
    with pytest.raises(ValueError, match="Unknown source owner for error evidence"):
        CodeGraph.from_snapshot(snapshot)


def test_unsupported_and_missing_call_evidence(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "go", "package p\nfunc fail()error{return err}\nfunc run(){}\n")
    graph.edges.append(CodeEdge("app:run", "app:fail", EdgeKind.CALLS))
    trace = QueryEngine.from_graph(graph).error_trace("fail")
    assert _outcomes(trace) == ["missing_call_site"]
    assert "missing_call_site" in trace["gaps"]
    (tmp_path / "app.py").write_text("def f(): raise ValueError\n")
    other = QueryEngine.from_directory(str(tmp_path), language="python")
    assert _outcomes(other.error_trace("f")) == ["graph_boundary"]
    assert other.error_trace("f")["origins"][0]["error_type"] == "ValueError"


def test_cli_matches_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    graph = _graph(
        tmp_path, "java", "class X {void fail(){throw new Error();} void run(){fail();}}"
    )
    args = ["trailmark", "analyze", str(tmp_path), "--language", "java", "--error-trace", "fail"]
    monkeypatch.setattr("sys.argv", args + ["--max-depth", "0", "--max-paths", "1"])
    main()
    assert json.loads(capsys.readouterr().out) == QueryEngine.from_graph(graph).error_trace(
        "fail", max_depth=0, max_paths=1
    )
    monkeypatch.setattr("sys.argv", args + ["--summary"])
    with pytest.raises(SystemExit):
        main()


def test_go_check_alone_and_wrapper_identity(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "go",
            """
package p
import "fmt"
func fail() error {return problem}
func a() error {return fmt.Errorf("wrapped: %w", fail())}
func b() error {var err = fail(); if err == nil {return nil}; return err}
func c() {if err := fail(); err != nil {}}
func d(fmt Printer) error {e:=fail();return fmt.Errorf("%w",e)}
func e() error {err:= fail();fmt:=printer;return fmt.Errorf("%w",err)}
func f() error {err := fail(); if err != nil {err:=other; return err};return nil}
func g() {var err = fail(); if err != nil {log(err)}}
""",
        )
    )
    trace = engine.error_trace("fail")
    assert _actions(trace)[:2] == [
        ["return_error", "caller", "wrap"],
        ["return_error", "caller", "check", "forward"],
    ]
    assert _outcomes(trace)[2:] == ["unknown_result_use"] * 5


def test_go_custom_error_type_is_a_gap(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(tmp_path, "go", 'package p\ntype error string\nfunc f() error {return "ok"}\n')
    )
    trace = engine.error_trace("f")
    assert trace["origins"] == []
    assert "shadowed_error_type" in trace["gaps"]


def test_php_dynamic_state_and_callable_references(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "php",
            """<?php
function emit($condition) {
    $reference = trigger_error(...);
    set_error_handler(fn() => false);
    trigger_error("default", E_USER_WARNING);
    if ($condition) { restore_error_handler(); }
    user_error("maybe");
    set_error_handler(function(){exit(1);});
    trigger_error("stop");
}
""",
        )
    )
    trace = engine.error_trace("emit")
    assert _outcomes(trace) == ["continued", "unknown_diagnostic", "terminated"]
    assert _actions(trace)[-1][-1] == "exit"


def test_php_complex_handler_exit_and_branch_limit(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "php",
            """<?php
function fail($failure) {throw $failure;}
function run($f){try{fail($f);} catch(Exception $e) {if ($e) {throw $e;}} catch(Error $e){}}
""",
        )
    )
    trace = engine.error_trace("fail")
    assert _outcomes(trace) == ["unknown_handler_exit", "caught", "graph_boundary"]
    limited = engine.error_trace("fail", max_paths=1)
    assert limited["truncated"] and "path_limit" in limited["gaps"]
    assert limited["paths"] == trace["paths"][:1]


def test_multiple_sources_preserve_error_records(tmp_path: Path) -> None:
    (tmp_path / "Fail.java").write_text(
        "import java.io.IOException; class Fail {static void fail(){throw new IOException();}}"
    )
    (tmp_path / "Caller.java").write_text(
        "class Caller {void f(){try{Fail.fail();}catch(java.io.IOException e){}}}"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="java")
    trace = engine.error_trace("Fail.fail")
    assert _outcomes(trace) == ["caught"]
    assert trace["origins"][0]["error_type"] == "java.io.IOException"
    assert engine.exception_support()[0]["interprocedural_propagation"] == "partial"
    with pytest.raises(ValueError, match="max_depth"):
        engine.error_trace("missing", max_depth=33)


def test_error_evidence_merge_and_validation(tmp_path: Path) -> None:
    from dataclasses import replace

    graph = _graph(tmp_path, "go", "package p\nfunc fail()error{return err}\nfunc run(){fail()}\n")
    owner = "app:fail"
    facts = graph.error_evidence[owner]
    combined = CodeGraph()
    combined.merge(graph)
    assert combined.error_evidence == graph.error_evidence
    conflict = CodeGraph(error_evidence={owner: replace(facts, returns=())})
    with pytest.raises(ValueError, match="Conflicting error evidence"):
        combined.merge(conflict)
    assert combined.error_evidence[owner] == facts
    snapshot = json.loads(QueryEngine.from_graph(graph).to_snapshot())
    item = snapshot["graph"]["error_evidence"][owner]["returns"][0]
    item["index"] = -1
    with pytest.raises(ValueError, match="Negative error result"):
        CodeGraph.from_snapshot(snapshot)
    item["index"] = 0
    item["location"]["file_path"] = "unrelated.go"
    with pytest.raises(ValueError, match="outside its source file"):
        CodeGraph.from_snapshot(snapshot)


def test_candidates_are_bounded_independently(tmp_path: Path) -> None:
    engine = QueryEngine.from_graph(
        _graph(
            tmp_path,
            "go",
            """
package p
func fail() error { return err }
func run(){ a.fail(); b.fail() }
""",
        )
    )
    trace = engine.error_trace("fail", max_paths=1)
    assert _outcomes(trace) == ["graph_boundary"]
    assert len(trace["candidates"]) == 1
    assert "candidate_limit" in trace["gaps"]
    assert trace["truncated"]
