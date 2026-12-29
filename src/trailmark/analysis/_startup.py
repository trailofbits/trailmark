"""Recognize program startup conventions on declarations and script bodies."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

import rustworkx as rx

from trailmark._paths import lower_suffix
from trailmark.analysis._dart_startup import dart_main
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._java_startup import java_mains
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph, source_manifests
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin

# These frontends have specific declaration roles. A field, private helper or
# policy named "main" does not become a CLI just because of its spelling.
_NO_CLI = frozenset(
    {
        ".proto",
        ".thrift",
        ".graphql",
        ".gql",
        ".graphqls",
        ".sql",
        ".rego",
        ".sol",
        ".ak",
        ".move",
        ".tact",
        ".masm",
        ".erl",
        ".fc",
        ".func",
    }
)

_INTERPRETERS = {
    ".bash": {"bash"},
    ".sh": {"sh", "bash", "dash", "ksh", "zsh"},
    ".jl": {"julia"},
    ".lua": {"lua", "lua5.1", "lua5.2", "lua5.3", "lua5.4", "luajit"},
    ".pl": {"perl"},
    ".ps1": {"pwsh", "powershell"},
    ".r": {"Rscript"},
    ".php": {"php"},
}


def is_script_entry(unit: CodeUnit, extension: str) -> bool:
    """Recognize an interpreter directive on the outer file body only."""
    if extension not in _INTERPRETERS or not unit.id.endswith(":" + unit.name):
        return False
    if unit.name != ("<chunk>" if extension == ".lua" else "<script>"):
        return False
    if extension == ".ps1" and unit.parameters:
        return True
    try:
        with Path(unit.location.file_path).open("rb") as source:
            line = source.readline(512)
    except OSError:
        return False
    if not line.startswith(b"#!"):
        return False
    words = line[2:].decode("utf-8", errors="replace").split()
    if not words:
        return False
    command = Path(words[0]).name
    if command == "env":
        args = words[1:]
        if args and args[0] == "-S":
            args = args[1:]
        if not args:
            return False
        command = Path(args[0]).name
    return command in _INTERPRETERS[extension]


def _csharp_programs(graph: CodeGraph, files: set[str]) -> dict[str, Path]:
    """Group by the nearest unique project, or by directory for loose sources."""
    roots = {Path(graph.root_path).absolute()}
    for manifest in source_manifests(graph):
        selected = manifest.get("roots")
        if isinstance(selected, list):
            roots.update(Path(r["path"]).absolute() for r in selected if isinstance(r, dict))
    programs = {}
    projects: dict[Path, list[Path]] = {}
    for file in files:
        path = Path(file).absolute()
        programs[file] = path.parent
        root = next((p for p in path.parents if p in roots), None)
        if root is None:
            continue
        for directory in path.parents:
            if directory not in projects:
                projects[directory] = [
                    p for p in directory.glob("*.csproj", case_sensitive=False) if p.is_file()
                ]
            if matches := projects[directory]:
                # Multiple projects in one directory can select disjoint files.
                programs[file] = matches[0] if len(matches) == 1 else path
                break
            if directory == root:
                break
    return programs


def _dafny_mains(graph: CodeGraph) -> set[str]:
    """Select before validating. An invalid explicit method still blocks the default."""
    files: dict[str, list[CodeUnit]] = defaultdict(list)
    modules: dict[str, str] = {}
    for unit in graph.nodes.values():
        if lower_suffix(unit.location.file_path) != ".dfy":
            continue
        # Unresolved includes use a proxy located at the include site. Treating
        # that location as a file can hide a root or join independent programs.
        if unit.kind == NodeKind.MODULE and unit.origin == NodeOrigin.SOURCE:
            modules[unit.id] = unit.location.file_path
            continue
        attrs = dict(unit.attributes)
        if attrs.get("declaration_role") == "method" and attrs.get(
            "dafny_main", unit.name == "Main"
        ):
            files[unit.location.file_path].append(unit)

    includes: rx.PyDiGraph[str, None] = rx.PyDiGraph()
    paths = {path: includes.add_node(path) for path in files.keys() | modules.values()}
    for edge in graph.edges:
        if edge.kind != EdgeKind.IMPORTS or not dict(edge.attributes).get("import_path"):
            continue
        source = modules.get(edge.source_id)
        target = modules.get(edge.target_id)
        if source is not None and target is not None:
            includes.add_edge(paths[source], paths[target], None)

    # Mutual includes are legal. Starting from any member of a cycle reaches
    # the same files. Each group contributes its methods once per root,
    # even when several include paths reach it.
    groups = rx.digraph_condensation(includes)
    selected: set[str] = set()
    for root in groups.node_indices():
        if groups.in_degree(root):
            continue
        methods = []
        for group in {root, *rx.descendants(groups, root)}:
            for path in groups[group]:
                methods.extend(files.get(path, ()))
        winners = [m for m in methods if dict(m.attributes).get("dafny_main")] or methods
        if len(winners) == 1:
            selected.add(winners[0].id)
    return selected


def selected_mains(graph: CodeGraph, declarations: DeclarationCache) -> list[CodeUnit]:
    """Apply startup precedence after checking individual declarations."""
    candidates = [unit for unit in graph.nodes.values() if is_main(unit, declarations)]
    if any(lower_suffix(u.location.file_path) == ".dfy" for u in candidates):
        dafny = _dafny_mains(graph)
        candidates = [
            u for u in candidates if lower_suffix(u.location.file_path) != ".dfy" or u.id in dafny
        ]
    java = [u for u in candidates if lower_suffix(u.location.file_path) == ".java"]
    if java:
        selected = java_mains(graph, declarations, java)
        candidates = [
            u
            for u in candidates
            if lower_suffix(u.location.file_path) != ".java" or u.id in selected
        ]
    kotlin = [u for u in candidates if lower_suffix(u.location.file_path) in {".kt", ".kts"}]
    if kotlin:
        from trailmark.analysis._kotlin_startup import kotlin_mains

        selected = kotlin_mains(declarations, kotlin)
        candidates = [
            u
            for u in candidates
            if lower_suffix(u.location.file_path) not in {".kt", ".kts"} or u.id in selected
        ]
    top_level = {u.location.file_path for u in candidates if u.name == "<top-level>"}
    if top_level:
        programs = _csharp_programs(
            graph,
            {
                u.location.file_path
                for u in candidates
                if lower_suffix(u.location.file_path) == ".cs"
            },
        )
        implicit = {programs[file] for file in top_level}
        candidates = [
            u
            for u in candidates
            if u.name == "<top-level>" or programs.get(u.location.file_path) not in implicit
        ]
    return candidates


def is_main(unit: CodeUnit, declarations: DeclarationCache) -> bool:
    """Apply language startup rules before the generic lowercase main fallback."""
    if unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD}:
        return False
    attributes = dict(unit.attributes)
    if attributes.get("executable") is False or attributes.get("assumed"):
        return False
    extension = lower_suffix(unit.location.file_path)
    if extension in _NO_CLI:
        return False
    if extension == ".vb":
        return attributes.get("vb_main") is True
    if extension == ".cs":
        return attributes.get("csharp_main") is True
    if extension == ".dfy":
        return (
            attributes.get("declaration_role") == "method"
            and not attributes.get("dafny_invalid_main")
            and bool(attributes.get("dafny_main", unit.name == "Main"))
        )
    if extension == ".lean":
        return (
            attributes.get("lean_qualified_name") == "main"
            and attributes.get("lean_declaration") in {"def", "opaque", "abbrev"}
            and not attributes.get("lean_private")
        )
    if extension in {".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}:
        # Namespace functions have qualified IDs. Alternative definitions
        # under preprocessor guards also carry a source-position suffix.
        local_id = unit.id.rpartition(":")[2].partition("@")[0]
        if local_id != unit.name:
            return False
    if extension in {".c", ".cc", ".cpp", ".cxx", ".m", ".mm"}:
        if unit.kind != NodeKind.FUNCTION:
            return False
        if unit.name not in {"WinMain", "wWinMain"}:
            return unit.name in {"main", "wmain"}
        if extension == ".c":
            from trailmark.parsers.c.parser import fixed_parameter_count as c_parameter_count

            node = declarations.declaration(unit)
            if node is not None:
                return c_parameter_count(node, len(unit.parameters)) == 4
        if extension in {".cc", ".cpp", ".cxx"}:
            from trailmark.parsers.cpp.parser import fixed_parameter_count

            node = declarations.declaration(unit)
            if node is not None:
                return fixed_parameter_count(node) == 4
        return len(unit.parameters) == 4
    if extension in {".ps1", ".psm1"}:
        return unit.kind == NodeKind.FUNCTION and unit.name.casefold() == "main"
    if unit.name != "main":
        return False
    if extension == ".jl":
        return attributes.get("julia_main") is True
    if extension in {".fst", ".fsti"}:
        return not attributes.get("signature") and extension == ".fst"
    if extension in {".mlw", ".why"}:
        return attributes.get("declaration_role") in {"let", "recursive_binding"}
    if extension == ".go":
        return (
            unit.kind == NodeKind.FUNCTION
            and attributes.get("go_package") == "main"
            and not unit.parameters
            and unit.return_type is None
        )
    if extension == ".zig":
        return unit.kind == NodeKind.FUNCTION and bool(attributes.get("zig_public"))
    if extension == ".rs":
        node = declarations.declaration(unit)
        return unit.kind == NodeKind.FUNCTION and (
            node is None or node.parent == declarations.syntax_root(unit.location.file_path)
        )
    if extension == ".dart":
        return (
            unit.kind == NodeKind.FUNCTION
            and unit.id.endswith(":main")
            and dart_main(declarations.declaration(unit))
        )
    if extension == ".hs":
        return unit.kind == NodeKind.FUNCTION and unit.id.endswith(":main")
    return True
