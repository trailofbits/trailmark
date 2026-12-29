"""Recognize Java EE and Jakarta servlet signatures in inspected inheritance chains."""

from __future__ import annotations

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.analysis._java_startup import JavaTypes
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind
from trailmark.parsers._jvm import java_bases

_METHODS = {
    "doGet",
    "doPost",
    "doPut",
    "doDelete",
    "doPatch",
    "doHead",
    "doOptions",
    "doTrace",
    "service",
}
_TYPES = frozenset(
    {
        "HttpServlet",
        "HttpServletRequest",
        "HttpServletResponse",
        "ServletRequest",
        "ServletResponse",
    }
)


def servlet_callbacks(graph: CodeGraph, declarations: DeclarationCache) -> set[str]:
    """Resolve the namespace at the base and argument types at the method."""
    direct = {
        unit.id: namespace
        for unit in graph.nodes.values()
        if unit.kind == NodeKind.CLASS
        and lower_suffix(unit.location.file_path) == ".java"
        and isinstance(namespace := dict(unit.attributes).get("java_servlet_namespace"), str)
    }
    if not direct:
        return set()

    types = JavaTypes(graph, declarations, watched=_TYPES)
    servlets: dict[str, str] = {}
    for owner, namespace in direct.items():
        unit = graph.nodes[owner]
        node = declarations.declaration(unit)
        if node is None:
            continue
        if (EdgeKind.INHERITS, "HttpServlet") not in java_bases(node) or types.external_name(
            unit, f"{namespace}.HttpServlet"
        ):
            servlets[owner] = namespace
    for owner in types.order:
        if owner in servlets:
            continue
        for base in types.bases.get(owner, ()):
            if base in servlets:
                servlets[owner] = servlets[base]
                break
    return {
        unit.id
        for unit in graph.nodes.values()
        if unit.kind == NodeKind.METHOD
        and unit.name in _METHODS
        and (namespace := servlets.get(types.owner.get(unit.id, "")))
        and _matches(unit, namespace, types)
    }


def _matches(unit: CodeUnit, namespace: str, types: JavaTypes) -> bool:
    flags = dict(unit.attributes)
    if (
        flags.get("java_static")
        or flags.get("java_private")
        or flags.get("java_package_private")
        or len(unit.parameters) != 2
        or unit.return_type is None
        or unit.return_type.name != "void"
    ):
        return False
    if unit.name == "doPatch" and namespace != "jakarta.servlet.http":
        return False

    written = [p.type_ref.name if p.type_ref is not None else "" for p in unit.parameters]
    names = [t.rsplit(".", 1)[-1] for t in written]
    if names == ["ServletRequest", "ServletResponse"]:
        # The generic service entrypoint is public. Its HTTP overload can be protected.
        if unit.name != "service" or flags.get("java_protected"):
            return False
        namespace = namespace.removesuffix(".http")
    elif names != ["HttpServletRequest", "HttpServletResponse"]:
        return False
    path = unit.location.file_path
    imports = types.declarations.jvm_imports(path)
    stars = types.declarations.wildcard_imports(path)
    prefix, _, package = namespace.partition(".")
    other = f"javax.{package}" if prefix == "jakarta" else f"jakarta.{package}"
    for spelling, name in zip(written, names, strict=True):
        expected = f"{namespace}.{name}"
        if "." in spelling:
            if spelling != expected:
                return False
        elif not types.external_name(unit, expected) or (name not in imports and other in stars):
            return False
    return True
