"""Recognize direct writes to LÖVE's callback table in a main chunk."""

from collections import ChainMap

from tree_sitter import Node

from trailmark.models.nodes import SourceLocation
from trailmark.parsers._common import make_location, node_text
from trailmark.parsers._simple import first_child_type

# LÖVE 11.5's love.run and love.createhandlers in src/modules/love/callbacks.lua.
_CALLBACKS = frozenset(
    {
        "load",
        "run",
        "update",
        "draw",
        "quit",
        "resize",
        "focus",
        "keypressed",
        "keyreleased",
        "textinput",
        "textedited",
        "mousepressed",
        "mousereleased",
        "mousemoved",
        "mousefocus",
        "wheelmoved",
        "touchpressed",
        "touchreleased",
        "touchmoved",
        "gamepadpressed",
        "gamepadreleased",
        "gamepadaxis",
        "joystickpressed",
        "joystickreleased",
        "joystickaxis",
        "joystickhat",
        "joystickadded",
        "joystickremoved",
        "filedropped",
        "directorydropped",
        "visible",
        "threaderror",
        "lowmemory",
        "displayrotated",
    }
)
_Scope = ChainMap[str, str]


def _string(node: Node) -> str | None:
    if node.type == "string" and (content := node.child_by_field_name("content")):
        return node_text(content)
    return None


def _field(node: Node) -> str | None:
    field = node.child_by_field_name("field") or node.child_by_field_name("method")
    if field is None:
        return None
    return _string(field) if node.type == "bracket_index_expression" else node_text(field)


class _Chunk:
    """Track table identity in source order without entering function bodies."""

    def __init__(self) -> None:
        self.globals = {
            "love": "love",
            "_G": "_G",
            "_ENV": "_G",
            "require": "require",
            "package": "package",
        }
        self.loader_changed = False
        self.selected: dict[str, tuple[str, Node]] = {}

    def value(self, node: Node | None, scope: _Scope) -> str:
        """Follow plain captures, global fields and a literal require("love")."""
        steps: list[str | None] = []
        while node and node.type != "identifier":
            if node.type == "parenthesized_expression":
                node = node.named_child(0)
            elif table := node.child_by_field_name("table"):
                steps.append(_field(node) or "")
                node = table
            elif node.type == "function_call" and not self.loader_changed:
                args = node.child_by_field_name("arguments")
                values = args.named_children if args else []
                if len(values) != 1 or _string(values[0]) != "love":
                    return ""
                steps.append(None)
                node = node.child_by_field_name("name")
            else:
                return ""
        if not node:
            return ""
        name = node_text(node)
        for frame in scope.maps[:-1]:
            if name in frame:
                alias = frame[name]
                break
        else:
            alias = self.globals.get(name, "") if scope.get("_ENV") == "_G" else ""
        for key in reversed(steps):
            if alias == "require" and key is None:
                alias = "love"
            elif alias == "_G" and key:
                alias = self.globals.get(key, "")
            elif alias == "package" and key in {"loaded", "preload"}:
                alias = "modules"
            else:
                return ""
        return alias

    def assign(self, node: Node, scope: _Scope, guarded: bool) -> None:
        local = node.children[0].type == "local"
        if node.type == "function_declaration":
            names = node.children_by_field_name("name")
            values = [node]
        else:
            assignment = first_child_type(node, {"assignment_statement"}) or node
            variables = first_child_type(assignment, {"variable_list"})
            expressions = first_child_type(assignment, {"expression_list"})
            names = variables.children_by_field_name("name") if variables else []
            values = expressions.children_by_field_name("value") if expressions else []

        # Lua evaluates the right-hand side before any local becomes visible.
        pending = []
        for index, name in enumerate(names):
            value = values[index] if index < len(values) else None
            raw = node_text(name)
            if name.type == "identifier":
                frame = (
                    scope.maps[0]
                    if local
                    else next((s for s in scope.maps if raw in s), self.globals)
                )
                pending.append((frame, raw, self.value(value, scope)))
                continue
            receiver = self.value(name.child_by_field_name("table"), scope)
            key = _field(name)
            if receiver == "_G" and key:
                pending.append((self.globals, key, self.value(value, scope)))
            elif (receiver == "modules" and key in {None, "love"}) or (
                receiver == "package" and key in {None, "loaded", "preload"}
            ):
                self.loader_changed = True
            elif receiver == "love":
                if key is None:
                    self.selected.clear()
                elif (
                    not guarded
                    and value
                    and value.type in {"function_declaration", "function_definition"}
                ):
                    if key in _CALLBACKS:
                        self.selected[key] = (raw.replace(":", "."), value)
                elif not value or node_text(value) != raw:
                    self.selected.pop(key, None)
        for frame, name, alias in pending:
            frame[name] = "" if guarded and not local else alias

    def visit(self, root: Node) -> None:
        stack = [(root, _Scope({}, self.globals), False)]
        while stack:
            node, scope, guarded = stack.pop()
            if node.type in {
                "function_declaration",
                "assignment_statement",
                "variable_declaration",
            }:
                self.assign(node, scope, guarded)
                continue
            if node.type == "block":
                scope = scope.new_child()
                if (
                    node.parent
                    and node.parent.type == "for_statement"
                    and (clause := node.parent.child_by_field_name("clause"))
                ):
                    variables = first_child_type(clause, {"variable_list"}) or clause
                    for name in variables.children_by_field_name("name"):
                        scope[node_text(name)] = ""
            elif node.type not in {"chunk", "do_statement"}:
                if node.type not in {
                    "if_statement",
                    "elseif_statement",
                    "else_statement",
                    "for_statement",
                    "while_statement",
                    "repeat_statement",
                }:
                    continue
                guarded = True
            stack.extend((child, scope, guarded) for child in reversed(node.named_children))


def love_callbacks(root: Node | None, path: str) -> dict[SourceLocation, str]:
    """Return only the surviving unambiguous declarations in the original chunk."""
    if root is None or root.has_error:
        return {}
    chunk = _Chunk()
    chunk.visit(root)
    return {make_location(node, path): name for name, node in chunk.selected.values()}
