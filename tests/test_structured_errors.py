"""Lexical dispatch, handler exits and cleanup across exception frontends."""

from pathlib import Path

import pytest

from trailmark.analysis._error_handlers import Flow, Handlers
from trailmark.models import CodeGraph, EdgeConfidence, ErrorPath, ExceptionEventKind
from trailmark.parse import parse_file

pytestmark = pytest.mark.mutation_fast
_FIXTURES = Path(__file__).parent / "fixtures" / "exceptions"


def _graph(root: Path, suffix: str, text: str) -> CodeGraph:
    source = root / f"app.{suffix}"
    source.write_text(text)
    return parse_file(str(source), strict=True)


def _paths(graph: CodeGraph, name: str) -> list[ErrorPath]:
    (node,) = [n for n in graph.nodes.values() if n.name == name]
    trace = graph.error_trace(node.id)
    assert trace is not None
    return list(trace.paths)


def _actions(paths: list[ErrorPath]) -> list[str]:
    return [" ".join(step.action for step in p.steps) for p in paths]


@pytest.mark.parametrize(
    ("filename", "actions", "result"),
    [
        ("python.py", "catch rethrow finally", "graph_boundary"),
        ("typescript.ts", "catch rethrow finally", "graph_boundary"),
        ("javascript.js", "catch rethrow finally", "graph_boundary"),
        ("cpp.cpp", "catch rethrow", "graph_boundary"),
        ("csharp.cs", "catch rethrow finally", "graph_boundary"),
        ("objc.m", "catch rethrow finally", "graph_boundary"),
        ("dart.dart", "catch rethrow finally", "graph_boundary"),
        ("kotlin.kt", "catch rethrow finally", "graph_boundary"),
        ("vb.vb", "catch rethrow finally", "graph_boundary"),
        ("ruby.rb", "catch rethrow finally", "graph_boundary"),
        ("swift.swift", "catch rethrow", "graph_boundary"),
        ("julia.jl", "catch rethrow finally", "graph_boundary"),
        ("erlang.erl", "catch replace finally", "graph_boundary"),
        ("powershell.ps1", "catch finally", "caught"),
        ("perl.pl", "catch", "caught"),
        ("tact.tact", "catch", "caught"),
        ("func.fc", "catch", "caught"),
    ],
)
def test_structured_handlers(filename: str, actions: str, result: str) -> None:
    graph = parse_file(str(_FIXTURES / filename), strict=True)
    paths = [p for p in _paths(graph, "f") if p.origin == 0]
    assert paths[0].outcome == result
    assert " ".join(s.action for s in paths[0].steps[1:]) == actions
    if filename in {"csharp.cs", "objc.m"}:
        # C# has a when filter and Objective-C throws an untyped identifier.
        assert len(paths) == 2
        assert paths[0].steps[1].confidence == EdgeConfidence.UNCERTAIN
        assert _actions(paths)[1].endswith("possible_bypass finally")
    else:
        assert len(paths) == 1
    if filename == "erlang.erl":
        assert [s.error_type for s in paths[0].steps] == ["throw", "throw", "error", "error"]


def test_solidity_only_attempt_is_protected() -> None:
    graph = parse_file(str(_FIXTURES / "solidity.sol"), strict=True)
    f = graph.nodes["solidity:App.f"]
    handler, revert = f.exception_events
    assert handler.protected_region and revert.kind == ExceptionEventKind.RAISE
    handlers = Handlers(graph, "solidity")
    (route,) = handlers.unwind(f.id, handler.protected_region, Flow((), "Error"))
    assert [step.action for step in route.steps] == ["catch", "replace"]
    assert route.error_type == "Bad" and route.outcome is None
    assert _actions(_paths(graph, "f")) == ["throw"]


def test_python_superclass_rethrow_and_caller_cleanup(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "py",
        """
class Invalid(ValueError): pass
def fail():
    raise Invalid()
def wrap():
    try: fail()
    except LookupError: return
    except ValueError as issue: raise issue
    except Exception: pass
    finally: clean()
def run():
    try: wrap()
    except Exception: return 0
""",
    )
    (route,) = _paths(graph, "fail")
    assert _actions([route]) == ["throw caller catch rethrow finally caller catch return"]
    assert route.outcome == "returned"
    assert route.steps[2].expression == "except ValueError as issue:"
    assert route.steps[-1].error_type == "Invalid"


def test_python_else_skips_handlers_and_finally_can_suppress(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "py",
        """
def fail():
    try: work()
    except: pass
    else: raise TypeError()
    finally: return 2
def run():
    try: raise KeyboardInterrupt
    except Exception: pass
    except: raise
""",
    )
    (route,) = _paths(graph, "fail")
    assert _actions([route]) == ["throw finally return"]
    assert route.outcome == "suppressed"
    (route,) = [p for p in _paths(graph, "run") if p.origin == 0]
    assert _actions([route]) == ["throw catch rethrow"]
    assert route.steps[1].expression == "except:"


def test_python_exception_groups_and_complex_handlers_are_uncertain(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "py",
        """
def fail():
    try: raise ExceptionGroup("bad", [TypeError()])
    except* TypeError:
        if check(): raise
""",
    )
    paths = [p for p in _paths(graph, "fail") if p.origin == 0]
    assert _actions(paths) == ["throw catch", "throw possible_bypass"]
    assert [p.outcome for p in paths] == ["unknown_handler_exit", "graph_boundary"]


@pytest.mark.parametrize("keyword", ["except*", "except *"])
def test_python_exception_group_alias_keeps_partial_dispatch(tmp_path: Path, keyword: str) -> None:
    graph = _graph(
        tmp_path,
        "py",
        f"""
def fail():
    try: raise ExceptionGroup("bad", [TypeError(), KeyError()])
    {keyword} (TypeError, ValueError) as caught:
        raise caught
""",
    )
    unit = graph.nodes["app:fail"]
    (branch,) = unit.branches
    (handler,) = [e for e in unit.exception_events if e.kind == ExceptionEventKind.HANDLER]
    assert branch.condition == handler.syntax == "except_clause"
    assert [t.name for t in handler.types] == ["TypeError", "ValueError"]
    paths = [p for p in _paths(graph, "fail") if p.origin == 0]
    assert _actions(paths) == ["throw catch rethrow", "throw possible_bypass"]


def test_python_nested_owner_is_not_protected_by_outer_try(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "py",
        """
def build():
    try:
        def fail():
            raise RuntimeError()
        return fail
    except: pass
""",
    )
    (route,) = _paths(graph, "fail")
    assert route.outcome == "unknown_execution"
    assert _actions([route]) == ["throw caller"]


def test_javascript_catches_only_the_protected_call(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "js",
        """
function fail(){throw 1;}
function run(){try{fail()} catch (e) {return 1} finally {clean()} fail()}
""",
    )
    paths = _paths(graph, "fail")
    assert _actions(paths) == ["throw caller catch return finally", "throw caller"]
    assert [p.outcome for p in paths] == ["returned", "graph_boundary"]


def test_dart_on_and_separate_body_run_cleanup_once(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "dart",
        """
void fail() { throw Bad(); }
void run() {
  try { fail(); }
  on Bad { throw Other(); }
  catch(error) { throw Foo(); }
  finally { cleanup(); }
}
""",
    )
    (route,) = _paths(graph, "fail")
    assert _actions([route]) == ["throw caller catch replace finally"]
    assert route.steps[2].expression == "on Bad"
    assert route.steps[-1].error_type == "Other"
    assert _actions(_paths(graph, "run")) == ["throw finally", "throw finally"]


def test_filter_can_bypass_to_next_handler(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "cs",
        """
class App {
    void fail(){ throw new Failure(); }
    void run(){
        try { fail(); }
        catch(Failure e) when(check(e)) { throw e; }
        catch {} finally { clean(); }
    }
}
""",
    )
    paths = _paths(graph, "fail")
    assert _actions(paths) == [
        "throw caller catch rethrow finally",
        "throw caller possible_bypass catch finally",
    ]
    assert [p.outcome for p in paths] == ["graph_boundary", "caught"]


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        ("cpp", "void fail(){try { throw 42; } catch (...) {}}"),
        ("m", "void fail(){@try { @throw error; } @catch (id e) {}}"),
        ("rb", "def fail\n raise 'oops'\nrescue\n observe()\nend\n"),
        ("erl", "-module(app).\nfail() -> catch error(bad).\n"),
    ],
)
def test_catch_all_and_implicit_rescue(tmp_path: Path, suffix: str, source: str) -> None:
    (route,) = _paths(_graph(tmp_path, suffix, source), "fail")
    assert route.outcome == "caught"
    assert _actions([route]) == ["throw catch"]
