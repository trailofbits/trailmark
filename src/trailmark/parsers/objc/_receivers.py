"""Bind class and instance-variable messages from inspected Objective-C types."""

from collections.abc import Iterator
from dataclasses import replace

from tree_sitter import Node

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers._binding_index import lexical_declaration
from trailmark.parsers._c_signature_macros import shadows_parameter
from trailmark.parsers._common import first_child_by_type, link_cross_file_calls, node_text
from trailmark.parsers.objc._functions import header_sources

_RECEIVER_SCOPES = frozenset(
    {
        "translation_unit",
        "function_definition",
        "method_definition",
        "block_literal",
        "compound_statement",
        "for_statement",
    }
)
_VALUE_DECLARATIONS = (
    ("declaration", "declarator"),
    ("init_declarator", "declarator"),
    ("enumerator", "name"),
    ("preproc_def", "name"),
)


def _declared_name(node: Node | None) -> str | None:
    while node is not None:
        if node.type in {"identifier", "type_identifier"}:
            return node_text(node)
        node = node.child_by_field_name("declarator")
    return None


def record_class(node: Node, owner: str, graph: CodeGraph) -> None:
    """Keep explicit pointer ivars and ordinary property declarations separate."""
    if node.type not in {"class_interface", "class_implementation"}:
        return
    attrs = dict(graph.nodes[owner].attributes)
    attrs["objc_class"] = True
    if any(child.type == "(" for child in node.children):
        # This grammar represents categories/extensions with ordinary class nodes.
        graph.nodes[owner] = replace(graph.nodes[owner], attributes=tuple(attrs.items()))
        return
    scope = graph._parse_state.objc_visibility[owner.split(":", 1)[0]]
    scope.classes.setdefault(
        graph.nodes[owner].name, (node.start_point.row + 1, node.start_point.column)
    )
    if node.type == "class_implementation":
        count = attrs.get("objc_implementation_count", 0)
        attrs["objc_implementation_count"] = (count if isinstance(count, int) else 0) + 1
    superclass = node.child_by_field_name("superclass")
    if superclass is not None:
        name = node_text(superclass)
        attrs["objc_superclass"] = (
            name if "objc_superclass" not in attrs or attrs["objc_superclass"] == name else None
        )
    pending = list(node.named_children)
    while pending:
        child = pending.pop()
        if child.type in {"instance_variables", "instance_variable", "implementation_definition"}:
            pending.extend(child.named_children)
        elif child.type in {"property_declaration", "struct_declaration"}:
            declaration = (
                first_child_by_type(child, "struct_declaration")
                if child.type == "property_declaration"
                else child
            )
            if declaration is None or declaration.has_error:
                continue
            for declarator in declaration.named_children:
                if declarator.type != "struct_declarator" or len(declarator.named_children) != 1:
                    continue
                pointer = declarator.named_children[0]
                declared = _declared_name(pointer)
                if child.type == "property_declaration":
                    if declared is not None:
                        attrs["objc_declared_property:" + declared] = True
                    else:
                        attrs["objc_opaque_property"] = True
                elif declared is not None:
                    scope.ivars.add((owner, declared))
                if pointer.type != "pointer_declarator":
                    continue
                type_node = first_child_by_type(declaration, "type_identifier")
                if type_node is None:
                    continue
                type_name = node_text(type_node)
                names = [n for n in pointer.named_children if n.type == "identifier"]
                if len(names) != 1 or any(
                    n.type == "pointer_declarator" for n in pointer.named_children
                ):
                    continue
                name = node_text(names[0])
                prefix = "objc_property:" if child.type == "property_declaration" else "objc_ivar:"
                key = prefix + name
                attrs[key] = type_name if key not in attrs or attrs[key] == type_name else None
                if child.type == "property_declaration":
                    properties = first_child_by_type(child, "property_attributes_declaration")
                    if properties is not None and any(
                        node_text(prop) == "class"
                        or any(token.type == "=" for token in prop.children)
                        for prop in properties.named_children
                    ):
                        attrs["objc_property_custom:" + name] = True
        elif child.type == "property_implementation":
            for name in child.named_children:
                if name.type == "identifier":
                    attrs["objc_property_custom:" + node_text(name)] = True
    graph.nodes[owner] = replace(graph.nodes[owner], attributes=tuple(attrs.items()))


def message_receiver(node: Node) -> str | None:
    """Keep a bare receiver only when no lexical value shadows its name."""
    receiver = node.child_by_field_name("receiver")
    if receiver is None or receiver.type != "identifier":
        return None
    name = node_text(receiver)
    if name in {"self", "super"} or shadows_parameter(node, name):
        return None
    ancestor = node.parent
    while ancestor is not None:
        if ancestor.type == "method_definition":
            if any(
                child.type == "identifier" and node_text(child) == name
                for parameter in ancestor.named_children
                if parameter.type == "method_parameter"
                for child in parameter.named_children
            ):
                return None
        elif ancestor.type in {"block_literal", "function_definition"}:
            declarator = ancestor.child_by_field_name("declarator")
            while declarator is not None and declarator.type != "function_declarator":
                declarator = declarator.child_by_field_name("declarator")
            parameters = first_child_by_type(declarator or ancestor, "parameter_list")
            if parameters is not None:
                for parameter in parameters.named_children:
                    if _declared_name(parameter) == name:
                        return None
        elif ancestor.type == "for_statement":
            body = ancestor.child_by_field_name("body")
            if body is None and ancestor.named_children:
                body = ancestor.named_children[-1]
            if body is not None and body.start_byte <= node.start_byte < body.end_byte:
                before_in = []
                for child in ancestor.children:
                    if child.type == "in":
                        if any(n.type == "identifier" and node_text(n) == name for n in before_in):
                            return None
                        break
                    before_in.append(child)
        elif ancestor.type == "catch_clause":
            declaration = first_child_by_type(ancestor, "type_name")
            if declaration is not None:
                # In "id x" the grammar calls x a type_identifier. In "T *x"
                # the pointer declarator supplies x, and T is just the type.
                fields = [c for c in declaration.named_children if c.type != "comment"]
                if len(fields) > 1 and _declared_name(fields[-1]) == name:
                    return None
        ancestor = ancestor.parent
    declaration = lexical_declaration(
        node, name, scopes=_RECEIVER_SCOPES, declarations=_VALUE_DECLARATIONS
    )
    return name if declaration is None else None


def _visible_class(graph: CodeGraph, edge: CodeEdge, receiver: str) -> bool:
    """A class elsewhere in the directory is insufficient evidence for this receiver."""
    visibility = graph._parse_state.objc_visibility
    scope = visibility.get(edge.source_id.split(":", 1)[0])
    if scope is None or edge.location is None:
        return False
    position = (edge.location.start_line, edge.location.start_col or 0)
    if receiver in scope.classes and scope.classes[receiver] < position:
        return True
    return any(
        line < position[0] and module in visibility and receiver in visibility[module].classes
        for module, line in scope.imports.items()
    )


def bind_ivar_messages(graph: CodeGraph) -> None:
    """Resolve visible class names before treating a bare receiver as an ivar."""
    owners = {e.target_id: e.source_id for e in graph.edges if e.kind == EdgeKind.CONTAINS}
    classes: dict[str, list[str]] = {}
    methods: dict[tuple[str, str, bool], list[str]] = {}
    implemented: set[tuple[str, str]] = set()
    for unit in graph.nodes.values():
        attrs = dict(unit.attributes)
        if attrs.get("objc_class"):
            classes.setdefault(unit.name, []).append(unit.id)
        if unit.kind == NodeKind.METHOD and unit.id in owners:
            owner = owners[unit.id]
            methods.setdefault((owner, unit.name, unit.id.startswith(f"{owner}.+")), []).append(
                unit.id
            )
            if attrs.get("objc_method_definition"):
                implemented.add((owner, unit.name))

    def cluster(name: str) -> list[str]:
        ids = classes.get(name, [])
        implementations = sum(
            count
            for key in ids
            if isinstance(
                count := dict(graph.nodes[key].attributes).get("objc_implementation_count"), int
            )
        )
        inconsistent = any(
            value is None and key.startswith(("objc_ivar:", "objc_property:", "objc_superclass"))
            for ident in ids
            for key, value in graph.nodes[ident].attributes
        )
        return ids if implementations <= 1 and not inconsistent else []

    def superclasses(local: list[str]) -> set[str]:
        return {
            value
            for ident in local
            for key, value in graph.nodes[ident].attributes
            if key == "objc_superclass" and isinstance(value, str)
        }

    def ancestors(local: list[str]) -> Iterator[list[str]]:
        """Yield inspected bases, using an empty group for conflicting ancestry."""
        seen: set[str] = set()
        while bases := superclasses(local):
            if len(bases) != 1 or (base := bases.pop()) in seen:
                yield []
                return
            if base not in classes:
                return
            seen.add(base)
            local = cluster(base)
            yield local

    def inherited_property(local: list[str], name: str) -> bool:
        """An inherited declaration prevents a new default backing ivar."""
        seen: set[str] = set()
        while local:
            bases = superclasses(local)
            if not bases:
                return False
            if len(bases) != 1:
                return True
            base = bases.pop()
            if base in seen:
                return True
            seen.add(base)
            if base == "NSObject" and base not in classes:
                return name in {"description", "debugDescription", "hash", "superclass"}
            local = cluster(base)
            if not local or any(
                dict(graph.nodes[ident].attributes).get("objc_declared_property:" + name)
                or dict(graph.nodes[ident].attributes).get("objc_opaque_property")
                for ident in local
            ):
                return True
        return False

    def unique_selector(local: list[str], selector: str, *, class_method: bool) -> str | None:
        targets = [
            method for key in local for method in methods.get((key, selector, class_method), [])
        ]
        definitions = [
            key
            for key in targets
            if dict(graph.nodes[key].attributes).get("objc_method_definition")
        ]
        targets = definitions or targets
        if len(targets) != 1:
            return None
        target = targets[0]
        if dict(graph.nodes[target].attributes).get("objc_definition_count", 1) != 1:
            return None
        if not class_method:
            return target
        scope = graph._parse_state.objc_visibility[target.split(":", 1)[0]]
        # A primary implementation overrides its ancestors. A signature or category
        # alone does not settle a collision with an inherited implementation.
        if definitions and target not in scope.category_methods:
            return target if len(superclasses(local)) <= 1 else None
        for parents in ancestors(local):
            if not parents or any((owner, selector, True) in methods for owner in parents):
                return None
        return target

    def instance_owners(owner: str) -> list[str]:
        if ".+" in owner.partition(":")[2]:
            # Class methods have no implicit access to an instance's ivars.
            return []
        while owner in graph.nodes and graph.nodes[owner].kind != NodeKind.CLASS:
            owner = owners.get(owner, "")
        return cluster(graph.nodes[owner].name) if owner in graph.nodes else []

    def has_ivar(local: list[str], name: str) -> bool:
        return any(
            (key, name) in graph._parse_state.objc_visibility[key.split(":", 1)[0]].ivars
            for key in local
        )

    def ivar_type(local: list[str], receiver: str) -> str | None:
        types = set()
        for key in local:
            type_name = dict(graph.nodes[key].attributes).get("objc_ivar:" + receiver)
            if isinstance(type_name, str):
                types.add(type_name)
        if receiver.startswith("_"):
            property_name = receiver[1:]
            custom = any(
                dict(graph.nodes[key].attributes).get("objc_property_custom:" + property_name)
                for key in local
            )
            setter = "set" + property_name[:1].upper() + property_name[1:] + ":"
            custom = custom or any(
                (key, property_name) in implemented or (key, setter) in implemented for key in local
            )
            if not custom and not inherited_property(local, property_name):
                for key in local:
                    type_name = dict(graph.nodes[key].attributes).get(
                        "objc_property:" + property_name
                    )
                    if isinstance(type_name, str):
                        types.add(type_name)
        return next(iter(types)) if len(types) == 1 else None

    edges = []
    for edge in graph.edges:
        attrs = dict(edge.attributes)
        receiver, selector = attrs.get("objc_bare_receiver"), attrs.get("objc_selector")
        if (
            edge.kind != EdgeKind.CALLS
            or not isinstance(receiver, str)
            or not isinstance(selector, str)
        ):
            edges.append(edge)
            continue
        # Directory linking can reveal conflicts absent during the per-file pass.
        original = attrs.setdefault("objc_untyped_target", edge.target_id)
        if not isinstance(original, str):
            edges.append(edge)
            continue
        class_method = receiver in classes and _visible_class(graph, edge, receiver)
        local = instance_owners(edge.source_id)
        if class_method and edge.location and edge.location.file_path.endswith(".mm"):
            # Objective-C++ looks up an ivar before an outer class name. Plain
            # Objective-C only considers ivars after ordinary name lookup fails.
            class_method = not has_ivar(local, receiver) and all(
                parents and not has_ivar(parents, receiver) for parents in ancestors(local)
            )
        receiver_type = receiver if class_method else ivar_type(local, receiver)
        target = (
            unique_selector(cluster(receiver_type), selector, class_method=class_method)
            if receiver_type is not None
            else None
        )
        attrs["binding_blocked"] = target is None
        if target is None:
            attrs.pop("objc_receiver_type", None)
        else:
            attrs["objc_receiver_type"] = receiver_type
        edges.append(
            replace(
                edge,
                target_id=target or original,
                confidence=EdgeConfidence.INFERRED if target else EdgeConfidence.UNCERTAIN,
                attributes=tuple(attrs.items()),
            )
        )
    graph.edges[:] = edges


def link_calls(graph: CodeGraph) -> None:
    bind_ivar_messages(graph)
    headers = header_sources(graph.root_path)
    link_cross_file_calls(graph, included_files=headers.included_files)
