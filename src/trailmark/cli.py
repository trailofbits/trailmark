"""Trailmark CLI entry point."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, TextIO

from trailmark import __version__
from trailmark._progress import analysis_progress
from trailmark.diagram import add_diagram_arguments, build_engine, render_diagram
from trailmark.models.annotations import AnnotationKind
from trailmark.models.binary import BinaryImportOptions, BinaryLimits, BinarySelection
from trailmark.models.graph import CodeGraph
from trailmark.plugins import ParserConfig, ParserSelection
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

_VERSION_STRING = f"trailmark {__version__}"


def _complexity_threshold(value: str) -> int:
    """Parse a nonnegative complexity threshold for the CLI."""
    threshold = int(value)
    if threshold < 0:
        msg = "complexity threshold must be nonnegative"
        raise argparse.ArgumentTypeError(msg)
    return threshold


def _binary_range(value: str) -> tuple[int, int]:
    try:
        left, right = value.split(":")
        selection = BinarySelection(int(left, 0), int(right, 0))
    except (ValueError, TypeError) as error:
        raise argparse.ArgumentTypeError("expected START:END with 0 <= START < END") from error
    return selection.start, selection.end


def _path_map(value: str) -> tuple[str, str]:
    old, separator, new = value.partition("=")
    if not separator or not old or not new:
        raise argparse.ArgumentTypeError("expected a nonempty OLD=NEW path prefix mapping")
    return old, new


def _add_binary_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--backend", choices=("auto", "llvm", "gnu"), default="auto")
    parser.add_argument("--objdump", help="Path to the trusted host GNU or LLVM objdump")
    parser.add_argument("--symbolizer", help="Path to llvm-symbolizer or GNU addr2line")
    parser.add_argument("--debug-file", help="Identity-checked local ELF debug file, dSYM, or PDB")
    parser.add_argument("--mapping-file", help="SHA-256-bound explicit source/range mappings JSON")
    parser.add_argument(
        "--path-map", action="append", type=_path_map, default=[], metavar="OLD=NEW"
    )
    parser.add_argument(
        "--slice", dest="slice_index", type=int, help="Select one universal-image slice index"
    )
    for flag in ("range", "rva-range", "file-range"):
        parser.add_argument(
            f"--{flag}", action="append", type=_binary_range, default=[], metavar="START:END"
        )
    parser.add_argument(
        "--mode", choices=("arm", "thumb"), help="Instruction mode for explicit ARM ranges"
    )
    parser.add_argument("--tool-timeout", type=float, default=30.0)
    parser.add_argument("--import-timeout", type=float, default=300.0)
    parser.add_argument("--max-tool-output-bytes", type=int, default=64 * 1024 * 1024)
    parser.add_argument("--max-scan-instructions", type=int, default=1_000_000)


def _binary_options(args: argparse.Namespace) -> BinaryImportOptions:
    ranges = tuple(
        BinarySelection(start, end, kind, args.mode)
        for key, kind in (("range", "va"), ("rva_range", "rva"), ("file_range", "file_offset"))
        for start, end in getattr(args, key)
    )
    if args.mode is not None and not ranges:
        raise ValueError("--mode requires an explicit --range, --rva-range, or --file-range")
    return BinaryImportOptions(
        backend=args.backend,
        objdump=args.objdump,
        symbolizer=args.symbolizer,
        debug_file=args.debug_file,
        mapping_file=args.mapping_file,
        path_mappings=tuple(args.path_map),
        slice_index=args.slice_index,
        ranges=ranges,
        strict=args.strict if args.command == "binary" else args.binary_strict,
        limits=BinaryLimits(
            args.tool_timeout,
            args.import_timeout,
            args.max_tool_output_bytes,
            args.max_scan_instructions,
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    """Construct the Trailmark CLI's argparse tree."""
    parser = argparse.ArgumentParser(
        prog="trailmark",
        description=f"Parse source code into queryable graphs (v{__version__})",
    )
    parser.add_argument("--version", "-V", action="version", version=_VERSION_STRING)
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("version", help="Print the Trailmark version and exit")
    commands = (
        ("analyze", "Analyze a directory and output the code graph", _add_analyze_options),
        ("diff", "Structural diff between two code graphs", _add_diff_options),
        (
            "entrypoints",
            "List detected entrypoints and their trust classification",
            _add_entrypoint_options,
        ),
        ("augment", "Augment a code graph with SARIF or weAudit findings", _add_augment_options),
        ("diagram", "Generate a Mermaid diagram from the code graph", add_diagram_arguments),
        ("binary", "Inspect a linked native image and connect source ranges", _add_native_options),
        (
            "constraints",
            "Review source-bound constraint claims and summaries",
            _add_constraint_options,
        ),
    )
    for name, description, configure in commands:
        command = subparsers.add_parser(name, help=description)
        configure(command)
        if name == "diagram":
            _add_parser_options(command)
    return parser


def _constraint_depth(value: str) -> int:
    depth = int(value)
    if not 0 <= depth <= 32:
        raise argparse.ArgumentTypeError("constraint depth must be between 0 and 32")
    return depth


def _add_constraint_options(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="constraint_command", required=True)
    for command in ("list", "summary", "export", "import"):
        child = commands.add_parser(command, help=f"{command.capitalize()} constraint evidence")
        child.add_argument("path", help="Source directory to analyze")
        _add_language(child)
        _add_source_selection(child)
        _add_source_validation(child)
        child.add_argument("--no-progress", action="store_true", help="Disable stderr progress")
        child.add_argument(
            "--claims",
            action="append",
            default=[],
            metavar="FILE",
            required=command in {"export", "import"},
            help="Import a portable claim file (repeatable)",
        )
        if command in {"list", "summary"}:
            child.add_argument("--node", required=command == "summary", help="Node name or ID")
        if command == "summary":
            child.add_argument("--parameter", type=int, required=True, help="Zero-based parameter")
            child.add_argument("--assume", action="append", default=[], help="Explicit assumption")
            child.add_argument(
                "--max-depth", type=_constraint_depth, default=8, help="Wrapper depth (0–32)"
            )
        if command == "export":
            child.add_argument("--output", metavar="FILE", help="Write JSON to this file")
        else:
            child.add_argument("--json", action="store_true", help="Emit structured JSON")


def _add_language(parser: argparse.ArgumentParser, *, default: str = "python") -> None:
    """Add the source frontend selection shared by source-reading commands."""
    _add_parser_options(parser)
    parser.add_argument(
        "--language", "-l", default=default, help=f"Source language (default: {default})"
    )


def _add_parser_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--parser",
        action="append",
        type=_path_map,
        default=[],
        metavar="LANGUAGE=BACKEND",
        help="Select an installed parser backend for a language (repeatable)",
    )
    parser.add_argument(
        "--parser-options",
        action="append",
        type=_path_map,
        default=[],
        metavar="LANGUAGE=JSON",
        help="Pass a JSON object of options to a selected parser (repeatable)",
    )


def _parser_selection(args: argparse.Namespace) -> ParserSelection:
    selections: dict[str, str | ParserConfig] = {}
    for language, backend in args.parser:
        if language in selections:
            raise ValueError(f"Duplicate --parser selection for {language}")
        selections[language] = backend
    seen: set[str] = set()
    for language, raw in args.parser_options:
        if language not in selections:
            raise ValueError(f"--parser-options requires --parser for {language}")
        if language in seen:
            raise ValueError(f"Duplicate --parser-options for {language}")
        options = json.loads(raw)
        if not isinstance(options, dict):
            raise ValueError("--parser-options must contain a JSON object")
        selections[language] = ParserConfig(str(selections[language]), options)
        seen.add(language)
    return selections


def _add_source_validation(parser: argparse.ArgumentParser) -> None:
    """Add explicit source completeness controls."""
    parser.add_argument(
        "--strict", action="store_true", help="Reject source analysis with parse diagnostics"
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Allow an existing directory with zero matching source files",
    )


def _add_source_selection(parser: argparse.ArgumentParser) -> None:
    """Add named roots and root-relative selection patterns."""
    parser.add_argument(
        "--source-root",
        action="append",
        default=[],
        metavar="NAME=PATH",
        help="Add an explicitly selected source root (repeatable)",
    )
    _add_glob_selection(parser)


def _add_glob_selection(parser: argparse.ArgumentParser) -> None:
    """Add selection patterns relative to each parsed directory."""
    parser.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="GLOB",
        help="Include files despite exclusions, relative to each root (repeatable)",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help="Exclude files relative to each root (repeatable)",
    )


def _add_preanalysis(parser: argparse.ArgumentParser) -> None:
    """Expose the preanalysis consumed by graph-evolution snapshot workflows."""
    parser.add_argument(
        "--preanalysis",
        action="store_true",
        help="Populate preanalysis annotations and named subgraphs",
    )


def _add_analyze_options(parser: argparse.ArgumentParser) -> None:
    """Configure source analysis and its mutually exclusive result formats."""
    parser.add_argument("path", help="Directory to analyze")
    _add_language(parser)
    _add_source_validation(parser)
    _add_source_selection(parser)
    _add_preanalysis(parser)
    output = parser.add_mutually_exclusive_group()
    output.add_argument(
        "--error-trace", metavar="NAME", help="Trace failures through callers as JSON"
    )
    parser.add_argument(
        "--max-depth", type=int, help="Caller depth for --error-trace (0–32, default 8)"
    )
    parser.add_argument("--max-paths", type=int, help="Maximum error paths (default 100)")
    output.add_argument(
        "--summary", "-s", action="store_true", help="Print summary instead of full graph"
    )
    output.add_argument(
        "--complexity",
        "-c",
        type=_complexity_threshold,
        default=None,
        help="Show functions with complexity >= threshold (nonnegative)",
    )
    output.add_argument(
        "--call-structure",
        action="store_true",
        help="Report function complexity, caller and callee counts, and call cycles as JSON",
    )
    output.add_argument(
        "--resolution",
        action="store_true",
        help="Report extracted call-resolution counts and unresolved callee groups as JSON",
    )
    output.add_argument(
        "--snapshot",
        action="store_true",
        help="Export complete reloadable analysis as compact JSON",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the summary as JSON (graph, call structure and resolution already use JSON)",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable the progress indicator on stderr (automatically hidden outside terminals)",
    )


def _add_diff_options(parser: argparse.ArgumentParser) -> None:
    """Configure the two source revisions and their diff result."""
    parser.add_argument("before", help="Path or git ref for the 'before' snapshot")
    parser.add_argument("after", help="Path or git ref for the 'after' snapshot")
    _add_language(parser)
    _add_source_validation(parser)
    _add_preanalysis(parser)
    _add_glob_selection(parser)
    parser.add_argument(
        "--repo",
        default=".",
        help=(
            "Repository root used to resolve git refs (default: cwd). Ignored for directory inputs."
        ),
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit the structured diff as JSON instead of a report"
    )


def _add_entrypoint_options(parser: argparse.ArgumentParser) -> None:
    """Configure entrypoint tags and their source observations."""
    parser.add_argument("path", help="Directory to analyze")
    _add_language(parser)
    _add_source_validation(parser)
    _add_source_selection(parser)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit entrypoints as JSON instead of a human-readable list",
    )
    evidence = parser.add_mutually_exclusive_group()
    evidence.add_argument(
        "--evidence", action="store_true", help="Emit all entrypoint evidence as JSON"
    )
    evidence.add_argument(
        "--candidates",
        action="store_true",
        help="Emit candidates outside the attack surface as JSON",
    )


def _add_augment_options(parser: argparse.ArgumentParser) -> None:
    """Configure external findings and native-image augmentation."""
    parser.add_argument("path", help="Directory to analyze")
    _add_language(parser)
    _add_source_validation(parser)
    parser.add_argument("--sarif", action="append", default=[], help="SARIF file(s) (repeatable)")
    parser.add_argument(
        "--weaudit", action="append", default=[], help="weAudit file(s) (repeatable)"
    )
    parser.add_argument(
        "--binary", action="append", default=[], help="Linked native image (repeatable)"
    )
    parser.add_argument(
        "--binary-strict", action="store_true", help="Reject incomplete native evidence"
    )
    _add_binary_options(parser)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Export graph topology and selected node metadata as JSON (omits finding details)",
    )


def _add_native_options(parser: argparse.ArgumentParser) -> None:
    """Configure linked native-image inspection and disassembly."""
    parser.add_argument("artifact", help="Linked ELF, Mach-O, or PE image")
    parser.add_argument("--source-root", help="Optional source directory to connect")
    _add_language(parser, default="auto")
    parser.add_argument(
        "--strict", action="store_true", help="Reject incomplete source or binary evidence"
    )
    parser.add_argument("--allow-empty", action="store_true")
    parser.add_argument(
        "--function", help="Source/binary function whose ranges should be disassembled"
    )
    parser.add_argument(
        "--disassemble", action="store_true", help="Include bounded instruction evidence"
    )
    parser.add_argument(
        "--max-instructions",
        type=int,
        default=256,
        help="Maximum returned instructions across ranges",
    )
    parser.add_argument(
        "--json", action="store_true", help="Emit graph, report, and optional disassembly as JSON"
    )
    _add_binary_options(parser)


def main() -> None:
    """Run the Trailmark CLI."""
    parser = build_parser()
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        sys.exit(1)
    try:
        _COMMANDS[args.command](args)
    except (ValueError, OSError) as exc:
        parser.exit(2, f"trailmark: error: {exc}\n")
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr or str(exc)
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        parser.exit(2, f"trailmark: error: {detail.strip()}\n")


def _import_constraint_files(engine: QueryEngine, paths: list[str]) -> dict[str, Any]:
    report: dict[str, Any] = {"imported": 0, "duplicates": 0, "stale": [], "orphaned": []}
    for path in paths:
        imported = engine.import_claims(_read_constraint_file(Path(path)))
        for key in ("imported", "duplicates"):
            report[key] += imported[key]
        for key in ("stale", "orphaned"):
            report[key].extend(imported[key])
    return report


def _read_constraint_file(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except RecursionError as error:
        raise ValueError("Constraint claim JSON exceeds the decoder nesting limit") from error


def _constraint_result(
    engine: QueryEngine, args: argparse.Namespace, report: dict[str, Any]
) -> dict[str, Any] | list[dict[str, Any]]:
    if args.constraint_command == "import":
        return report
    if args.constraint_command == "summary":
        return engine.constraint_summary(
            args.node, args.parameter, assumptions=tuple(args.assume), max_depth=args.max_depth
        )
    selected = engine._store.find_node_id(args.node) if args.node else None
    names = (
        [selected]
        if args.node
        else sorted(node["id"] for node in engine.nodes_with_annotation(AnnotationKind.CONSTRAINT))
    )
    return [
        {"node_id": name, **claim}
        for name in names
        if name is not None
        for claim in engine.constraints_of(name)
    ]


def _constraint_text(command: str, result: dict[str, Any] | list[dict[str, Any]]) -> str:
    if isinstance(result, list):
        return _constraint_list_text(result)
    if command == "import":
        return (
            f"Imported: {result['imported']}; duplicates: {result['duplicates']}; "
            f"stale: {len(result['stale'])}; orphaned: {len(result['orphaned'])}"
        )
    if not result:
        return "No constraint evidence."
    return (
        f"{result['status']}: {result['rendered']}\n"
        f"Assumptions: {', '.join(result['assumptions']) or 'none'}\n"
        f"Gaps: {', '.join(result['gaps']) or 'none'}\n"
        f"Proposed assumptions: {', '.join(result['unblock']) or 'none'}"
    )


def _constraint_list_text(result: list[dict[str, Any]]) -> str:
    return (
        "\n".join(
            f"{row['node_id']} [{'active' if row['active'] else 'stale'}]: {row['rendered']}"
            + (
                f"; stale reasons: {', '.join(row['stale_reasons'])}"
                if row["stale_reasons"]
                else ""
            )
            for row in result
        )
        or "No constraint claims."
    )


def _run_constraints(args: argparse.Namespace) -> None:
    """Parse current source and review explicitly supplied sidecars without retaining state."""
    with analysis_progress(enabled=not args.no_progress):
        engine = QueryEngine.from_directory(
            args.path,
            language=args.language,
            parsers=_parser_selection(args),
            allow_empty=args.allow_empty,
            strict=args.strict,
            source_policy=_source_policy(
                args.path,
                source_roots=tuple(args.source_root),
                include=tuple(args.include),
                exclude=tuple(args.exclude),
            ),
        )
        report = _import_constraint_files(engine, args.claims)
    if args.constraint_command == "export":
        payload = json.dumps(engine.export_claims(), indent=2) + "\n"
        if args.output:
            Path(args.output).write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
        return
    result = _constraint_result(engine, args, report)
    print(
        json.dumps(result, indent=2)
        if args.json
        else _constraint_text(args.constraint_command, result)
    )


def _run_analyze(args: argparse.Namespace) -> None:
    """Execute the analyze subcommand."""
    if args.error_trace is None and (args.max_depth is not None or args.max_paths is not None):
        raise ValueError("--max-depth and --max-paths require --error-trace")
    if args.json and args.complexity is not None:
        raise ValueError("--json cannot be combined with --complexity")
    with analysis_progress(enabled=not args.no_progress):
        engine = QueryEngine.from_directory(
            args.path,
            language=args.language,
            parsers=_parser_selection(args),
            allow_empty=args.allow_empty,
            strict=args.strict,
            source_policy=_source_policy(
                args.path,
                source_roots=tuple(args.source_root),
                include=tuple(args.include),
                exclude=tuple(args.exclude),
            ),
        )
        if args.preanalysis:
            engine.preanalysis()

    if args.error_trace is not None:
        trace = engine.error_trace(
            args.error_trace,
            max_depth=8 if args.max_depth is None else args.max_depth,
            max_paths=100 if args.max_paths is None else args.max_paths,
        )
        print(json.dumps(trace, indent=2))
    elif args.snapshot:
        print(engine.to_snapshot(indent=None))
    elif args.call_structure:
        print(json.dumps(engine.call_structure(), indent=2))
    elif args.resolution:
        print(json.dumps(engine.call_resolution(), indent=2))
    elif args.summary:
        if args.json:
            print(json.dumps(engine.summary(), indent=2))
        else:
            _print_summary(engine)
    elif args.complexity is not None:
        _print_complexity(engine, args.complexity)
    else:
        print(engine.to_json())


def _print_summary(engine: QueryEngine) -> None:
    """Print a graph summary."""
    summary = engine.summary()
    print(f"Nodes: {summary['total_nodes']}")
    print(f"  Functions: {summary['functions']}")
    print(f"  Classes: {summary['classes']}")
    print(f"  Proxies: {summary['proxies']}")
    print(f"Call edges: {summary['call_edges']}")
    print(f"Dependencies: {', '.join(summary['dependencies'])}")
    print(f"Entrypoints: {summary['entrypoints']}")
    print(f"Languages: {', '.join(summary['languages'])}")
    print(f"Source files: {summary['source_files']}")
    print(f"Parse diagnostics: {len(summary['parse_diagnostics'])}")


def _print_complexity(engine: QueryEngine, threshold: int) -> None:
    """Print complexity hotspots."""
    hotspots = engine.complexity_hotspots(threshold)
    if not hotspots:
        print(f"No functions with complexity >= {threshold}")
        return
    for h in hotspots:
        loc = h["location"]
        print(
            f"  {h['id']}  "
            f"complexity={h['cyclomatic_complexity']}  "
            f"{loc['file_path']}:{loc['start_line']}",
        )


def _run_augment(args: argparse.Namespace) -> None:
    """Execute the augment subcommand."""
    if args.debug_file and len(args.binary) != 1:
        raise ValueError("--debug-file requires exactly one --binary image")
    options = _binary_options(args)
    engine = QueryEngine.from_directory(
        args.path,
        language=args.language,
        parsers=_parser_selection(args),
        allow_empty=args.allow_empty,
        strict=args.strict,
    )
    summary_stream = sys.stderr if args.json else sys.stdout

    for index, sarif_path in enumerate(args.sarif):
        result = engine.augment_sarif(sarif_path, replace_existing=index == 0)
        _print_augment_result("SARIF", sarif_path, result, file=summary_stream)

    for index, weaudit_path in enumerate(args.weaudit):
        result = engine.augment_weaudit(weaudit_path, replace_existing=index == 0)
        _print_augment_result("weAudit", weaudit_path, result, file=summary_stream)

    complete = True
    for binary_path in args.binary:
        result = engine.augment_binary_file(binary_path, options=options)
        complete = complete and bool(result["complete"])
        print(
            f"Binary {binary_path}: {result['binary_nodes']} nodes, "
            f"{result['correspondences']} correspondences, complete={result['complete']}",
            file=summary_stream,
        )

    if args.json:
        print(engine.to_json())
    if not complete:
        sys.exit(3)


def _run_binary(args: argparse.Namespace) -> None:
    options = _binary_options(args)
    if args.max_instructions <= 0:
        raise ValueError("--max-instructions must be positive")
    engine = (
        QueryEngine.from_directory(
            args.source_root,
            language=args.language,
            parsers=_parser_selection(args),
            strict=args.strict,
            allow_empty=args.allow_empty,
        )
        if args.source_root
        else QueryEngine.from_graph(CodeGraph())
    )
    report = engine.augment_binary_file(args.artifact, options=options)
    output: dict[str, object] = {"graph": json.loads(engine.to_json()), "report": report}
    complete = report["complete"]
    if args.disassemble:
        if args.function:
            ranges = engine.binary_ranges(args.function)
            if not ranges:
                raise ValueError(f"No compiled ranges match function: {args.function}")
        else:
            ranges = [asdict(row) for row in engine._store._graph.binary_ranges.values()]  # noqa: SLF001
        remaining = args.max_instructions
        disassembly = []
        for index, row in enumerate(ranges):
            if remaining <= 0:
                break
            result = engine.disassemble_binary(
                row["artifact_id"], row["start"], row["end"], max_instructions=remaining
            )
            disassembly.append(result)
            remaining -= len(result["instructions"])
            complete = complete and result["complete"]
            if remaining <= 0 and index + 1 < len(ranges):
                result["truncated"] = True
                result["complete"] = False
                result["diagnostics"].append(
                    {"code": "instruction_limit", "message": "Further ranges omitted"}
                )
                complete = False
        output["disassembly"] = disassembly
    if args.json:
        print(json.dumps(output))
    else:
        print(
            f"Binary {args.artifact}: {report['binary_nodes']} nodes, {report['ranges']} ranges, "
            f"{report['correspondences']} correspondences, complete={report['complete']}"
        )
        for diagnostic in report["diagnostics"]:
            print(f"  {diagnostic['code']}: {diagnostic['message']}")
        if args.disassemble:
            print(json.dumps(output["disassembly"], indent=2))
    if not complete:
        sys.exit(3)


def _run_diagram(args: argparse.Namespace) -> None:
    """Execute the diagram subcommand."""
    engine = build_engine(
        args.target,
        args.language,
        allow_empty=args.allow_empty,
        strict=args.strict,
        parsers=_parser_selection(args),
    )
    print(render_diagram(engine, args))


def _print_augment_result(
    label: str,
    path: str,
    result: dict[str, Any],
    *,
    file: TextIO | None = None,
) -> None:
    """Print a summary of an augmentation result."""
    print(f"{label}: {path}", file=file)
    print(f"  Matched: {result['matched_findings']}", file=file)
    print(f"  Unmatched: {result['unmatched_findings']}", file=file)
    subgraphs = result.get("subgraphs_created", [])
    if subgraphs:
        print(f"  Subgraphs: {', '.join(str(s) for s in subgraphs)}", file=file)


def _run_entrypoints(args: argparse.Namespace) -> None:
    """Execute the entrypoints subcommand."""
    engine = QueryEngine.from_directory(
        args.path,
        language=args.language,
        parsers=_parser_selection(args),
        allow_empty=args.allow_empty,
        strict=args.strict,
        source_policy=_source_policy(
            args.path,
            source_roots=tuple(args.source_root),
            include=tuple(args.include),
            exclude=tuple(args.exclude),
        ),
    )
    if args.evidence or args.candidates:
        facts = engine.entrypoint_candidates() if args.candidates else engine.entrypoint_evidence()
        print(json.dumps(facts, indent=2))
        return
    surface = engine.attack_surface()

    if args.json:
        print(json.dumps(surface, indent=2))
        return

    if not surface:
        print("No entrypoints detected.")
        print("Hint: declare entrypoints manually in .trailmark/entrypoints.toml")
        return

    print(f"{len(surface)} entrypoint(s) detected:")
    for ep in surface:
        print(
            f"  {ep['node_id']}  "
            f"kind={ep['kind']}  "
            f"trust={ep['trust_level']}  "
            f"asset={ep['asset_value']}",
        )
        if ep.get("description"):
            print(f"    {ep['description']}")


def _source_policy(
    root: str,
    *,
    source_roots: tuple[str, ...] = (),
    include: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
) -> SourcePolicy | None:
    """Build selection relative to the source root actually being parsed."""
    if not (source_roots or include or exclude):
        return None
    roots = [SourceRoot(root, "root")]
    for specification in source_roots:
        name, separator, path = specification.partition("=")
        if not separator or not path:
            raise ValueError("--source-root requires NAME=PATH")
        roots.append(SourceRoot(path, name))
    return SourcePolicy(tuple(roots), exclude=exclude, include=include)


def _run_diff(args: argparse.Namespace) -> None:
    """Execute the diff subcommand."""
    from trailmark.analysis.diff import format_diff

    before_engine = _load_diff_side(
        args.before,
        args.language,
        args.repo,
        allow_empty=args.allow_empty,
        strict=args.strict,
        include=tuple(args.include),
        exclude=tuple(args.exclude),
        parsers=_parser_selection(args),
    )
    after_engine = _load_diff_side(
        args.after,
        args.language,
        args.repo,
        allow_empty=args.allow_empty,
        strict=args.strict,
        include=tuple(args.include),
        exclude=tuple(args.exclude),
        parsers=_parser_selection(args),
    )
    if args.preanalysis:
        for engine in (before_engine, after_engine):
            engine.preanalysis()
    diff = after_engine.diff_against(before_engine)

    if args.json:
        print(json.dumps(diff, indent=2))
        return
    print(format_diff(diff))


def _load_diff_side(
    side: str,
    language: str,
    repo: str,
    *,
    allow_empty: bool = False,
    strict: bool = False,
    include: tuple[str, ...] = (),
    exclude: tuple[str, ...] = (),
    parsers: ParserSelection | None = None,
) -> QueryEngine:
    """Read a historical snapshot, source directory, or git revision."""
    from trailmark.analysis.diff import git_worktree

    def directory(path: Path) -> QueryEngine:
        return QueryEngine.from_directory(
            str(path),
            language=language,
            parsers=parsers,
            allow_empty=allow_empty,
            strict=strict,
            source_policy=_source_policy(str(path), include=include, exclude=exclude),
        )

    candidate = Path(side)
    if candidate.is_file():
        return _read_snapshot(candidate)
    if candidate.exists() or candidate.is_absolute() or side.endswith("/"):
        return directory(candidate)
    with git_worktree(Path(repo).resolve(), side) as worktree:
        return directory(worktree)


def _read_snapshot(path: Path) -> QueryEngine:
    """Load stored analysis without reading or reparsing historical source files."""
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except RecursionError as error:
        raise ValueError("Analysis snapshot JSON exceeds the decoder nesting limit") from error
    if isinstance(snapshot, dict):
        _check_snapshot_version(snapshot)
    return QueryEngine.from_snapshot(snapshot, verify_sources=False)


def _check_snapshot_version(snapshot: dict[str, object]) -> None:
    """Explain version mismatches before validating the version-specific schema."""
    version = snapshot.get("trailmark_version")
    if not isinstance(version, str) or version == __version__:
        return
    guidance = "rebuild it with this version"
    provenance = snapshot.get("provenance")
    if isinstance(provenance, dict) and isinstance(provenance.get("source_revision"), str):
        revision = provenance["source_revision"]
        guidance = f"rebuild it, or diff its source revision {revision} as a git ref"
    raise ValueError(f"snapshot was produced by Trailmark {version}, not {__version__}; {guidance}")


def _run_version(_args: argparse.Namespace) -> None:
    """Print the installed package version."""
    print(_VERSION_STRING)


_COMMANDS: dict[str, Callable[[argparse.Namespace], None]] = {
    "version": _run_version,
    "analyze": _run_analyze,
    "diff": _run_diff,
    "entrypoints": _run_entrypoints,
    "augment": _run_augment,
    "diagram": _run_diagram,
    "binary": _run_binary,
    "constraints": _run_constraints,
}
