"""Discover language-level exposure evidence without inventing execution edges."""

from __future__ import annotations

import re
from pathlib import Path
from typing import cast

from trailmark._paths import lower_suffix
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph, source_manifests
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin, SourceLocation

_DECLARATIVE_EXTENSIONS = {
    ".graphql",
    ".gql",
    ".graphqls",
    ".json",
    ".yaml",
    ".yml",
    ".xml",
    ".toml",
}
_QUALIFIED = re.compile(r"[\\]?[A-Za-z_$][\w$]*(?:(?:\.|::?|\\)[A-Za-z_$][\w$]*)+\Z")


def record_native_initializers(graph: CodeGraph, unit: CodeUnit) -> None:
    """Bind the marker to the selected implementation after root and overload renaming."""
    if unit.origin != NodeOrigin.SOURCE:
        return
    for marker in graph._parse_state.native_initializers.get(unit.location, ()):
        if unit.name != marker.name:
            continue
        objc = marker.language == "objc"
        if objc:
            attrs = dict(unit.attributes)
            if (
                unit.kind != NodeKind.METHOD
                or not unit.id.endswith(".+load")
                or not attrs.get("objc_method_definition")
                or attrs.get("objc_definition_count") != 1
            ):
                continue
        elif unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD}:
            continue
        conditional = marker.conditional or dict(unit.attributes).get("conditional_source")
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                unit.id,
                "language" if objc else "declaration",
                "objc.load" if objc else f"{marker.language}.constructor",
                marker.location,
                symbol="+load" if objc else unit.name,
                details=tuple(
                    (key, value)
                    for key, value in (
                        ("attribute", marker.attribute),
                        ("category", marker.category),
                    )
                    if value is not None
                ),
                unresolved=("runtime_activation",)
                + (("build_configuration",) if conditional else ()),
            )
        )


def _lua_chunks(graph: CodeGraph) -> None:
    """A relative dofile path depends on the process working directory."""
    loads = graph._parse_state.lua_loads
    if not loads:
        return
    chunks = {
        unit.location.file_path: unit.id
        for unit in graph.nodes.values()
        if unit.name == "<chunk>" and unit.kind == NodeKind.FUNCTION
    }
    for edge in graph.edges:
        if edge.kind != EdgeKind.CALLS or not edge.location or edge.location not in loads:
            continue
        raw, path = loads[edge.location]
        target = chunks.get(path) if path else None
        graph.add_entrypoint_evidence(
            EntrypointEvidence(
                target,
                "reference",
                "lua.dofile",
                edge.location,
                source_id=edge.source_id,
                symbol=raw,
                details=(("path_base", "source_root"),),
                binding="resolved" if target else "unresolved",
                unresolved=("working_directory", "builtin_binding", "runtime_activation")
                + (() if target else ("target_not_in_selected_sources",)),
            )
        )


def discover_entrypoint_candidates(graph: CodeGraph) -> None:
    """Collect references and file bodies; candidates do not become entrypoint tags."""
    from trailmark.analysis._callable_references import discover_callable_references
    from trailmark.analysis._contract_hooks import record_contract_hooks
    from trailmark.analysis._pyramid_includes import discover_pyramid_includes
    from trailmark.analysis._reference_literals import scan_reference_literals

    for unit in graph.nodes.values():
        if graph._parse_state.native_initializers:
            record_native_initializers(graph, unit)
        if unit.name in {"<script>", "<template>", "<chunk>"} and unit.kind == NodeKind.FUNCTION:
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    unit.id,
                    "language",
                    "executable_file_body",
                    unit.location,
                    unresolved=("invocation_context",),
                )
            )
    _lua_chunks(graph)
    discover_callable_references(graph)
    discover_pyramid_includes(graph)
    record_contract_hooks(graph)
    index = _ReferenceIndex(graph)
    # Hashing every edge is needed only once a declarative literal resolves.
    edges: set[CodeEdge] | None = None
    owners: dict[str, list[CodeUnit]] | None = None
    for path in _declarative_files(graph):
        scan = scan_reference_literals(path)
        if scan.issues:
            graph.add_entrypoint_evidence(
                EntrypointEvidence(
                    None,
                    "reference",
                    "declarative_scan",
                    SourceLocation(path, 1, 1),
                    binding="unresolved",
                    unresolved=scan.issues,
                )
            )
        for literal in scan.literals:
            match = index.resolve(literal.value, literal.location)
            if match is None:
                continue
            targets, exact = match
            uncertainty = ("consumer_semantics", "invocation_context")
            if not targets:
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        None,
                        "reference",
                        "declarative_reference",
                        literal.location,
                        symbol=literal.value,
                        binding="unresolved",
                        unresolved=("target_not_in_selected_sources", *uncertainty),
                    )
                )
                continue
            if owners is None:
                owners = {}
                for unit in graph.nodes.values():
                    owners.setdefault(unit.location.file_path, []).append(unit)
            owner = _literal_owner(graph, literal.location, owners)
            for target in targets:
                ambiguous = len(targets) > 1 or not exact
                graph.add_entrypoint_evidence(
                    EntrypointEvidence(
                        target,
                        "reference",
                        "declarative_reference",
                        literal.location,
                        source_id=owner,
                        symbol=literal.value,
                        binding="ambiguous" if ambiguous else "resolved",
                        unresolved=(("target_selection",) if ambiguous else ()) + uncertainty,
                    )
                )
                edge = CodeEdge(
                    owner,
                    target,
                    EdgeKind.REFERENCES,
                    EdgeConfidence.UNCERTAIN if ambiguous else EdgeConfidence.INFERRED,
                    location=literal.location,
                    attributes=(
                        ("reference_context", "declarative_value"),
                        ("symbol", literal.value),
                    ),
                )
                if edges is None:
                    edges = set(graph.edges)
                if edge not in edges:
                    edges.add(edge)
                    graph.edges.append(edge)


def _declarative_files(graph: CodeGraph) -> list[str]:
    files = {
        node.location.file_path
        for node in graph.nodes.values()
        if lower_suffix(node.location.file_path) in _DECLARATIVE_EXTENSIONS
    }
    for file in [
        file
        for manifest in source_manifests(graph)
        for file in cast(list[dict[str, str]], manifest.get("files", []))
    ]:
        if (
            file["status"] == "unparsed"
            and file["unit"] == "file"
            and lower_suffix(file["path"]) in _DECLARATIVE_EXTENSIONS
        ):
            files.add(file["path"])
    return sorted(files)


def _normalized(symbol: str) -> str:
    return re.sub(r"::?|\\", ".", symbol).strip(".")


class _ReferenceIndex:
    """Exact qualified names and file suffixes; never join terminal names."""

    def __init__(self, graph: CodeGraph) -> None:
        from trailmark.parse import _LANGUAGE_EXTENSIONS

        self.extensions = {ext for exts in _LANGUAGE_EXTENSIONS.values() for ext in exts}
        # Synthetic data nodes may be added during resolution. Index only the
        # nodes present at the start, and only for literal kinds encountered.
        self.units = tuple(graph.nodes.values())
        self.symbols: dict[str, set[str]] | None = None
        self.files: dict[str, dict[str, set[str]]] | None = None
        self.canonical_files: dict[Path, set[str]] = {}
        self.prefixes = tuple(
            str(root["name"]) + "::"
            for manifest in source_manifests(graph)
            for root in cast(list[dict[str, object]], manifest.get("roots", []))
        )

    def _index_symbols(self) -> dict[str, set[str]]:
        by_name: dict[str, set[str]] = {}
        for unit in self.units:
            if unit.kind in {NodeKind.PROXY, NodeKind.MODULE}:
                continue
            identifier = unit.id
            for prefix in self.prefixes:
                if identifier.startswith(prefix):
                    identifier = identifier[len(prefix) :]
                    break
            module, _, symbol = identifier.partition(":")
            for name in (module + "." + symbol, symbol):
                normalized = _normalized(name)
                if "." in normalized:
                    by_name.setdefault(normalized, set()).add(unit.id)
        return by_name

    def _index_files(self) -> dict[str, dict[str, set[str]]]:
        files: dict[str, dict[str, set[str]]] = {}
        for unit in self.units:
            if unit.kind == NodeKind.MODULE:
                path = Path(unit.location.file_path)
                files.setdefault(path.name, {}).setdefault(path.as_posix(), set()).add(unit.id)
                self.canonical_files.setdefault(path.resolve(), set()).add(unit.id)
        return files

    def resolve(self, value: str, location: SourceLocation) -> tuple[list[str], bool] | None:
        """Return possible targets and whether their qualifier/base is exact."""
        normalized_path = value.replace("\\", "/").rsplit("::", 1)[-1]
        if lower_suffix(normalized_path) in self.extensions:
            if "://" in value or any(char in value for char in "*?["):
                return None
            anchored = Path(normalized_path)
            if not anchored.is_absolute():
                anchored = Path(location.file_path).parent / anchored
            if self.files is None:
                self.files = self._index_files()
            direct = self.canonical_files.get(anchored.resolve(), set())
            if "::" not in value and (direct or normalized_path.startswith(("/", "./", "../"))):
                return sorted(direct), True
            suffix = normalized_path.removeprefix("./").lstrip("/")
            return sorted(
                {
                    node
                    for path, nodes in self.files.get(Path(normalized_path).name, {}).items()
                    if path == normalized_path or path.endswith("/" + suffix)
                    for node in nodes
                }
            ), False
        if _QUALIFIED.fullmatch(value):
            if self.symbols is None:
                self.symbols = self._index_symbols()
            return sorted(self.symbols.get(_normalized(value), set())), True
        return None


def _literal_owner(
    graph: CodeGraph, location: SourceLocation, owners: dict[str, list[CodeUnit]]
) -> str:
    candidates = [
        unit for unit in owners.get(location.file_path, []) if _encloses(unit.location, location)
    ]
    if candidates:
        return min(
            candidates,
            key=lambda unit: (
                unit.location.end_line - unit.location.start_line,
                (unit.location.end_col or 0) - (unit.location.start_col or 0),
                unit.id,
            ),
        ).id
    # Data-only files get an explicit provenance node, never an executable body.
    identifier = _data_source_id(graph, location.file_path)
    if identifier not in graph.nodes:
        try:
            end_line = max(
                location.end_line, len(Path(location.file_path).read_bytes().splitlines())
            )
        except OSError:
            end_line = location.end_line
        graph.nodes[identifier] = CodeUnit(
            identifier,
            Path(location.file_path).name,
            NodeKind.MODULE,
            SourceLocation(location.file_path, 1, end_line),
            origin=NodeOrigin.SYNTHETIC,
            attributes=(("analysis_role", "declarative_source"),),
        )
        owners.setdefault(location.file_path, []).append(graph.nodes[identifier])
    return identifier


def _data_source_id(graph: CodeGraph, path: str) -> str:
    file = Path(path)
    for manifest in source_manifests(graph):
        files = cast(list[dict[str, str]], manifest.get("files", []))
        selected = next((item["root"] for item in files if item["path"] == path), None)
        roots = cast(list[dict[str, object]], manifest.get("roots", []))
        for root in roots:
            if root["name"] == selected:
                prefix = f"{selected}::" if len(roots) > 1 else ""
                return prefix + "@source:" + file.relative_to(str(root["path"])).as_posix()
    root_path = Path(graph.root_path)
    root = root_path if root_path.is_dir() else root_path.parent
    relative = file.relative_to(root).as_posix() if file.is_relative_to(root) else file.name
    return "@source:" + relative


def _encloses(outer: SourceLocation, inner: SourceLocation) -> bool:
    return (outer.start_line, outer.start_col or 0) <= (
        inner.start_line,
        inner.start_col or 0,
    ) and (outer.end_line, outer.end_col if outer.end_col is not None else float("inf")) >= (
        inner.end_line,
        inner.end_col or 0,
    )
