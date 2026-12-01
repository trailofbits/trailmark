"""Stateless constraint commands load explicit sidecars and preserve evidence gaps."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from _pytest.capture import CaptureResult

from trailmark.cli import main
from trailmark.models import (
    ArgumentRef,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
    ParameterForward,
)
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.fixture
def claims(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "source"
    root.mkdir()
    (root / "app.py").write_text("def target(v): return v\ndef caller(v): return target(v)\n")
    guard = root / "guard.py"
    guard.write_text("def guard(v): return True\n")
    engine = QueryEngine.from_directory(str(root))
    site = engine._store.call_sites("app:caller")[0]
    engine.annotate_constraint(
        "caller",
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("text", "safe"),)),
        semantics="python:text",
        reviewed=True,
        evidence=(
            ConstraintEvidence(
                engine._store._graph.nodes["guard:guard"].location,
                engine._store._graph.source_digests[str(guard)],
            ),
        ),
    )
    destination = tmp_path / "claims.json"
    destination.write_text(json.dumps(engine.export_claims()))
    return root, destination


@pytest.fixture
def forwarding_claims(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "forwarded"
    root.mkdir()
    (root / "app.py").write_text(
        "def target(value): return value\n"
        "def wrap(ignored, value): return target(value)\n"
        "def entry(value): return wrap(None, value)\n"
    )
    engine = QueryEngine.from_directory(str(root))
    for caller, predicate in (
        ("wrap", ParameterForward(ArgumentRef(0), 1)),
        (
            "entry",
            ConstraintPredicate(ArgumentRef(1), "equals", (ConstraintLiteral("text", "safe"),)),
        ),
    ):
        site = engine._store.call_sites(f"app:{caller}")[0]
        engine.annotate_constraint(
            caller,
            site.id,
            predicate,
            semantics="python:text",
            reviewed=True,
            evidence=(ConstraintEvidence(site.location, site.source_sha256),),
        )
    sidecar = tmp_path / "forwarded-claims.json"
    sidecar.write_text(json.dumps(engine.export_claims()))
    return root, sidecar


def _invoke(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], args: list[str]
) -> CaptureResult[str]:
    monkeypatch.setattr(sys, "argv", ["trailmark", "constraints", *args])
    main()
    return capsys.readouterr()


def test_list_reads_only_supplied_claims_and_keeps_producer_provenance(
    claims: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, sidecar = claims
    assert json.loads(_invoke(monkeypatch, capsys, ["list", str(root), "--json"]).out) == []
    args = ["list", str(root), "--claims", str(sidecar), "--json", "--no-progress"]
    captured = _invoke(monkeypatch, capsys, args)
    rows = json.loads(captured.out)
    assert captured.err == "" and len(rows) == 1
    assert rows[0]["node_id"] == "app:caller"
    assert rows[0]["rendered"] == 'arg[0] == "safe"' and rows[0]["active"] is True
    assert rows[0]["constraint"]["justification"] == "asserted"
    assert rows[0]["constraint"]["provenance"] == [
        {"source": "manual", "justification": "reviewed"}
    ]
    assert json.loads(_invoke(monkeypatch, capsys, [*args, "--node", "caller"]).out) == rows
    assert json.loads(_invoke(monkeypatch, capsys, [*args, "--node", "absent"]).out) == []
    assert json.loads(_invoke(monkeypatch, capsys, ["list", str(root), "--json"]).out) == []


@pytest.mark.parametrize("depth", [0, 8, 32])
def test_summary_json_matches_the_api_and_requires_explicit_assumptions(
    claims: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    depth: int,
) -> None:
    root, sidecar = claims
    args = [
        "summary",
        str(root),
        "--node",
        "target",
        "--parameter",
        "0",
        "--claims",
        str(sidecar),
        "--max-depth",
        str(depth),
        "--json",
    ]
    unknown = json.loads(_invoke(monkeypatch, capsys, args).out)
    assert unknown["status"] == "unknown"
    assert "asserted_constraint_not_accepted" in unknown["gaps"]
    assumptions = ("complete_callers", "accept_asserted_constraints")
    for assumption in assumptions:
        args.extend(["--assume", assumption])
    actual = json.loads(_invoke(monkeypatch, capsys, args).out)
    engine = QueryEngine.from_directory(str(root))
    engine.import_claims(json.loads(sidecar.read_text()))
    expected = engine.constraint_summary("target", 0, assumptions=assumptions, max_depth=depth)
    assert actual == json.loads(json.dumps(expected))
    assert actual["status"] == "conditional" and actual["gaps"] == []
    assert actual["rendered"] == 'p[0] == "safe"' and len(actual["sites"]) == 1


@pytest.mark.parametrize("as_json", [False, True])
def test_import_reports_repeated_files_and_export_does_not_overwrite_input(
    claims: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    as_json: bool,
) -> None:
    root, sidecar = claims
    original = sidecar.read_text()
    args = ["import", str(root), "--claims", str(sidecar), "--claims", str(sidecar)]
    captured = _invoke(monkeypatch, capsys, [*args, "--json"] if as_json else args)
    if as_json:
        assert json.loads(captured.out) == {
            "imported": 1,
            "duplicates": 1,
            "stale": [],
            "orphaned": [],
        }
    else:
        assert captured.out.strip() == "Imported: 1; duplicates: 1; stale: 0; orphaned: 0"
    destination = sidecar.with_name("exported.json")
    captured = _invoke(
        monkeypatch,
        capsys,
        ["export", str(root), "--claims", str(sidecar), "--output", str(destination)],
    )
    assert captured.out == captured.err == "" and sidecar.read_text() == original
    exported = json.loads(destination.read_text())
    assert exported["claims_version"] == 1 and len(exported["claims"]) == 1
    assert exported == json.loads(
        _invoke(monkeypatch, capsys, ["export", str(root), "--claims", str(sidecar)]).out
    )


@pytest.mark.parametrize("orphaned", [False, True])
def test_stale_and_orphan_reports_succeed_without_activating_candidates(
    claims: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    orphaned: bool,
) -> None:
    root, sidecar = claims
    if orphaned:
        source = root / "app.py"
        source.write_text(source.read_text().replace("target(v)\n", "target(str(v))\n"))
    else:
        (root / "guard.py").write_text("def guard(v): return False\n")
    captured = _invoke(
        monkeypatch, capsys, ["import", str(root), "--claims", str(sidecar), "--json"]
    )
    report = json.loads(captured.out)
    assert len(report["orphaned" if orphaned else "stale"]) == 1
    captured = _invoke(monkeypatch, capsys, ["list", str(root), "--claims", str(sidecar)])
    if orphaned:
        assert captured.out.strip() == "No constraint claims."
        assert len(report["orphaned"][0]["candidates"]) <= 5
    else:
        assert "[stale]" in captured.out and "evidence_file_changed" in captured.out


@pytest.mark.parametrize("contents", ["[", "[]", '{"claims_version":99}', "[" * 2000 + "]" * 2000])
def test_invalid_sidecars_exit_two_without_stdout(
    claims: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    contents: str,
) -> None:
    root, sidecar = claims
    sidecar.write_text(contents)
    monkeypatch.setattr(
        sys, "argv", ["trailmark", "constraints", "import", str(root), "--claims", str(sidecar)]
    )
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.startswith("trailmark: error:")


@pytest.mark.parametrize("depth", ["-1", "33", "x"])
def test_invalid_depth_is_an_input_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], depth: str
) -> None:
    args = ["summary", str(tmp_path), "--node", "target", "--parameter", "0", "--max-depth", depth]
    with pytest.raises(SystemExit) as error:
        _invoke(monkeypatch, capsys, args)
    assert error.value.code == 2 and capsys.readouterr().out == ""


def test_source_roots_exclusions_inclusions_strict_and_empty_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, dependency, empty = (tmp_path / name for name in ("app", "dependency", "empty"))
    for directory in (root, dependency, empty):
        directory.mkdir()
    (root / "app.py").write_text("def main(): pass\n")
    (dependency / "broken.py").write_text("def broken(\n")
    args = [
        "list",
        str(root),
        "-l",
        "auto",
        "--source-root",
        f"dep={dependency}",
        "--strict",
        "--json",
    ]
    with pytest.raises(SystemExit) as error:
        _invoke(monkeypatch, capsys, args)
    assert error.value.code == 2 and capsys.readouterr().out == ""
    assert json.loads(_invoke(monkeypatch, capsys, [*args, "--exclude", "broken.py"]).out) == []
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, capsys, [*args, "--exclude", "broken.py", "--include", "broken.py"])
    capsys.readouterr()
    with pytest.raises(SystemExit):
        _invoke(monkeypatch, capsys, ["list", str(empty)])
    capsys.readouterr()
    assert (
        _invoke(monkeypatch, capsys, ["list", str(empty), "--allow-empty"]).out.strip()
        == "No constraint claims."
    )


def test_forwarded_sidecars_keep_nonzero_caller_indices_and_cli_depth_limits(
    forwarding_claims: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, sidecar = forwarding_claims
    args = [
        "summary",
        str(root),
        "--node",
        "target",
        "--parameter",
        "0",
        "--claims",
        str(sidecar),
        "--assume",
        "complete_callers",
        "--assume",
        "accept_asserted_constraints",
        "--json",
    ]
    incomplete = json.loads(_invoke(monkeypatch, capsys, args).out)
    assert incomplete["status"] == "unknown"
    assert "complete_callers:app:wrap" in incomplete["unblock"]
    args.extend(["--assume", "complete_callers:app:wrap"])
    limited = json.loads(_invoke(monkeypatch, capsys, [*args, "--max-depth", "0"]).out)
    assert limited["status"] == "unknown" and "forwarding_depth_exceeded" in limited["gaps"]
    complete = json.loads(_invoke(monkeypatch, capsys, [*args, "--max-depth", "1"]).out)
    assert complete["status"] == "conditional" and complete["gaps"] == []
    assert complete["rendered"] == 'p[0] == "safe"'
    assert complete["sites"][0]["forwarded"][0]["parameter"] == 1


def test_fresh_import_rejects_invalid_forward_indices_atomically(
    forwarding_claims: tuple[Path, Path],
) -> None:
    root, sidecar = forwarding_claims
    records = json.loads(sidecar.read_text())
    record = next(record for record in records["claims"] if record["caller"] == "app:wrap")
    record["claim"]["predicate"]["parameter"] = 3
    engine = QueryEngine.from_directory(str(root))
    before = engine.to_snapshot()
    with pytest.raises(ValueError, match="Unknown forwarding caller parameter index"):
        engine.import_claims(records)
    assert engine.to_snapshot() == before
