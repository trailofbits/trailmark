"""Conservative path and content classification for Ansible source files."""

from __future__ import annotations

import re
from pathlib import Path

_ROLE_PARTS = frozenset({"tasks", "handlers", "defaults", "vars", "meta", "templates"})
_PLAYBOOK_MARKER = re.compile(r"(?m)^\s*(?:-\s*)?(?:hosts|import_playbook):")


def is_ansible_source(path: str) -> bool:
    """Select conventional Ansible files without claiming every YAML file."""
    file = Path(path)
    if file.suffix.lower() not in {".yml", ".yaml", ".j2"}:
        return False
    parts = file.parts
    if "roles" in parts:
        index = parts.index("roles")
        if len(parts) > index + 3 and parts[index + 2] in _ROLE_PARTS:
            return file.suffix.lower() != ".j2" or parts[index + 2] == "templates"
    if "playbooks" in parts and file.suffix.lower() in {".yml", ".yaml"}:
        return True
    if file.suffix.lower() == ".j2":
        return False
    try:
        with file.open(encoding="utf-8") as source:
            prefix = source.read(65536)
    except (OSError, UnicodeError):
        return False
    return _PLAYBOOK_MARKER.search(prefix) is not None
