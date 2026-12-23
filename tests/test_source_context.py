"""Directory selection and file identity through parsing, linking and proxy creation."""

from pathlib import Path

import pytest

from trailmark._progress import _REPORTER
from trailmark._source_context import _DIRECTORY_SOURCES, source_path_key
from trailmark.analysis.proxies import ensure_proxy_nodes
from trailmark.models.graph import CodeGraph
from trailmark.parse import parse_file
from trailmark.parsers._common import directory_sources, parse_directory, planned_root
from trailmark.parsers.python.parser import PythonParser

pytestmark = pytest.mark.mutation_fast


def test_planned_selection_and_deferred_call_identity(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    original = tmp_path / "original.py"
    original.write_text("def outer():\n    def inner():\n        target()\n")
    link = package / "alias.py"
    link.symlink_to(original)
    owners = {
        str(link): "python",
        str(tmp_path / "other.py"): "other",
        str(tmp_path / "excluded.txt"): "python",
    }
    with directory_sources(str(tmp_path), owners, defer_proxies=True) as plan:
        graph = PythonParser().parse_directory(str(tmp_path))
        assert _DIRECTORY_SOURCES.get() is plan
        assert graph.source_file_counts == {"python": 1}
        assert "pkg.alias:outer.inner" in graph.nodes
        (call,) = graph.call_sites.values()
        assert call.execution == "call"
        assert call.source_key == ("root", "pkg/alias.py")
        ensure_proxy_nodes(graph)
        ensure_proxy_nodes(graph)
        assert len(graph.call_sites) == 2
        (deferred,) = (site for site in graph.call_sites.values() if site.execution == "deferred")
        assert deferred.caller_id == "pkg.alias:outer"
        assert deferred.source_key == call.source_key

    standalone = parse_file(str(link))
    assert {site.execution for site in standalone.call_sites.values()} == {"call", "deferred"}
    assert {site.source_key for site in standalone.call_sites.values()} == {("root", "alias.py")}


def test_nested_directory_restores_outer_plan_on_success_and_failure(tmp_path: Path) -> None:
    inner = tmp_path / "nested"
    inner.mkdir()
    path = inner / "unit.py"
    path.write_text("def unit(): pass\n")

    def fail_link(graph: CodeGraph) -> None:
        assert planned_root() == inner
        assert "unit:unit" in graph.nodes
        raise RuntimeError("link failed")

    with directory_sources(str(tmp_path), {str(path): "python"}) as outer:
        parser = PythonParser()
        assert "unit:unit" in parser.parse_directory(str(inner)).nodes
        assert _DIRECTORY_SOURCES.get() is outer
        with pytest.raises(RuntimeError, match="link failed"):
            parse_directory(parser.parse_file, "python", str(inner), (".py",), link_calls=fail_link)
        assert _DIRECTORY_SOURCES.get() is outer
        assert source_path_key(str(path), str(path)) == ("root", "nested/unit.py")
    assert planned_root() is None


def test_empty_selection_still_links_and_reports_zero_files(tmp_path: Path) -> None:
    (tmp_path / "unselected.py").touch()
    messages: list[str] = []
    token = _REPORTER.set(messages.append)
    try:
        with directory_sources(str(tmp_path), {}):
            graph = PythonParser().parse_directory(str(tmp_path))
    finally:
        _REPORTER.reset(token)
    assert graph.nodes == {}
    assert graph.source_file_counts == {"python": 0}
    assert messages == [f"Linking python graph [0/0 files parsed]: {tmp_path}"]


def test_serial_progress_precedes_each_parse_in_merge_order(tmp_path: Path) -> None:
    for name in ("b.py", "a.PY"):
        (tmp_path / name).touch()
    events: list[str] = []

    def parse(path: str) -> CodeGraph:
        events.append(Path(path).name)
        return CodeGraph(language="python", root_path=path)

    token = _REPORTER.set(events.append)
    try:
        graph = parse_directory(parse, "python", str(tmp_path), (".py",))
    finally:
        _REPORTER.reset(token)
    assert graph.source_file_counts == {"python": 2}
    assert events == [
        "Parsing python [0/2 files]: a.PY",
        "a.PY",
        "Parsing python [1/2 files]: b.py",
        "b.py",
        f"Linking python graph [2/2 files parsed]: {tmp_path}",
    ]
