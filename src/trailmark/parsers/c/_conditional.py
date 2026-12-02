"""Preserve C's existing syntactic views through the shared profile generator."""

from collections.abc import Iterator

from tree_sitter import Parser, Tree

from trailmark.parsers._c_conditional_profiles import condition, profile_views
from trailmark.parsers.c._recovery import _CONDITIONAL, _TOKENS, _directive_text


def conditional_views(source: bytes, parser: Parser) -> Iterator[tuple[Tree, str, bool]]:
    """Yield the same byte-mapped C views and the same 64-profile bound."""
    directives = []
    for token in _TOKENS.finditer(source):
        text = _directive_text(token[0]).strip()
        match = _CONDITIONAL.match(text)
        if match is None:
            continue
        kind = match[1]
        predicate = condition(text, kind)
        directives.append((token.start(), token.end(), kind, predicate))
    for view in profile_views(source, directives):
        yield parser.parse(view.source), view.evidence, view.complete
