"""Bounded wrapper traversal with cache validity tied to depth and gray ancestry."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from trailmark.analysis._constraint_sites import (
    _bound_argument,
    _site_summary,
    _summary_from_sites,
)
from trailmark.models.constraints import (
    CallSite,
    ConstraintBoolean,
    ConstraintExpr,
    ConstraintPredicate,
    ConstraintSummary,
    ForwardedSummary,
    ParameterForward,
    ParameterRef,
    SiteContribution,
)
from trailmark.models.edges import CodeEdge, EdgeKind

if TYPE_CHECKING:
    from collections.abc import Iterator

    from trailmark.models.graph import CodeGraph
    from trailmark.models.nodes import SourceLocation

type _State = tuple[str, int]
type _Occurrence = tuple[str, SourceLocation | None]


@dataclass(frozen=True)
class _Request:
    site_id: str
    forward: ParameterForward


@dataclass(frozen=True)
class _Result:
    summary: ConstraintSummary
    touched: frozenset[_State]
    blocked_by: frozenset[_State]


@dataclass(frozen=True)
class _Task:
    state: _State
    remaining: int
    gray: frozenset[_State]
    output: dict[_Request | None, _Result]
    key: _Request | None


@dataclass(frozen=True)
class _Frame:
    task: _Task
    sites: tuple[SiteContribution, ...]
    requests: tuple[_Request, ...]
    unsupported: frozenset[str]
    results: dict[_Request | None, _Result] = field(default_factory=dict)


@dataclass(frozen=True)
class _Indexes:
    incoming: dict[str, tuple[_Occurrence, ...]]
    sites: dict[_Occurrence, CallSite]
    edges: dict[_Occurrence, tuple[CodeEdge, ...]]
    cache: dict[tuple[_State, int], list[_Result]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Context:
    graph: CodeGraph
    assumptions: tuple[str, ...]
    root: _State
    indexes: _Indexes


def _context(
    graph: CodeGraph, node_id: str, parameter: int, assumptions: tuple[str, ...]
) -> _Context:
    incoming: dict[str, set[_Occurrence]] = defaultdict(set)
    edges: dict[_Occurrence, list[CodeEdge]] = defaultdict(list)
    wanted = _forwarding_nodes(graph, node_id)
    for edge in graph.edges:
        if edge.kind == EdgeKind.CALLS and edge.target_id in wanted:
            incoming[edge.target_id].add((edge.source_id, edge.location))
    occurrences = {occurrence for values in incoming.values() for occurrence in values}
    for edge in graph.edges:
        if edge.kind == EdgeKind.CALLS and (edge.source_id, edge.location) in occurrences:
            edges[edge.source_id, edge.location].append(edge)
    return _Context(
        graph,
        assumptions,
        (node_id, parameter),
        _Indexes(
            {node: tuple(values) for node, values in incoming.items()},
            {
                (site.caller_id, site.location): site
                for site in graph.call_sites.values()
                if (site.caller_id, site.location) in occurrences
            },
            {occurrence: tuple(values) for occurrence, values in edges.items()},
        ),
    )


def _forwarding_nodes(graph: CodeGraph, node_id: str) -> set[str]:
    """Only annotated forwarding owners can become upstream summary requests."""
    return {node_id} | {
        owner
        for owner, annotations in graph.annotations.items()
        if any(
            annotation.constraint is not None and any(_references(annotation.constraint.predicate))
            for annotation in annotations
        )
    }


def _references(expression: ConstraintExpr) -> Iterator[tuple[ParameterForward, bool]]:
    pending = [(expression, False)]
    while pending:
        current, negated = pending.pop()
        if isinstance(current, ParameterForward):
            yield current, negated
        elif isinstance(current, ConstraintBoolean):
            pending.extend(
                (term, negated or current.operation == "not") for term in reversed(current.terms)
            )


def _site_requests(
    context: _Context, state: _State, contribution: SiteContribution, site: CallSite
) -> tuple[list[_Request], bool]:
    argument = _bound_argument(context.graph, state[0], site, state[1], context.assumptions)
    requests = []
    unsupported = False
    for claim in contribution.claims:
        for forward, negated in _references(claim.predicate):
            if forward.argument.index != argument:
                continue
            if negated:
                unsupported = True
            else:
                requests.append(_Request(site.id, forward))
    return requests, unsupported


def _make_frame(context: _Context, task: _Task) -> _Frame:
    node_id, parameter = task.state
    sites = tuple(
        _site_summary(
            context.graph,
            node_id,
            context.indexes.sites.get(occurrence),
            parameter,
            context.assumptions,
            occurrence=occurrence,
            edges=context.indexes.edges.get(occurrence, ()),
        )
        for occurrence in sorted(context.indexes.incoming.get(node_id, ()), key=repr)
    )
    requests = []
    unsupported = set()
    for contribution in sites:
        if contribution.call_site_id is None:
            continue
        site = context.graph.call_sites[contribution.call_site_id]
        wanted, unavailable = _site_requests(context, task.state, contribution, site)
        requests.extend(wanted)
        if unavailable:
            unsupported.add(contribution.call_site_id)
    return _Frame(task, sites, tuple(dict.fromkeys(requests)), frozenset(unsupported))


def _boundary(context: _Context, task: _Task, gap: str) -> _Result:
    node_id, parameter = task.state
    summary = ConstraintSummary(
        node_id,
        parameter,
        ConstraintBoolean("true"),
        context.assumptions,
        (gap,),
        (),
        (),
        "unknown",
    )
    cycle = frozenset({task.state}) if gap == "forwarding_cycle" else frozenset()
    return _Result(summary, cycle, cycle)


def _cached(context: _Context, task: _Task) -> _Result | None:
    for result in context.indexes.cache.get((task.state, task.remaining), ()):
        if result.blocked_by <= task.gray and result.touched & task.gray <= result.blocked_by:
            return result
    return None


def _retarget(expression: ConstraintExpr, parameter: int) -> ConstraintExpr:
    pending = [(expression, False)]
    results: list[ConstraintExpr] = []
    while pending:
        current, visited = pending.pop()
        if isinstance(current, ConstraintPredicate):
            subject = current.subject
            results.append(replace(current, subject=ParameterRef(parameter, subject.slices)))
        elif isinstance(current, ConstraintBoolean):
            if not visited:
                pending.append((current, True))
                pending.extend((term, False) for term in reversed(current.terms))
            else:
                start = len(results) - len(current.terms)
                terms = tuple(results[start:])
                del results[start:]
                results.append(ConstraintBoolean(current.operation, terms))
        else:
            raise ValueError("Forwarded summaries must contain projected parameter facts")
    return results[0]


def _receipt(summary: ConstraintSummary) -> ForwardedSummary:
    return ForwardedSummary(
        summary.node_id,
        summary.parameter,
        summary.predicate,
        summary.status,
        summary.gaps,
        assumptions=summary.assumptions,
        semantics=summary.semantics,
        call_site_ids=summary.call_site_ids,
        unblock=summary.unblock,
    )


def _forward_gaps(
    contribution: SiteContribution, results: list[tuple[_Request, _Result]], unsupported: bool
) -> set[str]:
    gaps = {gap for _, result in results for gap in result.summary.gaps}
    if unsupported or any(result.summary.status == "unknown" for _, result in results):
        gaps.add("forwarded_summary_unknown")
    profiles = {claim.semantics for claim in contribution.claims} | {
        profile for _, result in results for profile in result.summary.semantics
    }
    if len(profiles) > 1:
        gaps.add("conflicting_semantics_profiles")
    return gaps


def _finish_site(
    context: _Context,
    frame: _Frame,
    contribution: SiteContribution,
    results: list[tuple[_Request, _Result]],
) -> SiteContribution:
    site_id = contribution.call_site_id
    if not results and site_id not in frame.unsupported:
        return contribution
    projected = {
        request.forward: _retarget(result.summary.predicate, frame.task.state[1])
        for request, result in results
    }
    site = context.graph.call_sites.get(site_id or "")
    current = _site_summary(
        context.graph,
        frame.task.state[0],
        site,
        frame.task.state[1],
        context.assumptions,
        occurrence=(contribution.caller_id, contribution.location),
        forwarded=projected,
        edges=context.indexes.edges.get((contribution.caller_id, contribution.location), ()),
    )
    gaps = _forward_gaps(current, results, site_id in frame.unsupported)
    if "conflicting_semantics_profiles" in gaps:
        current = replace(current, predicate=ConstraintBoolean("true"), status="unknown")
    return replace(
        current,
        gaps=tuple(sorted(set(current.gaps) | gaps)),
        unblock=tuple(
            sorted(
                set(current.unblock)
                | {name for _, result in results for name in result.summary.unblock}
            )
        ),
        forwarded=tuple(_receipt(result.summary) for _, result in results),
    )


def _finish(context: _Context, frame: _Frame) -> None:
    grouped: dict[str, list[tuple[_Request, _Result]]] = defaultdict(list)
    for request in frame.requests:
        grouped[request.site_id].append((request, frame.results[request]))
    sites = [
        _finish_site(context, frame, site, grouped.get(site.call_site_id or "", []))
        for site in frame.sites
    ]
    node_id, parameter = frame.task.state
    summary = _summary_from_sites(
        context.graph,
        node_id,
        parameter,
        context.assumptions,
        sites,
        root=frame.task.state[0] == context.root[0],
    )
    touched = {frame.task.state}
    blocked = set()
    for result in frame.results.values():
        touched.update(result.touched)
        blocked.update(result.blocked_by)
    result = _Result(summary, frozenset(touched), frozenset(blocked & frame.task.gray))
    context.indexes.cache.setdefault((frame.task.state, frame.task.remaining), []).append(result)
    frame.task.output[frame.task.key] = result


def _enter(context: _Context, task: _Task, pending: list[_Task | _Frame]) -> None:
    if task.remaining < 0:
        task.output[task.key] = _boundary(context, task, "forwarding_depth_exceeded")
    elif task.state in task.gray:
        task.output[task.key] = _boundary(context, task, "forwarding_cycle")
    elif (result := _cached(context, task)) is not None:
        task.output[task.key] = result
    else:
        frame = _make_frame(context, task)
        pending.append(frame)
        for request in reversed(frame.requests):
            site = context.graph.call_sites[request.site_id]
            state = site.caller_id, request.forward.parameter
            pending.append(
                _Task(state, task.remaining - 1, task.gray | {task.state}, frame.results, request)
            )


def summarize_forwarded(
    graph: CodeGraph,
    node_id: str,
    parameter: int,
    assumptions: tuple[str, ...],
    *,
    max_depth: int,
) -> ConstraintSummary:
    """Use an explicit DFS stack; a cached result must be valid in the current ancestry."""
    context = _context(graph, node_id, parameter, assumptions)
    output: dict[_Request | None, _Result] = {}
    pending: list[_Task | _Frame] = [_Task(context.root, max_depth, frozenset(), output, None)]
    while pending:
        current = pending.pop()
        if isinstance(current, _Frame):
            _finish(context, current)
        else:
            _enter(context, current, pending)
    return output[None].summary
