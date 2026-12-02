"""Versioned interface for explicitly selected, separately installed parsers."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from importlib.metadata import entry_points
from pathlib import Path

from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeOrigin

PARSER_API_VERSION = 1
PARSER_ENTRY_POINT_GROUP = "trailmark.parsers"


@dataclass(frozen=True)
class ParserSource:
    """An absolute source path and its Trailmark-planned module identity."""

    path: str
    module_id: str


@dataclass(frozen=True)
class ParseRequest:
    """Selected inputs for one language in one root; includes are context only."""

    language: str
    root_path: str
    files: tuple[ParserSource, ...]
    options: Mapping[str, object] = field(default_factory=dict)
    single_file: bool = False


@dataclass(frozen=True)
class ParserPlugin:
    """Entry-point value: a parser callable and the languages it implements."""

    languages: tuple[str, ...]
    parse: Callable[[ParseRequest], CodeGraph]
    api_version: int


@dataclass(frozen=True)
class ParserConfig:
    """Select a backend and pass options defined by that backend."""

    backend: str
    options: Mapping[str, object] = field(default_factory=dict)


type ParserSelection = Mapping[str, str | ParserConfig]


def _validate_selection(parsers: ParserSelection | None, languages: tuple[str, ...]) -> None:
    for language, value in (parsers or {}).items():
        if language not in languages:
            raise ValueError(f"Unsupported parser selection language: {language}")
        config = _parser_config(value)
        if not isinstance(config.backend, str) or not config.backend.strip():
            raise ValueError("Parser backend name must not be empty")
        if config.backend == "builtin" and config.options:
            raise ValueError("The builtin parser does not accept plugin options")


def _parser_config(value: str | ParserConfig) -> ParserConfig:
    if isinstance(value, str):
        return ParserConfig(value)
    if not isinstance(value, ParserConfig):
        raise ValueError("Parser selections must be backend names or ParserConfig objects")
    return value


def _selected_parser(parsers: ParserSelection | None, language: str) -> ParserConfig:
    return _parser_config((parsers or {}).get(language, "builtin"))


def _parse_plugin(config: ParserConfig, request: ParseRequest) -> CodeGraph:
    """Load only the requested backend; never silently substitute another one."""
    matches = tuple(entry_points(group=PARSER_ENTRY_POINT_GROUP, name=config.backend))
    if not matches:
        raise ValueError(
            f"Parser backend {config.backend!r} is not installed; install its plugin "
            "in the same Python environment as Trailmark"
        )
    if len(matches) != 1:
        raise ValueError(f"Multiple plugins register parser backend {config.backend!r}")
    try:
        plugin = matches[0].load()
        if not isinstance(plugin, ParserPlugin):
            raise ValueError("entry point must export a ParserPlugin object")
        if plugin.api_version != PARSER_API_VERSION:
            raise ValueError(
                f"parser API version {plugin.api_version} is incompatible with "
                f"version {PARSER_API_VERSION}"
            )
        if request.language not in plugin.languages:
            raise ValueError(f"does not support language {request.language!r}")
        graph = plugin.parse(replace(request, options=deepcopy(dict(config.options))))
        if not isinstance(graph, CodeGraph):
            raise ValueError("parser must return a CodeGraph")
        selected = {Path(source.path).resolve() for source in request.files}
        for key, node in graph.nodes.items():
            if key != node.id:
                raise ValueError(f"node key {key!r} differs from its ID {node.id!r}")
            if node.origin == NodeOrigin.SOURCE:
                if Path(node.location.file_path).resolve() not in selected:
                    raise ValueError(
                        f"emitted source outside selected files: {node.location.file_path}"
                    )
                graph.nodes[key] = replace(
                    node,
                    attributes=tuple(
                        a
                        for a in node.attributes
                        if a[0] not in {"parser_backend", "parser_language"}
                    )
                    + (("parser_backend", config.backend), ("parser_language", request.language)),
                )
        graph.language = request.language
        graph.root_path = request.files[0].path if request.single_file else request.root_path
        graph.source_file_counts = {request.language: len(request.files)}
        return graph
    except Exception as error:
        raise ValueError(f"Parser backend {config.backend!r}: {error}") from error


__all__ = [
    "PARSER_API_VERSION",
    "PARSER_ENTRY_POINT_GROUP",
    "ParseRequest",
    "ParserConfig",
    "ParserPlugin",
    "ParserSelection",
    "ParserSource",
]
