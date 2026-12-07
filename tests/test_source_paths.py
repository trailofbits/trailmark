"""Persisted roots resolve evidence without parsing context or live source files."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

from trailmark.models.graph import CodeGraph
from trailmark.models.source_paths import source_path_key, source_roots
from trailmark.parse import parse_file

pytestmark = pytest.mark.mutation_fast


def test_named_roots_use_manifest_file_ownership_when_they_overlap(tmp_path: Path) -> None:
    root = tmp_path / "app"
    dependency = root / "vendor"
    path = dependency / "same.py"
    graph = CodeGraph(
        root_path=str(root),
        source_policy={
            "roots": [{"name": "app", "path": str(root)}, {"name": "dep", "path": str(dependency)}],
            "files": [{"root": "dep", "path": str(path)}],
        },
    )
    assert not path.exists()
    assert source_path_key(graph, str(path)) == ("dep", "same.py")
    assert source_path_key(graph, str(root / "same.py")) == ("app", "same.py")
    assert source_path_key(graph, str(root / "sub/../same.py")) == ("app", "same.py")


def test_primary_and_single_file_roots_do_not_need_live_files(tmp_path: Path) -> None:
    path = tmp_path / "missing.py"
    graph = CodeGraph(root_path=str(tmp_path))
    assert source_roots(graph) == (("root", tmp_path),)
    assert source_path_key(graph, str(path)) == ("root", "missing.py")
    graph.root_path = str(path)
    assert source_path_key(graph, str(path)) == ("root", "missing.py")


def test_single_file_call_receipts_supply_missing_root_metadata(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    path.write_text("def target(): pass\ndef caller(): target()\n")
    graph = parse_file(str(path))
    graph.root_path = ""
    path.unlink()
    assert source_path_key(graph, str(path)) == ("root", "app.py")


def test_unrooted_relative_paths_remain_distinct_and_external_paths_fail(tmp_path: Path) -> None:
    graph = CodeGraph()
    assert source_roots(graph) == ()
    assert source_path_key(graph, "one/app.py") == ("root", "one/app.py")
    assert source_path_key(graph, "two/app.py") == ("root", "two/app.py")
    for path in (str(tmp_path / "app.py"), "../app.py"):
        with pytest.raises(ValueError, match="outside the graph's recorded roots"):
            source_path_key(graph, path)
    graph.root_path = str(tmp_path / "inside")
    with pytest.raises(ValueError, match="outside the graph's recorded roots"):
        source_path_key(graph, str(tmp_path / "outside.py"))


def test_nested_merged_manifests_keep_named_roots_and_evidence_only_files(tmp_path: Path) -> None:
    from trailmark.models.source_paths import SourcePathIndex

    graphs = []
    for name in ("app", "library", "guards"):
        root = tmp_path / name
        graphs.append(
            CodeGraph(
                root_path=str(root),
                source_policy={
                    "roots": [{"name": name, "path": str(root)}],
                    "files": [{"root": name, "path": str(root / "same.py")}],
                },
                source_digests={str(root / "same.py"): "a" * 64},
            )
        )
    graphs[1].merge(graphs[2])
    graphs[0].merge(graphs[1])
    paths = SourcePathIndex(graphs[0])
    assert paths.roots == tuple((name, tmp_path / name) for name in ("app", "library", "guards"))
    for name in ("app", "library", "guards"):
        path = str(tmp_path / name / "same.py")
        assert paths.key(path) == (name, "same.py")
        assert paths.path((name, "same.py")) == path
    assert paths.path(("guards", "missing.py")) == str(tmp_path / "guards/missing.py")


@pytest.mark.parametrize("excluded", [False, True])
def test_overlapping_selection_uses_the_recorded_selected_owner(
    tmp_path: Path, excluded: bool
) -> None:
    from trailmark.models.source_paths import SourcePathIndex
    from trailmark.parse import parse_directory
    from trailmark.source_policy import SourcePolicy, SourceRoot

    dependency = tmp_path / "shared"
    dependency.mkdir()
    path = dependency / "guard.py"
    path.write_text("VALUE = 1\n")
    graph = parse_directory(
        str(tmp_path),
        source_policy=SourcePolicy(
            (SourceRoot(str(tmp_path), "app"), SourceRoot(str(dependency), "dep")),
            exclude=("shared/guard.py",) if excluded else (),
        ),
    )
    paths = SourcePathIndex(graph)
    selected = ("dep", "guard.py") if excluded else ("app", "shared/guard.py")
    rejected = ("app", "shared/guard.py") if excluded else ("dep", "guard.py")
    assert paths.key(str(path)) == selected
    assert paths.path(selected) == str(path)
    with pytest.raises(ValueError, match="ownership"):
        paths.path(rejected)


def test_conflicting_root_names_and_file_owners_are_rejected(tmp_path: Path) -> None:
    from trailmark.models.source_paths import SourcePathIndex

    graph = CodeGraph(source_policy={"roots": [{"name": "app", "path": str(tmp_path)}]})
    graph.merge(CodeGraph(source_policy={"roots": [{"name": "app", "path": str(tmp_path)}]}))
    assert SourcePathIndex(graph).roots == (("app", tmp_path),)
    graph.merge(
        CodeGraph(source_policy={"roots": [{"name": "app", "path": str(tmp_path / "other")}]}),
    )
    with pytest.raises(ValueError, match="Conflicting source root name"):
        SourcePathIndex(graph)

    path = str(tmp_path / "guard.py")
    graph.source_policy = {
        "roots": [{"name": name, "path": str(tmp_path)} for name in ("app", "dep")],
        "files": [{"root": name, "path": path} for name in ("app", "dep")],
    }
    with pytest.raises(ValueError, match="Conflicting source file ownership"):
        SourcePathIndex(graph)
    graph.source_policy["files"] = [{"root": "missing", "path": path}]
    with pytest.raises(ValueError, match="ownership is outside"):
        SourcePathIndex(graph)


def test_receipt_only_sources_resolve_both_directions_without_live_files(tmp_path: Path) -> None:
    from trailmark.models.source_paths import SourcePathIndex

    path = tmp_path / "app.py"
    path.write_text("def target(): pass\ndef caller(): target()\n")
    graph = parse_file(str(path))
    graph.root_path = ""
    path.unlink()
    paths = SourcePathIndex(graph)
    assert paths.key(str(path)) == ("root", "app.py")
    assert paths.path(("root", "app.py")) == str(path)
    with pytest.raises(ValueError, match="Unknown claim evidence root"):
        paths.path(("missing", "app.py"))
    for relative in ("../app.py", "/app.py"):
        with pytest.raises(ValueError, match="relative"):
            paths.path(("root", relative))


def test_source_index_has_linear_work_for_many_bidirectional_lookups() -> None:
    from tests.parse_work import count_work
    from trailmark.models.source_paths import SourcePathIndex

    def round_trip(graph: CodeGraph) -> list[str]:
        paths = SourcePathIndex(graph)
        return [paths.path(paths.key(path)) for path in graph.source_digests]

    work = []
    for count in (100, 400):
        files = [f"/source/file{index}.py" for index in range(count)]
        graph = CodeGraph(
            root_path="/source",
            source_policy={
                "roots": [{"name": "root", "path": "/source"}],
                "files": [{"root": "root", "path": path} for path in files],
            },
            source_digests=dict.fromkeys(files, "a" * 64),
        )
        result, visits = count_work(lambda graph=graph: round_trip(graph), max_work=250_000)
        assert result == files
        work.append(visits)
    assert 0 < work[1] <= 5 * work[0]


def test_overlapping_excluded_files_do_not_prevent_empty_claim_export_or_diff(
    tmp_path: Path,
) -> None:
    from trailmark.models.graph import source_manifests
    from trailmark.models.source_paths import SourcePathIndex
    from trailmark.parse import parse_directory
    from trailmark.query.api import QueryEngine
    from trailmark.source_policy import SourcePolicy, SourceRoot

    dependency = tmp_path / "shared"
    dependency.mkdir()
    (tmp_path / "main.py").write_text("def main(): pass\n")
    (dependency / "keep.py").write_text("def keep(): pass\n")
    ignored = dependency / "ignored.py"
    ignored.write_text("def ignored(): pass\n")
    graph = parse_directory(
        str(tmp_path),
        source_policy=SourcePolicy(
            (SourceRoot(str(tmp_path), "app"), SourceRoot(str(dependency), "dep")),
            exclude=("**/ignored.py", "ignored.py"),
        ),
    )
    skipped = [
        file
        for manifest in source_manifests(graph)
        for file in cast(list[dict[str, str]], manifest["files"])
        if file["path"] == str(ignored)
    ]
    assert len(skipped) == 2
    assert {file["status"] for file in skipped} == {"skipped"}
    engine = QueryEngine.from_graph(graph)
    assert engine.export_claims()["claims"] == []
    assert engine.diff_against(engine)["call_sites"] == {"added": [], "removed": []}
    assert SourcePathIndex(graph).path(("dep", "ignored.py")) == str(ignored)
