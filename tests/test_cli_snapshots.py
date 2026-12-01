"""Reloadable CLI exports retain evidence and opt-in preanalysis results."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from trailmark.cli import main
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("preanalysis", [False, True])
def test_analyze_snapshot_round_trips_complete_graph(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    preanalysis: bool,
) -> None:
    (tmp_path / "app.py").write_text(
        "def target(value): return value\n"
        "def main(): return target(7)\n"
        "if __name__ == '__main__': main()\n"
    )
    argv = ["trailmark", "analyze", str(tmp_path), "--snapshot", "--no-progress"]
    if preanalysis:
        argv.append("--preanalysis")
    monkeypatch.setattr(sys, "argv", argv)
    main()
    output = capsys.readouterr()
    assert output.err == ""
    assert len(output.out.splitlines()) == 1
    snapshot = json.loads(output.out)
    assert snapshot["format"] == "trailmark.analysis"
    restored = QueryEngine.from_snapshot(snapshot, verify_sources=True)
    assert restored.call_sites("main")
    graph = restored._store._graph
    assert bool(graph.annotations) is preanalysis
    assert bool(graph.subgraphs) is preanalysis


@pytest.mark.parametrize("option", [["--summary"], ["--resolution"], ["--complexity", "1"]])
def test_snapshot_rejects_other_output_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    option: list[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["trailmark", "analyze", str(tmp_path), "--snapshot", *option])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "not allowed" in output.err
