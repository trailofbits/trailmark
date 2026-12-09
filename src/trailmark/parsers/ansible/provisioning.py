"""Conservative artifact and Jinja references from Ansible tasks."""

from __future__ import annotations

import re
from dataclasses import replace
from hashlib import sha256

from yaml.nodes import Node, SequenceNode

from trailmark.models.edges import CodeEdge, EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import CodeUnit, NodeKind, NodeOrigin, SourceLocation
from trailmark.parsers.ansible.discovery import role_reference_id
from trailmark.parsers.ansible.syntax import fields, location, scalar

_IMPORTS = frozenset(
    {"import_playbook", "import_tasks", "include_tasks", "import_role", "include_role", "include"}
)
_GENERATORS = frozenset(
    {
        "community.crypto.openssl_privatekey",
        "openssl_privatekey",
        "community.crypto.openssl_publickey",
        "openssl_publickey",
        "community.crypto.x509_certificate",
        "x509_certificate",
        "community.crypto.openssl_pkcs12",
        "openssl_pkcs12",
        "x25519_pubkey",
    }
)
_JINJA_LOOKUP = re.compile(r"lookup\(\s*['\"](file|template)['\"]\s*,\s*([^,)]+)")
_JINJA_VAR = re.compile(r"\{\{\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)")
_INTERPOLATION = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_STRING = re.compile(r"^['\"](.*)['\"]$")


def _symbolic_path(expression: str) -> str:
    expression = _INTERPOLATION.sub(lambda match: f"${match.group(1).strip()}", expression)
    if "+" not in expression and "~" not in expression:
        return expression.strip()
    parts = re.split(r"\s*[+~]\s*", expression)
    return "".join(
        match.group(1) if (match := _STRING.fullmatch(part.strip())) else f"${part.strip()}"
        for part in parts
    )


def _artifact(graph: CodeGraph, expression: str, host: str, source: SourceLocation) -> str:
    symbolic = _symbolic_path(expression)
    identity = f"{host}\0{symbolic}"
    digest = sha256(identity.encode()).hexdigest()[:20]
    node_id = f"ansible:artifact:{digest}"
    if node_id not in graph.nodes:
        graph.nodes[node_id] = CodeUnit(
            node_id,
            symbolic,
            NodeKind.ARTIFACT,
            SourceLocation(f"<ansible-artifact:{host}>", 1, 1),
            origin=NodeOrigin.SYNTHETIC,
            attributes=(("domain", "ansible"), ("path_expression", expression), ("host", host)),
        )
    return node_id


def _edge(
    graph: CodeGraph,
    source: str,
    target: str,
    kind: EdgeKind,
    evidence: SourceLocation,
    *,
    module: str = "",
    conditional: bool = False,
) -> None:
    graph.edges.append(
        CodeEdge(
            source,
            target,
            kind,
            EdgeConfidence.UNCERTAIN if conditional else EdgeConfidence.CERTAIN,
            evidence,
            (("ansible_module", module), ("conditional", conditional)),
        )
    )


def extract_provisioning(
    graph: CodeGraph, task_id: str, action: str, values: dict[str, Node], path: str
) -> None:
    """Extract known module effects without executing tasks or Jinja."""
    arguments = fields(values[action])
    module = action.removeprefix("ansible.builtin.").removeprefix("ansible.legacy.")
    if module in _IMPORTS:
        _extract_import(graph, task_id, module, values[action], arguments=arguments, path=path)
        return
    _extract_register_flow(graph, task_id, values, path)
    context = dict(graph.nodes[task_id].attributes)
    host = context.get("delegate_to", "target")
    if not isinstance(host, str):
        host = "target"
    conditional = "when" in context or "loop" in context or "with_items" in values or "{{" in host
    if module in _GENERATORS:
        _extract_generator(
            graph,
            task_id,
            action,
            values[action],
            arguments=arguments,
            path=path,
            host=host,
            conditional=conditional,
        )
    elif module in {"copy", "template", "slurp", "fetch", "file"}:
        _extract_file_action(
            graph,
            task_id,
            module,
            values,
            values[action],
            arguments=arguments,
            path=path,
            host=host,
            conditional=conditional,
        )


def _extract_import(
    graph: CodeGraph,
    task_id: str,
    action: str,
    node: Node,
    *,
    arguments: dict[str, Node],
    path: str,
) -> None:
    target = scalar(node) or scalar(arguments.get("name")) or ""
    if not target:
        return
    if action.endswith("role"):
        target_id = role_reference_id(path, target)
    else:
        digest = sha256((path + target).encode()).hexdigest()[:16]
        target_id = f"ansible:unresolved:{digest}"
    graph.edges.append(
        CodeEdge(
            task_id,
            target_id,
            EdgeKind.INCLUDES,
            EdgeConfidence.UNCERTAIN if action.startswith("include") else EdgeConfidence.CERTAIN,
            location(node, path),
            (("ansible_import", action), ("ansible_target", target)),
        )
    )


def _extract_register_flow(
    graph: CodeGraph, task_id: str, values: dict[str, Node], path: str
) -> None:
    register = scalar(values.get("register"))
    if register:
        register_id = f"{task_id}:register:{register}"
        graph.nodes[register_id] = CodeUnit(
            register_id,
            register,
            NodeKind.CONFIG_VARIABLE,
            location(values["register"], path),
            origin=NodeOrigin.SYNTHETIC,
            attributes=(("domain", "ansible"), ("register", register)),
        )
        _edge(
            graph,
            task_id,
            register_id,
            EdgeKind.PRODUCES,
            location(values["register"], path),
            module="register",
            conditional=True,
        )
    loop_expression = scalar(values.get("loop"))
    if loop_expression:
        match = re.fullmatch(r"\{\{\s*(\w+)\.results\s*\}\}", loop_expression)
        if match:
            register_name = match.group(1)
            reference_id = f"ansible:register-ref:{register_name}"
            if reference_id not in graph.nodes:
                graph.nodes[reference_id] = CodeUnit(
                    reference_id,
                    register_name,
                    NodeKind.CONFIG_VARIABLE,
                    location(values["loop"], path),
                    origin=NodeOrigin.PROXY,
                    attributes=(("domain", "ansible"),),
                )
            _edge(
                graph,
                reference_id,
                task_id,
                EdgeKind.CONSUMED_BY,
                location(values["loop"], path),
                module="loop",
                conditional=True,
            )


def _extract_generator(
    graph: CodeGraph,
    task_id: str,
    action: str,
    node: Node,
    *,
    arguments: dict[str, Node],
    path: str,
    host: str,
    conditional: bool,
) -> None:
    task = graph.nodes[task_id]
    algorithm_fields = ("type", "curve", "size", "format", "encryption_level")
    algorithm_attributes = tuple(
        (f"ansible_{key}", value)
        for key in algorithm_fields
        if (value := scalar(arguments.get(key))) is not None
    )
    if algorithm_attributes:
        graph.nodes[task_id] = replace(task, attributes=task.attributes + algorithm_attributes)
    output = scalar(arguments.get("path")) or scalar(arguments.get("public_key_path"))
    if output:
        artifact_id = _artifact(graph, output, host, location(node, path))
        _edge(
            graph,
            task_id,
            artifact_id,
            EdgeKind.PRODUCES,
            location(node, path),
            module=action,
            conditional=conditional,
        )
    input_keys = (
        "privatekey_path",
        "private_key_path",
        "certificate_path",
        "ownca_path",
        "ownca_privatekey_path",
    )
    for key in input_keys:
        if (source := scalar(arguments.get(key))) is not None:
            artifact_id = _artifact(graph, source, host, location(arguments[key], path))
            _edge(
                graph,
                artifact_id,
                task_id,
                EdgeKind.CONSUMED_BY,
                location(arguments[key], path),
                module=action,
                conditional=conditional,
            )


def _extract_file_action(
    graph: CodeGraph,
    task_id: str,
    action: str,
    values: dict[str, Node],
    node: Node,
    *,
    arguments: dict[str, Node],
    path: str,
    host: str,
    conditional: bool,
) -> None:
    loop = values.get("loop") or values.get("with_items")
    rows = _loop_rows(loop)
    for row in rows:
        _extract_file_operation(
            graph,
            task_id,
            action,
            arguments=arguments,
            node=node,
            path=path,
            host=host,
            conditional=conditional,
            row=row,
        )


def _loop_rows(loop: Node | None) -> list[dict[str, str]]:
    if not isinstance(loop, SequenceNode):
        return [{}]
    rows = []
    for entry in loop.value:
        mapping = fields(entry)
        if mapping:
            rows.append(
                {key: value for key, node in mapping.items() if (value := scalar(node)) is not None}
            )
        elif (value := scalar(entry)) is not None:
            rows.append({"__item__": value})
        else:
            rows.append({})
    return rows


def _replace_item(expression: str | None, row: dict[str, str]) -> str | None:
    if expression is None:
        return None
    for key, value in row.items():
        if key == "__item__":
            expression = re.sub(r"\{\{\s*item\s*\}\}", value, expression)
            inner = value.removeprefix("{{").removesuffix("}}").strip()
            basename = (
                f"{{{{ {inner} | basename }}}}"
                if value.startswith("{{") and value.endswith("}}")
                else value.rsplit("/", maxsplit=1)[-1]
            )
            expression = re.sub(r"\{\{\s*item\s*\|\s*basename\s*\}\}", basename, expression)
            continue
        expression = re.sub(r"\{\{\s*item\." + re.escape(key) + r"\s*\}\}", value, expression)
    return expression


def _extract_file_operation(
    graph: CodeGraph,
    task_id: str,
    action: str,
    *,
    arguments: dict[str, Node],
    node: Node,
    path: str,
    host: str,
    conditional: bool,
    row: dict[str, str] | None = None,
) -> None:
    row = row or {}
    source = _replace_item(scalar(arguments.get("src")), row)
    dest_node = arguments.get("dest") or arguments.get("path")
    dest = _replace_item(scalar(dest_node), row)
    if dest and action == "copy":
        task = graph.nodes[task_id]
        if (loop := dict(task.attributes).get("loop")) and ".results" in str(loop):
            dest = dest.replace("{{ item.item }}", "{{ item }}")
    if action == "file" and scalar(arguments.get("state")) == "absent" and dest and dest_node:
        artifact_id = _artifact(graph, dest, host, location(dest_node, path))
        _edge(
            graph,
            task_id,
            artifact_id,
            EdgeKind.REMOVES,
            location(node, path),
            module=action,
            conditional=conditional,
        )
        return
    if action == "slurp":
        if source:
            artifact_id = _artifact(graph, source, host, location(arguments["src"], path))
            _edge(
                graph,
                artifact_id,
                task_id,
                EdgeKind.CONSUMED_BY,
                location(node, path),
                module=action,
                conditional=conditional,
            )
        return
    if source and (action != "template" or not source.endswith(".j2")):
        remote_src = scalar(arguments.get("remote_src"))
        source_host = "controller" if action in {"copy", "template"} else host
        if action == "copy" and remote_src is not None:
            source_host = host if remote_src.lower() == "true" else "controller"
            if remote_src.lower() not in {"true", "false"}:
                source_host = "unknown"
        source_id = _artifact(graph, source, source_host, location(arguments["src"], path))
        _edge(
            graph,
            source_id,
            task_id,
            EdgeKind.CONSUMED_BY,
            location(arguments["src"], path),
            module=action,
            conditional=conditional or source_host == "unknown",
        )
    if dest and dest_node and action in {"copy", "template", "fetch"}:
        dest_host = "controller" if action == "fetch" else host
        dest_id = _artifact(graph, dest, dest_host, location(dest_node, path))
        _edge(
            graph,
            task_id,
            dest_id,
            EdgeKind.PRODUCES,
            location(dest_node, path),
            module=action,
            conditional=conditional,
        )
    if action == "template" and source and source.endswith(".j2"):
        graph.edges.append(
            CodeEdge(
                f"ansible:template-ref:{source}",
                task_id,
                EdgeKind.RENDERS,
                EdgeConfidence.INFERRED,
                location(arguments["src"], path),
                (("ansible_target", source),),
            )
        )


def extract_template(graph: CodeGraph, template_id: str, source: str, path: str) -> None:
    """Record Jinja file reads and variable references without rendering."""
    for match in _JINJA_LOOKUP.finditer(source):
        line = source.count("\n", 0, match.start()) + 1
        evidence = SourceLocation(path, line, line)
        target = match.group(2).strip().strip("\"'")
        if match.group(1) == "template":
            graph.edges.append(
                CodeEdge(
                    template_id,
                    f"ansible:template-ref:{target}",
                    EdgeKind.INCLUDES,
                    EdgeConfidence.INFERRED,
                    evidence,
                    (("ansible_target", target), ("ansible_import", "jinja_lookup")),
                )
            )
        else:
            artifact_id = _artifact(graph, target, "controller", evidence)
            _edge(
                graph,
                artifact_id,
                template_id,
                EdgeKind.CONSUMED_BY,
                evidence,
                module="jinja.lookup.file",
                conditional=True,
            )
    for match in _JINJA_VAR.finditer(source):
        name = match.group(1)
        if name == "lookup":
            continue
        line = source.count("\n", 0, match.start()) + 1
        variable_id = f"ansible:variable-ref:{name}"
        if variable_id not in graph.nodes:
            graph.nodes[variable_id] = CodeUnit(
                variable_id,
                name,
                NodeKind.CONFIG_VARIABLE,
                SourceLocation(path, line, line),
                origin=NodeOrigin.PROXY,
                attributes=(("domain", "ansible"),),
            )
        graph.edges.append(
            CodeEdge(
                variable_id,
                template_id,
                EdgeKind.CONFIGURES,
                EdgeConfidence.UNCERTAIN,
                SourceLocation(path, line, line),
                (("variable_reference", name),),
            )
        )
