"""Optional, bounded runtime characterization; never a language-wide guarantee."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from trailmark.models import ExceptionEventKind
from trailmark.parse import parse_file

FIXTURE = Path(__file__).parent / "fixtures/exceptions/php_runtime.php"


def test_php_runtime_exposes_implicit_failure_paths_absent_from_direct_throw_metadata() -> None:
    php = shutil.which("php")
    if php is None:
        pytest.skip("PHP 7.4+ is required for the optional interruption characterization")
    version = subprocess.run(  # noqa: S603
        [php, "-n", "-r", "echo PHP_VERSION_ID;"],
        capture_output=True,
        text=True,
        check=True,
    )
    if int(version.stdout) < 70400:
        pytest.skip("Throwing from __toString and __unserialize require PHP 7.4+")
    result = subprocess.run(  # noqa: S603
        [php, "-n", str(FIXTURE)],
        capture_output=True,
        text=True,
        check=True,
    )
    observed = json.loads(result.stdout)
    assert observed["state"] == "changed"
    assert observed["events"] == [
        "convert",
        "finally",
        "error-handler",
        "warning-callback",
        "converted-warning",
        "unserialize",
        "initialization-failed",
        "LogicException:RuntimeException",
    ]
    graph = parse_file(str(FIXTURE), "php", strict=True)
    convert = next(unit for unit in graph.nodes.values() if unit.name == "convert")
    # Coercion really throws, but the source model promises only lexical evidence.
    assert convert.exception_types == ()
    assert [event.kind for event in convert.exception_events] == [
        ExceptionEventKind.HANDLER,
        ExceptionEventKind.CLEANUP,
    ]
    assert graph.exception_support()[0].implicit_execution.value == "partial"
    trace = graph.error_trace("php_runtime:<script>")
    assert trace is not None
    conversion = trace.paths[0]
    assert [step.action for step in conversion.steps] == [
        "diagnostic",
        "registration",
        "callback",
        "throw",
        "catch",
        "finally",
    ]
    assert conversion.outcome == "caught"
    assert conversion.steps[3].error_type == "ErrorException"


def _runtime(command: str, *args: str, cwd: Path) -> str:
    executable = shutil.which(command)
    if not executable:
        pytest.skip(f"{command} is required for the optional runtime comparison")
    return subprocess.run(  # noqa: S603
        [executable, *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_java_runtime_rethrows_and_runs_cleanup(tmp_path: Path) -> None:
    source = tmp_path / "Probe.java"
    source.write_text("""
class Probe {
    static void fail(){throw new IllegalStateException();}
    static void wrap(){
        try {fail();}
        catch(RuntimeException e){System.out.println("rethrow"); throw e;}
        finally {System.out.println("finally");}
    }
    public static void main(String[] args) {
        try {wrap();} catch(Exception e){System.out.println("caught");}
    }
}
""")
    _runtime("javac", source.name, cwd=tmp_path)
    observed = _runtime("java", "-cp", ".", "Probe", cwd=tmp_path).splitlines()
    graph = parse_file(str(source), "java", strict=True)
    trace = graph.error_trace("Probe:Probe.fail")
    assert trace is not None
    (route,) = trace.paths
    markers = [s.action for s in route.steps if s.action in {"rethrow", "finally"}]
    assert observed == [*markers, route.outcome] == ["rethrow", "finally", "caught"]


def test_go_runtime_wrap_and_discard(tmp_path: Path) -> None:
    source = tmp_path / "probe.go"
    source.write_text("""
package main
import ("errors"; "fmt")
var problem = errors.New("test")
func fail() (int,error) {return 0, problem}
func wrap() error {
    _, err := fail()
    if err != nil {return fmt.Errorf("wrapped: %w",err)}
    return nil
}
func main() {
    _, _ = fail()
    fmt.Println("discarded")
    if errors.Is(wrap(),problem) {fmt.Println("wrap")}
}
""")
    observed = _runtime("go", "run", source.name, cwd=tmp_path).splitlines()
    graph = parse_file(str(source), "go", strict=True)
    trace = graph.error_trace("probe:fail")
    assert trace is not None
    discard, wrap = trace.paths
    assert observed == [discard.outcome, *[s.action for s in wrap.steps if s.action == "wrap"]]
    assert observed == ["discarded", "wrap"]


def test_php_runtime_diagnostic_masks_and_restoration(tmp_path: Path) -> None:
    source = tmp_path / "probe.php"
    source.write_text("""<?php
function probe() {
    set_error_handler(function(){ echo "log "; return true; }, E_USER_WARNING);
    user_error("log", E_USER_WARNING);
    trigger_error("masked", E_USER_NOTICE);
    set_error_handler(function(){throw new ErrorException();});
    try {trigger_error("throw");} catch (Exception $e) {echo "caught ";}
    restore_error_handler();
    user_error("restored", E_USER_WARNING);
}
probe();
""")
    observed = _runtime("php", "-n", "-d", "display_errors=0", source.name, cwd=tmp_path)
    graph = parse_file(str(source), "php", strict=True)
    trace = graph.error_trace("probe:probe")
    assert trace is not None
    markers = [
        p.outcome if p.outcome == "caught" else "log"
        for p in trace.paths
        if any(s.action == "callback" for s in p.steps)
    ]
    assert observed.split() == markers == ["log", "caught", "log"]
    assert [p.outcome for p in trace.paths] == ["continued", "continued", "caught", "continued"]


@pytest.mark.parametrize(
    ("runtime", "filename", "source"),
    [
        (
            "python3",
            "probe.py",
            """def fail():
    raise ValueError()
def run():
    try: fail()
    except Exception: print("caught")
    finally: print("finally")
run()
""",
        ),
        (
            "node",
            "probe.js",
            """async function fail() { throw new Error(); }
async function run() {
    try { await fail(); }
    catch (e) { console.log("caught"); }
    finally { console.log("finally"); }
}
run();
""",
        ),
        (
            "ruby",
            "probe.rb",
            """def fail
  raise "bad"
end
def run
  begin
    fail()
  rescue
    puts("caught")
  ensure
    puts("finally")
  end
end
run()
""",
        ),
    ],
)
def test_runtime_handler_and_cleanup(
    tmp_path: Path, runtime: str, filename: str, source: str
) -> None:
    path = tmp_path / filename
    path.write_text(source)
    observed = _runtime(runtime, filename, cwd=tmp_path).splitlines()
    graph = parse_file(str(path), strict=True)
    trace = graph.error_trace("probe:fail")
    assert trace is not None
    (route,) = trace.paths
    cleanup = [s.action for s in route.steps if s.action == "finally"]
    assert observed == [route.outcome, *cleanup] == ["caught", "finally"]
