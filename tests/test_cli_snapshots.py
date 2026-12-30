"""Reloadable CLI exports retain evidence and opt-in preanalysis results."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from trailmark.cli import main
from trailmark.models.annotations import AnnotationKind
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


def _snapshot(root: Path, source: str) -> Path:
    root.mkdir()
    (root / "app.py").write_text(source)
    path = root.with_suffix(".json")
    path.write_text(QueryEngine.from_directory(str(root)).to_snapshot())
    return path


@pytest.mark.parametrize(
    ("before_snapshot", "after_snapshot"), [(True, True), (True, False), (False, True)]
)
def test_diff_combines_snapshot_and_source_inputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    before_snapshot: bool,
    after_snapshot: bool,
) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    saved_before = _snapshot(before, "def target(value): return value\n")
    saved_after = _snapshot(after, "def target(value): return value\ndef added(): pass\n")
    if before_snapshot:
        shutil.rmtree(before)
    if after_snapshot:
        shutil.rmtree(after)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "trailmark",
            "diff",
            "--json",
            str(saved_before if before_snapshot else before),
            str(saved_after if after_snapshot else after),
        ],
    )
    main()
    output = capsys.readouterr()
    assert output.err == ""
    result = json.loads(output.out)
    assert [node["id"] for node in result["nodes"]["added"]] == ["app:added"]
    assert result["source_coverage"] == {"before": {"python": 1}, "after": {"python": 1}}


@pytest.mark.parametrize("saved_after", [False, True])
def test_snapshot_diff_exposes_evidence_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    saved_after: bool,
) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    before.mkdir()
    after.mkdir()
    (before / "app.py").write_text(
        "def target(value): return value\ndef caller(value):\n"
        "    target(value)\n    target(value)\n"
    )
    engine = QueryEngine.from_directory(str(before))
    engine.annotate("caller", AnnotationKind.AUDIT_NOTE, "reviewed", source="manual")
    engine._store.add_subgraph("reviewed", {"app:caller"})
    snapshot = tmp_path / "before.json"
    snapshot.write_text(engine.to_snapshot())
    shutil.rmtree(before)
    (after / "app.py").write_text(
        "def target(value): return value\ndef caller(value):\n    target(value)\n(\n"
    )
    after_input = after
    if saved_after:
        after_input = tmp_path / "after.json"
        after_input.write_text(QueryEngine.from_directory(str(after)).to_snapshot())
        shutil.rmtree(after)
    monkeypatch.setattr(
        sys,
        "argv",
        ["trailmark", "diff", "--json", str(snapshot), str(after_input)],
    )
    main()
    output = capsys.readouterr()
    assert output.err == ""
    result = json.loads(output.out)
    assert result["call_sites"]["removed"]
    assert result["parse_diagnostics"]["added"]
    assert result["annotations"]["removed"][0]["description"] == "reviewed"
    assert result["subgraphs"]["reviewed"]["deleted"]


def test_snapshot_version_mismatch_precedes_schema_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "old.json"
    path.write_text(
        json.dumps(
            {
                "trailmark_version": "0.0.1",
                "snapshot_version": 999,
                "provenance": {"source_revision": "source-before-upgrade"},
            }
        )
    )
    monkeypatch.setattr(sys, "argv", ["trailmark", "diff", str(path), str(path), "--json"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "snapshot was produced by Trailmark 0.0.1, not " in output.err
    assert "diff its source revision source-before-upgrade as a git ref" in output.err


@pytest.mark.parametrize("payload", ["{", "[]", "{}", "[" * 2000 + "]" * 2000])
def test_bad_snapshot_reports_invalid_input_without_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    payload: str,
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(payload)
    monkeypatch.setattr(sys, "argv", ["trailmark", "diff", str(path), str(path), "--json"])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "trailmark: error:" in output.err


def test_source_filters_preserve_snapshot_selection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before, after = tmp_path / "before", tmp_path / "after"
    saved_before = _snapshot(before, "def target(): pass\n")
    (before / "extra.py").write_text("def retained_in_snapshot(): pass\n")
    saved_before.write_text(QueryEngine.from_directory(str(before)).to_snapshot())
    shutil.rmtree(before)
    _snapshot(after, "def target(): pass\n")
    (after / "extra.py").write_text("def excluded(): pass\n")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "trailmark",
            "diff",
            str(saved_before),
            str(after),
            "--json",
            "--exclude",
            "**",
            "--include",
            "app.py",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["nodes"]["added"] == []
    assert {node["id"] for node in result["nodes"]["removed"]} == {
        "extra",
        "extra:retained_in_snapshot",
    }
    assert result["source_coverage"] == {"before": {"python": 2}, "after": {"python": 1}}


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", *arguments],  # noqa: S607
        cwd=root,
        check=True,
        capture_output=True,
    )


def test_diff_source_filters_apply_to_git_worktrees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")
    (tmp_path / "app.py").write_text("def target(): pass\n")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "before")
    _git(tmp_path, "tag", "before")
    (tmp_path / "extra.py").write_text("def excluded(): pass\n")
    _git(tmp_path, "add", "extra.py")
    _git(tmp_path, "commit", "-m", "after")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "trailmark",
            "diff",
            "before",
            "HEAD",
            "--repo",
            str(tmp_path),
            "--exclude",
            "extra.py",
            "--json",
        ],
    )
    main()
    result = json.loads(capsys.readouterr().out)
    assert result["nodes"] == {"added": [], "removed": [], "modified": []}
    assert result["source_coverage"] == {"before": {"python": 1}, "after": {"python": 1}}


@pytest.mark.mutation_fast
def test_cpp_guard_diff_preserves_structural_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshots = []
    for i, flag in enumerate(("FIRST", "SECOND")):
        folder = tmp_path / str(i)
        folder.mkdir()
        (folder / "app.cpp").write_text(
            f"class Base {{}};\n#if {flag}\nclass Child : public Base {{}};\n#endif\n"
        )
        snapshot = folder / "graph.json"
        snapshot.write_text(QueryEngine.from_directory(str(folder), "cpp").to_snapshot())
        snapshots.append(str(snapshot))
    monkeypatch.setattr(sys, "argv", ["trailmark", "diff", "--json", *snapshots])
    main()
    diff = json.loads(capsys.readouterr().out)
    assert diff["edges"] == diff["call_sites"] == {"added": [], "removed": []}
    (change,) = diff["nodes"]["modified"]
    assert change["id"] == r"app\.cpp:Child"
    assert list(change["changes"]) == ["attributes"]
    for side, name in (("added", "SECOND"), ("removed", "FIRST")):
        rows = diff["relationship_guards"][side]
        assert sorted(row["kind"] for row in rows) == ["contains", "inherits"]
        base = next(row for row in rows if row["kind"] == "inherits")
        assert base["source"]["name"] == "Child" and base["target"]["name"] == "Base"
        assert base["conditional_guards"] == [{"expression": name, "value": True}]
        assert base["confidence"] == "inferred" and base["occurrence"] == 1
    monkeypatch.setattr(sys, "argv", ["trailmark", "diff", *snapshots])
    main()
    assert "Relationship guards: +2  -2" in capsys.readouterr().out
