"""Validate each mutation shard and report individual outcomes before scoring."""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pytest_gremlins.instrumentation.gremlin import Gremlin
from pytest_gremlins.instrumentation.transformer import transform_source

from tests.mutation_campaign import combine, evaluate
from tests.mutation_controls import digest
from tests.mutation_coverage import validate_plan
from tests.mutation_shards import Assignments, assigned_mutants, ordered_tests, validate_assignments
from tests.run_mutations import RUNNER, VERSION, _source_hashes, parse_shard, select_shard


class _RemoveSwitches(ast.NodeTransformer):
    def visit_IfExp(self, node: ast.IfExp) -> ast.AST:  # noqa: N802
        if (
            isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__gremlin_active__"
        ):
            return self.visit(node.orelse)
        return self.generic_visit(node)


def _ast_dump(value: Any) -> str:
    """Serialize AST fields explicitly, independent of ast.dump's display defaults."""
    if isinstance(value, ast.AST):
        fields = []
        for name, field in sorted(ast.iter_fields(value)):
            # Eager imports predate Python 3.15's optional lazy-import flag.
            if isinstance(value, (ast.Import, ast.ImportFrom)) and name == "is_lazy" and not field:
                continue
            # Type parameter defaults were added in Python 3.13.
            if (
                isinstance(value, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple))
                and name == "default_value"
                and field is None
            ):
                continue
            fields.append(f"{name}={_ast_dump(field)}")
        return f"{type(value).__name__}({', '.join(fields)})"
    if isinstance(value, list):
        return f"[{', '.join(_ast_dump(item) for item in value)}]"
    return repr(value)


def _code(node: ast.AST) -> str:
    return _ast_dump(_RemoveSwitches().visit(copy.deepcopy(node)))


def functions_in(
    node: ast.AST, parents: tuple[str, ...] = ()
) -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        parents = (*parents, node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield ".".join(parents), node
    for child in ast.iter_child_nodes(node):
        yield from functions_in(child, parents)


def describe(
    gremlin: Gremlin,
    source: str,
    path: str,
    context: tuple[ast.Module, list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]]
    | None = None,
) -> dict[str, Any]:
    if context is None:
        tree = ast.parse(source)
        context = tree, list(functions_in(tree))
    tree, owners = context
    matches = [
        (name, node)
        for name, node in owners
        if node.lineno <= gremlin.line_number <= (node.end_lineno or node.lineno)
    ]
    name, owner = (
        min(matches, key=lambda item: (item[1].end_lineno or item[1].lineno) - item[1].lineno)
        if matches
        else ("<module>", tree)
    )
    fingerprint_context = {
        "path": path,
        "function": name,
        "function_source": _ast_dump(owner),
        "offset": [
            gremlin.line_number - getattr(owner, "lineno", 1),
            gremlin.original_node.col_offset,
        ],
        "operator": gremlin.operator_name,
        "original": _code(gremlin.original_node),
        "mutated": _code(gremlin.mutated_node),
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_context, sort_keys=True).encode()
    ).hexdigest()
    return {
        "fingerprint": fingerprint,
        "source_hash": hashlib.sha256(_ast_dump(owner).encode()).hexdigest(),
        "path": path,
        "function": name,
        "line": gremlin.line_number,
        "operator": gremlin.operator_name,
        "original": ast.unparse(_RemoveSwitches().visit(copy.deepcopy(gremlin.original_node))),
        "mutated": ast.unparse(_RemoveSwitches().visit(copy.deepcopy(gremlin.mutated_node))),
    }


def _validate_versions(run: dict[str, Any], baseline: dict[str, Any]) -> None:
    if run["pytest_gremlins"] != VERSION or baseline["pytest_gremlins"] != VERSION:
        raise ValueError("Mutation version does not match the reviewed baseline")
    if run["runner"] != RUNNER:
        raise ValueError("Report lacks validated pytest execution")
    if run.get("test_selection") not in {"coverage", "full"}:
        raise ValueError("Unknown mutation test selection mode")
    confirmation = "baseline-orders" if run["test_selection"] == "full" else "failure-prefix"
    if run.get("kill_confirmation") != confirmation:
        raise ValueError("Report lacks validated pytest failure confirmation")


def _validate_test_selection(
    root: Path, report: dict[str, Any], run: dict[str, Any], report_dir: Path | None = None
) -> Assignments | None:
    if run["test_selection"] == "full":
        return None
    directory = report_dir if report_dir is not None else root / "coverage/gremlins"
    envelope = json.loads((directory / "coverage-plan.json").read_text())
    expected = {
        key: run[key]
        for key in (
            "inputs",
            "pytest_gremlins",
            "runner",
            "targets",
            "tests",
            "test_order",
            "test_selection",
        )
    }
    expected["addopts"] = envelope["context"]["addopts"]
    expected["test_group"] = run.get("test_group", "full")
    expected["coverage_plan"] = run["selection_plan"]
    tests = envelope["plan"]["tests"]
    plan = validate_plan(envelope, expected, tests, set(run["sources"]))
    for row in report["results"]:
        selected = ordered_tests(
            plan, row["file_path"], row["line_number"], run["test_order"], root
        )
        if row["selected_tests"] != selected:
            raise ValueError("Mutation test selection differs from the validated coverage plan")
    if "partition" in plan:
        return validate_assignments(plan["partition"], run["shard"][1], set(run["sources"]))
    return None


def _validate_report(
    report: dict[str, Any], baseline: dict[str, Any], *, allow_empty: bool = False
) -> None:
    skipped = report.get("skipped_files", {})
    if not isinstance(skipped, dict) or skipped:
        raise ValueError("Mutation report contains skipped files or invalid skip metadata")
    results = report["results"]
    if (not results and not allow_empty) or len(results) != report["summary"]["total"]:
        raise ValueError("Missing or incomplete mutation results")
    actual_counts = Counter(row["status"] for row in results)
    statuses = {"zapped", "survived", "error", "timeout", "pardoned"}
    if actual_counts.keys() - statuses:
        raise ValueError("Unknown mutation outcome")
    if not baseline["scope"]:
        raise ValueError("Mutation gate has no scope")
    for status in statuses:
        if report["summary"].get(status, 0) != actual_counts[status]:
            raise ValueError(f"Inconsistent {status} count")


def _reviewed_exceptions(baseline: dict[str, Any]) -> dict[str, Any]:
    reviewed = {row["fingerprint"]: row for row in baseline["exceptions"]}
    if len(reviewed) != len(baseline["exceptions"]) or any(
        not r.get("reason", "").strip() for r in reviewed.values()
    ):
        raise ValueError("Baseline exceptions must be unique and include a review reason")
    return reviewed


def _file_findings(
    root: Path,
    path: str,
    scope: str | list[str],
    source_hash: str,
    rows: list[dict[str, Any]],
    *,
    reviewed: dict[str, Any],
    legacy: dict[tuple[str, str], str],
    shard: tuple[int, int],
    assignments: Assignments | None,
) -> list[dict[str, Any]]:
    source_path = root / path
    if (
        not source_path.resolve().is_relative_to(root.resolve())
        or hashlib.sha256(source_path.read_bytes()).hexdigest() != source_hash
    ):
        raise ValueError(f"Missing or stale mutation input: {path}")
    source = source_path.read_text()
    mutants, _ = transform_source(source, str(source_path.resolve()))
    if assignments is None:
        mutants = select_shard(mutants, shard)
    else:
        mutants = [g for _, g in assigned_mutants(assignments, path, mutants, shard[0])]
    by_id = {r["gremlin_id"]: r for r in rows}
    if len(by_id) != len(rows) or set(by_id) != {g.gremlin_id for g in mutants}:
        raise ValueError(f"Mutation inventory does not match source: {path}")
    tree = ast.parse(source)
    context = tree, list(functions_in(tree))
    findings = []
    for mutant in mutants:
        row = by_id[mutant.gremlin_id]
        if row["line_number"] != mutant.line_number or row["operator"] != mutant.operator_name:
            raise ValueError(f"Mutation inventory does not match source: {path}")
        if row["status"] == "zapped":
            continue
        detail = describe(mutant, source, path, context)
        if row["status"] == "survived":
            if scope != "*" and detail["function"] not in scope:
                continue
            if legacy.get((path, detail["function"])) == detail["source_hash"]:
                continue
            if detail["fingerprint"] in reviewed:
                continue
        findings.append({"gremlin_id": mutant.gremlin_id, **detail, "status": row["status"]})
    return findings


def check(
    root: Path,
    report: dict[str, Any],
    run: dict[str, Any],
    baseline: dict[str, Any],
    *,
    shard: tuple[int, int] = (1, 1),
    report_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Reject invalid evidence and list timeouts and new survivors for review."""
    _validate_versions(run, baseline)
    if run.get("shard") != list(shard):
        raise ValueError("Mutation report shard does not match the requested partition")
    _validate_report(report, baseline, allow_empty=shard[1] > 1)
    assignments = _validate_test_selection(root, report, run, report_dir)
    if baseline["scope"].keys() - run["sources"].keys():
        raise ValueError("Missing reviewed mutation input")
    by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in report["results"]:
        if not row.get("selected_tests"):
            raise ValueError(f"Mutation {row['gremlin_id']} has no tests")
        if row["status"] in {"error", "pardoned"}:
            raise ValueError(f"Invalid mutation outcome: {row['gremlin_id']} {row['status']}")
        path = Path(row["file_path"]).resolve().relative_to(root.resolve()).as_posix()
        if path not in run["sources"]:
            raise ValueError(f"Unexpected mutation source: {path}")
        by_file[path].append(row)
    reviewed = _reviewed_exceptions(baseline)
    legacy = {
        (entry["path"], entry["function"]): entry["source_hash"]
        for entry in baseline.get("unchanged_legacy_functions", [])
    }
    findings = []
    for path, source_hash in run["sources"].items():
        findings.extend(
            _file_findings(
                root,
                path,
                baseline["scope"].get(path, []),
                source_hash,
                by_file[path],
                reviewed=reviewed,
                legacy=legacy,
                shard=shard,
                assignments=assignments,
            )
        )
    return findings


def _campaign_report(
    report: dict[str, Any], run: dict[str, Any], baseline: dict[str, Any]
) -> dict[str, Any]:
    """Send only the validated outcomes and shared input identity to the final job."""
    if run["targets"] == "src/trailmark":
        scope = "repository"
    elif set(run["targets"].split(",")) == set(baseline["scope"]):
        scope = "reviewed"
    else:
        raise ValueError("Unexpected mutation campaign targets")
    if run["sources"] != _source_hashes(run["targets"]):
        raise ValueError("Incomplete mutation source inventory")
    if not run["inputs"] or run["baseline_validation"] not in {"shared", "local"}:
        raise ValueError("Missing mutation baseline evidence")
    context = {k: v for k, v in run.items() if k not in {"shard", "wall_seconds", "timings"}}
    return {
        "shard": run["shard"],
        "scope": scope,
        "context": digest(context),
        "total": report["summary"]["total"],
        "outcomes": {r["gremlin_id"]: r["status"] for r in report["results"]},
    }


def _profile(directory: Path, report: dict[str, Any], run: dict[str, Any]) -> dict[str, Any] | None:
    """Keep optional timing data outside the identity used for scoring."""
    try:
        metrics = json.loads((directory / "prefix-summary.json").read_text())
        pool_size = metrics["pool_size"]
        return {
            "shard_seconds": run["wall_seconds"],
            "full_pool_mutants": sum(
                len(row["selected_tests"]) == pool_size for row in report["results"]
            ),
            **{
                key: metrics[key]
                for key in (
                    "prefix_process_seconds",
                    "prefix_before_first_test_seconds",
                    "actual_mutant_test_executions",
                    "distinct_prefix_controls",
                    "executed_neutral_tests",
                )
            },
        }
    except (OSError, KeyError, TypeError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shard", type=parse_shard, default=(1, 1))
    parser.add_argument("--report-dir", type=Path, default=Path("coverage/gremlins"))
    args = parser.parse_args()
    root = Path.cwd()
    destination = args.report_dir / "campaign.json"
    try:
        destination.unlink(missing_ok=True)
        report = json.loads((args.report_dir / "gremlins.json").read_text())
        run = json.loads((args.report_dir / "run.json").read_text())
        baseline = json.loads((root / "tests/mutation_baseline.json").read_text())
        findings = check(root, report, run, baseline, shard=args.shard, report_dir=args.report_dir)
        for finding in findings:
            print(json.dumps(finding, sort_keys=True))
        receipt = _campaign_report(report, run, baseline)
        if args.shard[1] > 1:
            if metrics := _profile(args.report_dir, report, run):
                receipt["performance"] = metrics
            destination.write_text(json.dumps(receipt) + "\n")
            print(f"Validated shard {args.shard[0]}/{args.shard[1]}. The campaign sets the score.")
            return 0
        counts = combine([receipt], shards=1, scope=receipt["scope"])
        summary, passed = evaluate(counts, receipt["scope"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Mutation gate failed: {exc}", file=sys.stderr)
        return 1
    print(summary)
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
