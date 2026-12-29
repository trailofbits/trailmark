"""Select source methods for the Java 25+ launch protocol (JLS §12.1.4)."""

from __future__ import annotations

from collections import defaultdict
from contextlib import suppress
from graphlib import CycleError, TopologicalSorter

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.edges import EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TYPE_KINDS, CodeUnit, NodeKind
from trailmark.parsers._jvm import java_bases


def _base_order(bases: dict[str, list[str]]) -> dict[str, int]:
    """Visit superclasses and superinterfaces first, skipping cyclic hierarchies."""
    sorter = TopologicalSorter(bases)
    with suppress(CycleError):
        sorter.prepare()
    order = {}
    while ready := sorter.get_ready():
        for name in ready:
            order[name] = len(order)
        sorter.done(*ready)
    return order


class _JavaTypes:
    """Index the declarations needed for lookup, inheritance and construction."""

    def __init__(self, graph: CodeGraph, declarations: DeclarationCache) -> None:
        self.nodes = graph.nodes
        self.declarations = declarations
        self.owner: dict[str, str] = {}
        self.bases: dict[str, list[str]] = defaultdict(list)
        self.constructors: dict[str, list[CodeUnit]] = defaultdict(list)
        self.strings: dict[str, CodeUnit] = {}
        self.packages = {
            u.location.file_path: str(dict(u.attributes).get("java_package", ""))
            for u in self.nodes.values()
            if u.kind == NodeKind.MODULE and lower_suffix(u.location.file_path) == ".java"
        }
        self.qualified: dict[str, str | None] = {}
        for unit in self.nodes.values():
            package = self.packages.get(unit.location.file_path)
            if package is not None and unit.kind in TYPE_KINDS:
                name = f"{package}.{unit.id.partition(':')[2]}".lstrip(".")
                self.qualified[name] = None if name in self.qualified else unit.id

        for edge in graph.edges:
            if edge.kind != EdgeKind.CONTAINS:
                continue
            source = self.nodes.get(edge.source_id)
            if source is None or source.location.file_path not in self.packages:
                continue
            if member := self.nodes.get(edge.target_id):
                self._member(source, member)

        self.order = _base_order(self.bases)
        for child in self.order:
            for base in self.bases.get(child, ()):
                nested = self.strings.get(base)
                if nested and self._visible(nested, child):
                    self.strings.setdefault(child, nested)

    def _member(self, parent: CodeUnit, member: CodeUnit) -> None:
        self.owner[member.id] = parent.id
        if (
            member.kind == NodeKind.METHOD
            and member.name == parent.name
            and member.return_type is None
        ):
            self.constructors[parent.id].append(member)
        if member.kind in TYPE_KINDS and member.name == "String":
            self.strings[parent.id] = member
        if member.kind in TYPE_KINDS and (node := self.declarations.declaration(member)):
            for _, name in java_bases(node):
                if base := self._base(member, name):
                    self.bases[member.id].append(base)

    def _base(self, source: CodeUnit, name: str) -> str | None:
        """Resolve the written name. A same-named type elsewhere may be unrelated."""
        path = source.location.file_path
        package = self.packages[path]
        scope = source.id.partition(":")[2].rpartition(".")[0]
        while scope:
            nested = f"{package}.{scope}.{name}".lstrip(".")
            if nested in self.qualified:
                return self.qualified[nested]
            scope = scope.rpartition(".")[0]
        first, dot, rest = name.partition(".")
        imports = self.declarations.jvm_imports(path)
        if first in imports:
            target = imports[first]
            return self.qualified.get(f"{target}{dot}{rest}") if target else None
        local = f"{package}.{name}".lstrip(".")
        if local in self.qualified:
            return self.qualified[local]
        matches = [
            self.qualified[qualified]
            for prefix in self.declarations.wildcard_imports(path)
            if (qualified := f"{prefix}.{name}") in self.qualified
        ]
        if matches:
            return matches[0] if len(matches) == 1 else None
        return self.qualified.get(name) if dot else None

    def _visible(self, member: CodeUnit, child: str) -> bool:
        flags = dict(member.attributes)
        return not flags.get("java_private") and (
            not flags.get("java_package_private")
            or self.packages[member.location.file_path]
            == self.packages[self.nodes[child].location.file_path]
        )

    def string_array(self, unit: CodeUnit) -> bool:
        param = unit.parameters[0].type_ref
        if param is None or param.generic_args:
            return False
        name = "".join(param.name.split())
        if name == "java.lang.String[]":
            return True
        if name != "String[]":
            return False
        scope = unit.id
        seen = set()
        while scope in self.owner and scope not in seen:
            seen.add(scope)
            if scope in self.strings or any(
                p.name == "String" for p in self.nodes[scope].type_parameters
            ):
                return False
            scope = self.owner[scope]
        path = unit.location.file_path
        imports = self.declarations.jvm_imports(path)
        if "String" in imports:
            return imports["String"] == "java.lang.String"
        return f"{self.packages[path]}.String".lstrip(".") not in self.qualified

    def constructible(self, owner: CodeUnit) -> bool:
        if owner.kind == NodeKind.MODULE:  # Compact compilation unit
            return True
        flags = dict(owner.attributes)
        if owner.kind != NodeKind.CLASS or flags.get("java_inner") or flags.get("java_abstract"):
            return False
        constructors = self.constructors.get(owner.id, [])
        if flags.get("java_record"):
            # An implicit canonical constructor takes one parameter per component,
            # even in the presence of explicit noncanonical constructors.
            if not owner.parameters and not any(not c.parameters for c in constructors):
                return not flags.get("java_private")
        elif not constructors:
            # The implicit constructor has the same access as the class.
            return not flags.get("java_private")
        return any(
            not c.parameters and not dict(c.attributes).get("java_private") for c in constructors
        )

    def _priority(self, method: CodeUnit) -> tuple[bool, int]:
        # Concrete class methods win. Among competing defaults a valid hierarchy
        # has a most-specific override, which follows its ancestors in base order.
        owner = self.owner[method.id]
        return self.nodes[owner].kind != NodeKind.INTERFACE, self.order[owner]

    def inherit(self, methods: dict[str, dict[int, CodeUnit]]) -> None:
        for child in self.order:
            for base in self.bases.get(child, ()):
                for arity, method in methods.get(base, {}).items():
                    if not self._visible(method, child):
                        continue
                    if self.nodes[base].kind == NodeKind.INTERFACE and dict(method.attributes).get(
                        "java_static"
                    ):
                        continue
                    prior = methods[child].get(arity)
                    if prior is None or self._priority(method) > self._priority(prior):
                        methods[child][arity] = method

    def eligible(self, unit: CodeUnit) -> bool:
        if dict(unit.attributes).get("java_private"):
            return False
        if unit.return_type is None or unit.return_type.name != "void":
            return False
        if unit.parameters and (len(unit.parameters) != 1 or not self.string_array(unit)):
            return False
        method = self.declarations.declaration(unit)
        if method is None or method.type != "method_declaration":
            return False
        if method.child_by_field_name("body") is None and not dict(unit.attributes).get(
            "java_native"
        ):
            return False
        parameters = method.child_by_field_name("parameters")
        return parameters is not None and not parameters.has_error


def java_mains(
    graph: CodeGraph, declarations: DeclarationCache, candidates: list[CodeUnit]
) -> set[str]:
    """Prefer the array form per launch type, before testing instance construction."""
    types = _JavaTypes(graph, declarations)
    methods: dict[str, dict[int, CodeUnit]] = defaultdict(dict)
    for unit in candidates:
        owner = types.owner.get(unit.id)
        if owner is not None and types.eligible(unit):
            methods[owner][len(unit.parameters)] = unit

    # Keep the declaring node. A subclass may inherit a method even if its
    # declaring class cannot be instantiated.
    types.inherit(methods)
    result = set()
    for owner, overloads in methods.items():
        method = overloads[max(overloads)]
        if dict(method.attributes).get("java_static") or types.constructible(graph.nodes[owner]):
            result.add(method.id)
    return result
