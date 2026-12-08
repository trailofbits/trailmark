"""Public parse-only API for building raw Trailmark code graphs."""

from __future__ import annotations

import importlib
import os
from dataclasses import replace
from pathlib import Path
from typing import cast

from trailmark._progress import report_progress
from trailmark.analysis.links import apply_repository_links
from trailmark.analysis.proxies import ensure_proxy_nodes, materialize_type_use_edges
from trailmark.models.constraints import CallSite
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._common import (
    directory_sources,
    link_cross_file_calls,
    link_type_relationships,
    module_id_from_path,
    walk_source_files,
)
from trailmark.parsers.base import LanguageParser
from trailmark.plugins import (
    ParseRequest,
    ParserSelection,
    ParserSource,
    _parse_plugin,
    _selected_parser,
    _validate_selection,
)
from trailmark.source_policy import SourcePolicy, SourceRoot

_PARSER_MAP: dict[str, tuple[str, str]] = {
    "python": ("trailmark.parsers.python", "PythonParser"),
    "r": ("trailmark.parsers.r", "RParser"),
    "javascript": ("trailmark.parsers.javascript", "JavaScriptParser"),
    "typescript": ("trailmark.parsers.typescript", "TypeScriptParser"),
    "php": ("trailmark.parsers.php", "PHPParser"),
    "perl": ("trailmark.parsers.perl", "PerlParser"),
    "ruby": ("trailmark.parsers.ruby", "RubyParser"),
    "lua": ("trailmark.parsers.lua", "LuaParser"),
    "c": ("trailmark.parsers.c", "CParser"),
    "bash": ("trailmark.parsers.bash", "BashParser"),
    "cpp": ("trailmark.parsers.cpp", "CppParser"),
    "c_sharp": ("trailmark.parsers.csharp", "CSharpParser"),
    "powershell": ("trailmark.parsers.powershell", "PowerShellParser"),
    "java": ("trailmark.parsers.java", "JavaParser"),
    "vb": ("trailmark.parsers.vb", "VisualBasicParser"),
    "go": ("trailmark.parsers.go", "GoParser"),
    "rust": ("trailmark.parsers.rust", "RustParser"),
    "zig": ("trailmark.parsers.zig", "ZigParser"),
    "solidity": ("trailmark.parsers.solidity", "SolidityParser"),
    "aiken": ("trailmark.parsers.aiken", "AikenParser"),
    "cairo": ("trailmark.parsers.cairo", "CairoParser"),
    "circom": ("trailmark.parsers.circom", "CircomParser"),
    "haskell": ("trailmark.parsers.haskell", "HaskellParser"),
    "lean": ("trailmark.parsers.lean", "LeanParser"),
    "julia": ("trailmark.parsers.julia", "JuliaParser"),
    "erlang": ("trailmark.parsers.erlang", "ErlangParser"),
    "masm": ("trailmark.parsers.masm", "MasmParser"),
    "swift": ("trailmark.parsers.swift", "SwiftParser"),
    "objc": ("trailmark.parsers.objc", "ObjCParser"),
    "kotlin": ("trailmark.parsers.kotlin", "KotlinParser"),
    "dart": ("trailmark.parsers.dart", "DartParser"),
    "move": ("trailmark.parsers.move", "MoveParser"),
    "tact": ("trailmark.parsers.tact", "TactParser"),
    "func": ("trailmark.parsers.func", "FuncParser"),
    "sway": ("trailmark.parsers.sway", "SwayParser"),
    "rego": ("trailmark.parsers.rego", "RegoParser"),
    "proto": ("trailmark.parsers.proto", "ProtoParser"),
    "thrift": ("trailmark.parsers.thrift", "ThriftParser"),
    "graphql": ("trailmark.parsers.graphql", "GraphQLParser"),
    "sql": ("trailmark.parsers.sql", "SQLParser"),
    "dafny": ("trailmark.parsers.dafny", "DafnyParser"),
    "fstar": ("trailmark.parsers.fstar", "FStarParser"),
    "rocq": ("trailmark.parsers.rocq", "RocqParser"),
    "whyml": ("trailmark.parsers.whyml", "WhyMLParser"),
    "tlaplus": ("trailmark.parsers.tlaplus", "TLAPlusParser"),
    "tamarin": ("trailmark.parsers.tamarin", "TamarinParser"),
    "proverif": ("trailmark.parsers.proverif", "ProVerifParser"),
    "ansible": ("trailmark.parsers.ansible", "AnsibleParser"),
}

# Auto-detection uses unambiguous extensions. Explicit C/Objective-C parsers
# also accept .h; polyglot parsing assigns each shared header one owner.
_LANGUAGE_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "python": (".py",),
    "r": (".r",),
    "javascript": (".js", ".jsx", ".mjs", ".cjs"),
    "typescript": (".ts", ".tsx"),
    "php": (".php", ".phtml"),
    "perl": (".pl", ".pm"),
    "ruby": (".rb",),
    "lua": (".lua",),
    "c": (".c",),
    "bash": (".sh", ".bash"),
    "cpp": (".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx"),
    "c_sharp": (".cs",),
    "powershell": (".ps1", ".psm1"),
    "java": (".java",),
    "vb": (".vb",),
    "go": (".go",),
    "rust": (".rs",),
    "zig": (".zig",),
    "solidity": (".sol",),
    "aiken": (".ak",),
    "cairo": (".cairo",),
    "circom": (".circom",),
    "haskell": (".hs",),
    "lean": (".lean",),
    "julia": (".jl",),
    "erlang": (".erl",),
    "masm": (".masm",),
    "swift": (".swift",),
    # `.h` files can be C, ObjC, or C++; auto-detect only fires on .m/.mm.
    # The parser itself still walks .h when invoked with language="objc".
    "objc": (".m", ".mm"),
    "kotlin": (".kt", ".kts"),
    "dart": (".dart",),
    "move": (".move",),
    "tact": (".tact",),
    "func": (".fc", ".func"),
    "sway": (".sw",),
    "rego": (".rego",),
    "proto": (".proto",),
    "thrift": (".thrift",),
    "graphql": (".graphql", ".gql", ".graphqls"),
    "sql": (".sql",),
    "dafny": (".dfy",),
    "fstar": (".fst", ".fsti"),
    "rocq": (".v",),
    "whyml": (".mlw", ".why"),
    "tlaplus": (".tla",),
    "tamarin": (".spthy",),
    "proverif": (".pv", ".pvl"),
    "ansible": (".yml", ".yaml", ".j2"),
}

_SUPPORTED_LANGUAGES = tuple(_PARSER_MAP.keys())


def supported_languages() -> tuple[str, ...]:
    """Return the supported Trailmark parser language names."""
    return _SUPPORTED_LANGUAGES


def parse_file(
    path: str,
    language: str | None = None,
    *,
    strict: bool = False,
    parsers: ParserSelection | None = None,
) -> CodeGraph:
    """Parse a single file into a raw ``CodeGraph``.

    Args:
        path: Source file to parse.
        language: Optional explicit parser language. If omitted, language is
            inferred from the file extension.
        strict: Reject parse or unsupported-syntax diagnostics.
        parsers: Explicit language-to-backend selections; defaults to built-in parsers.

    Raises:
        ValueError: If the language is unsupported, cannot be inferred, or
            strict mode finds parse diagnostics.
    """
    _validate_selection(parsers, _SUPPORTED_LANGUAGES)
    file_path = Path(path)
    resolved_language = _resolve_file_language(file_path, language)
    config = _selected_parser(parsers, resolved_language)
    if config.backend == "builtin":
        graph = _get_parser(resolved_language).parse_file(str(file_path))
    else:
        source = ParserSource(str(file_path.absolute()), module_id_from_path(str(file_path)))
        request = ParseRequest(
            resolved_language, str(file_path.absolute().parent), (source,), single_file=True
        )
        graph = _parse_plugin(config, request)
    graph.source_file_counts = {resolved_language: 1}
    link_type_relationships(graph)
    _check_diagnostics(graph, strict=strict)
    return ensure_proxy_nodes(graph)


def parse_directory(
    path: str,
    language: str = "python",
    *,
    allow_empty: bool = False,
    strict: bool = False,
    source_policy: SourcePolicy | None = None,
    parsers: ParserSelection | None = None,
) -> CodeGraph:
    """Parse a directory into a raw ``CodeGraph``.

    ``language`` accepts a specific language name (e.g. ``"python"``),
    ``"auto"`` to detect and merge all supported languages found under the
    directory, or a comma-separated list like ``"python,rust"``.

    Raises ``ValueError`` for a missing/non-directory root or zero inspected
    source files. ``allow_empty=True`` permits the latter. Coverage is recorded
    in ``CodeGraph.source_file_counts``, including declaration-free files.
    ``strict=True`` raises ``ValueError`` when any file has parse or
    unsupported-syntax diagnostics.
    ``parsers`` selects optional backends per language; see ``trailmark.plugins``.
    """
    _validate_selection(parsers, _SUPPORTED_LANGUAGES)
    if source_policy is not None:
        return parse_roots(
            source_policy, language, allow_empty=allow_empty, strict=strict, parsers=parsers
        )
    root = Path(path)
    if not root.is_dir():
        msg = f"Not a directory: {path}"
        raise ValueError(msg)
    report_progress(f"Discovering source files: {path}")
    manifest = SourcePolicy((SourceRoot(path, "root"),)).discover()
    files = cast(list[dict[str, str]], manifest["files"])
    selected = [f["path"] for f in files if f["status"] == "inspected" and f["unit"] == "file"]
    report_progress("Selecting source languages")
    languages = _resolve_directory_languages(
        path, language, allow_empty=allow_empty, selected_files=selected
    )
    graph = _parse_and_merge(os.path.abspath(root), languages, selected, parsers=parsers)
    _finish_source_manifest(manifest, languages)
    graph.source_policy = manifest
    if not allow_empty and not sum(graph.source_file_counts.values()):
        msg = (
            f"No source files inspected under {path} for languages: {', '.join(languages)}. "
            "Choose the source language (or 'auto'), or set allow_empty=True "
            "(--allow-empty in the CLI) for an intentional empty input."
        )
        raise ValueError(msg)
    _check_diagnostics(graph, strict=strict)
    return graph


def _check_diagnostics(graph: CodeGraph, *, strict: bool) -> None:
    if strict and graph.parse_diagnostics:
        first = graph.parse_diagnostics[0]
        raise ValueError(
            f"Incomplete source analysis: {len(graph.parse_diagnostics)} diagnostic(s); "
            f"{first.location.file_path}:{first.location.start_line}: {first.message}"
        )


def detect_languages(path: str) -> list[str]:
    """Return detected languages in registry order.

    Detection walks the directory once, classifies each file by extension,
    and returns the languages that have at least one match. Order is the
    order languages are registered in ``_LANGUAGE_EXTENSIONS``, so repeated
    detection uses a deterministic order rather than sorting alphabetically.
    """
    root = Path(path)
    if not root.is_dir():
        return []
    manifest = SourcePolicy((SourceRoot(path, "root"),)).discover()
    return _languages_for_paths(
        [
            file["path"]
            for file in cast(list[dict[str, str]], manifest["files"])
            if file["status"] == "inspected" and file["unit"] == "file"
        ]
    )


def _languages_for_paths(paths: list[str]) -> list[str]:
    ext_to_language: dict[str, str] = {}
    for lang, exts in _LANGUAGE_EXTENSIONS.items():
        for ext in exts:
            # .v also denotes Verilog; select Rocq explicitly.
            if ext != ".v":
                ext_to_language.setdefault(ext, lang)

    found: set[str] = set()
    for path in paths:
        ext = _file_extension(path)
        if ext in ext_to_language and (
            ext_to_language[ext] != "ansible" or _is_ansible_source(path)
        ):
            found.add(ext_to_language[ext])

    return [lang for lang in _LANGUAGE_EXTENSIONS if lang in found]


def _get_parser(language: str) -> LanguageParser:
    """Lazily import and instantiate a parser for the given language."""
    entry = _PARSER_MAP.get(language)
    if entry is None:
        msg = f"Unsupported language: {language}"
        raise ValueError(msg)
    module = importlib.import_module(entry[0])
    cls = getattr(module, entry[1])
    return cls()


def _resolve_file_language(path: Path, language: str | None) -> str:
    """Resolve a single-file parse request to one concrete language."""
    if language is None or language == "auto":
        detected = _detect_file_language(path)
        if detected is None:
            msg = f"Could not infer supported language from file extension: {path}"
            raise ValueError(msg)
        return detected
    if "," in language:
        msg = f"Single-file parse requires one language, got: {language}"
        raise ValueError(msg)
    if language not in _PARSER_MAP:
        msg = f"Unsupported language: {language}"
        raise ValueError(msg)
    return language


def _resolve_directory_languages(
    path: str, spec: str, *, allow_empty: bool = False, selected_files: list[str] | None = None
) -> list[str]:
    """Expand a directory ``language`` argument into concrete languages."""
    if spec == "auto":
        detected = (
            detect_languages(path)
            if selected_files is None
            else _languages_for_paths(selected_files)
        )
        if not detected and not allow_empty:
            msg = f"No supported languages detected under {path}"
            raise ValueError(msg)
        return detected
    names = list(dict.fromkeys(name.strip() for name in spec.split(",") if name.strip()))
    if not names:
        msg = "At least one language must be specified"
        raise ValueError(msg)
    for name in names:
        if name not in _PARSER_MAP:
            msg = f"Unsupported language: {name}"
            raise ValueError(msg)
    return names


def _parse_and_merge(
    path: str,
    languages: list[str],
    selected_files: list[str] | None = None,
    *,
    parsers: ParserSelection | None = None,
) -> CodeGraph:
    """Assign files once and plan collision-safe module IDs before parsing."""
    extensions = {
        lang: _LANGUAGE_EXTENSIONS[lang] + ((".h",) if lang in {"c", "cpp", "objc"} else ())
        for lang in languages
    }
    all_extensions = tuple({ext for values in extensions.values() for ext in values})
    owners: dict[str, str] = {}
    paths = walk_source_files(path, all_extensions) if selected_files is None else selected_files
    for file_path in paths:
        suffix = _file_extension(file_path)
        candidates = [
            lang
            for lang in languages
            if suffix in extensions[lang] and (lang != "ansible" or _is_ansible_source(file_path))
        ]
        if not candidates:
            continue
        # Headers are inspected once. Keep Objective-C's existing precedence;
        # otherwise select C++ when it is among the requested/detected frontends.
        owner = (
            next(lang for lang in ("objc", "cpp", "c") if lang in candidates)
            if suffix == ".h"
            else candidates[0]
        )
        owners[file_path] = "csharp" if owner == "c_sharp" else owner
    with directory_sources(path, owners, defer_proxies=True):
        sources = {
            lang: tuple(
                ParserSource(file_path, module_id_from_path(file_path))
                for file_path, owner in owners.items()
                if owner == ("csharp" if lang == "c_sharp" else lang)
            )
            for lang in languages
            if _selected_parser(parsers, lang).backend != "builtin"
        }
        return _merge_language_graphs(path, languages, parsers=parsers, sources=sources)


def parse_roots(
    policy: SourcePolicy,
    language: str = "auto",
    *,
    allow_empty: bool = False,
    strict: bool = False,
    parsers: ParserSelection | None = None,
) -> CodeGraph:
    """Parse explicit roots once, with optional per-language ``parsers`` selections."""
    _validate_selection(parsers, _SUPPORTED_LANGUAGES)
    report_progress("Discovering source files across selected roots")
    manifest = policy.discover()
    files = cast(list[dict[str, str]], manifest["files"])
    merged = CodeGraph(language="polyglot", root_path=os.path.abspath(policy.roots[0].path))
    for selected in policy.roots:
        report_progress(f"Selecting source languages: {selected.name}")
        paths = [
            str(f["path"])
            for f in files
            if f["root"] == selected.name and f["status"] == "inspected"
        ]
        languages = _resolve_directory_languages(
            selected.path, language, allow_empty=True, selected_files=paths
        )
        path = os.path.abspath(selected.path)
        if len(policy.roots) > 1 and "python" in languages:
            from trailmark.parsers.python.parser import collect_cross_root_imports

            with collect_cross_root_imports():
                sub = _parse_and_merge(path, languages, paths, parsers=parsers)
        else:
            sub = _parse_and_merge(path, languages, paths, parsers=parsers)
        if len(policy.roots) == 1:
            merged.language = sub.language
        _assign_root_identity(sub, selected.name, len(policy.roots))
        merged.merge(sub)
        _finish_source_manifest(manifest, languages, root_name=selected.name)
    merged.source_policy = manifest
    from trailmark.parsers.php._includes import link_php_includes

    report_progress("Linking source roots")
    link_php_includes(merged)
    if len(policy.roots) > 1 and merged.source_file_counts.get("python"):
        from trailmark.parsers.python.parser import link_cross_root_imports

        link_cross_root_imports(merged)
    if not allow_empty and not sum(merged.source_file_counts.values()):
        raise ValueError("No source files inspected under the selected source policy")
    _check_diagnostics(merged, strict=strict)
    return merged


def _finish_source_manifest(
    manifest: dict[str, object], languages: list[str], *, root_name: str | None = None
) -> None:
    extensions = {extension for lang in languages for extension in _LANGUAGE_EXTENSIONS[lang]}
    if any(lang in {"c", "cpp", "objc"} for lang in languages):
        extensions.add(".h")
    for file in cast(list[dict[str, str]], manifest["files"]):
        if root_name is not None and file["root"] != root_name:
            continue
        supported = _file_extension(file["path"]) in extensions
        if (
            supported
            and "ansible" in languages
            and _file_extension(file["path"]) in {".yml", ".yaml", ".j2"}
        ):
            supported = _is_ansible_source(file["path"])
        if file["status"] == "inspected" and not supported:
            file["status"], file["reason"] = "unparsed", "unsupported_extension"
    for root in cast(list[dict[str, object]], manifest["roots"]):
        counts: dict[str, int] = {}
        for file in cast(list[dict[str, str]], manifest["files"]):
            if file["root"] == root["name"]:
                key = file["status"] + ":" + file["reason"]
                counts[key] = counts.get(key, 0) + 1
        root["counts"] = counts


def _assign_root_identity(graph: CodeGraph, name: str, root_count: int) -> None:
    if root_count > 1:
        _namespace_root(graph, name)
    else:
        _remap_call_sites(graph, name, {})


def _remap_call_sites(graph: CodeGraph, name: str, mapping: dict[str, str]) -> None:
    def remap(site: CallSite) -> CallSite:
        return replace(
            site,
            caller_id=mapping.get(site.caller_id, site.caller_id),
            source_key=(name, site.source_key[1]),
        )

    remapped_sites = {key: remap(site) for key, site in graph.call_sites.items()}
    site_ids = {key: site.id for key, site in remapped_sites.items()}
    graph.call_sites = {site.id: site for site in remapped_sites.values()}
    graph._parse_state.call_sites = {
        updated.id: updated
        for site in graph._parse_state.call_sites.values()
        for updated in (remap(site),)
    }
    graph.annotations = {
        key: [
            replace(
                annotation,
                constraint=replace(
                    annotation.constraint,
                    call_site_id=site_ids.get(
                        annotation.constraint.call_site_id, annotation.constraint.call_site_id
                    ),
                ),
            )
            if annotation.constraint is not None
            else annotation
            for annotation in values
        ]
        for key, values in graph.annotations.items()
    }


def _namespace_root(graph: CodeGraph, name: str) -> None:
    mapping = {node_id: f"{name}::{node_id}" for node_id in graph.nodes}
    _remap_call_sites(graph, name, mapping)
    graph.parameter_bindings = {
        mapping.get(key, key): profile for key, profile in graph.parameter_bindings.items()
    }
    graph.nodes = {mapping[k]: replace(v, id=mapping[k]) for k, v in graph.nodes.items()}
    graph.edges = [
        replace(
            edge,
            source_id=mapping.get(edge.source_id, edge.source_id),
            target_id=mapping.get(edge.target_id, edge.target_id),
        )
        for edge in graph.edges
    ]
    graph.annotations = {mapping.get(key, key): values for key, values in graph.annotations.items()}
    graph.entrypoints = {mapping.get(k, k): v for k, v in graph.entrypoints.items()}
    evidence = [
        replace(
            fact,
            node_id=mapping.get(fact.node_id, fact.node_id),
            source_id=mapping.get(fact.source_id, fact.source_id),
        )
        for fact in graph.entrypoint_evidence.values()
    ]
    graph.entrypoint_evidence = {fact.id: fact for fact in evidence}
    graph.subgraphs = {k: {mapping.get(n, n) for n in v} for k, v in graph.subgraphs.items()}


def _parse_language_directory(
    path: str,
    language: str,
    parsers: ParserSelection | None,
    sources: dict[str, tuple[ParserSource, ...]],
) -> CodeGraph:
    config = _selected_parser(parsers, language)
    if config.backend == "builtin":
        return _get_parser(language).parse_directory(path)
    graph = _parse_plugin(config, ParseRequest(language, path, sources[language]))
    link_type_relationships(graph)
    return graph


def _merge_language_graphs(
    path: str,
    languages: list[str],
    *,
    parsers: ParserSelection | None = None,
    sources: dict[str, tuple[ParserSource, ...]] | None = None,
) -> CodeGraph:
    """Parse ``path`` with each language parser and merge into one graph."""
    sources = sources or {}
    if len(languages) == 1:
        # Single-language directory parses also apply repository links and proxies.
        report_progress(f"Loading {languages[0]} parser")
        graph = _parse_language_directory(path, languages[0], parsers, sources)
        report_progress("Applying repository links")
        apply_repository_links(graph, path)
        report_progress("Resolving external references")
        return ensure_proxy_nodes(graph)

    merged = CodeGraph(language="polyglot", root_path=str(Path(path).resolve()))
    node_languages: dict[str, str] = {}
    for lang in languages:
        report_progress(f"Loading {lang} parser")
        sub = _parse_language_directory(path, lang, parsers, sources)
        report_progress(f"Merging {lang} graph")
        # Resolve local type uses before another language can introduce an
        # unrelated same-named type. Calls stay raw until after graph merging.
        materialize_type_use_edges(sub)
        for node_id in sorted(merged.nodes.keys() & sub.nodes.keys()):
            if merged.nodes[node_id].kind == sub.nodes[node_id].kind == NodeKind.PROXY:
                continue
            msg = (
                f"Node ID collision for {node_id!r} between languages "
                f"{node_languages[node_id]!r} and {lang!r}; "
                "parse the languages separately or rename the colliding modules"
            )
            raise ValueError(msg)
        merged.merge(sub)
        node_languages.update(dict.fromkeys(sub.nodes, lang))
    # Headers are owned once, but C-family functions may be called from another
    # selected C-family frontend. Link before proxy normalization, without
    # guessing relationships to free functions in unrelated languages.
    c_family_ids = {
        node_id for node_id, lang in node_languages.items() if lang in {"c", "cpp", "objc"}
    }
    report_progress("Linking language graphs")
    link_cross_file_calls(merged, eligible_ids=c_family_ids)
    if any(lang in {"javascript", "typescript"} for lang in languages):
        from trailmark.parsers._ecmascript import bind_imported_constructors

        bind_imported_constructors(merged)
    # merge() doesn't touch `language`; preserve the polyglot marker.
    merged.language = "polyglot"
    report_progress("Applying repository links")
    apply_repository_links(merged, path)
    report_progress("Resolving external references")
    return ensure_proxy_nodes(merged)


def _detect_file_language(path: Path) -> str | None:
    """Infer one supported language from a file extension."""
    ext = _file_extension(path.name)
    if ext == ".v":
        return None
    for language, exts in _LANGUAGE_EXTENSIONS.items():
        if ext in exts and (language != "ansible" or _is_ansible_source(str(path))):
            return language
    return None


def _is_ansible_source(path: str) -> bool:
    from trailmark.parsers.ansible.discovery import is_ansible_source

    return is_ansible_source(path)


def _file_extension(name: str) -> str:
    """Return the lowercase extension including leading dot, or ``''``."""
    dot = name.rfind(".")
    if dot < 0:
        return ""
    return name[dot:].lower()


__all__ = [
    "detect_languages",
    "parse_directory",
    "parse_file",
    "parse_roots",
    "supported_languages",
]
