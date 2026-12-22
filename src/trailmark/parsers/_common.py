"""Shared utilities for tree-sitter language parsers."""

from __future__ import annotations

import dataclasses
import os
import re
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING

from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark._progress import report_progress
from trailmark.analysis.proxies import ensure_proxy_nodes
from trailmark.models._parsing import CHeaderFacts
from trailmark.models._replace import replace
from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    BranchInfo,
    CodeUnit,
    NodeKind,
    NodeOrigin,
    SourceLocation,
    TypeParameter,
    TypeRef,
)
from trailmark.parsers._binding import resolve_inherited_method_calls
from trailmark.parsers._binding_index import initialize_bindings, record_unit
from trailmark.parsers._c_headers import HeaderSources
from trailmark.parsers._callable_syntax import unwrap_callable
from trailmark.parsers._php_linking import link_php_calls

if TYPE_CHECKING:
    from collections.abc import Iterator

    from tree_sitter import Node

    from trailmark.parsers.base import LanguageParser


def node_text(node: Node) -> str:
    """Get the UTF-8 text content of a tree-sitter node."""
    return text.decode("utf-8") if (text := node.text) else ""


def make_location(node: Node, file_path: str) -> SourceLocation:
    """Create a SourceLocation from a tree-sitter node."""
    return SourceLocation(
        file_path=file_path,
        start_line=node.start_point.row + 1,
        end_line=node.end_point.row + 1,
        start_col=node.start_point.column,
        end_col=node.end_point.column,
    )


@dataclasses.dataclass(frozen=True)
class _DirectorySources:
    root: Path
    owners: dict[Path, str]
    module_ids: dict[Path, str]
    defer_proxies: bool


_DIRECTORY_SOURCES: ContextVar[_DirectorySources | None] = ContextVar(
    "_DIRECTORY_SOURCES", default=None
)


def _relative_module_id(path: Path, root: Path, *, include_extension: bool) -> str:
    relative = path.relative_to(root)
    if include_extension:
        module_path = relative
    elif relative.stem == "__init__":
        module_path = relative.parent
        if module_path == Path("."):
            return _escape_module_path_part(root.name)
    else:
        module_path = relative.with_suffix("")
    return ".".join(_escape_module_path_part(part) for part in module_path.parts)


@contextmanager
def directory_sources(
    dir_path: str, owners: dict[str, str], *, defer_proxies: bool = False
) -> Generator[None]:
    """Plan source ownership and module identities before any graph is merged.

    C-family identities always retain the extension. Other unique module IDs retain
    their historical form. Colliding stems use the
    full root-relative filename, including its escaped extension. Planning all
    selected languages together makes identities independent of parser order.
    """
    root = _absolute_lexical_path(Path(dir_path))
    absolute_owners = {_absolute_lexical_path(Path(path)): lang for path, lang in owners.items()}
    module_ids = {
        path: _relative_module_id(path, root, include_extension=lang in {"c", "cpp", "objc"})
        for path, lang in absolute_owners.items()
    }
    # An expanded name can itself meet an unexpanded stem (a.py vs a.py.py).
    # Expand the whole collision group until all relative filenames are unique.
    # Each collision pass expands at least one previously unexpanded path.
    # All full relative filenames are unique, so at most N passes are needed.
    for _ in range(len(module_ids) + 1):
        groups: dict[str, list[Path]] = {}
        for path, module_id in module_ids.items():
            groups.setdefault(module_id, []).append(path)
        collisions = [paths for paths in groups.values() if len(paths) > 1]
        if not collisions:
            break
        for paths in collisions:
            for path in paths:
                module_ids[path] = ".".join(
                    _escape_module_path_part(part) for part in path.relative_to(root).parts
                )
    else:
        raise ValueError("Unable to assign distinct source module IDs")
    token = _DIRECTORY_SOURCES.set(
        _DirectorySources(root, absolute_owners, module_ids, defer_proxies)
    )
    try:
        yield
    finally:
        _DIRECTORY_SOURCES.reset(token)


def module_id_from_path(file_path: str) -> str:
    """Return a planned directory identity or a single file's historical stem."""
    path = Path(file_path)
    sources = _DIRECTORY_SOURCES.get()
    if sources is not None:
        module_id = sources.module_ids.get(_absolute_lexical_path(path))
        if module_id is not None:
            return module_id
    return path.stem if path.stem != "__init__" else path.parent.name


def planned_root() -> Path | None:
    """Return the selected directory root, or None for a standalone file."""
    sources = _DIRECTORY_SOURCES.get()
    return sources.root if sources is not None else None


def planned_source(file_path: str) -> tuple[str, str] | None:
    """Return a directory-selected source's module and language, without fallback."""
    sources = _DIRECTORY_SOURCES.get()
    if sources is None:
        return None
    path = _absolute_lexical_path(Path(file_path))
    owner = sources.owners.get(path)
    # directory_sources creates both maps from the same selected path keys.
    return (sources.module_ids[path], owner) if owner is not None else None


def source_path_key(file_path: str, root_path: str) -> tuple[str, str]:
    """Identify a file independently of its checkout's absolute location."""
    path = _absolute_lexical_path(Path(file_path))
    sources = _DIRECTORY_SOURCES.get()
    root = sources.root if sources is not None else _absolute_lexical_path(Path(root_path))
    relative = path.name if path == root else path.relative_to(root).as_posix()
    return "root", relative


def _absolute_lexical_path(path: Path) -> Path:
    """Return an absolute path without resolving symlink targets."""
    return Path(os.path.abspath(path))


def _escape_module_path_part(part: str) -> str:
    """Escape separators used in dotted module IDs."""
    return part.replace("\\", "\\\\").replace(".", "\\.")


_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        ".tox",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "build",
        "dist",
        ".eggs",
        "vendor",
    }
)


def should_skip_dir(dirname: str) -> bool:
    """Return whether a directory should be skipped during source walks."""
    return dirname in _EXCLUDED_DIRS or dirname.startswith(".")


def walk_source_files(
    dir_path: str,
    extensions: tuple[str, ...],
) -> Iterator[str]:
    """Yield source paths with case-insensitive extensions under dir_path.

    Skips common non-source directories (VCS, caches, vendored deps)
    and does not traverse directory symlinks.
    """
    selected = _DIRECTORY_SOURCES.get()
    if selected is not None and selected.root == _absolute_lexical_path(Path(dir_path)):
        for path in sorted(selected.owners):
            if str(path).lower().endswith(extensions):
                yield str(path)
        return
    for root, dirs, files in os.walk(dir_path, followlinks=False):
        dirs[:] = [d for d in dirs if not should_skip_dir(d)]
        dirs.sort()
        for fname in sorted(files):
            if fname.lower().endswith(extensions):
                yield os.path.join(root, fname)


def parse_directory(
    parse_file_fn: Callable[[str], CodeGraph],
    language: str,
    dir_path: str,
    extensions: tuple[str, ...],
    *,
    link_calls: Callable[[CodeGraph], None] | None = None,
    parser_factory: Callable[[], LanguageParser] | None = None,
) -> CodeGraph:
    """Parse all matching files under dir_path into a merged graph.

    Args:
        parse_file_fn: A callable(file_path: str) -> CodeGraph.
        language: Language name for the merged graph.
        dir_path: Directory to walk.
        extensions: File extensions to include.
        parser_factory: A picklable zero-argument callable returning a parser
            whose ``parse_file`` equals ``parse_file_fn`` and depends only on
            the file and the planned directory sources. Such frontends may
            parse files in worker processes when ``TRAILMARK_JOBS`` asks for it.
    """
    sources = _DIRECTORY_SOURCES.get()
    if sources is None or sources.root != _absolute_lexical_path(Path(dir_path)):
        owners = dict.fromkeys(walk_source_files(dir_path, extensions), language)
        with directory_sources(dir_path, owners):
            return parse_directory(
                parse_file_fn,
                language,
                dir_path,
                extensions,
                link_calls=link_calls,
                parser_factory=parser_factory,
            )

    merged = CodeGraph(language=language, root_path=dir_path)
    paths = [
        fpath
        for fpath in walk_source_files(dir_path, extensions)
        if sources.owners.get(_absolute_lexical_path(Path(fpath))) == language
    ]
    jobs = min(parse_jobs(), len(paths)) if parser_factory is not None else 1
    inspected = 0
    total = len(paths)
    if parser_factory is not None and jobs > 1:
        if paths:
            relative = os.path.relpath(paths[0], dir_path)
            report_progress(f"Parsing {language} [0/{total} files]: {relative}")
        for file_graph in _parse_in_processes(parser_factory, language, sources, paths, jobs):
            merged.merge(file_graph)
            inspected += 1
            if inspected < total:
                relative = os.path.relpath(paths[inspected], dir_path)
                report_progress(f"Parsing {language} [{inspected}/{total} files]: {relative}")
    else:
        for fpath in paths:
            relative = os.path.relpath(fpath, dir_path)
            report_progress(f"Parsing {language} [{inspected}/{total} files]: {relative}")
            merged.merge(_parse_with_diagnostics(parse_file_fn, fpath, language))
            inspected += 1
    report_progress(f"Linking {language} graph [{inspected}/{total} files parsed]: {dir_path}")
    coverage_language = "c_sharp" if language == "csharp" else language
    merged.source_file_counts = {coverage_language: inspected}
    link_type_relationships(merged)
    resolve_inherited_method_calls(merged)
    (link_calls or link_cross_file_calls)(merged)
    return merged if sources.defer_proxies else ensure_proxy_nodes(merged)


def parse_jobs() -> int:
    """Worker processes requested by ``TRAILMARK_JOBS``: a count, or ``auto`` for all CPUs.

    Unset, empty or invalid values mean 1, which parses in this process.
    """
    value = os.environ.get("TRAILMARK_JOBS", "").strip().lower()
    if value == "auto":
        if hasattr(os, "sched_getaffinity"):
            return max(1, len(os.sched_getaffinity(0)))
        return max(1, os.cpu_count() or 1)
    try:
        return max(1, int(value))
    except ValueError:
        return 1


_WORKER_PARSER: tuple[Callable[[str], CodeGraph], str] | None = None


def _start_worker(
    parser_factory: Callable[[], LanguageParser], language: str, sources: _DirectorySources
) -> None:
    global _WORKER_PARSER  # noqa: PLW0603 - one parser per worker process
    _DIRECTORY_SOURCES.set(sources)
    _WORKER_PARSER = (parser_factory().parse_file, language)


def _parse_in_worker(path: str) -> CodeGraph:
    if _WORKER_PARSER is None:
        raise RuntimeError("parser worker was not initialized")
    parse_file_fn, language = _WORKER_PARSER
    return _parse_with_diagnostics(parse_file_fn, path, language)


def _parse_in_processes(
    parser_factory: Callable[[], LanguageParser],
    language: str,
    sources: _DirectorySources,
    paths: list[str],
    jobs: int,
) -> Iterator[CodeGraph]:
    """Parse files in worker processes and yield their graphs in ``paths`` order.

    Each worker plans module identities from the same directory sources, so a
    file's graph is what this process would build; merging in the original
    order then yields the same directory graph.
    """
    import multiprocessing
    from concurrent.futures import Future, ProcessPoolExecutor

    context = multiprocessing.get_context(_worker_start_method())
    with ProcessPoolExecutor(
        max_workers=jobs,
        mp_context=context,
        initializer=_start_worker,
        initargs=(parser_factory, language, sources),
    ) as pool:
        # Start the largest files first so that no long parse is left for the end;
        # results are still merged in ``paths`` order.
        sizes = [_file_size(path) for path in paths]
        futures: list[Future[CodeGraph] | None] = [None] * len(paths)
        for index in sorted(range(len(paths)), key=lambda index: -sizes[index]):
            futures[index] = pool.submit(_parse_in_worker, paths[index])
        for future in futures:
            if future is not None:
                yield future.result()


def _worker_start_method() -> str:
    """Choose a supported process start method without forking a threaded caller."""
    import multiprocessing
    import threading

    methods = multiprocessing.get_all_start_methods()
    if sys.platform != "darwin" and threading.active_count() == 1 and "fork" in methods:
        return "fork"
    return "spawn"


def _file_size(path: str) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def _parse_with_diagnostics(
    parse_file_fn: Callable[[str], CodeGraph],
    path: str,
    language: str,
) -> CodeGraph:
    try:
        return parse_file_fn(path)
    except RecursionError:
        graph = CodeGraph(language=language, root_path=path)
        ident = module_id_from_path(path)
        location = SourceLocation(path, 1, 1)
        graph.nodes[ident] = CodeUnit(ident, ident, NodeKind.MODULE, location)
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                language,
                language,
                location,
                "unsupported_syntax",
                "File exceeds parser recursion limit; remaining files are still analyzed",
            )
        )
        return graph


_BODY_BOUNDARIES: ContextVar[list[Node] | None] = ContextVar("body_boundaries", default=None)


def with_body_boundaries[**P, R](func: Callable[P, R]) -> Callable[P, tuple[R, list[Node]]]:
    """Return skipped named nodes alongside the result of a function body scan."""

    def capture(*args: P.args, **kwargs: P.kwargs) -> tuple[R, list[Node]]:
        boundaries: list[Node] = []
        token = _BODY_BOUNDARIES.set(boundaries)
        try:
            return func(*args, **kwargs), boundaries
        finally:
            _BODY_BOUNDARIES.reset(token)

    return capture


def collect_body_info(
    body: Node,
    file_path: str,
    branch_types: frozenset[str],
    call_type: str | None,
    throw_types: frozenset[str],
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
    *,
    skip_types: frozenset[str] = frozenset(),
    named_types: bool = False,
) -> None:
    """Collect branches, exceptions, and calls from a function body.

    Uses an explicit stack instead of recursion to avoid stack overflow
    on deeply nested ASTs from untrusted source files. When every selected
    type is a named node type (``named_types``), a syntax query finds them in
    the same pre-order instead of visiting every token in Python. Pass
    `None` for a frontend that handles its own invocation syntax.
    """
    if named_types:
        from trailmark.parsers._walk import owned_syntax

        boundaries = _BODY_BOUNDARIES.get()
        selected = (branch_types | throw_types) - skip_types
        if call_type is not None and call_type not in skip_types:
            selected |= {call_type}
        if boundaries is not None:
            selected |= skip_types
        for node in owned_syntax(body, selected, boundaries=skip_types):
            if boundaries is not None and node.type in skip_types:
                boundaries.append(node)
                continue
            _collect_body_node(
                node,
                file_path,
                branch_types,
                call_type,
                throw_types,
                branches,
                exception_types,
                calls,
            )
        return
    stack: list[Node] = [body]
    while stack:
        node = stack.pop()
        if node.type in skip_types:
            continue
        _collect_body_node(
            node, file_path, branch_types, call_type, throw_types, branches, exception_types, calls
        )
        stack.extend(reversed(node.children))


def _collect_body_node(
    node: Node,
    file_path: str,
    branch_types: frozenset[str],
    call_type: str | None,
    throw_types: frozenset[str],
    branches: list[BranchInfo],
    exception_types: list[TypeRef],
    calls: list[tuple[str, Node]],
) -> None:
    if node.type in branch_types:
        condition = _extract_condition_text(node)
        branches.append(
            BranchInfo(
                location=make_location(node, file_path),
                condition=condition,
            )
        )
    if node.type in throw_types:
        _collect_throw_type(node, exception_types)
    if node.type == call_type:
        call_name = extract_call_name(node)
        if call_name:
            calls.append((call_name, node))


def _extract_condition_text(node: Node) -> str:
    """Extract the condition expression from a branch node."""
    if node.type == "boolean_operator":
        return "boolean_operator"
    condition = node.child_by_field_name("condition")
    if condition is not None:
        return node_text(condition)
    return node.type


def _collect_throw_type(
    node: Node,
    exception_types: list[TypeRef],
) -> None:
    """Extract the exception type from a raise/throw statement."""
    for child in node.children:
        if child.type in ("call", "call_expression"):
            func = child.child_by_field_name("function")
            if func is not None:
                name = node_text(func)
                exception_types.append(TypeRef(name=name))
            return
        if child.type == "new_expression":
            ctor = child.child_by_field_name("constructor")
            if ctor is not None:
                exception_types.append(TypeRef(name=node_text(ctor)))
            return
        if child.type == "identifier":
            exception_types.append(TypeRef(name=node_text(child)))
            return


_CALL_NAME_TYPES = frozenset(
    {
        "identifier",
        "attribute",
        "field_expression",
        "member_expression",
        "scoped_identifier",
        "qualified_identifier",  # C++ namespace-qualified calls
        "selector_expression",
        "simple_identifier",  # Swift
        "navigation_expression",  # Swift dot access (e.g. self.method)
    }
)

_INDIRECT_CALLEES = frozenset(
    {
        "binary_expression",
        "boolean_operator",
        "conditional_expression",
        "ternary_expression",
        "if_expression",
        "pointer_expression",
        "subscript",
    }
)


def extract_call_name(node: Node) -> str:
    """Extract the function/method name from a call node."""
    func = node.child_by_field_name("function")
    func = unwrap_callable(func) if func is not None else None
    if func is not None and func.type == "generic_function":
        func = func.child_by_field_name("function")
    if func is not None and func.type in {"call", "call_expression"}:
        return f"$returned@{node.start_point.row + 1}_{node.start_point.column}_{node.end_byte}"
    if func is not None and func.type in _INDIRECT_CALLEES:
        return f"$indirect@{node.start_point.row + 1}_{node.start_point.column}_{node.end_byte}"
    if func is None:
        # Fallback for grammars that don't label the callable (e.g. Swift):
        # the callable is conventionally the first named child.
        for child in node.children:
            if child.type in _CALL_NAME_TYPES:
                return node_text(child)
        return ""
    return _named_callee(func)


def _named_callee(func: Node) -> str:
    """Read a direct callee without selecting operands of compound expressions."""
    if func.type in _CALL_NAME_TYPES:
        return node_text(func)
    if func.type in {"function_expression", "function", "generator_function"}:
        name = func.child_by_field_name("name")
        return node_text(name) if name is not None else ""
    # Solidity's expression node is a grammar wrapper, unlike compound callees.
    if func.type == "expression":
        for child in func.children:
            if child.type in _CALL_NAME_TYPES:
                return node_text(child)
    return ""


def compute_complexity(branches: list[BranchInfo]) -> int:
    """Compute cyclomatic complexity from collected branches."""
    return 1 + len(branches)


def add_module_node(
    root: Node,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    grammar: str | None = None,
) -> None:
    """Create a MODULE node and add it to the graph."""
    if file_path not in graph.source_digests:
        from hashlib import sha256

        # In-memory parser clients can supply a synthetic source path.
        with suppress(OSError):
            source = root.text if root.start_byte == 0 else Path(file_path).read_bytes()
            if source is not None:
                graph.source_digests[file_path] = sha256(source).hexdigest()
    initialize_bindings(root)
    module_loc = make_location(root, file_path)
    module_unit = CodeUnit(
        id=module_id,
        name=module_id,
        kind=NodeKind.MODULE,
        location=module_loc,
    )
    graph.nodes[module_id] = module_unit
    if root.has_error and not _comments_only(root):
        seen = set(graph.parse_diagnostics)
        graph.parse_diagnostics.extend(
            _syntax_diagnostics(root, file_path, graph.language, grammar, seen)
        )


def _comments_only(root: Node) -> bool:
    """Recognize file-level comment trivia without walking declaration bodies."""
    source = root.text or b""
    cursor = 0
    for node in root.named_children:
        if "comment" not in node.type:
            continue
        start, end = node.start_byte - root.start_byte, node.end_byte - root.start_byte
        if source[cursor:start].strip():
            return False
        cursor = end
    return not source[cursor:].strip()


def _syntax_diagnostics(
    root: Node, path: str, language: str, grammar: str | None, seen: set[ParseDiagnostic]
) -> Iterator[ParseDiagnostic]:
    pending = [root]
    emitted = 0
    while pending:
        node = pending.pop()
        if node.type != "ERROR" and not node.is_missing:
            pending.extend(
                reversed([child for child in node.children if child.has_error or child.is_missing])
            )
            continue
        if emitted == 256:
            yield ParseDiagnostic(
                language,
                grammar or language,
                make_location(root, path),
                "syntax_error",
                "Additional syntax diagnostics omitted after 256 reports",
            )
            return
        diagnostic = ParseDiagnostic(
            language="c_sharp" if language == "csharp" else language,
            grammar=grammar or language,
            location=make_location(node, path),
            kind="missing_syntax" if node.is_missing else "syntax_error",
            message=f"Missing {node.type}"
            if node.is_missing
            else "Grammar could not parse this source range",
        )
        if diagnostic not in seen:
            seen.add(diagnostic)
            emitted += 1
            yield diagnostic


def add_contains_edge(
    graph: CodeGraph,
    container_id: str,
    child_id: str,
) -> None:
    """Add a CONTAINS edge from container to child."""
    unit = graph.nodes.get(child_id)
    if unit is not None:
        record_unit(unit)
    graph.edges.append(
        CodeEdge(
            source_id=container_id,
            target_id=child_id,
            kind=EdgeKind.CONTAINS,
        )
    )


def extract_type_parameters(
    node: Node, *, field_name: str | None = None
) -> tuple[TypeParameter, ...]:
    """Best-effort extraction of generic parameter declarations."""
    if field_name is None:
        raw = _generic_parameter_block(node_text(node))
    else:
        parameters = node.child_by_field_name(field_name)
        raw = node_text(parameters)[1:-1] if parameters is not None else None
    if raw is None:
        return ()
    params = [_parse_type_parameter(part) for part in _split_top_level(raw)]
    return tuple(param for param in params if param is not None)


def _generic_parameter_block(text: str) -> str | None:
    """Return the first likely generic parameter block from a declaration."""
    # Each search below needs a literal the text may lack; checking for it first
    # avoids scanning whole function and class bodies with the regexes.
    if "template" in text:
        template = re.search(r"\btemplate\s*<(?P<params>[^<>]*)>", text)
        if template is not None:
            return template.group("params")

    header = text.partition("{")[0].partition("=>")[0]
    if "<" not in header and "[" not in header:
        return None
    leading = re.search(r"^\s*(?:[\w@[\]().,\"']+\s+)*<", header)
    if leading is not None:
        result = _delimited_block_at(header, leading.end() - 1, "<", ">")
        if result is not None:
            return result

    declaration = re.search(
        r"\b(?:class|interface|struct|enum|trait|protocol|extension|type)"
        r"\s+[A-Za-z_$][\w$]*\s*(?P<open><|\[)",
        header,
    )
    if declaration is not None:
        return _block_from_match(header, declaration)

    function = re.search(
        r"\b(?:def|fn|func|function|fun)\s+[A-Za-z_$][\w$]*\s*(?P<open><|\[)",
        header,
    )
    if function is not None:
        return _block_from_match(header, function)

    method = re.search(r"\b[A-Za-z_$][\w$]*\s*(?P<open><|\[)\s*[^\]>\n]*[\]>]\s*\(", header)
    if method is not None:
        return _block_from_match(header, method)

    arrow = re.search(r"^\s*(?P<open><|\[)", header)
    if arrow is not None:
        result = _block_from_match(header, arrow)
        if result is not None:
            return result
    return None


def _block_from_match(text: str, match: re.Match[str]) -> str | None:
    opener = match.group("open")
    closer = ">" if opener == "<" else "]"
    return _delimited_block_at(text, match.end("open") - 1, opener, closer)


def _delimited_block_at(
    text: str,
    start: int,
    opener: str,
    closer: str,
) -> str | None:
    depth = 0
    for idx in range(start, len(text)):
        char = text[idx]
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return text[start + 1 : idx]
    return None


def _split_top_level(text: str) -> list[str]:
    parts: list[str] = []
    start = 0
    depth = 0
    pairs = {"<": ">", "[": "]", "(": ")"}
    closers = set(pairs.values())
    for idx, char in enumerate(text):
        if char in pairs:
            depth += 1
        elif char in closers and depth > 0:
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:idx].strip())
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_type_parameter(text: str) -> TypeParameter | None:
    item = text.strip()
    if not item:
        return None

    item = re.sub(r"^(typename|class|const|in|out)\s+", "", item)
    item = re.sub(r"^\?\s*(extends|super)\s+", "", item)

    default_ref: TypeRef | None = None
    if "=" in item:
        item, default = item.split("=", 1)
        default_ref = TypeRef(name=default.strip())

    constraints: list[TypeRef] = []
    for marker in (" extends ", " super ", " implements ", ":"):
        if marker in item:
            name, raw_constraints = item.split(marker, 1)
            constraints = [
                TypeRef(name=constraint.strip())
                for constraint in re.split(r"[&|+]", raw_constraints)
                if constraint.strip()
            ]
            item = name
            break

    tokens = item.strip().split()
    if not tokens:
        return None
    name = tokens[0]
    if len(tokens) > 1 and not constraints:
        constraints = [TypeRef(name=" ".join(tokens[1:]))]
    return TypeParameter(
        name=name,
        constraints=tuple(constraints),
        default=default_ref,
    )


def first_child_by_type(node: Node, type_name: str) -> Node | None:
    """Return the first direct child of ``node`` whose type matches.

    Shared helper used by parsers that hand-walk AST children by type.
    """
    for child in node.children:
        if child.type == type_name:
            return child
    return None


def link_cross_file_calls(
    graph: CodeGraph,
    *,
    eligible_ids: set[str] | None = None,
    included_files: Callable[[str], set[str]] | None = None,
) -> None:
    """Infer unique free-function targets without guessing receiver semantics.

    Bare calls cannot safely be assigned to an unrelated class method. Existing
    exact targets are retained; overloaded and ambiguous names stay unresolved.
    A unique name across files is a heuristic, so its confidence is inferred.
    """
    if graph.language == "php":
        link_php_calls(graph)
        return
    name_to_ids = _free_functions(graph, eligible_ids)
    targets = _CrossFileTargets(graph, included_files)
    new_edges: list[CodeEdge] = []
    for edge in graph.edges:
        if not _needs_cross_file_target(edge, graph, eligible_ids):
            new_edges.append(edge)
            continue
        candidates = _cross_file_candidates(edge, targets, name_to_ids)
        if len(candidates) == 1:
            edge = replace(
                edge,
                target_id=candidates[0],
                confidence=EdgeConfidence.UNCERTAIN
                if edge.confidence == EdgeConfidence.UNCERTAIN
                else EdgeConfidence.INFERRED,
                attributes=(*edge.attributes, ("include_unverified", True))
                if targets.unverified(edge.source_id, candidates[0])
                else edge.attributes,
            )
        elif candidates:
            edge = replace(edge, confidence=EdgeConfidence.UNCERTAIN)
        elif dict(edge.attributes).get("literal_callable") and not dict(edge.attributes).get(
            "literal_callable_declared"
        ):
            continue
        new_edges.append(edge)
    graph.edges[:] = new_edges


def _free_functions(graph: CodeGraph, eligible_ids: set[str] | None) -> dict[str, list[str]]:
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    if graph.language == "python":
        return _python_runtime_functions(graph, owners, eligible_ids)
    names: dict[str, list[str]] = {}
    for node_id, unit in graph.nodes.items():
        owner = graph.nodes.get(owners.get(node_id, ""))
        if (
            unit.kind == NodeKind.FUNCTION
            and (eligible_ids is None or node_id in eligible_ids)
            and (owner is None or owner.kind not in {NodeKind.FUNCTION, NodeKind.METHOD})
        ):
            names.setdefault(unit.name, []).append(node_id)
    return names


def _python_runtime_functions(
    graph: CodeGraph, owners: dict[str, str], eligible_ids: set[str] | None
) -> dict[str, list[str]]:
    """Cross-file calls observe the final module binding, including classes."""
    final: dict[tuple[str, str], CodeUnit] = {}
    position = attrgetter("location.start_line", "location.start_col")
    for unit in graph.nodes.values():
        owner = owners.get(unit.id, "")
        container = graph.nodes.get(owner)
        if (
            unit.kind not in {NodeKind.FUNCTION, NodeKind.CLASS}
            or (eligible_ids is not None and unit.id not in eligible_ids)
            or (container is not None and container.kind != NodeKind.MODULE)
        ):
            continue
        key = (unit.location.file_path, unit.name)
        final[key] = max((final.get(key, unit), unit), key=position)
    names: dict[str, list[str]] = {}
    for unit in final.values():
        names.setdefault(unit.name, []).append(unit.id)
    return names


def _needs_cross_file_target(
    edge: CodeEdge, graph: CodeGraph, eligible_ids: set[str] | None
) -> bool:
    target = edge.target_id
    return (
        (
            edge.kind == EdgeKind.CALLS
            or (
                edge.kind == EdgeKind.REFERENCES
                and bool(dict(edge.attributes).get("literal_callable"))
            )
        )
        and target not in graph.nodes
        and edge.source_id in graph.nodes
        and _allows_cross_file_lookup(edge, graph.language)
        and (eligible_ids is None or edge.source_id in eligible_ids)
        and _bare_cross_file_target(target)
    )


_LOOKUP_BLOCKERS = frozenset({"binding_blocked", "import_binding", "circom_dependency"})


def _allows_cross_file_lookup(edge: CodeEdge, language: str) -> bool:
    if language == "erlang":
        return False
    # dict(edge.attributes) keeps each key's last value; test only those values.
    last: dict[str, object] = {}
    for key, value in edge.attributes:
        if key in _LOOKUP_BLOCKERS:
            last[key] = value
    return not any(last.values())


class _CrossFileTargets:
    """Cache path and linkage metadata once for the current linking pass."""

    def __init__(self, graph: CodeGraph, included_files: Callable[[str], set[str]] | None) -> None:
        self.graph = graph
        self.included_files = included_files
        paths = {unit.location.file_path for unit in graph.nodes.values()}
        resolved = {path: str(Path(path).resolve()) for path in paths}
        self.resolved = resolved
        self.files = {
            node_id: resolved[unit.location.file_path] for node_id, unit in graph.nodes.items()
        }
        self.parents = {node_id: path.rpartition(os.sep)[0] for node_id, path in self.files.items()}
        self.attributes = {node_id: dict(unit.attributes) for node_id, unit in graph.nodes.items()}
        header_files = {
            path
            for path in resolved.values()
            if Path(path).suffix.lower() in {".h", ".hh", ".hpp", ".hxx"}
        }
        self.header_statics = {
            node_id
            for node_id, attributes in self.attributes.items()
            if attributes.get("internal_linkage") and self.files[node_id] in header_files
        }
        self.headers = getattr(included_files, "__self__", None)
        self.externs: dict[str, set[str]] = {}

    def visible(self, source: str, candidate: str) -> bool:
        if not self.attributes[candidate].get("internal_linkage"):
            return True
        path = self.files[source]
        target = self.files[candidate]
        if ":$anonymous" in candidate or ".$anonymous" in candidate:
            return path == target
        if path == target or self.header_static(candidate):
            return True
        return self.included(source, candidate)

    def header_static(self, candidate: str) -> bool:
        return candidate in self.header_statics

    def included(self, source: str, candidate: str) -> bool:
        path, target = self.files[source], self.files[candidate]
        if path == target:
            return True
        if self.included_files is None:
            self.included_files = self.header_sources().included_files
        return target in self.included_files(path) or path in self.included_files(target)

    def header_sources(self) -> HeaderSources:
        if not isinstance(self.headers, HeaderSources):
            root = Path(self.graph.root_path)
            self.headers = HeaderSources(
                root.parent if root.is_file() else root,
                Parser(get_language("cpp")),
                self._prepared_headers(),
            )
        return self.headers

    def _prepared_headers(self) -> dict[Path, CHeaderFacts]:
        """Facts the C++ grammar recorded for parsed files, by canonical path."""
        prepared = {}
        for path, facts in self.graph._parse_state.c_headers.items():  # noqa: SLF001
            if facts.grammar == "cpp":
                canonical = self.resolved.get(path)
                prepared[Path(canonical or Path(path).resolve())] = facts
        return prepared

    def external(self, source: str, name: str) -> bool:
        path = self.files[source]
        if path not in self.externs:
            headers = self.header_sources()
            paths = headers.included_files(path) | {path}
            self.externs[path] = set().union(*(headers.external_declarations(p) for p in paths))
        return name in self.externs[path]

    def unverified(self, source: str, candidate: str) -> bool:
        return self.header_static(candidate) and not self.included(source, candidate)

    def prefer_included(self, source: str, name: str, candidates: list[str]) -> list[str]:
        if not any(self.header_static(c) for c in candidates):
            return candidates
        verified = [c for c in candidates if not self.unverified(source, c)]
        if verified:
            return verified
        return [] if self.external(source, name) else candidates


def _cross_file_candidates(
    edge: CodeEdge, targets: _CrossFileTargets, names: dict[str, list[str]]
) -> list[str]:
    source = targets.attributes.get(edge.source_id, {})
    candidates = [
        candidate
        for candidate in names.get(edge.target_id.rsplit(":", 1)[-1], [])
        if targets.visible(edge.source_id, candidate)
    ]
    if "go_package" in source:
        candidates = [
            candidate
            for candidate in candidates
            if targets.parents[candidate] == targets.parents.get(edge.source_id)
            and targets.attributes[candidate].get("go_package") == source["go_package"]
        ]
    if dict(edge.attributes).get("external_prototype"):
        candidates = [c for c in candidates if not targets.unverified(edge.source_id, c)]
    return targets.prefer_included(edge.source_id, edge.target_id.rsplit(":", 1)[-1], candidates)


def link_type_relationships(graph: CodeGraph) -> None:
    """Link unambiguous inheritance/implementation targets within one language.

    Exact local targets win. Qualified and bare type names are indexed only for
    type declarations; ambiguous imports are left unresolved for later analysis.
    """
    type_kinds = {
        NodeKind.CLASS,
        NodeKind.STRUCT,
        NodeKind.INTERFACE,
        NodeKind.TRAIT,
        NodeKind.ENUM,
        NodeKind.CONTRACT,
        NodeKind.LIBRARY,
    }
    names: dict[str, set[str]] = {}
    for unit in graph.nodes.values():
        if unit.kind not in type_kinds or unit.origin != NodeOrigin.SOURCE:
            continue
        for name in (unit.name, unit.id, unit.id.replace(":", ".", 1)):
            names.setdefault(name, set()).add(unit.id)
    edges: list[CodeEdge] = []
    for edge in graph.edges:
        if edge.kind in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}:
            if dict(edge.attributes).get("exact_target"):
                edges.append(edge)
                continue
            raw = edge.target_id.rsplit(":", 1)[-1]
            # Nested types can refer to siblings in an enclosing lexical type.
            # Walk outward before falling back to the language-wide name index.
            local_target = None
            module, _, qualified = edge.source_id.partition(":")
            enclosing = qualified.split(".")[:-1]
            if "." not in raw:
                for depth in range(len(enclosing), 0, -1):
                    candidate = f"{module}:{'.'.join(enclosing[:depth])}.{raw}"
                    unit = graph.nodes.get(candidate)
                    if unit is not None and unit.kind in type_kinds:
                        local_target = candidate
                        break
            candidates = {local_target} if local_target is not None else names.get(raw, set())
            if local_target is None and edge.target_id in graph.nodes:
                edges.append(edge)
                continue
            if len(candidates) == 1:
                edge = replace(
                    edge, target_id=next(iter(candidates)), confidence=EdgeConfidence.INFERRED
                )
        edges.append(edge)
    graph.edges[:] = edges


def _bare_cross_file_target(target: str) -> bool:
    """Exclude qualified receivers from free-function name matching."""
    return "::" not in target and "->" not in target and "." not in target.rsplit(":", 1)[-1]
