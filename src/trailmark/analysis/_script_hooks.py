"""Record direct lifecycle registrations without adding executable tags or calls."""

from __future__ import annotations

import re
from dataclasses import dataclass

from tree_sitter import Node

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.edges import EdgeKind
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, SourceLocation
from trailmark.parsers._binding_index import ScopeIndex, syntax_nodes
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers.bash.parser import _invocation, _literal
from trailmark.parsers.ruby.parser import (
    _BINDING_DECLARATIONS,
    _BINDING_SCOPES,
    _numbered_parameter,
)

SCRIPT_HOOK_SUFFIXES = frozenset({".sh", ".bash", ".rb", ".pl", ".pm", ".r"})


def _field(node: Node, name: str) -> str:
    child = node.child_by_field_name(name)
    return node_text(child) if child else ""


@dataclass(frozen=True)
class _Script:
    graph: CodeGraph
    owner: CodeUnit
    functions: dict[SourceLocation, str]

    def location(self, node: Node) -> SourceLocation:
        return make_location(node, self.owner.location.file_path)

    def target(self, declaration: Node | None) -> str | None:
        return self.functions.get(self.location(declaration)) if declaration else None

    def record(
        self, rule: str, site: Node, symbol: str, target: str | None, *unknowns: str
    ) -> None:
        self.graph.add_entrypoint_evidence(
            EntrypointEvidence(
                target,
                "reference",
                rule,
                self.location(site),
                source_id=self.owner.id,
                symbol=symbol,
                binding="resolved" if target else "unresolved",
                unresolved=(() if target else ("callback_binding",))
                + ("invocation_context", *unknowns),
            )
        )


def _bash_exit(script: _Script, root: Node) -> None:
    """Retain the last unconditional, literal single-command EXIT trap."""
    functions: dict[str, Node | None] = {}
    for node in syntax_nodes(root, frozenset({"function_definition"})):
        name = _field(node, "name")
        functions[name] = node if node.parent == root and name not in functions else None
    active = None
    for item in root.named_children:
        if item.next_sibling and item.next_sibling.type == "&":
            if item.type == "function_definition":
                functions[_field(item, "name")] = None
            continue
        if item.type == "unset_command":
            return
        if item.type != "command":
            continue
        name, args, forced = _invocation(item)
        if name in {"alias", "eval", "source", ".", "enable"}:
            return
        if name != "trap" or not args:
            continue
        if not forced and "trap" in functions:
            shadow = functions["trap"]
            if not shadow or shadow.start_byte < item.start_byte:
                continue
        if forced and ({"builtin", "command"} & functions.keys()):
            continue
        words = [node_text(a) if a.type == "number" else _literal(a) for a in args]
        if words[0] == "--":
            words.pop(0)
        if not words or words[0] in {"-p", "-P", "-l"}:
            continue
        signals = words[1:] if len(words) > 1 else words
        if None in signals:
            active = None
        elif any(re.fullmatch(r"EXIT|0+", (signal or "").upper()) for signal in signals):
            action = (words[0] or "").strip()
            active = (
                (item, action)
                if len(words) > 1 and re.fullmatch(r"[a-zA-Z_][\w-]*", action)
                else None
            )
    if active:
        site, action = active
        script.record(
            "bash.trap_exit", site, action, script.target(functions.get(action)), "trap_replacement"
        )


def _ruby_methods(root: Node) -> dict[str, Node | None] | None:
    """Ignore unrelated class bodies. Reopening Kernel can replace the registrar."""
    methods: dict[str, Node | None] = {}
    pending = root.named_children
    while pending:
        item = pending.pop()
        if item.type in {"class", "module"}:
            if _field(item, "name").removeprefix("::") in {"Kernel", "Object", "BasicObject"}:
                return None
            continue
        if item.type in {"alias", "undef", "singleton_class"} or _field(item, "method") in {
            "define_method",
            "define_singleton_method",
            "alias_method",
            "remove_method",
        }:
            return None
        if item.type in {"method", "singleton_method"}:
            name = _field(item, "name")
            if item.type == "singleton_method" and _field(item, "object") != "self":
                if name == "at_exit" and _field(item, "object") in {"Kernel", "::Kernel"}:
                    return None
                continue
            direct = item.type == "method" and item.parent == root
            methods[name] = item if direct and name not in methods else None
        else:
            pending.extend(item.named_children)
    return methods


def _ruby_exit(script: _Script, root: Node) -> None:
    """A top-level registration has a block, but Ruby has no graph unit for it."""
    registrations = [
        item
        for item in root.named_children
        if item.type == "call" and _field(item, "method") == "at_exit"
    ]
    if not registrations or (methods := _ruby_methods(root)) is None:
        return
    # Block parameters and enclosing file locals can both hide bare method calls.
    scope = ScopeIndex(
        root, _BINDING_SCOPES | {"program", "class", "module"}, _BINDING_DECLARATIONS
    )
    for call in registrations:
        receiver = _field(call, "receiver")
        if not receiver and "at_exit" in methods:
            continue
        if receiver and (
            receiver not in {"Kernel", "::Kernel"} or scope.declaration(call, "Kernel", True)
        ):
            continue
        args = call.child_by_field_name("arguments")
        block = call.child_by_field_name("block")
        if not block or (args and args.named_child_count):
            continue
        body = block.child_by_field_name("body")
        bound = False
        for expr in body.named_children if body else []:
            if expr.type in {"next", "return", "break", "redo"}:
                break
            if (
                expr.type == "call"
                and not expr.child_by_field_name("receiver")
                and not expr.child_by_field_name("block")
            ):
                name = _field(expr, "method")
            elif expr.type == "identifier" and not _numbered_parameter(expr):
                name = node_text(expr)
                if scope.declaration(expr, name, True) or scope.callback_parameter(expr, name):
                    continue
            else:
                continue
            target = script.target(methods.get(name))
            if target:
                script.record(
                    "ruby.at_exit", call, name, target, "receiver_dispatch", "block_execution"
                )
                bound = True
        if not bound:
            script.record("ruby.at_exit", call, "at_exit", None, "block_execution")


def _perl_begin(script: _Script, root: Node, calls: dict[SourceLocation, str]) -> None:
    for item in root.named_children:
        if (
            item.type == "subroutine_declaration_statement"
            and _field(item, "name") == "BEGIN"
            and item.child_by_field_name("body")
        ):
            script.record("perl.BEGIN", item, "BEGIN", script.target(item))
            continue
        if item.type != "phaser_statement" or item.children[0].type != "BEGIN":
            continue
        block = next((node for node in item.named_children if node.type == "block"), None)
        bound = False
        for stmt in block.named_children if block else []:
            if stmt.type != "expression_statement" or stmt.named_child_count != 1:
                continue
            call = stmt.named_child(0)
            if call.type not in {"function_call_expression", "bareword"}:
                continue
            target = calls.get(script.location(call))
            if not target:
                continue
            # A later declaration may resolve in the complete graph, but BEGIN
            # runs as soon as its block has compiled.
            unit = script.graph.nodes[target]
            end = unit.location
            if (end.end_line - 1, end.end_col or 0) <= item.start_point:
                script.record("perl.BEGIN", item, unit.name, target)
                bound = True
        if not bound:
            script.record("perl.BEGIN", item, "BEGIN", None)


def _r_on_load(script: _Script, root: Node) -> None:
    matches = []
    for item in root.named_children:
        if item.type == "call" and _field(item, "function") in {"rm", "remove", "assign"}:
            return
        if item.type == "binary_operator":
            operator = _field(item, "operator")
            if operator not in {"<-", "=", "<<-", "->", "->>"}:
                continue
            field = "rhs" if operator in {"->", "->>"} else "lhs"
            if _field(item, field).strip("`") == ".onLoad":
                matches.append(item)
    if len(matches) != 1 or _field(matches[0], "operator") not in {"<-", "="}:
        return
    site = matches[0]
    value = site.child_by_field_name("rhs")
    if not value or value.type != "function_definition":
        return
    params = value.child_by_field_name("parameters")
    names = params.children_by_field_name("parameter") if params else []
    if len(names) != 2 or any(_field(param, "name") == "..." for param in names):
        return
    if target := script.target(value):
        script.graph.add_entrypoint_evidence(
            EntrypointEvidence(
                target,
                "declaration",
                "r.onLoad",
                script.location(site),
                source_id=script.owner.id,
                symbol=".onLoad",
                binding="unresolved",
                unresolved=("package_context", "namespace_loading"),
            )
        )


def record_script_hooks(graph: CodeGraph, declarations: DeclarationCache) -> None:
    """Restrict hook evidence to inspected source and exact local declarations."""
    modules: dict[str, CodeUnit] = {}
    functions = {}
    for unit in graph.nodes.values():
        path = unit.location.file_path
        if lower_suffix(path) not in SCRIPT_HOOK_SUFFIXES:
            continue
        if unit.kind == NodeKind.MODULE:
            modules.setdefault(path, unit)
        elif unit.kind == NodeKind.FUNCTION and unit.name != "<script>":
            functions[unit.location] = unit.id
    calls = None
    for path, module in modules.items():
        root = declarations.syntax_root(path)
        if not root or root.has_error:
            continue
        suffix = lower_suffix(path)
        owner = graph.nodes.get(f"{module.id}:<script>", module)
        script = _Script(graph, owner, functions)
        if suffix in {".sh", ".bash"}:
            _bash_exit(script, root)
        elif suffix == ".rb":
            _ruby_exit(script, root)
        elif suffix == ".r":
            _r_on_load(script, root)
        else:
            if calls is None:
                calls = {
                    edge.location: edge.target_id
                    for edge in graph.edges
                    if edge.kind == EdgeKind.CALLS
                    and edge.location
                    and (unit := graph.nodes.get(edge.target_id))
                    and unit.kind == NodeKind.FUNCTION
                    and unit.location.file_path == edge.location.file_path
                    and edge.source_id.endswith(":<script>")
                }
            _perl_begin(script, root, calls)
