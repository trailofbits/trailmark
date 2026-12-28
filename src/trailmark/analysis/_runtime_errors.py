"""Handle failure boundaries that are not ordinary lexical catch clauses."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

from trailmark.analysis._error_handlers import Flow, _contains
from trailmark.models.constraints import CallSite
from trailmark.models.edges import EdgeConfidence
from trailmark.models.exceptions import ExceptionEventKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import SourceLocation

_UNCERTAIN = EdgeConfidence.UNCERTAIN


def _before(left: SourceLocation, right: SourceLocation) -> bool:
    return (left.end_line, left.end_col or 0) <= (right.start_line, right.start_col or 0)


def _argument(site: CallSite | None) -> str | None:
    return site.arguments[0].expression if site and site.arguments else None


def runtime_exits(
    graph: CodeGraph,
    owner: str,
    loc: SourceLocation,
    flow: Flow,
    sites: dict[tuple[str, SourceLocation], CallSite],
    bound: set[tuple[str, SourceLocation]],
    gaps: set[str],
) -> Iterator[Flow]:
    """Show a possible named handler and retain the branch that bypasses it."""
    language = graph.error_evidence[owner].language
    start = flow.steps[0]
    origin = sites.get((start.node_id, start.location))
    events = graph.nodes[owner].exception_events
    for event in reversed(events):
        key = owner, event.location
        if key in bound:
            continue
        site = sites.get(key)
        if language == "haskell" and not site:
            # A curried handler's event spans its first application. Its call
            # site covers the complete application, including the handler.
            site = next(
                (
                    s
                    for (caller, location), s in sites.items()
                    if caller == owner
                    and location.start_line == event.location.start_line
                    and location.start_col == event.location.start_col
                    and _contains(location, event.location)
                ),
                None,
            )
            if site and (owner, site.location) in bound:
                continue
        if event.kind == ExceptionEventKind.CLEANUP:
            if language in {"go", "zig", "swift", "r"} and _before(event.location, loc):
                flow = flow.step(
                    owner, event.location, "possible_cleanup", _UNCERTAIN, expression=event.syntax
                )
                gaps.add("cleanup_effects_unknown")
                if language == "go":
                    for end in graph.error_evidence[owner].exits:
                        if (
                            end.action == "recover"
                            and end.block == event.location
                            and (owner, end.location) not in bound
                        ):
                            recovered = flow.step(owner, end.location, "recover", _UNCERTAIN)
                            yield replace(recovered, outcome="recovered")
                            flow = flow.step(owner, end.location, "possible_bypass", _UNCERTAIN)
            if language == "haskell" and site and _contains(event.location, loc):
                flow = flow.step(
                    owner,
                    event.location,
                    "possible_cleanup",
                    _UNCERTAIN,
                    expression=event.expression,
                )
                gaps.add("cleanup_effects_unknown")
            continue
        if not site or event.kind != ExceptionEventKind.HANDLER:
            continue
        action = "catch"
        outcome = "caught"
        if language == "c":
            if (
                not _before(event.location, loc)
                or not _argument(site)
                or _argument(site) != _argument(origin)
            ):
                continue
            gaps.add("jump_buffer_identity_unknown")
            action, outcome = "possible_jump_target", "nonlocal_jump"
        elif language == "ruby":
            if event.expression != "catch" or not _contains(event.location, loc):
                continue
            tag = _argument(site)
            if not tag or not tag.startswith(":") or tag != _argument(origin):
                continue
            action, outcome = "catch_tag", "nonlocal_jump"
        elif language in {"r", "haskell"}:
            name = event.expression
            arg = 1 if name == "handle" else 0
            if len(site.arguments) <= arg or not _contains(site.arguments[arg].location, loc):
                continue
            if language == "r":
                names = {a.name for a in site.arguments}
                if not names.intersection({"condition", "error", "simpleError"}):
                    continue
                if name == "withCallingHandlers":
                    outcome = "unknown_handler"
            elif name == "try":
                outcome = "consumed"
            elif len(site.arguments) < 2:
                continue
            gaps.add("handler_effects_unknown")
        else:
            continue
        handled = flow.step(
            owner, event.location, action, _UNCERTAIN, site=site.id, expression=event.expression
        )
        if language == "r":
            final = next((a for a in site.arguments if a.name == "finally"), None)
            if final:
                handled = handled.step(
                    owner, final.location, "finally", _UNCERTAIN, expression=final.expression
                )
        yield replace(handled, outcome=outcome)
        flow = flow.step(owner, event.location, "possible_bypass", _UNCERTAIN, site=site.id)
    if start.action == "panic":
        gaps.add("panic_recovery_unknown" if language == "go" else "panic_strategy_unknown")
    if start.action == "nonlocal_jump":
        gaps.add("nonlocal_target_unknown")
    yield flow
