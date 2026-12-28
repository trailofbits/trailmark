"""Error evidence for database routines, policies, formal languages and schemas.

Only executable operations can unwind a call. Keep specification clauses,
verification obligations and declared wire types as terminal source evidence.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace
from itertools import pairwise

from tree_sitter import Node

from trailmark.models.annotations import AnnotationKind
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.error_trace import (
    FORMAL_LANGUAGES,
    SCHEMA_LANGUAGES,
    ErrorSignal,
    HandlerExit,
)
from trailmark.models.exceptions import ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._binding_index import syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._exceptions import _Owners

_CERTAIN = EdgeConfidence.CERTAIN
_UNCERTAIN = EdgeConfidence.UNCERTAIN


def _schema(unit: CodeUnit, language: str) -> Iterator[ErrorSignal]:
    role = dict(unit.attributes).get("schema_role")
    if language == "thrift":
        for event in unit.exception_events:
            if event.kind == ExceptionEventKind.DECLARES:
                for name in [ref.name for ref in event.types] or [None]:
                    yield ErrorSignal(
                        event.location,
                        "throws",
                        event.expression,
                        "declared_exception",
                        event.confidence,
                        name,
                    )
    elif unit.return_type:
        name = unit.return_type.name
        if language == "graphql" and role in {"root_operation", "field"} and "!" in name:
            yield ErrorSignal(unit.location, "non_null", name, "schema_contract", _CERTAIN)
        if language == "proto" and role == "rpc" and name.lstrip(".") == "google.rpc.Status":
            yield ErrorSignal(unit.location, "status_result", name, "schema_contract", _CERTAIN)


def _contracts(unit: CodeUnit, graph: CodeGraph) -> Iterator[ErrorSignal]:
    attrs = dict(unit.attributes)
    role = attrs.get("declaration_role", attrs.get("lean_declaration"))
    if role in {"theorem", "lemma", "goal", "query"}:
        yield ErrorSignal(unit.location, str(role), unit.name, "proof_obligation", _CERTAIN)
    for clause in graph.annotations.get(unit.id, ()):
        if clause.location is None:
            continue
        if clause.keyword == "expect" and graph.language == "dafny" and attrs.get("executable"):
            yield ErrorSignal(clause.location, "expect", clause.description, "possible_halt")
        elif clause.keyword == "raises" and graph.language == "whyml":
            yield ErrorSignal(
                clause.location, "raises", clause.description, "declared_exception", _CERTAIN
            )
        elif clause.kind == AnnotationKind.ASSERTION:
            yield ErrorSignal(
                clause.location, "assert", clause.description, "proof_obligation", _CERTAIN
            )


def _try_regions(root: Node, path: str, graph: CodeGraph) -> Iterator[tuple[str, HandlerExit]]:
    """Protect the try body only. A raise in a handler goes to the enclosing try."""
    owners = _Owners(graph, path)
    for node in syntax_nodes(root, frozenset({"try_expression"})):
        parts = [c for c in node.named_children if not c.is_extra]
        if len(parts) < 2 or parts[1].type not in {"match_case", "match_branch"}:
            continue
        owner = owners.owner(node)
        if owner and dict(owner.attributes).get("executable"):
            handler = make_location(parts[1], path)
            yield (
                owner.id,
                HandlerExit(
                    handler,
                    "unknown",
                    handler,
                    protected_region=make_location(parts[0], path),
                    match="unknown",
                ),
            )


def _applications(root: Node, path: str, graph: CodeGraph) -> Iterator[tuple[str, ErrorSignal]]:
    """Use each frontend's unbound application sites, excluding lexical shadowing."""
    lean = graph.language == "lean"
    declarations = {u.name for u in graph.nodes.values() if u.kind == NodeKind.FUNCTION}
    sites: dict[SourceLocation, str] = {}
    for edge in graph.edges:
        if not edge.location:
            continue
        attrs = dict(edge.attributes)
        if lean:
            if edge.kind == EdgeKind.CALLS and not attrs.get("binding_blocked"):
                sites[edge.location] = edge.source_id
        elif attrs.get("reference_context") in {"body", "argument"}:
            pending = graph._parse_state.reference(edge)
            if pending and pending.application and not pending.bound_application:
                sites[edge.location] = edge.source_id

    names = {"throw", "throwError", "panic!"} if lean else {"raise", "failwith"}
    for node in syntax_nodes(root, frozenset({"app" if lean else "application_expression"})):
        head = node.child_by_field_name("fn" if lean else "function")
        if not head or head.type != "identifier" or node.has_error:
            continue
        name = node_text(head)
        if name not in names or name in declarations:
            continue
        owner = sites.get(make_location(node if lean else head, path))
        if not owner:
            continue
        attrs = dict(graph.nodes[owner].attributes)
        if lean and attrs.get("lean_declaration") in {"theorem", "lemma"}:
            continue
        if not lean and not attrs.get("executable"):
            continue
        argument = node.child_by_field_name("argument")
        error_type = (
            node_text(argument) if argument and argument.type == "constructor_identifier" else None
        )
        panic = name == "panic!"
        outcome = "possible_panic" if panic else None
        yield (
            owner,
            ErrorSignal(
                make_location(node, path),
                "panic" if panic else "throw",
                node_text(node),
                outcome,
                _UNCERTAIN,
                error_type,
            ),
        )


def _whyml(root: Node, path: str, graph: CodeGraph) -> Iterator[tuple[str, ErrorSignal]]:
    # The frontend already separates executable references from ghost expressions,
    # specification clauses, proof annotations and ghost local bindings.
    sites = {
        edge.location: edge.source_id
        for edge in graph.edges
        if dict(edge.attributes).get("reference_context") in {"body", "argument"}
    }
    for node in syntax_nodes(root, frozenset({"raise_expression"})):
        head = node.child_by_field_name("body")
        while head and head.type in {"parenthesized_expression", "application"}:
            head = head.named_child(0)
        if (
            not head
            or node.has_error
            or head.type not in {"constructor_identifier", "qualified_identifier"}
        ):
            continue
        owner = sites.get(make_location(head, path))
        if not owner or not dict(graph.nodes[owner].attributes).get("executable"):
            continue
        yield (
            owner,
            ErrorSignal(
                make_location(node, path),
                "throw",
                node_text(node),
                confidence=_CERTAIN,
                error_type=node_text(head),
            ),
        )


def _rego(root: Node, path: str, graph: CodeGraph) -> Iterator[tuple[str, ErrorSignal]]:
    # A logical rule may aggregate clauses from several source files.
    clauses = {u.location: u.id for u in graph.nodes.values() if u.name == "$clause"}
    for node in syntax_nodes(root, frozenset({"expr_infix"})):
        if node.has_error or node.named_child_count != 3:
            continue
        _, op, divisor = node.named_children
        if node_text(op) not in {"/", "%"} or node_text(divisor) != "0":
            continue
        rule = node.parent
        while rule and rule.type != "rule":
            rule = rule.parent
        if rule and (owner := clauses.get(make_location(rule, path))):
            yield (
                owner,
                ErrorSignal(
                    make_location(node, path),
                    "zero_divisor",
                    node_text(node),
                    "undefined_or_error",
                    _CERTAIN,
                ),
            )


def _plpgsql(
    routine: str, loc: SourceLocation, body: str, offset: int
) -> Iterator[ErrorSignal | HandlerExit]:
    from trailmark.parsers.sql.parser import _tokens

    starts = [0, *(i + 1 for i, c in enumerate(routine) if c == "\n")]

    def point(pos: int) -> tuple[int, int]:
        line = bisect_right(starts, offset + pos) - 1
        column = len(routine[starts[line] : offset + pos].encode())
        return loc.start_line + line, column + ((loc.start_col or 0) if line == 0 else 0)

    def span(start: int, end: int) -> SourceLocation:
        line, col = point(start)
        last, final = point(end)
        return SourceLocation(loc.file_path, line, last, col, final)

    tokens = list(_tokens(body))
    words = [token[0].upper() for token in tokens]
    blocks: list[int] = []
    for index, (word, following) in enumerate(pairwise(words)):
        start = tokens[index][1]
        previous = words[index - 1] if index else ""
        if word == "BEGIN" or (word == "CASE" and previous != "END"):
            blocks.append(start)
        elif word == "END" and following not in {"IF", "LOOP"} and blocks:
            blocks.pop()
        elif word == "EXCEPTION" and following == "WHEN" and blocks:
            handler = span(start, tokens[index + 1][2])
            yield HandlerExit(
                handler,
                "unknown",
                handler,
                protected_region=span(blocks[-1], start),
                match="unknown",
            )
        elif word == "RAISE" and previous in {"BEGIN", ";", "THEN", "ELSE", "LOOP"}:
            if following in {":", "=", "."}:
                continue
            end = next(
                (tokens[i][2] for i in range(index + 1, len(words)) if words[i] == ";"), None
            )
            if end is None:
                break
            diagnostic = following in {"DEBUG", "LOG", "INFO", "NOTICE", "WARNING"}
            action = "diagnostic" if diagnostic else "rethrow" if following == ";" else "throw"
            yield ErrorSignal(
                span(start, end),
                action,
                body[start:end],
                "continued" if diagnostic else None,
            )


def _sql(
    root: Node, path: str, graph: CodeGraph
) -> Iterator[tuple[str, ErrorSignal | HandlerExit]]:
    # The SQL grammar treats dollar bodies as literals or recovery regions.
    # Use the same nested-comment and quoting rules as routine extraction.
    from trailmark.parsers.sql.parser import _dollar_quote_tag, _tokens

    source = b"\n" * root.start_point.row + b" " * root.start_point.column + (root.text or b"")
    lines = source.split(b"\n")
    for unit in graph.nodes.values():
        loc = unit.location
        if unit.kind not in {NodeKind.FUNCTION, NodeKind.PROCEDURE} or loc.file_path != path:
            continue
        parts = lines[loc.start_line - 1 : loc.end_line]
        parts[-1] = parts[-1][: loc.end_col]
        parts[0] = parts[0][loc.start_col :]
        routine = b"\n".join(parts).decode()
        pairs = list(pairwise(_tokens(routine)))
        if not any(
            a.upper() == "LANGUAGE" and b.lower() == "plpgsql" for (a, _, _), (b, _, _) in pairs
        ):
            continue
        for (word, _, _), (literal, start, _) in pairs:
            if word.upper() != "AS":
                continue
            tag = _dollar_quote_tag(literal, 0)
            if not tag or not literal.endswith(tag):
                continue
            body = literal[len(tag) : -len(tag)]
            for fact in _plpgsql(routine, loc, body, start + len(tag)):
                yield unit.id, fact


def _rocq(root: Node, path: str, graph: CodeGraph) -> Iterator[tuple[str, ErrorSignal]]:
    owners = _Owners(graph, path)
    for node in syntax_nodes(root, frozenset({"fail"})):
        if node.parent and node.parent.type == "sentence" and not node.parent.has_error:
            owner = owners.owner(node)
            if owner:
                yield (
                    owner.id,
                    ErrorSignal(
                        make_location(node.parent, path),
                        "fail",
                        node_text(node.parent),
                        "expected_failure",
                        _CERTAIN,
                    ),
                )


def collect_other_errors(root: Node, path: str, graph: CodeGraph) -> None:
    """Add only source-local evidence, before directory linking or ID remapping."""
    language = graph.language
    signals: dict[str, list[ErrorSignal]] = defaultdict(list)
    exits: dict[str, list[HandlerExit]] = defaultdict(list)
    collector = {
        "lean": _applications,
        "fstar": _applications,
        "whyml": _whyml,
        "sql": _sql,
        "rego": _rego,
        "rocq": _rocq,
    }.get(language)
    if collector:
        for owner, fact in collector(root, path, graph):
            if isinstance(fact, HandlerExit):
                exits[owner].append(fact)
            else:
                signals[owner].append(fact)
    if language in {"fstar", "whyml"}:
        for owner, region in _try_regions(root, path, graph):
            exits[owner].append(region)

    for key, facts in graph.error_evidence.items():
        unit = graph.nodes[key]
        if unit.location.file_path != path:
            continue
        items = signals.get(key, [])
        handlers = exits.get(key, [])
        gaps = set(facts.gaps)
        if language in SCHEMA_LANGUAGES:
            items.extend(_schema(unit, language))
            gaps.add("schema_only")
        elif language in FORMAL_LANGUAGES or language == "lean":
            items.extend(_contracts(unit, graph))
            if language in {"rocq", "tlaplus", "tamarin", "proverif"} or any(
                s.outcome == "proof_obligation" and s.action != "assert" for s in items
            ):
                gaps.add("proof_only")
        elif language == "sql" and unit.kind in {NodeKind.FUNCTION, NodeKind.PROCEDURE}:
            gaps.add("sql_call_sites_unmodeled")
        elif language == "rego":
            # Only clauses have a single source file. The same package and rule
            # can appear in a clean file and one with a syntax error.
            if unit.name != "$clause":
                gaps.discard("source_parse_errors")
            if items:
                gaps.add("strict_builtin_errors_unknown")
        if handlers:
            gaps.add("handler_matching_unmodeled")
            handlers.sort(key=lambda h: (h.location.start_line, h.location.start_col or 0))
        if any(s.confidence == _UNCERTAIN for s in items):
            gaps.add("callee_binding_unknown")
        if items or handlers or gaps != set(facts.gaps):
            graph.error_evidence[key] = replace(
                facts,
                signals=(*facts.signals, *items),
                exits=(*facts.exits, *handlers),
                gaps=tuple(sorted(gaps)),
            )
