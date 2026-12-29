"""PostgreSQL-oriented SQL parser using tree-sitter-sql."""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path

import tree_sitter_sql
from tree_sitter import Language, Node, Parser

from trailmark.models._parsing import SQLFunction, SQLTrigger
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import (
    CodeUnit,
    NodeKind,
    NodeOrigin,
    Parameter,
    SourceLocation,
    TypeRef,
)
from trailmark.parsers._common import (
    add_contains_edge,
    add_module_node,
    make_location,
    module_id_from_path,
    node_text,
    parse_directory,
)
from trailmark.parsers._declarations import (
    add_callable,
    add_type,
    callable_scope,
    repair_body_edges,
)
from trailmark.parsers._evidence import collect_source_evidence

_EXTENSIONS = (".sql",)
_DECLARATIONS: dict[str, NodeKind] = {
    "create_schema": NodeKind.SCHEMA,
    "create_table": NodeKind.TABLE,
    "create_view": NodeKind.VIEW,
    "create_materialized_view": NodeKind.VIEW,
    "create_function": NodeKind.FUNCTION,
    "create_procedure": NodeKind.PROCEDURE,
}


class SQLParser:
    """Parse common PostgreSQL-style schema and routine declarations."""

    @property
    def language(self) -> str:
        return "sql"

    def __init__(self) -> None:
        self._parser = Parser(Language(tree_sitter_sql.language()))

    def parse_file(self, file_path: str) -> CodeGraph:
        return self._parse_file(file_path, materialize_dependencies=True)

    def _parse_file(self, file_path: str, *, materialize_dependencies: bool) -> CodeGraph:
        source = Path(file_path).read_bytes()
        tree = self._parser.parse(source)
        graph = CodeGraph(language="sql", root_path=file_path)
        module_id = module_id_from_path(file_path)
        add_module_node(tree.root_node, file_path, module_id, graph)
        declarations: dict[int, Node] = {}
        triggers: dict[int, Node] = {}
        for node in _walk(tree.root_node):
            if node.type in _DECLARATIONS:
                declarations[node.start_byte] = node
            elif node.type == "create_trigger" and not node.has_error:
                # A valid statement may sit under recovery for earlier PL/pgSQL.
                # The lexical pass below independently checks top-level bounds.
                triggers[node.start_byte] = node
        if tree.root_node.has_error:
            for view in _recover_joined_views(self._parser, source):
                original = declarations.get(view.start_byte)
                if original is None or original.has_error:
                    declarations[view.start_byte] = view
            if b"trigger" in source.lower():
                _recover_triggers(self._parser, source, triggers)
        with callable_scope(graph):
            for node in declarations.values():
                kind = _DECLARATIONS[node.type]
                if kind not in {NodeKind.FUNCTION, NodeKind.PROCEDURE}:
                    _extract_declaration(node, kind, file_path, module_id, graph)
            _extract_routines(
                source,
                file_path,
                module_id,
                graph,
                native_nodes={
                    node.start_byte: node
                    for node in declarations.values()
                    if node.type in {"create_function", "create_procedure"}
                },
                triggers=triggers,
            )
        _link_cross_file_sql_dependencies(graph)
        if materialize_dependencies:
            _materialize_sql_dependency_targets(graph, file_path)
        collect_source_evidence(tree.root_node, file_path, graph, source=source)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        graph = parse_directory(
            lambda file_path: self._parse_file(file_path, materialize_dependencies=False),
            "sql",
            dir_path,
            _EXTENSIONS,
        )
        _link_cross_file_sql_dependencies(graph)
        _materialize_sql_dependency_targets(graph, dir_path)
        return graph


def _extract_declaration(
    node: Node,
    kind: NodeKind,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    routine_options: list[_Token] | None = None,
) -> None:
    qualified = _declaration_name(node)
    if qualified is None:
        return
    schema, name = qualified
    unit_id = _sql_id(module_id, schema, name)
    container_id = module_id
    if kind == NodeKind.SCHEMA:
        name = schema or name
        unit_id = f"{module_id}:{name}"
    elif schema:
        schema_id = f"{module_id}:{schema}"
        if schema_id in graph.nodes:
            container_id = schema_id

    parameters = (
        _routine_parameters(node) if kind in {NodeKind.FUNCTION, NodeKind.PROCEDURE} else ()
    )
    existing = graph.nodes.get(unit_id)
    if (
        kind not in {NodeKind.FUNCTION, NodeKind.PROCEDURE}
        and existing is not None
        and existing.kind not in {NodeKind.FUNCTION, NodeKind.PROCEDURE, kind}
    ):
        unit_id = _disambiguate_sql_id(graph, unit_id, kind)
    unit = CodeUnit(
        id=unit_id,
        name=name,
        kind=kind,
        location=make_location(node, file_path),
        parameters=parameters,
        attributes=(("sql_schema", schema or ""),),
    )
    if kind in {NodeKind.FUNCTION, NodeKind.PROCEDURE}:
        unit_id = _add_routine(graph, unit)
    else:
        add_type(graph, unit)
    add_contains_edge(graph, container_id, unit_id)

    if kind in {NodeKind.VIEW, NodeKind.FUNCTION, NodeKind.PROCEDURE}:
        # Prefer native relation locations. A routine declaration can be intact
        # even when its quoted body is opaque or missing from the syntax tree.
        linked, incomplete = _add_dependencies(
            node, unit_id, qualified, module_id, file_path, graph
        )
        if routine_options is not None and (not linked or incomplete):
            _routine_dependencies(_routine_body(routine_options), unit_id, module_id, graph, linked)


def _declaration_name(node: Node) -> tuple[str | None, str] | None:
    for child in node.named_children:
        if child.type == "object_reference":
            return _object_reference(child)
    if node.type == "create_schema":
        for child in node.named_children:
            if child.type == "identifier":
                return (None, node_text(child))
    return None


def _object_reference(node: Node) -> tuple[str | None, str] | None:
    schema_node = node.child_by_field_name("schema")
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        return (node_text(schema_node) if schema_node is not None else None, node_text(name_node))
    identifiers = [node_text(child) for child in node.named_children if child.type == "identifier"]
    if len(identifiers) == 1:
        return (None, identifiers[0])
    if len(identifiers) >= 2:
        return (identifiers[-2], identifiers[-1])
    return None


def _routine_parameters(node: Node) -> tuple[Parameter, ...]:
    result: list[Parameter] = []
    for child in _walk(node):
        if child.type != "function_argument":
            continue
        named = child.named_children
        if not named:
            continue
        name = node_text(named[0])
        type_ref = TypeRef(node_text(named[1])) if len(named) > 1 else None
        default = next(
            (
                node_text(named[index + 1])
                for index, item in enumerate(named[:-1])
                if item.type == "keyword_default"
            ),
            None,
        )
        result.append(Parameter(name=name, type_ref=type_ref, default=default))
    return tuple(result)


def _add_dependencies(
    node: Node,
    source_id: str,
    declared: tuple[str | None, str],
    module_id: str,
    file_path: str,
    graph: CodeGraph,
) -> tuple[set[str], bool]:
    incomplete = node.has_error
    skipped_declaration = False
    seen: set[str] = set()
    children = _walk(node)
    # Recovery can consume the closing $$ as the end of an identifier. Let
    # the statement scanner check the delimiter before accepting those names.
    if node.has_error and any(c.type == "dollar_quote" and c.is_missing for c in children):
        return seen, True
    ignored = set()
    if node.has_error or any(child.type == "cte" for child in children):
        ignored = _native_non_tables(node)
    for child in children:
        if child.type != "object_reference" or child.start_byte in ignored:
            continue
        reference = _object_reference(child)
        if reference is None:
            continue
        if not skipped_declaration and reference == declared:
            skipped_declaration = True
            continue
        if not _is_relation_reference(child):
            # The grammar can parse ONLY (name) as a function even in a
            # clean list whose other tables have native source locations.
            if reference[1].upper() == "ONLY":
                incomplete = True
            continue
        target_id = _sql_reference_id(graph, module_id, *reference)
        if target_id == source_id or target_id in seen:
            continue
        seen.add(target_id)
        graph.edges.append(
            CodeEdge(
                source_id=source_id,
                target_id=target_id,
                kind=EdgeKind.CORRESPONDS_TO,
                confidence=EdgeConfidence.CERTAIN,
                location=make_location(child, file_path),
                attributes=(("relationship", "sql_dependency"),),
            )
        )
    return seen, incomplete


def _is_relation_reference(node: Node) -> bool:
    """Return true for references used as query relations rather than calls."""
    parent = node.parent
    # INSERT INTO and DELETE FROM contain the target directly.
    if parent is not None and parent.type in {"insert", "from"}:
        return True
    # MERGE places both simple operands directly on the statement.
    if parent is not None and parent.type == "statement":
        previous = node.prev_named_sibling
        return (
            previous is not None
            and previous.type in {"keyword_into", "keyword_using"}
            and any(child.type == "keyword_merge" for child in parent.named_children)
        )
    while parent is not None:
        # A field qualifier in a nested SELECT does not name the enclosing
        # FROM item. A real inner table reaches its own relation node first.
        if parent.type in {"invocation", "subquery"}:
            return False
        if parent.type == "relation":
            return True
        parent = parent.parent
    return False


def _sql_id(module_id: str, schema: str | None, name: str) -> str:
    qualified = f"{schema}.{name}" if schema else name
    return f"{module_id}:{qualified}"


def _disambiguate_sql_id(graph: CodeGraph, unit_id: str, kind: NodeKind) -> str:
    existing = graph.nodes.get(unit_id)
    if existing is None or existing.kind is kind:
        return unit_id
    return f"{unit_id}#{kind.value}"


def _sql_reference_id(graph: CodeGraph, module_id: str, schema: str | None, name: str) -> str:
    # Relation identity is independent of the callable namespace. Matching is
    # repeated after all declarations are known, including later files.
    return _sql_id(module_id, schema, name)


_Token = tuple[str, int, int]


def _join_parentheses(tokens: list[_Token]) -> list[int]:
    """Find grouping parentheses around joined relations, excluding subqueries."""
    stack: list[int] = []
    groups: set[int] = set()
    joins: set[int] = set()
    offsets: list[int] = []
    for i, (raw, start, _) in enumerate(tokens):
        word = raw.upper()
        if word == "(":
            if i and (tokens[i - 1][0].upper() in {"FROM", "JOIN"} or i - 1 in groups):
                groups.add(i)
            stack.append(i)
        elif word == ")":
            if not stack:
                return []
            opening = stack.pop()
            if opening in groups and opening in joins:
                offsets.extend((tokens[opening][1], start))
        elif stack and word == "JOIN":
            joins.add(stack[-1])
        elif stack and word in {"SELECT", "WITH", "VALUES"}:
            groups.discard(stack[-1])
    return [] if stack else offsets


def _recover_joined_views(parser: Parser, source: bytes) -> Iterator[Node]:
    """Reparse grouped joins that truncate views in the pinned grammar."""
    masked = bytearray(source)
    bounds: dict[int, int] = {}
    # One character per byte keeps token positions aligned with tree-sitter.
    for tokens in _statements(source.decode("latin1")):
        if tokens[0][0].upper() != "CREATE" or "VIEW" not in [t[0].upper() for t in tokens[:6]]:
            continue
        offsets = _join_parentheses(tokens)
        if not offsets:
            continue
        for offset in offsets:
            masked[offset] = ord(" ")
        start = tokens[0][1]
        end = tokens[-2 if tokens[-1][0] == ";" else -1][2]
        bounds[start] = start + len(masked[start:end].rstrip())
    if not bounds:
        return
    for node in _walk(parser.parse(bytes(masked)).root_node):
        if (
            _DECLARATIONS.get(node.type) == NodeKind.VIEW
            and not node.has_error
            and bounds.get(node.start_byte) == node.end_byte
        ):
            yield node


def _recover_triggers(parser: Parser, source: bytes, triggers: dict[int, Node]) -> None:
    """Reparse top-level registrations swallowed by an earlier quoted routine."""
    masked = None
    for tokens in _statements(source.decode("latin1")):
        if tokens[0][0].upper() != "CREATE" or not any(
            token[0].upper() == "TRIGGER" for token in tokens[1:5]
        ):
            continue
        start, end = tokens[0][1], tokens[-1][2]
        stop = tokens[-2][2] if tokens[-1][0] == ";" else end
        if start in triggers and triggers[start].end_byte == stop:
            continue
        if masked is None:
            # Keep the original line numbers and byte columns in one reparse.
            spaces = bytes(i if i == 10 else 32 for i in range(256))
            masked = bytearray(source.translate(spaces))
        masked[start:end] = source[start:end]
    if masked is None:
        return
    for node in _walk(parser.parse(bytes(masked)).root_node):
        # The ordinary extraction pass still requires an exact statement span.
        if node.type == "create_trigger" and not node.has_error:
            triggers[node.start_byte] = node


def _extract_routines(
    source: bytes,
    file_path: str,
    module_id: str,
    graph: CodeGraph,
    *,
    native_nodes: dict[int, Node],
    triggers: dict[int, Node],
) -> None:
    """Keep routines and trigger registrations within their top-level statement."""
    text = source.decode("utf-8", errors="replace")
    previous = byte_start = 0
    for tokens in _statements(text):
        header = _routine_header(tokens)
        if header is None and not triggers:
            continue
        start, end = tokens[0][1], tokens[-1][2]
        # Lexical offsets are characters. Tree-sitter uses UTF-8 bytes.
        byte_start += len(text[previous:start].encode())
        previous = start
        stop = tokens[-2][2] if len(tokens) > 1 and tokens[-1][0] == ";" else end
        byte_end = byte_start + len(text[start:stop].encode())
        if header is None:
            trigger = triggers.get(byte_start)
            if trigger is not None and trigger.end_byte == byte_end:
                _collect_trigger(trigger, file_path, graph)
            continue
        kind, schema, name, cursor = header
        end_params = _parameter_end(tokens, cursor)
        if end_params == cursor:
            continue
        options = tokens[end_params + 1 :]
        native = native_nodes.get(byte_start)
        # Error recovery may absorb following declarations or stop inside a
        # quoted body. Only trust a native routine with the same lexical bounds.
        if native is not None and native.end_byte != byte_end:
            native = None
        location = (
            make_location(native, file_path)
            if native
            else SourceLocation(
                file_path,
                text.count("\n", 0, start) + 1,
                text.count("\n", 0, end) + 1,
                len(text[text.rfind("\n", 0, start) + 1 : start].encode("utf-8")),
                len(text[text.rfind("\n", 0, end) + 1 : end].encode("utf-8")),
            )
        )
        if kind == NodeKind.FUNCTION and end_params == cursor + 1:
            graph._parse_state.sql_functions[location] = SQLFunction(
                _identifier(schema or ""),
                _identifier(name),
                _returns_trigger(options[:5]),
            )
        if native is not None:
            _extract_declaration(
                native,
                kind,
                file_path,
                module_id,
                graph,
                routine_options=options,
            )
            continue
        unit_id = _add_routine(
            graph,
            CodeUnit(
                id=_sql_id(module_id, schema, name),
                name=name,
                kind=kind,
                location=location,
                parameters=_recovered_parameters(tokens[cursor + 1 : end_params]),
                attributes=(("sql_schema", schema or ""),),
            ),
        )
        container = f"{module_id}:{schema}" if schema else module_id
        add_contains_edge(graph, container if container in graph.nodes else module_id, unit_id)
        _routine_dependencies(_routine_body(options), unit_id, module_id, graph)


def _returns_trigger(tokens: list[_Token]) -> bool:
    """Require the scalar pseudo-type in a function's written return clause."""
    if not tokens or tokens[0][0].upper() != "RETURNS":
        return False
    result = [_identifier(token[0]) for token in tokens[1:]]
    if result[:2] == ["pg_catalog", "."]:
        result = result[2:]
    return result[:1] == ["trigger"] and (
        len(result) == 1 or result[1] not in {".", "[", "array", "(", "%"}
    )


def _collect_trigger(node: Node, path: str, graph: CodeGraph) -> None:
    """Read the handler after EXECUTE, skipping any constraint's FROM relation."""
    parts = [c for c in node.named_children if not c.is_extra]
    fields = {n.type: i for i, n in enumerate(parts)}
    if not {"keyword_trigger", "keyword_on", "keyword_execute"} <= fields.keys():
        return
    name = parts[fields["keyword_trigger"] + 1]
    relation = parts[fields["keyword_on"] + 1]
    tail = parts[fields["keyword_execute"] + 1 :]
    if len(tail) < 2 or tail[0].type not in {"keyword_function", "keyword_procedure"}:
        return
    handler = tail[1]
    if handler.type != "object_reference" or handler.child_by_field_name("database"):
        return
    target = _object_reference(handler)
    if not target:
        return
    schema, function = target
    graph._parse_state.sql_triggers.append(
        SQLTrigger(
            make_location(node, path),
            node_text(name),
            node_text(relation),
            node_text(handler),
            len(node.children_by_field_name("parameter")),
            _identifier(schema) if schema else None,
            _identifier(function),
        )
    )


def _routine_header(tokens: list[_Token]) -> tuple[NodeKind, str | None, str, int] | None:
    words = [token[0].upper() for token in tokens[:5]]
    offset = 3 if words[:3] == ["CREATE", "OR", "REPLACE"] else 1
    if not words or words[0] != "CREATE" or len(tokens) <= offset:
        return None
    kinds = {"FUNCTION": NodeKind.FUNCTION, "PROCEDURE": NodeKind.PROCEDURE}
    kind = kinds.get(words[offset])
    qualified = _routine_name(tokens, offset + 1)
    return (kind, *qualified) if kind is not None and qualified is not None else None


def _routine_name(tokens: list[_Token], cursor: int) -> tuple[str | None, str, int] | None:
    if cursor >= len(tokens):
        return None
    name, schema = tokens[cursor][0], None
    cursor += 1
    if cursor + 1 < len(tokens) and tokens[cursor][0] == ".":
        schema, name = name, tokens[cursor + 1][0]
        cursor += 2
    return (schema, name, cursor) if cursor < len(tokens) and tokens[cursor][0] == "(" else None


def _parameter_end(tokens: list[_Token], cursor: int) -> int:
    depth = 0
    for index in range(cursor, len(tokens)):
        if tokens[index][0] == "(":
            depth += 1
        elif tokens[index][0] == ")":
            depth -= 1
            if depth == 0:
                return index
    return cursor


def _routine_body(body: list[_Token]) -> list[_Token]:
    """Exclude routine options such as SET work_mem FROM CURRENT."""
    for index, token in enumerate(body[:-1]):
        word = token[0].upper()
        if word == "RETURN" or (word == "BEGIN" and body[index + 1][0].upper() == "ATOMIC"):
            return body[index:]
        if word != "AS":
            continue
        literal = body[index + 1][0]
        # LANGUAGE can follow AS. A C routine's library name, for example,
        # uses the same quoting syntax but contains no SQL.
        sql = any(
            key.upper() == "LANGUAGE"
            and (value in {"'sql'", "'plpgsql'"} or _identifier(value) in {"sql", "plpgsql"})
            for (key, _, _), (value, _, _) in pairwise(body)
        )
        if not sql:
            return []
        if literal.startswith("'"):
            if not literal.endswith("'") or literal.count("'") % 2:
                return []
            # A continuation can split even a table name across literals.
            if index + 2 < len(body) and body[index + 2][0].startswith("'"):
                return []
            return list(_tokens(literal[1:-1].replace("''", "'")))
        if (tag := _dollar_quote_tag(literal, 0)) and literal.endswith(tag):
            return list(_tokens(literal[len(tag) : -len(tag)]))
        break
    return []


def _cte_reads(body: list[_Token], positions: set[int]) -> Iterator[tuple[int, int]]:
    """Yield (relation marker, identifier offset) for local WITH references."""
    if not any(token.upper() == "WITH" for token, _, _ in body):
        return
    words = [word.upper() for word, _, _ in body]
    # A reverse pass pairs parentheses and bounds each WITH by its containing
    # query. Jumping over balanced groups keeps deeply nested CTEs linear.
    limits = [len(words)]
    closes: dict[int, int] = {}
    starts: dict[int, list[tuple[str, int]]] = {}
    for index in reversed(range(len(words))):
        word = words[index]
        if word == ";":
            limits = [index]
        elif word == ")":
            limits.append(index)
        elif word == "(" and len(limits) > 1:
            closes[index] = limits.pop()
        elif word == "WITH":
            cursor = index + 1
            recursive = words[cursor : cursor + 1] == ["RECURSIVE"]
            if recursive:
                cursor += 1
            while cursor < limits[-1] and re.fullmatch(_IDENTIFIER, body[cursor][0]):
                name = _identifier(body[cursor][0])
                cursor += 1
                if cursor in closes:  # Optional output column list.
                    cursor = closes[cursor] + 1
                if words[cursor : cursor + 1] != ["AS"]:
                    break
                cursor += 1
                if words[cursor : cursor + 2] == ["NOT", "MATERIALIZED"]:
                    cursor += 2
                elif words[cursor : cursor + 1] == ["MATERIALIZED"]:
                    cursor += 1
                if cursor not in closes:
                    break
                cursor = closes[cursor] + 1
                # Nonrecursive definitions see only preceding siblings.
                start = index if recursive else cursor
                starts.setdefault(start, []).append((name, limits[-1]))
                if words[cursor : cursor + 1] != [","]:
                    break
                cursor += 1

    visible: dict[str, int] = {}
    for index, word in enumerate(words[:-1]):
        for name, end in starts.get(index, ()):
            # A nested namesake must not shorten an outer binding.
            visible[name] = max(visible.get(name, 0), end)
        if (
            index not in positions
            or word in {"INTO", "UPDATE"}
            or (word == "FROM" and index and words[index - 1] == "DELETE")
        ):
            continue
        cursor = _relation_start(body, index)
        if cursor < len(body) and words[cursor + 1 : cursor + 2] != ["."]:
            name, offset, _ = body[cursor]
            if visible.get(_identifier(name), 0) > index:
                yield index, offset


def _update_action(body: list[_Token], index: int) -> bool:
    """Row locks, conflict actions and MERGE actions name no new table."""
    previous = body[index - 1][0].upper() if index else ""
    return previous in {"FOR", "KEY", "DO"} or (
        previous == "THEN" and body[index + 1][0].upper() == "SET"
    )


def _rows_from(body: list[_Token], index: int) -> bool:
    return (
        body[index][0].upper() == "ROWS"
        and index + 1 < len(body)
        and body[index + 1][0].upper() == "FROM"
    )


def _native_non_tables(node: Node) -> set[int]:
    """Exclude local reads and misparsed relation names at their exact byte offsets."""
    sites: set[int] = set()
    for clause in node.named_children:
        if clause.type not in {"function_body", "procedure_body", "create_query"}:
            continue
        # Scan inside a dollar literal, or across a BEGIN ATOMIC block. An
        # ERROR node can split a lock clause between separate statements.
        # Exclude both delimiters. Otherwise the lexer treats the closing tag
        # as another opening tag and looks for its end beyond the body.
        quotes = [n for n in clause.named_children if n.type == "dollar_quote"]
        start = quotes[0].end_byte if quotes else clause.start_byte
        end = quotes[-1].start_byte if len(quotes) > 1 else clause.end_byte
        text = (clause.text or b"")[start - clause.start_byte : end - clause.start_byte].decode()
        body = list(_tokens(text))
        positions = set(_relation_keywords(body))
        offsets = {offset for _, offset in _cte_reads(body, positions)}
        if node.has_error:
            # Recovery can attach a second lock alias or window name to FROM.
            for i, token in enumerate(body[:-1]):
                if token[0] == "," and i not in positions:
                    offsets.add(body[i + 1][1])
                elif _rows_from(body, i):
                    offsets.add(token[1])
        offsets.update(
            body[i + 1][1]
            for i, token in enumerate(body[:-1])
            if token[0].upper() == "UPDATE" and _update_action(body, i)
        )
        previous, position = 0, start
        for offset in sorted(offsets):
            position += len(text[previous:offset].encode())
            previous = offset
            sites.add(position)
    return sites


def _relation_start(body: list[_Token], index: int) -> int:
    """Look through grouping parentheses and ONLY before a table name."""
    cursor = index + 1
    while cursor < len(body) and body[cursor][0] == "(":
        cursor += 1
    if cursor < len(body) and body[cursor][0].upper() == "ONLY":
        cursor += 1
        if cursor < len(body) and body[cursor][0] == "(":
            cursor += 1
    return cursor


def _relation_operand(body: list[_Token], index: int) -> tuple[str | None, str] | None:
    """Read a possible relation operand in a routine."""
    cursor = _relation_start(body, index)
    if cursor >= len(body) or not re.fullmatch(_IDENTIFIER, body[cursor][0]):
        return None
    word = body[cursor][0].upper()
    # Subqueries are scanned separately. ROWS FROM introduces functions.
    if (
        word == "LATERAL"
        or (body[index + 1][0] == "(" and word in {"SELECT", "WITH", "VALUES", "TABLE"})
        or _rows_from(body, cursor)
    ):
        return None
    schema, name = None, body[cursor][0]
    cursor += 1
    if cursor < len(body) and body[cursor][0] == ".":
        cursor += 1
        if cursor >= len(body) or not re.fullmatch(_IDENTIFIER, body[cursor][0]):
            return None
        schema, name = name, body[cursor][0]
        cursor += 1
    # INSERT INTO can have a column list at the same position as call arguments.
    if body[index][0].upper() != "INTO" and cursor < len(body) and body[cursor][0] == "(":
        return None
    return schema, name


_SOURCE_LIST_END = {
    "WHERE",
    "GROUP",
    "HAVING",
    "WINDOW",
    "UNION",
    "INTERSECT",
    "EXCEPT",
    "ORDER",
    "LIMIT",
    "OFFSET",
    "FETCH",
    "FOR",
    "INTO",
    "RETURNING",
    "DO",
    "SELECT",
    "LOOP",
}


def _relation_keywords(body: list[_Token]) -> Iterator[int]:
    """Yield positions introducing relations, including source-list commas."""
    expressions: list[str] = []
    cursor_command = False
    sources: set[int] = set()
    pending_using: dict[int, str] = {}
    for index, token in enumerate(body[:-1]):
        word = token[0].upper()
        previous = body[index - 1][0].upper() if index else ""
        if word == ";":
            cursor_command = False
            sources.clear()
            pending_using.clear()
        elif word in {"FETCH", "MOVE"} and previous in {"", ";", "BEGIN", "THEN", "ELSE", "LOOP"}:
            cursor_command = True
        elif word in {"(", "["}:
            expressions.append(previous)
        elif word in {")", "]"} and expressions:
            sources.discard(len(expressions))
            pending_using.pop(len(expressions), None)
            expressions.pop()
        depth = len(expressions)
        # Each subquery has its own FROM list. Keep the outer one active
        # across functions, expressions, aliases and parenthesized joins.
        if word == "," and depth in sources:
            yield index
            continue
        # An unreserved name such as loop may also be a table or alias.
        if (
            word in _SOURCE_LIST_END
            and previous not in {".", "AS", ",", "FROM", "JOIN", "USING", "ONLY"}
            and body[index + 1][0] != ","
        ):
            sources.discard(depth)
        # DELETE accepts a list of USING sources. MERGE takes a single source.
        # Neither a JOIN column list nor EXECUTE arguments introduce tables.
        if (previous, word) in {("DELETE", "FROM"), ("MERGE", "INTO")}:
            pending_using[depth] = previous
        if word == "USING" and depth in pending_using:
            if pending_using.pop(depth) == "DELETE":
                sources.add(depth)
            yield index
        if word not in {"FROM", "JOIN", "UPDATE", "INTO"} or previous in {".", "AS"}:
            continue
        # SELECT INTO names local variables. EXTRACT and similar expressions
        # use FROM to introduce a value, not a relation.
        if word == "INTO" and previous not in {"INSERT", "MERGE"}:
            continue
        if word == "UPDATE" and _update_action(body, index):
            continue
        if word == "FROM":
            if cursor_command and not expressions:
                continue
            if expressions and expressions[-1] in {"EXTRACT", "SUBSTRING", "TRIM", "OVERLAY"}:
                continue
            # DISTINCT alone can be a column label, as in SELECT id AS distinct FROM t.
            if previous == "DISTINCT":
                before = [t[0].upper() for t in body[max(0, index - 3) : index - 1]]
                if before[-1:] == ["IS"] or before == ["IS", "NOT"]:
                    continue
            if previous != "DELETE":
                sources.add(depth)
        yield index


def _routine_dependencies(
    body: list[_Token], unit_id: str, module_id: str, graph: CodeGraph, seen: set[str] | None = None
) -> None:
    if seen is None:
        seen = set()
    positions = list(_relation_keywords(body))
    local_reads = {i for i, _ in _cte_reads(body, set(positions))}
    for index in positions:
        if index in local_reads:
            continue
        operand = _relation_operand(body, index)
        if operand is None:
            continue
        target = _sql_reference_id(graph, module_id, *operand)
        if target not in seen:
            seen.add(target)
            graph.edges.append(
                CodeEdge(
                    unit_id,
                    target,
                    EdgeKind.CORRESPONDS_TO,
                    confidence=EdgeConfidence.INFERRED,
                    attributes=(("relationship", "sql_dependency"),),
                )
            )


def _dollar_quote_tag(text: str, index: int) -> str | None:
    match = re.match(r"\$[A-Za-z_][A-Za-z_0-9]*\$|\$\$", text[index:])
    return match.group(0) if match else None


def _materialize_sql_dependency_targets(graph: CodeGraph, file_path: str) -> None:
    for edge in graph.edges:
        if edge.kind != EdgeKind.CORRESPONDS_TO or edge.target_id in graph.nodes:
            continue
        graph.nodes[edge.target_id] = CodeUnit(
            id=edge.target_id,
            name=edge.target_id.rsplit(":", 1)[-1],
            kind=NodeKind.PROXY,
            location=edge.location or SourceLocation(file_path, 0, 0),
            origin=NodeOrigin.PROXY,
            attributes=(
                ("raw_symbol", edge.target_id),
                ("proxy_kind", "sql_relation"),
            ),
        )


def _link_cross_file_sql_dependencies(graph: CodeGraph) -> None:
    by_name: dict[tuple[str, str], list[str]] = {}
    for node_id, unit in graph.nodes.items():
        if unit.kind not in {NodeKind.TABLE, NodeKind.VIEW}:
            continue
        schema = str(dict(unit.attributes).get("sql_schema", ""))
        by_name.setdefault((_identifier(schema), _identifier(unit.name)), []).append(node_id)
    rewritten: list[CodeEdge] = []
    for edge in graph.edges:
        if edge.kind != EdgeKind.CORRESPONDS_TO:
            rewritten.append(edge)
            continue
        attributes = dict(edge.attributes)
        qualified = str(
            attributes.get(
                "sql_reference", edge.target_id.rsplit(":", 1)[-1].removesuffix("#relation")
            )
        )
        pieces = re.findall(_IDENTIFIER, qualified)
        key = (
            (_identifier(pieces[-2]) if len(pieces) > 1 else "", _identifier(pieces[-1]))
            if pieces
            else ("", "")
        )
        matches = by_name.get(key, [])
        local = [
            candidate
            for candidate in matches
            if candidate.split(":", 1)[0] == edge.source_id.split(":", 1)[0]
        ]
        candidates = local or matches
        attributes["sql_reference"] = qualified
        unresolved = edge.target_id
        existing = graph.nodes.get(unresolved)
        if existing is not None and existing.kind not in {
            NodeKind.TABLE,
            NodeKind.VIEW,
            NodeKind.PROXY,
        }:
            unresolved += "#relation"
        rewritten.append(
            dataclasses.replace(
                edge,
                target_id=candidates[0] if len(candidates) == 1 else unresolved,
                attributes=tuple(attributes.items()),
            )
        )
    graph.edges = rewritten


def _walk(root: Node) -> list[Node]:
    result: list[Node] = []
    stack = list(reversed(root.named_children))
    while stack:
        node = stack.pop()
        result.append(node)
        stack.extend(reversed(node.named_children))
    return result


_IDENTIFIER = r'"(?:[^"\n]|"")+"|[A-Za-z_][\w$]*'


def _identifier(raw: str) -> str:
    return (
        raw[1:-1].replace('""', '"') if raw.startswith('"') and raw.endswith('"') else raw.lower()
    )


def _add_routine(graph: CodeGraph, unit: CodeUnit) -> str:
    signature = ",".join(
        _identifier(parameter.type_ref.name if parameter.type_ref else parameter.name)
        for parameter in unit.parameters
    )
    schema = dict(unit.attributes).get("sql_schema", "")
    for old in list(graph.nodes.values()):
        if _same_routine(old, unit, schema, signature):
            repair_body_edges(graph)
            graph.nodes[old.id] = dataclasses.replace(
                unit, id=old.id, attributes=(*unit.attributes, ("sql_signature", signature))
            )
            _remove_routine_edges(graph, old.id)
            return old.id
    return add_callable(
        graph,
        dataclasses.replace(unit, attributes=(*unit.attributes, ("sql_signature", signature))),
    )


def _remove_routine_edges(graph: CodeGraph, ident: str) -> None:
    graph.edges[:] = [
        edge
        for edge in graph.edges
        if edge.source_id != ident
        and not (edge.kind == EdgeKind.CONTAINS and edge.target_id == ident)
    ]


def _same_routine(old: CodeUnit, unit: CodeUnit, schema: object, signature: str) -> bool:
    attributes = dict(old.attributes)
    return (
        old.kind == unit.kind
        and _identifier(old.name) == _identifier(unit.name)
        and _identifier(str(attributes.get("sql_schema", ""))) == _identifier(str(schema))
        and attributes.get("sql_signature") == signature
    )


_SQL_TOKEN = re.compile(r"[A-Za-z_][\w$]*|[0-9]+(?:\.[0-9]+)?")


def _tokens(text: str) -> Iterator[tuple[str, int, int]]:
    """Yield lexical tokens and character spans; skip nested SQL comments."""
    index = 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        start = index
        if text.startswith("--", index):
            end = text.find("\n", index)
            index = len(text) if end < 0 else end + 1
            continue
        if text.startswith("/*", index):
            index = _comment_end(text, index)
            continue
        tag = _dollar_quote_tag(text, index) if text[index] == "$" else None
        if tag:
            end = text.find(tag, index + len(tag))
            index = len(text) if end < 0 else end + len(tag)
        elif text[index] in "'\"":
            index = _quoted_end(text, index)
        else:
            match = _SQL_TOKEN.match(text, index)
            index += len(match.group(0)) if match else 1
        yield text[start:index], start, index


def _statements(text: str) -> Iterator[list[tuple[str, int, int]]]:
    statement = []
    parentheses, atomic = 0, 0
    previous = ""
    for token in _tokens(text):
        value = token[0].upper()
        statement.append(token)
        if value == "(":
            parentheses += 1
        elif value == ")":
            parentheses -= 1
        elif (value == "ATOMIC" and previous == "BEGIN") or (value == "CASE" and atomic):
            atomic += 1
        elif value == "END" and atomic:
            atomic -= 1
        if value == ";" and parentheses == 0 and atomic == 0:
            yield statement
            statement = []
        previous = value
    if statement:
        yield statement


def _recovered_parameters(tokens: list[tuple[str, int, int]]) -> tuple[Parameter, ...]:
    parts: list[list[str]] = [[]]
    depth = 0
    for lexeme, _, _ in tokens:
        if lexeme == "," and depth == 0:
            parts.append([])
        else:
            parts[-1].append(lexeme)
        if lexeme in {"(", "["}:
            depth += 1
        elif lexeme in {")", "]"}:
            depth -= 1
    result = []
    for index, words in enumerate(parts):
        if not words:
            continue
        if words[0].upper() in {"IN", "OUT", "INOUT", "VARIADIC"}:
            words = words[1:]
        if not words:
            continue
        default = None
        for position, word in enumerate(words):
            if word.upper() in {"DEFAULT", "="}:
                default = " ".join(words[position + 1 :])
                words = words[:position]
                break
        if not words:
            continue
        name = words[0] if len(words) > 1 else f"$arg{index}"
        type_name = " ".join(words[1:] if len(words) > 1 else words)
        result.append(Parameter(name, TypeRef(type_name), default=default))
    return tuple(result)


def _comment_end(text: str, index: int) -> int:
    depth, index = 1, index + 2
    while index < len(text) and depth:
        if text.startswith("/*", index):
            depth, index = depth + 1, index + 2
        elif text.startswith("*/", index):
            depth, index = depth - 1, index + 2
        else:
            index += 1
    return index


def _quoted_end(text: str, index: int) -> int:
    quote, index = text[index], index + 1
    while index < len(text):
        if text[index] == quote:
            index += 1
            if index >= len(text) or text[index] != quote:
                break
        elif text[index] == "\\" and quote == "'":
            index += 1
        index += 1
    return index
