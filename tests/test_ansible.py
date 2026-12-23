"""Behavioral coverage for static Ansible task and key-provisioning graphs."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import pytest

from trailmark import cli, diagram
from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import detect_languages, parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _write(root: Path, relative: str, content: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def test_ansible_key_flow_crosses_imports_register_and_jinja(tmp_path: Path) -> None:
    _write(tmp_path, "unrelated.yaml", "services:\n  web: image\n")
    _write(
        tmp_path,
        "site.yml",
        """- hosts: vpn
  tasks:
    - import_role:
        name: vpn
""",
    )
    _write(
        tmp_path,
        "roles/vpn/tasks/main.yml",
        """- import_tasks: keys.yml
  delegate_to: localhost
- name: Install client config
  template:
    src: client.conf.j2
    dest: /etc/vpn/client.conf
""",
    )
    _write(
        tmp_path,
        "roles/vpn/tasks/keys.yml",
        """- name: Generate raw key
  community.crypto.openssl_privatekey:
    type: X25519
    path: "{{ key_dir }}/private/{{ item }}.raw"
  loop: "{{ users }}"
- name: Read raw key
  slurp:
    src: "{{ key_dir }}/private/{{ item }}.raw"
  loop: "{{ users }}"
  register: private_keys
- name: Save encoded key
  copy:
    dest: "{{ key_dir }}/private/{{ item.item }}"
    content: "{{ item.content }}"
  loop: "{{ private_keys.results }}"
""",
    )
    _write(
        tmp_path,
        "roles/vpn/templates/client.conf.j2",
        """PrivateKey = {{ lookup('file', key_dir + '/private/' + item) }}
""",
    )
    assert detect_languages(str(tmp_path)) == ["ansible"]
    graph = parse_directory(str(tmp_path), "auto")
    assert graph.source_file_counts == {"ansible": 4}
    assert not graph.parse_diagnostics
    assert any(node.kind == NodeKind.ROLE and node.name == "vpn" for node in graph.nodes.values())
    raw_task = next(node for node in graph.nodes.values() if node.name == "Generate raw key")
    assert dict(raw_task.attributes)["ansible_type"] == "X25519"
    raw = next(node.id for node in graph.nodes.values() if node.name == "Generate raw key")
    install = next(node.id for node in graph.nodes.values() if node.name == "Install client config")
    engine = QueryEngine.from_graph(graph)
    paths = engine.paths_between(
        raw,
        install,
        max_depth=12,
        edge_kinds=("produces", "consumed_by", "configures", "renders"),
    )
    assert len(paths) == 1
    assert any(graph.nodes[node_id].kind == NodeKind.CONFIG_TEMPLATE for node_id in paths[0])
    artifacts = [
        graph.nodes[node_id]
        for node_id in paths[0]
        if graph.nodes[node_id].kind == NodeKind.ARTIFACT
    ]
    assert len(artifacts) == 2
    assert all(dict(node.attributes)["host"] == "controller" for node in artifacts)
    evidence = engine.provisioning_paths_between(raw, install)
    assert len(evidence) == 1
    assert len(evidence[0]["steps"]) == len(paths[0]) - 1
    assert all(step["edges"][0]["location"]["file_path"] for step in evidence[0]["steps"])
    rendered = diagram.emit_provisioning(engine, raw, install, 20, "LR")
    assert rendered.startswith("flowchart LR\n")
    assert "Generate raw key, task" in rendered
    assert "Install client config, task" in rendered
    assert "@ controller" in rendered
    assert "produces " in rendered and "consumed_by " in rendered
    assert "keys.yml:" in rendered
    all_edges = diagram.emit_provisioning(engine, None, None, 20, "TB")
    assert "Generate raw key, task" in all_edges
    assert "Install client config, task" in all_edges
    from_only = diagram.emit_provisioning(engine, raw, None, 1, "TB")
    assert "Generate raw key, task" in from_only
    assert "Read raw key, task" not in from_only
    to_only = diagram.emit_provisioning(engine, None, install, 1, "TB")
    assert "Install client config, task" in to_only
    assert "Generate raw key, task" not in to_only
    assert not engine.reachable_from(raw)
    assert any(edge.kind == EdgeKind.INCLUDES for edge in graph.edges)


def test_provisioning_diagram_optional_endpoints_and_valid_depth(tmp_path: Path) -> None:
    _write(tmp_path, "site.yml", "- hosts: all\n  tasks: []\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="ansible")
    args = diagram.parse_args(["-t", str(tmp_path), "-l", "ansible", "-T", "provisioning"])
    assert "No provisioning edges found" in diagram.render_diagram(engine, args)
    args = diagram.parse_args(
        ["-t", str(tmp_path), "-l", "ansible", "-T", "provisioning", "--from", "a", "--to", "b"]
    )
    assert args.source == "a" and args.target_node == "b"
    args.focus = "task"
    with pytest.raises(ValueError, match="--focus cannot be combined"):
        diagram.render_diagram(engine, args)
    args.diagram_type = "call-graph"
    args.focus = None
    with pytest.raises(ValueError, match="require --type provisioning"):
        diagram.render_diagram(engine, args)
    with pytest.raises(ValueError, match="not found"):
        diagram.emit_provisioning(engine, "missing", None, 2, "TB")
    node_id = next(node.id for node in engine._store._graph.nodes.values())
    with pytest.raises(ValueError, match="depth must be at least 1"):
        diagram.emit_provisioning(engine, node_id, node_id, 0, "TB")
    assert "No provisioning path found" in diagram.emit_provisioning(
        engine, node_id, node_id, 2, "TB"
    )


def test_provisioning_cli_detects_ansible_without_language_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        "site.yml",
        "- hosts: vpn\n  tasks:\n    - name: Save key\n      copy:\n"
        "        dest: /etc/vpn/key\n        content: '{{ key }}'\n",
    )
    _write(tmp_path, "helper.py", "def helper():\n    return 1\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys, "argv", ["trailmark", "diagram", "--target", ".", "--type", "provisioning"]
    )
    cli.main()
    output = capsys.readouterr().out
    assert output.startswith("flowchart TB\n")
    assert "Save key, task" in output
    assert "produces " in output and "site.yml:" in output


def test_ansible_reports_unresolved_import_and_yaml_error(tmp_path: Path) -> None:
    _write(tmp_path, "site.yml", "- hosts: all\n  tasks:\n    - include_tasks: '{{ task_file }}'\n")
    graph = parse_directory(str(tmp_path), "ansible")
    assert any(item.kind == "unresolved_import" for item in graph.parse_diagnostics)
    with pytest.raises(ValueError, match="Incomplete source analysis"):
        parse_directory(str(tmp_path), "ansible", strict=True)
    broken = tmp_path / "broken.yml"
    broken.write_text("- hosts: [\n")
    assert any(
        item.kind == "syntax_error"
        for item in parse_file(str(broken), language="ansible").parse_diagnostics
    )


def test_ansible_links_role_handler_and_reports_cyclic_alias(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "roles/vpn/tasks/main.yml",
        "- name: Configure VPN\n  debug: msg=ready\n  notify: Restart VPN\n",
    )
    _write(
        tmp_path,
        "roles/vpn/handlers/main.yml",
        "- name: Restart VPN\n  debug: msg=restarted\n",
    )
    _write(tmp_path, "site.yml", "- hosts: vpn\n  roles: [vpn]\n")
    graph = parse_directory(str(tmp_path), "ansible")
    handler = next(node for node in graph.nodes.values() if node.name == "Restart VPN")
    task = next(node for node in graph.nodes.values() if node.name == "Configure VPN")
    assert handler.kind == NodeKind.HANDLER
    assert any(
        edge.source_id == task.id
        and edge.target_id == handler.id
        and edge.kind == EdgeKind.NOTIFIES
        for edge in graph.edges
    )
    assert not graph.parse_diagnostics

    _write(
        tmp_path,
        "roles/vpn/tasks/cycle.yml",
        "- &loop\n  name: Loop\n  block: [*loop]\n",
    )
    graph = parse_directory(str(tmp_path), "ansible")
    assert any(item.kind == "unsupported_syntax" for item in graph.parse_diagnostics)


def test_nested_role_imports_and_template_are_discovered(tmp_path: Path) -> None:
    _write(tmp_path, "site.yml", "- hosts: web\n  roles: [custom/web]\n")
    _write(
        tmp_path,
        "roles/custom/web/tasks/main.yml",
        "- name: Load settings\n"
        "  ansible.builtin.include_tasks: '{{ role_path }}/tasks/settings.yml'\n",
    )
    _write(
        tmp_path,
        "roles/custom/web/tasks/settings.yml",
        "- name: Install settings\n  ansible.builtin.copy:\n"
        "    src: settings.conf\n    dest: /etc/web/settings.conf\n",
    )
    _write(tmp_path, "roles/custom/web/templates/client.j2", "Setting = {{ setting_path }}\n")
    graph = parse_directory(str(tmp_path), "auto")
    assert graph.source_file_counts == {"ansible": 4}
    assert not graph.parse_diagnostics
    role = next(node for node in graph.nodes.values() if node.kind == NodeKind.ROLE)
    assert role.name == "web"
    assert any(edge.target_id == role.id and edge.kind == EdgeKind.INCLUDES for edge in graph.edges)
    assert any(node.kind == NodeKind.CONFIG_TEMPLATE for node in graph.nodes.values())
    assert any(
        node.kind == NodeKind.ARTIFACT and node.name == "/etc/web/settings.conf"
        for node in graph.nodes.values()
    )
    assert any(
        edge.kind == EdgeKind.INCLUDES and graph.nodes[edge.target_id].name == "settings.yml"
        for edge in graph.edges
    )


def test_standalone_role_and_local_playbook_imports_are_discovered(tmp_path: Path) -> None:
    role = tmp_path / "role"
    _write(
        role,
        "tasks/main.yml",
        "- name: Install config\n  ansible.builtin.template:\n"
        "    src: config.j2\n    dest: /etc/app/config\n",
    )
    _write(role, "templates/config.j2", "setting={{ value }}\n")
    graph = parse_directory(str(role), "auto")
    assert graph.source_file_counts == {"ansible": 2}
    assert any(node.kind == NodeKind.ROLE for node in graph.nodes.values())
    assert any(edge.kind == EdgeKind.RENDERS for edge in graph.edges)

    playbook = tmp_path / "playbook"
    _write(
        playbook,
        "main.yml",
        "- hosts: all\n  tasks:\n    - import_tasks: setup.yml\n"
        "    - import_tasks: tasks/config.yml\n",
    )
    _write(playbook, "setup.yml", "- name: Setup\n  debug: msg=ok\n")
    _write(playbook, "tasks/config.yml", "- name: Configure\n  debug: msg=ok\n")
    graph = parse_directory(str(playbook), "auto")
    assert graph.source_file_counts == {"ansible": 3}
    assert not graph.parse_diagnostics
    assert any(node.name == "Setup" for node in graph.nodes.values())
    assert any(node.name == "Configure" for node in graph.nodes.values())


def test_same_named_roles_in_separate_projects_stay_distinct(tmp_path: Path) -> None:
    for project in ("one", "two"):
        _write(tmp_path, f"{project}/site.yml", "- hosts: vpn\n  roles: [common]\n")
        _write(
            tmp_path, f"{project}/roles/common/tasks/main.yml", "- name: Work\n  debug: msg=ok\n"
        )
    graph = parse_directory(str(tmp_path), "ansible")
    roles = [node for node in graph.nodes.values() if node.kind == NodeKind.ROLE]
    assert len(roles) == 2
    assert {node.id for node in roles} == {
        "ansible:role:one/roles/common",
        "ansible:role:two/roles/common",
    }
    for edge in graph.edges:
        if edge.kind != EdgeKind.INCLUDES or graph.nodes[edge.target_id].kind != NodeKind.ROLE:
            continue
        source = graph.nodes[edge.source_id].location.file_path
        target = graph.nodes[edge.target_id].location.file_path
        assert Path(source).parts[-2] == Path(target).parts[-5]
    assert not graph.parse_diagnostics


def test_qualified_copy_loop_and_remote_source(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "site.yml",
        """- hosts: app
  tasks:
    - name: Upload configuration
      ansible.builtin.copy:
        src: '{{ item }}'
        dest: '/etc/app/{{ item | basename }}'
        remote_src: true
      with_items:
        - '/tmp/first.conf'
        - '/tmp/second.conf'
""",
    )
    graph = parse_directory(str(tmp_path), "ansible")
    assert sum(edge.kind == EdgeKind.PRODUCES for edge in graph.edges) == 2
    assert sum(edge.kind == EdgeKind.CONSUMED_BY for edge in graph.edges) == 2
    assert not graph.parse_diagnostics


def test_non_playbook_yaml_with_nested_hosts_is_not_claimed(tmp_path: Path) -> None:
    _write(tmp_path, "site.yml", "- hosts: all\n  tasks: []\n")
    _write(tmp_path, ".kitchen.yml", "provisioner:\n  hosts: localhost\n  <% ruby %>\n")
    graph = parse_directory(str(tmp_path), "auto")
    assert graph.source_file_counts == {"ansible": 1}
    assert not graph.parse_diagnostics


def test_ansible_source_policy_does_not_claim_unrelated_yaml(tmp_path: Path) -> None:
    _write(tmp_path, "site.yml", "- hosts: all\n  tasks: []\n")
    _write(tmp_path, "settings.yaml", "database: example\n")
    graph = parse_directory(str(tmp_path), "auto")
    files = cast(list[dict[str, str]], graph.source_policy["files"])
    assert any(
        file["path"].endswith("settings.yaml") and file["status"] == "unparsed" for file in files
    )


def test_ansible_merges_with_code_and_survives_snapshot(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "site.yml",
        "- hosts: all\n  tasks:\n    - name: Run helper\n      debug: msg=ok\n",
    )
    _write(tmp_path, "helper.py", "def helper():\n    return 1\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert engine.summary()["source_file_counts"] == {"python": 1, "ansible": 1}
    snapshot = engine.to_snapshot()
    restored = QueryEngine.from_snapshot(snapshot, verify_sources=True)
    assert restored.summary()["source_file_counts"] == {"python": 1, "ansible": 1}
    assert any(node.kind == NodeKind.TASK for node in restored._store._graph.nodes.values())
