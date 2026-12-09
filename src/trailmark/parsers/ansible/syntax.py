"""Source-located YAML accessors that never construct Python objects from tags."""

from __future__ import annotations

from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from trailmark.models.nodes import SourceLocation

type YamlNode = Node


def fields(node: YamlNode | None) -> dict[str, YamlNode]:
    """Return scalar-key mapping entries without interpreting YAML tags."""
    if not isinstance(node, MappingNode):
        return {}
    return {key.value: value for key, value in node.value if isinstance(key, ScalarNode)}


def items(node: YamlNode | None) -> list[YamlNode]:
    """Return sequence members or an empty list for another shape."""
    return list(node.value) if isinstance(node, SequenceNode) else []


def scalar(node: YamlNode | None) -> str | None:
    """Return source scalar text without evaluating expressions."""
    return node.value if isinstance(node, ScalarNode) else None


def location(node: YamlNode, path: str) -> SourceLocation:
    """Convert PyYAML marks to Trailmark's one-based lines."""
    return SourceLocation(
        path,
        node.start_mark.line + 1,
        node.end_mark.line + 1,
        node.start_mark.column,
        node.end_mark.column,
    )
