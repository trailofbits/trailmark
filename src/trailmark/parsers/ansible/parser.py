"""Static Ansible task and provisioning graph extraction."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import yaml
from yaml.nodes import MappingNode, Node, SequenceNode

from trailmark.models.diagnostics import ParseDiagnostic
from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin, SourceLocation
from trailmark.parsers._common import module_id_from_path, parse_directory
from trailmark.parsers.ansible.context import bind_artifact_hosts
from trailmark.parsers.ansible.provisioning import extract_provisioning, extract_template
from trailmark.parsers.ansible.syntax import fields, items, location, scalar

_EXTENSIONS = (".yml", ".yaml", ".j2")
_TASK_GROUPS = ("pre_tasks", "tasks", "post_tasks", "handlers", "block", "rescue", "always")
_META = frozenset(
    {
        "name",
        "when",
        "loop",
        "with_items",
        "loop_control",
        "vars",
        "tags",
        "register",
        "delegate_to",
        "become",
        "become_user",
        "notify",
        "no_log",
        "args",
        "environment",
        "changed_when",
        "failed_when",
        "check_mode",
        "ignore_errors",
        "run_once",
    }
)


class AnsibleParser:
    """Extract source-level Ansible structure and selected artifact flows."""

    @property
    def language(self) -> str:
        return "ansible"

    def parse_file(self, file_path: str) -> CodeGraph:
        path = Path(file_path)
        source = path.read_bytes()
        graph = CodeGraph(
            language="ansible",
            root_path=file_path,
            source_digests={file_path: sha256(source).hexdigest()},
        )
        module_id = f"ansible:{module_id_from_path(file_path)}"
        kind = NodeKind.CONFIG_TEMPLATE if path.suffix.lower() == ".j2" else NodeKind.MODULE
        graph.nodes[module_id] = CodeUnit(
            module_id,
            path.name,
            kind,
            SourceLocation(file_path, 1, max(1, source.count(b"\n") + 1)),
            attributes=(("domain", "ansible"),),
        )
        if kind == NodeKind.CONFIG_TEMPLATE:
            extract_template(graph, module_id, source.decode("utf-8"), file_path)
            return graph
        try:
            documents = list(yaml.compose_all(source))
        except yaml.YAMLError as error:
            mark = getattr(error, "problem_mark", None)
            line = mark.line + 1 if mark is not None else 1
            graph.parse_diagnostics.append(
                ParseDiagnostic(
                    "ansible",
                    "yaml",
                    SourceLocation(file_path, line, line),
                    "syntax_error",
                    str(error),
                )
            )
            return graph
        for document in documents:
            if document is not None:
                _extract_document(graph, module_id, document, file_path)
        return graph

    def parse_directory(self, dir_path: str) -> CodeGraph:
        return parse_directory(
            self.parse_file,
            "ansible",
            dir_path,
            _EXTENSIONS,
            link_calls=link_ansible,
        )


def _add_node(
    graph: CodeGraph,
    node_id: str,
    name: str,
    kind: NodeKind,
    node: Node,
    *,
    path: str,
    attributes: tuple[tuple[str, str | bool], ...] = (),
) -> None:
    graph.nodes[node_id] = CodeUnit(
        node_id,
        name,
        kind,
        location(node, path),
        attributes=(("domain", "ansible"), *attributes),
    )


def _extract_document(graph: CodeGraph, module_id: str, document: Node, path: str) -> None:
    if isinstance(document, SequenceNode):
        for index, entry in enumerate(items(document)):
            values = fields(entry)
            if "hosts" in values:
                play_id = f"{module_id}:play@{entry.start_mark.line + 1}_{index}"
                _add_node(
                    graph,
                    play_id,
                    scalar(values.get("name")) or "play",
                    NodeKind.PLAY,
                    entry,
                    path=path,
                    attributes=(("hosts", scalar(values["hosts"]) or ""),),
                )
                graph.edges.append(CodeEdge(module_id, play_id, EdgeKind.CONTAINS))
                _extract_groups(graph, play_id, values, path)
            else:
                _extract_task(
                    graph,
                    module_id,
                    entry,
                    path,
                    handler="handlers" in Path(path).parts,
                )
    elif isinstance(document, MappingNode):
        values = fields(document)
        if "tasks" in values or "handlers" in values:
            _extract_groups(graph, module_id, values, path)
        else:
            _extract_variables(graph, module_id, values, path)


def _extract_groups(graph: CodeGraph, parent: str, values: dict[str, Node], path: str) -> None:
    for group in _TASK_GROUPS:
        for entry in items(values.get(group)):
            _extract_task(graph, parent, entry, path, handler=group == "handlers")
    for entry in items(values.get("roles")):
        name = scalar(entry) or scalar(fields(entry).get("role"))
        if name:
            role_id = f"ansible:role:{name}"
            graph.edges.append(
                CodeEdge(
                    parent,
                    role_id,
                    EdgeKind.INCLUDES,
                    location=location(entry, path),
                    attributes=(("ansible_import", "roles"), ("ansible_target", name)),
                )
            )


def _extract_variables(graph: CodeGraph, parent: str, values: dict[str, Node], path: str) -> None:
    for name, value in values.items():
        variable_id = f"{parent}:var:{name}"
        _add_node(graph, variable_id, name, NodeKind.CONFIG_VARIABLE, value, path=path)
        graph.edges.append(CodeEdge(parent, variable_id, EdgeKind.CONTAINS))


def _extract_task(
    graph: CodeGraph,
    parent: str,
    node: Node,
    path: str,
    *,
    handler: bool,
    ancestry: frozenset[int] = frozenset(),
) -> None:
    if id(node) in ancestry:
        graph.parse_diagnostics.append(
            ParseDiagnostic(
                "ansible",
                "yaml",
                location(node, path),
                "unsupported_syntax",
                "Cyclic YAML alias cannot be expanded as Ansible tasks",
            )
        )
        return
    values = fields(node)
    if not values:
        return
    name = scalar(values.get("name")) or "task"
    task_id = f"{parent}:task@{node.start_mark.line + 1}_{node.start_mark.column}"
    action = next((key for key in values if key not in _META and key not in _TASK_GROUPS), "")
    attributes: tuple[tuple[str, str | bool], ...] = (
        ("action", action),
        *(
            (key, text)
            for key in ("when", "delegate_to", "become", "loop", "no_log")
            if (text := scalar(values.get(key))) is not None
        ),
    )
    _add_node(
        graph,
        task_id,
        name,
        NodeKind.HANDLER if handler else NodeKind.TASK,
        node,
        path=path,
        attributes=attributes,
    )
    graph.edges.append(CodeEdge(parent, task_id, EdgeKind.CONTAINS))
    for group in ("block", "rescue", "always"):
        for child in items(values.get(group)):
            _extract_task(
                graph, task_id, child, path, handler=handler, ancestry=ancestry | {id(node)}
            )
    if action:
        extract_provisioning(graph, task_id, action, values, path)
    for notification in [values["notify"]] if "notify" in values else []:
        for item in items(notification) or [notification]:
            if (target := scalar(item)) is not None:
                graph.edges.append(
                    CodeEdge(
                        task_id,
                        f"ansible:handler:{target}",
                        EdgeKind.NOTIFIES,
                        location=location(item, path),
                    )
                )


def link_ansible(graph: CodeGraph) -> None:
    """Resolve selected local imports and role definitions after file graphs merge."""
    files = {
        Path(node.location.file_path).resolve(): node.id
        for node in graph.nodes.values()
        if node.kind in {NodeKind.MODULE, NodeKind.CONFIG_TEMPLATE}
    }
    root = Path(graph.root_path)
    for path, module_id in files.items():
        parts = path.parts
        if "roles" in parts:
            index = parts.index("roles")
            if len(parts) > index + 3 and parts[index + 2] == "tasks" and path.name == "main.yml":
                role_id = f"ansible:role:{parts[index + 1]}"
                graph.nodes[role_id] = CodeUnit(
                    role_id,
                    parts[index + 1],
                    NodeKind.ROLE,
                    graph.nodes[module_id].location,
                    attributes=(("domain", "ansible"),),
                )
                graph.edges.append(CodeEdge(role_id, module_id, EdgeKind.CONTAINS))
    handlers: dict[str, list[str]] = {}
    for node in graph.nodes.values():
        if node.kind == NodeKind.HANDLER:
            handlers.setdefault(node.name, []).append(node.id)
    for index, edge in enumerate(tuple(graph.edges)):
        if edge.kind == EdgeKind.NOTIFIES and edge.target_id not in graph.nodes:
            _resolve_handler(graph, index, edge, handlers)
            continue
        if edge.kind not in {EdgeKind.INCLUDES, EdgeKind.RENDERS}:
            continue
        unresolved_id = edge.source_id if edge.kind == EdgeKind.RENDERS else edge.target_id
        if unresolved_id in graph.nodes:
            continue
        target = dict(edge.attributes).get("ansible_target")
        if not isinstance(target, str):
            continue
        if edge.target_id.startswith("ansible:role:"):
            _unresolved_import(graph, edge, target)
            continue
        source = graph.nodes[edge.target_id if edge.kind == EdgeKind.RENDERS else edge.source_id]
        source_path = Path(source.location.file_path)
        candidates = [source_path.parent / target, root / target]
        parts = source_path.parts
        if "roles" in parts:
            role_index = parts.index("roles")
            if len(parts) > role_index + 2:
                candidates.append(Path(*parts[: role_index + 2]) / "templates" / target)
        target_id = next((files[p.resolve()] for p in candidates if p.resolve() in files), None)
        if target_id is not None:
            graph.edges[index] = CodeEdge(
                target_id if edge.kind == EdgeKind.RENDERS else edge.source_id,
                edge.target_id if edge.kind == EdgeKind.RENDERS else target_id,
                edge.kind,
                edge.confidence,
                edge.location,
                edge.attributes,
            )
            if dict(edge.attributes).get("ansible_import") == "jinja_lookup":
                graph.edges.append(
                    CodeEdge(
                        target_id,
                        edge.source_id,
                        EdgeKind.RENDERS,
                        EdgeConfidence.INFERRED,
                        edge.location,
                        (("ansible_import", "jinja_lookup"),),
                    )
                )
        else:
            _unresolved_import(graph, edge, target)
    _link_variables(graph)
    bind_artifact_hosts(graph)


def _resolve_handler(
    graph: CodeGraph, index: int, edge: CodeEdge, handlers: dict[str, list[str]]
) -> None:
    candidates = handlers.get(edge.target_id.removeprefix("ansible:handler:"), [])
    source_parts = Path(graph.nodes[edge.source_id].location.file_path).parts
    if "roles" in source_parts:
        role = source_parts[source_parts.index("roles") + 1]
        scoped = [
            candidate
            for candidate in candidates
            if "/roles/" + role + "/" in graph.nodes[candidate].location.file_path
        ]
        if scoped:
            candidates = scoped
    if len(candidates) == 1:
        graph.edges[index] = CodeEdge(
            edge.source_id,
            candidates[0],
            edge.kind,
            edge.confidence,
            edge.location,
            edge.attributes,
        )
        return
    graph.nodes[edge.target_id] = CodeUnit(
        edge.target_id,
        edge.target_id.removeprefix("ansible:handler:"),
        NodeKind.HANDLER,
        edge.location or graph.nodes[edge.source_id].location,
        origin=NodeOrigin.PROXY,
        attributes=(("domain", "ansible"),),
    )
    graph.parse_diagnostics.append(
        ParseDiagnostic(
            "ansible",
            "yaml",
            edge.location or graph.nodes[edge.source_id].location,
            "unresolved_handler",
            "Handler notification has no unique inspected target",
        )
    )


def _link_variables(graph: CodeGraph) -> None:
    def role_of(path: str) -> str | None:
        parts = Path(path).parts
        if "roles" not in parts:
            return None
        index = parts.index("roles")
        return parts[index + 1] if len(parts) > index + 1 else None

    bindings: dict[str, list[str]] = {}
    for node in graph.nodes.values():
        if node.kind == NodeKind.CONFIG_VARIABLE and node.origin != NodeOrigin.PROXY:
            bindings.setdefault(node.name, []).append(node.id)
    for node in list(graph.nodes.values()):
        if node.kind != NodeKind.CONFIG_VARIABLE or node.origin != NodeOrigin.PROXY:
            continue
        name = node.name.split(".", maxsplit=1)[0]
        candidates = bindings.get(name, [])
        if node.id.startswith("ansible:register-ref:"):
            candidates = [candidate for candidate in candidates if ":register:" in candidate]
        else:
            candidates = [candidate for candidate in candidates if ":var:" in candidate]
        role = role_of(node.location.file_path)
        if role is not None:
            candidates = [
                candidate
                for candidate in candidates
                if role_of(graph.nodes[candidate].location.file_path) == role
            ]
        for candidate in candidates:
            graph.edges.append(
                CodeEdge(
                    candidate,
                    node.id,
                    EdgeKind.CONFIGURES,
                    EdgeConfidence.UNCERTAIN,
                    node.location,
                    (("candidate_binding", True),),
                )
            )


def _unresolved_import(graph: CodeGraph, edge: CodeEdge, target: str) -> None:
    node_id = edge.source_id if edge.kind == EdgeKind.RENDERS else edge.target_id
    if node_id not in graph.nodes:
        graph.nodes[node_id] = CodeUnit(
            node_id,
            target,
            NodeKind.ROLE if node_id.startswith("ansible:role:") else NodeKind.MODULE,
            edge.location or graph.nodes[edge.source_id].location,
            origin=NodeOrigin.PROXY,
            attributes=(("domain", "ansible"),),
        )
    graph.parse_diagnostics.append(
        ParseDiagnostic(
            "ansible",
            "yaml",
            edge.location or graph.nodes[node_id].location,
            "unresolved_import",
            f"Ansible import target was not inspected: {target}",
        )
    )
