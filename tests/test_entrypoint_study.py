"""Offline checks for the reviewed entrypoint inventory and its scorer."""

import json
import re
from pathlib import Path

import pytest

from tests import entrypoint_study as study
from trailmark.models.annotations import EntrypointKind
from trailmark.parse import supported_languages
from trailmark.query import QueryEngine


def test_reviewed_projects_are_pinned_and_cover_each_frontend() -> None:
    data = json.loads(study.MANIFEST.read_text())
    projects, components = data["projects"], data["components"]
    assert {c["repo"] for c in components} == set(projects)
    partitions = {p["partition"] for p in projects.values()}
    assert partitions == {"study", "validation"}
    for partition in partitions:
        languages = {
            c["language"] for c in components if projects[c["repo"]]["partition"] == partition
        }
        assert languages == set(supported_languages())
    for repo, project in projects.items():
        assert re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
        assert re.fullmatch(r"[0-9a-f]{40}", project["revision"]), repo


@pytest.mark.parametrize("manifest", ["projects.json", "context.json"])
def test_review_labels_refer_to_selected_files(manifest: str) -> None:
    expected = {kind.value for kind in EntrypointKind} | {"*", "-", "?"}
    for component in json.loads(study.MANIFEST.with_name(manifest).read_text())["components"]:
        files = component["files"]
        assert files and len(files) == len(set(files))
        assert component["framework"] and component["usage"] and component["cases"]
        assert component["group"]
        if "version" in component:
            assert component["version"].strip()
        for path in [component["root"], *files, *component.get("config", [])]:
            assert path and not Path(path).is_absolute() and ".." not in Path(path).parts
        for file, line, name, kind, *registration in component["cases"]:
            assert file in files and isinstance(line, int) and line > 0
            assert name and kind in expected
            if registration:
                (site,) = registration
                path, _, number = site.rpartition(":")
                assert path in files and int(number) > 0


def test_partition_checks_revision_and_scores_only_selected_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "example__app" / "src"
    root.mkdir(parents=True)
    (root / "handlers.js").write_text(
        "export function status() { return helper(); }\nfunction helper() { return 1; }\n"
    )
    (root / "app.js").write_text(
        "import { status } from './handlers.js';\n"
        "import express from 'express';\n"
        "express().get('/status', status);\n"
        "Bun.serve({ fetch(request) { return request; } });\n"
    )
    (root / "ignored.js").write_text("export function handler() {}\n")
    component = {
        "repo": "example/app",
        "root": "src",
        "files": ["handlers.js", "app.js"],
        "language": "javascript",
        "framework": "HTTP",
        "cases": [
            ["handlers.js", 1, "status", "api", "app.js:3"],
            ["handlers.js", 2, "helper", "-"],
            ["app.js", 4, "fetch", "*", "app.js:4"],
        ],
        "complete": True,
    }
    pinned = {"partition": "validation", "revision": "a" * 40}
    data = {
        "projects": {
            "example/app": pinned,
            "other/app": {"partition": "study", "revision": "b" * 40},
        },
        "components": [{**component, "repo": "other/app"}, component],
    }

    def local_git(path: Path, *args: str) -> str:
        assert path == root.parent
        return "a" * 40 if args == ("rev-parse", "HEAD") else ""

    monkeypatch.setattr(study, "_git", local_git)
    report = study.evaluate(tmp_path, data, "validation")
    (row,) = report["components"]
    assert row["index"] == 1 and row["unexpected"] == 0 and row["diagnostics"] == 0
    summary = report["summary"]
    assert summary["counts"] == {"correct": 2, "negative": 1}
    assert summary["registrations_bound"] == summary["registrations_expected"] == 2
    assert summary["verified_tags"] == summary["tags_in_complete_components"] == 2
    (root.parent / "pyproject.toml").write_text("[project.scripts]\n")
    with pytest.raises(ValueError, match="Unexpected entrypoint configuration"):
        study.evaluate(tmp_path, data, "validation")
    data["components"][1]["config"] = ["pyproject.toml"]
    assert study.evaluate(tmp_path, data, "validation") == report
    pinned["revision"] = "c" * 40
    with pytest.raises(ValueError, match="Wrong revision"):
        study.evaluate(tmp_path, data, "validation")
    with pytest.raises(ValueError, match="Missing or out-of-tree"):
        study.evaluate(tmp_path, data, "study")


def test_score_distinguishes_binding_failures_and_missing_declarations(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_text(
        "import express from 'express'; const app = express();\n"
        "function wrapped() {}\n"
        "function unused() {}\n"
        "app.get('/', wrap(wrapped));\n"
        "app.get('/first', () => 1);\n"
        "app.get('/second', () => 2);\n"
        "app.get('/extra', () => 3);\n"
    )
    (tmp_path / "broken.js").write_text("function broken(\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="javascript")
    cases = [
        ["app.js", 2, "wrapped", "api", "app.js:4"],
        ["app.js", 3, "unused", "api"],
        ["app.js", 3, "absent", "api"],
        ["app.js", 3, "absentControl", "-"],
        ["app.js", 5, "*", "user_input", "app.js:6"],
        ["app.js", 6, "*", "-"],
        ["app.js", 7, "unknown", "?"],
    ]
    row = study.score(engine, tmp_path, {"cases": cases})
    assert row["unexpected"] is None
    assert [label["result"] for label in row["labels"]] == [
        "unresolved",
        "unrecognized",
        "missing_declaration",
        "missing_control",
        "wrong_kind",
        "false_positive",
        "uncertain",
    ]
    summary = study.summarize([row])
    assert summary["handlers_found"] == 1 and summary["handlers_expected"] == 4
    assert summary["registrations_bound"] == 0 and summary["registrations_expected"] == 2
    assert summary["complete_components"] == 0
    assert summary["components_with_diagnostics"] == 1


def test_ambiguous_anonymous_label_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_text("Deno.serve(() => 1); Deno.serve(() => 2);\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="javascript")
    with pytest.raises(ValueError, match="Ambiguous review label"):
        study.score(engine, tmp_path, {"cases": [["app.js", 1, "*", "api"]]})


def test_callable_reference_alone_is_not_a_registration(tmp_path: Path) -> None:
    app = tmp_path / "app.py"
    app.write_text("def callback(): pass\ndef apply(f): pass\napply(callback)\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="python")
    assert any(f["rule"] == "python.callable_reference" for f in engine.entrypoint_evidence())
    row = study.score(engine, tmp_path, {"cases": [["app.py", 1, "callback", "api", "app.py:3"]]})
    assert row["labels"][0]["registered"] is False


@pytest.mark.parametrize(
    ("file", "source", "name"),
    [
        ("App.java", "class App { void main() {} }", "main"),
        ("App.cs", "System.Console.WriteLine(1);", "<top-level>"),
    ],
)
def test_startup_does_not_count_as_registration(
    tmp_path: Path, file: str, source: str, name: str
) -> None:
    (tmp_path / file).write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), "auto", strict=True)
    cases = [[file, 1, name, "user_input", f"{file}:1"]]
    (label,) = study.score(engine, tmp_path, {"cases": cases})["labels"]
    assert label["result"] == "correct"
    assert label["registered"] is False
    assert label["site_rules"] == []


def test_receiver_role_and_line_identify_the_reviewed_overload(tmp_path: Path) -> None:
    (tmp_path / "App.tact").write_text('contract App {\n  receive() {}\n  receive("ping") {}\n}\n')
    engine = QueryEngine.from_directory(str(tmp_path), language="tact")
    row = study.score(
        engine, tmp_path, {"cases": [["App.tact", 3, "receive", "api"]], "complete": True}
    )
    (label,) = row["labels"]
    assert label["node_id"] == "App:App.receive_2" and label["result"] == "correct"
    assert row["unexpected"] == 1


def test_rocq_project_prefix_is_pinned(tmp_path: Path) -> None:
    project = tmp_path / "sample__lib" / "theories"
    source = project / "Types"
    source.mkdir(parents=True)
    (project / "_CoqProject").write_text("-R . Example\n")
    (source / "Data.v").write_text("Definition marker := 1.\n")
    component = {
        "repo": "sample/lib",
        "language": "rocq",
        "root": "theories/Types",
        "files": ["Data.v"],
        "cases": [["Data.v", 1, "marker", "-"]],
    }
    with pytest.raises(ValueError, match="Unexpected entrypoint configuration"):
        study.analyze(tmp_path, component)
    component["config"] = ["theories/_CoqProject"]
    result = study.analyze(tmp_path, component)
    assert result["labels"][0]["node_id"] == "Data:Example.Types.Data.marker"


def test_context_replays_preserve_the_original_checks() -> None:
    primary = json.loads(study.MANIFEST.read_text())
    extra = json.loads(study.MANIFEST.with_name("context.json").read_text())

    def checks(component: study.Row) -> set[tuple[Path, int, str, str, str]]:
        root = Path(component["root"])
        return {
            (root / file, line, name, kind, str(root / site[0]) if site else "")
            for file, line, name, kind, *site in component["cases"]
        }

    seen = set()
    for component in extra["components"]:
        index = component["original_index"]
        assert index not in seen
        seen.add(index)
        original = primary["components"][index]
        for field in ("repo", "language", "framework"):
            assert component[field] == original[field]
        repo = component["repo"]
        assert extra["projects"][repo] == primary["projects"][repo]
        before, after = checks(original), checks(component)
        assert before <= after
        assert all(kind == "-" and not site for _, _, _, kind, site in after - before)
        original_files = {Path(original["root"]) / f for f in original["files"]}
        expanded_files = {Path(component["root"]) / f for f in component["files"]}
        assert original_files <= expanded_files
        assert Path(original["root"]).is_relative_to(component["root"])
        assert original["root"] != component["root"] or original_files < expanded_files


def test_study_go_config_stops_at_source_root(tmp_path: Path) -> None:
    root = tmp_path / "example__app" / "src"
    nested = root / "child"
    nested.mkdir(parents=True)
    (nested / "main.go").write_text("package main\nfunc main() {}\n")
    (root.parent / "go.mod").write_text("module example.org/outside\n")
    component = {
        "repo": "example/app",
        "language": "go",
        "root": "src",
        "files": ["child/main.go"],
        "cases": [["child/main.go", 2, "main", "*"]],
    }
    expected = study.analyze(tmp_path, component)
    (root / "go.mod").write_text("module example.org/selected\n")
    with pytest.raises(ValueError, match="Unexpected entrypoint configuration"):
        study.analyze(tmp_path, component)
    component["config"] = ["src/go.mod"]
    assert study.analyze(tmp_path, component) == expected
    (nested / "go.mod").write_text("module example.org/nested\n")
    component["config"] = ["src/child/go.mod"]
    assert study.analyze(tmp_path, component) == expected
