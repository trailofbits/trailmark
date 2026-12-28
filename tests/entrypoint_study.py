"""Compare reviewed source declarations with Trailmark using pinned local checkouts.

Run with python -m tests.entrypoint_study WORKSPACE --output report.json.
No downloads, builds, imports from the corpus, or application execution.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from trailmark.query import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

MANIFEST = Path(__file__).parent / "fixtures/entrypoints/projects.json"
type Row = dict[str, Any]


def _git(path: Path, *args: str) -> str:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("Git is required to verify pinned checkouts")
    return subprocess.run(  # noqa: S603 -- Local Git metadata, no shell or remote operations.
        [git, "--no-lazy-fetch", "--literal-pathspecs", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _check_source(folder: Path, revision: str, files: list[str]) -> None:
    """Reject moved revisions, missing source and local changes, including untracked input."""
    for file in files:
        source = folder / file
        if not source.is_file() or not source.resolve().is_relative_to(folder.resolve()):
            raise ValueError(f"Missing or out-of-tree input {source}")
    if _git(folder, "rev-parse", "HEAD") != revision:
        raise ValueError(f"Wrong revision for {folder}, expected {revision}")
    _git(folder, "ls-files", "--error-unmatch", "--", *files)
    _git(folder, "diff", "--no-ext-diff", "--exit-code", "--quiet", "HEAD", "--", *files)


def _matches(node: Row, file: Path, line: int, name: str) -> bool:
    loc = node["location"]
    if node.get("origin") == "proxy" or node["kind"] == "module" or Path(loc["file_path"]) != file:
        return False
    if name == "*":
        return node["kind"] in {"procedure", "method", "function"} and loc["start_line"] == line
    # The Tact parser suffixes overloaded receivers, retaining their source role.
    return loc["start_line"] <= line <= loc["end_line"] and name in {
        node["name"],
        node["name"].rsplit(".", 1)[-1],
        node.get("attributes", {}).get("tact_role"),
    }


def _at_site(fact: Row, path: Path, line: int) -> bool:
    loc = fact["location"]
    return (
        Path(loc["file_path"]) == path
        and loc["start_line"] <= line <= loc["end_line"]
        and not fact["rule"].endswith(".callable_reference")
        and fact["rule"]
        not in {
            "source_pattern",
            "main_name",
            "executable_file_body",
            "java.main",
            "csharp.top_level",
        }
    )


def score(engine: QueryEngine, root: Path, component: Row) -> Row:
    """Score declaration presence, effective kind, and registration evidence independently."""
    nodes = json.loads(engine.to_json())["nodes"]
    tags = {t["node_id"]: t["kind"] for t in engine.attack_surface()}
    evidence = engine.entrypoint_evidence()
    labels = []
    covered: set[str] = set()
    for file, line, name, expected, *site in component["cases"]:
        matching = [key for key, node in nodes.items() if _matches(node, root / file, line, name)]
        if len(matching) > 1:
            raise ValueError(f"Ambiguous review label in {root / file}:{line} {name}: {matching}")
        key = matching[0] if matching else None
        kind = tags.get(key) if key else None
        if key:
            covered.add(key)
        registered = None
        facts = []
        if site:
            path, _, number = site[0].rpartition(":")
            facts = [f for f in evidence if _at_site(f, root / path, int(number))]
            registered = key is not None and any(
                f["node_id"] == key and f["binding"] == "resolved" for f in facts
            )
        if expected == "?":
            result = "uncertain"
        elif expected == "-":
            result = "false_positive" if kind else ("negative" if key else "missing_control")
        elif kind:
            result = "correct" if expected in {kind, "*"} else "wrong_kind"
        elif key is None:
            result = "missing_declaration"
        elif any(f["binding"] != "resolved" for f in facts):
            result = "unresolved"
        else:
            result = "unrecognized"
        labels.append(
            {
                "result": result,
                "kind": kind,
                "registered": registered,
                "node_id": key,
                "site_rules": sorted({f["rule"] for f in facts if f["node_id"] == key}),
            }
        )
    return {
        "labels": labels,
        "unexpected": len(tags.keys() - covered) if component.get("complete") else None,
        "diagnostics": len(engine.parse_diagnostics()),
    }


def _nearest_config(
    root: Path, names: tuple[str, ...], *, boundary: Path | None = None
) -> set[Path]:
    for directory in (root, *root.parents):
        present = {directory / name for name in names if (directory / name).is_file()}
        if present or directory == boundary:
            return present
    return set()


def analyze(workspace: Path, component: Row) -> Row:
    checkout = (workspace / component["repo"].replace("/", "__")).resolve()
    root = (checkout / component["root"]).resolve()
    # Parent manifests may contribute console targets, overrides or logical names.
    expected = {checkout / path for path in component.get("config", [])}
    present = _nearest_config(root, ("pyproject.toml", ".trailmark/entrypoints.toml"))
    if component["language"] == "rocq":
        for file in component["files"]:
            present.update(_nearest_config((root / file).parent, ("_CoqProject",)))
    if component["language"] == "go":
        for file in component["files"]:
            present.update(_nearest_config((root / file).parent, ("go.mod",), boundary=root))
    if present != expected:
        raise ValueError(f"Unexpected entrypoint configuration for {root}: {present}")
    selection = SourcePolicy(
        (SourceRoot(str(root), "project"),), exclude=("**",), include=tuple(component["files"])
    )
    engine = QueryEngine.from_directory(
        str(root), language=component["language"], source_policy=selection
    )
    return score(engine, root, component)


def summarize(rows: list[Row]) -> Row:
    labels = [label for row in rows for label in row["labels"]]
    counts = Counter(label["result"] for label in labels)
    positives = counts["correct"] + counts["wrong_kind"]
    expected = (
        positives + counts["unrecognized"] + counts["unresolved"] + counts["missing_declaration"]
    )
    sites = [label["registered"] for label in labels if label["registered"] is not None]
    closed = [r for r in rows if r["unexpected"] is not None]
    verified = Counter(label["result"] for row in closed for label in row["labels"])
    hits = verified["correct"] + verified["wrong_kind"]
    return {
        "components": len(rows),
        "counts": dict(counts),
        "handlers_found": positives,
        "handlers_expected": expected,
        "registrations_bound": sum(sites),
        "registrations_expected": len(sites),
        "complete_components": len(closed),
        "verified_tags": hits,
        "tags_in_complete_components": hits
        + verified["false_positive"]
        + sum(row["unexpected"] for row in closed),
        "components_with_diagnostics": sum(bool(row["diagnostics"]) for row in rows),
    }


def evaluate(workspace: Path, data: Row, partition: str) -> Row:
    projects = data["projects"]
    selections: dict[str, list[str]] = {}
    components = {}
    for i, component in enumerate(data["components"]):
        repo = component["repo"]
        if partition != "all" and projects[repo]["partition"] != partition:
            continue
        components[i] = component
        selections.setdefault(repo, []).extend(
            str(Path(component["root"]) / file) for file in component["files"]
        )
        selections[repo].extend(component.get("config", []))
    for repo, files in selections.items():
        _check_source(workspace / repo.replace("/", "__"), projects[repo]["revision"], files)
    results = []
    for i, component in components.items():
        row = analyze(workspace, component)
        results.append(
            {"index": i, **{k: component[k] for k in ("repo", "language", "framework")}, **row}
        )
    return {
        "partition": partition,
        "summary": summarize(results),
        "components": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "workspace", type=Path, help="Directory containing owner__project checkouts"
    )
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--partition", choices=["study", "validation", "all"], default="all")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = evaluate(args.workspace, json.loads(args.manifest.read_text()), args.partition)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
