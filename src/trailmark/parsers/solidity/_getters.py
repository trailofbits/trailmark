"""Source evidence for generated Solidity getters, separate from storage accesses."""

import re
from collections import Counter

from tree_sitter import Node

from trailmark.models._parsing import ContractHook
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import Attribute, CodeUnit, NodeKind
from trailmark.parsers._common import first_child_by_type, make_location, node_text
from trailmark.parsers.solidity._state import StorageTypes, _element_type

_VALUE_TYPES = frozenset(
    {
        "user_defined_type_definition",
        "contract_declaration",
        "interface_declaration",
        "enum_declaration",
    }
)


def _legacy_abi(root: Node) -> str | None:
    """Recognize explicit ABI choices and conservative pre-0.8 syntax, without solving pragmas."""
    legacy = False
    for directive in root.named_children:
        if directive.type != "pragma_directive":
            continue
        for item in directive.named_children:
            if item.type == "any_pragma_token":
                name = first_child_by_type(item, "identifier")
                value = first_child_by_type(item, "pragma_value")
                if not name or not value:
                    continue
                if name.text == b"abicoder":
                    return "v1" if node_text(value).strip() == "v1" else None
                if name.text == b"experimental" and node_text(value).strip() == "ABIEncoderV2":
                    return "experimental"
            elif item.type == "solidity_pragma_token":
                legacy |= any(
                    child.type == "solidity_version"
                    and re.match(r"0\.[0-7](?:\.|$)", node_text(child).strip())
                    for child in item.named_children
                )
    return "legacy" if legacy else None


class _GetterTypes:
    """Resolve simple and qualified names within the declaring file only."""

    def __init__(self, root: Node, types: StorageTypes) -> None:
        self.structs = types.struct_fields
        self.abi = _legacy_abi(root)
        self.values: set[str] = set()
        self.tuples: set[str] = set()
        for item in root.named_children:
            if not (name := item.child_by_field_name("name")):
                continue
            if item.type in _VALUE_TYPES:
                self.values.add(node_text(name))
            body = item.child_by_field_name("body")
            if body and body.type == "contract_body":
                for member in body.named_children:
                    inner = member.child_by_field_name("name")
                    if member.type in _VALUE_TYPES and inner:
                        self.values.add(f"{node_text(name)}.{node_text(inner)}")

    def _name(self, node: Node, scope: str) -> str:
        name = (
            node
            if node.type == "user_defined_type"
            else first_child_by_type(node, "user_defined_type")
        )
        if not name:
            return ""
        symbol = node_text(name)
        local = f"{scope}.{symbol}"
        return local if local in self.structs or local in self.values else symbol

    def _value(self, node: Node, scope: str, storage: str) -> bool:
        if node.type == "type_name":
            if first_child_by_type(node, "function"):
                visibility = first_child_by_type(node, "visibility")
                return visibility is not None and visibility.text == b"external"
            primitive = first_child_by_type(node, "primitive_type")
        else:
            primitive = node if node.type == "primitive_type" else None
        if primitive:
            return storage in {"persistent", "constant"} or primitive.text not in {
                b"bytes",
                b"string",
            }
        return self._name(node, scope) in self.values

    def _returns(self, fields: list[Node], owner: str) -> bool:
        # Unlike an outer getter, an embedded tuple returns all of its members.
        # Visit an acyclic struct once. A mapping or a recursive tuple cannot be returned.
        active: set[str] = set()
        pending: list[tuple[Node | None, str]] = [(field, owner) for field in fields]
        while pending:
            field, scope = pending.pop()
            if field is None:
                active.remove(scope)
                self.tuples.add(scope)
                continue
            while element := _element_type(field):
                if field.child_by_field_name("key_type"):
                    return False
                field = element
            if self._value(field, scope, "persistent"):
                continue
            name = self._name(field, scope)
            if name in self.tuples:
                continue
            members = self.structs.get(name)
            if not members or name in active or self.abi in {"v1", "legacy"}:
                return False
            active.add(name)
            pending.append((None, name))
            pending.extend((member, name.rpartition(".")[0]) for member in members.values())
        return True

    def eligible(self, node: Node, storage: str, scope: str) -> bool:
        # Each array or mapping layer adds an index or key to a generated getter.
        while element := _element_type(node):
            key = node.child_by_field_name("key_type")
            length = first_child_by_type(node, "expression")
            if length and length.text == b"0":
                return False
            if storage != "persistent" or (key and not self._value(key, scope, storage)):
                return False
            node = element
        if self._value(node, scope, storage):
            return True
        name = self._name(node, scope)
        fields = self.structs.get(name)
        if storage != "persistent" or not fields:
            return False
        # An outer struct getter omits arrays and mappings but must return something.
        returned = [field for field in fields.values() if not _element_type(field)]
        return bool(returned) and self._returns(returned, name.rpartition(".")[0])


def _storage(node: Node) -> str | None:
    markers = [child.type for child in node.children if child.type in {"constant", "immutable"}]
    location = node.child_by_field_name("location")
    if location and location.text == b"transient":
        markers.append("transient")
    if len(markers) > 1 or ("constant" in markers and not node.child_by_field_name("value")):
        return None
    return markers[0] if markers else "persistent"


def collect_getters(
    body: Node,
    owner: CodeUnit,
    states: dict[str, CodeUnit],
    types: StorageTypes,
    graph: CodeGraph,
) -> None:
    """Bind only direct public declarations to their actual source owners."""
    if owner.kind not in {NodeKind.CONTRACT, NodeKind.LIBRARY}:
        return
    if not body.parent or not body.parent.parent:
        return
    root = body.parent.parent
    path = owner.location.file_path
    names = Counter(
        node_text(name)
        for item in body.named_children
        if (name := item.child_by_field_name("name"))
    )
    eligibility = None
    for node in body.named_children:
        if node.type != "state_variable_declaration" or node.has_error:
            continue
        visibility = node.children_by_field_name("visibility")
        name = node.child_by_field_name("name")
        annotation = node.child_by_field_name("type")
        if len(visibility) != 1 or visibility[0].text != b"public" or not name or not annotation:
            continue
        field = node_text(name)
        storage = _storage(node)
        if not storage or names[field] != 1:
            continue
        if owner.kind == NodeKind.LIBRARY and storage != "constant":
            continue
        if eligibility is None:
            eligibility = _GetterTypes(root, types)
        if not eligibility.eligible(annotation, storage, owner.name):
            continue
        target = states.get(field) if storage == "persistent" else owner
        if target:
            details: list[Attribute] = [
                ("generated", True),
                ("declared_type", node_text(annotation)),
                ("storage", storage),
            ]
            if eligibility.abi:
                details.append(("abi_coder", eligibility.abi))
            graph._parse_state.contract_hooks.setdefault(target.location, []).append(
                ContractHook(
                    "solidity.getter",
                    target.kind,
                    make_location(visibility[0], path),
                    f"{owner.name}.{field}",
                    tuple(details),
                )
            )
