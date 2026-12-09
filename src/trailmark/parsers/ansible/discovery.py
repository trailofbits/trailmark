"""Conservative path and content classification for Ansible source files."""

from __future__ import annotations

import re
from hashlib import sha256
from pathlib import Path

from trailmark.parsers._common import module_id_from_path

_ROLE_PARTS = frozenset({"tasks", "handlers", "defaults", "vars", "meta", "templates"})
_PLAYBOOK_ENTRY = re.compile(r"(?m)^-\s*(?:hosts|import_playbook):")
_NAMED_PLAY = re.compile(r"(?m)^-\s*name:")
_HOSTS_KEY = re.compile(r"(?m)^\s+hosts:")


def role_directory(path: str) -> Path | None:
    """Find the owning role in nested collections or a standalone role checkout."""
    file = Path(path)
    for directory in file.parents:
        if directory.name not in _ROLE_PARTS:
            continue
        role = directory.parent
        if "roles" in role.parts:
            return role
        if (role / "tasks" / "main.yml").is_file() or _standalone_playbook(role):
            return role
    return None


def role_node_id(directory: Path, root: Path) -> str:
    """Keep same-named roles in separate project trees distinct."""
    relative = directory.resolve().relative_to(root.resolve())
    return f"ansible:role:{relative.as_posix()}"


def role_reference_id(path: str, name: str) -> str:
    """Give an unresolved role reference a source-scoped identity."""
    digest = sha256(f"{module_id_from_path(path)}\0{name}".encode()).hexdigest()[:20]
    return f"ansible:role-ref:{digest}"


def _standalone_playbook(root: Path) -> bool:
    main = root / "main.yml"
    if not main.is_file():
        return False
    try:
        return _looks_like_playbook(main.read_text(encoding="utf-8")[:65536])
    except (OSError, UnicodeError):
        return False


def _looks_like_playbook(source: str) -> bool:
    return _PLAYBOOK_ENTRY.search(source) is not None or (
        _NAMED_PLAY.search(source) is not None and _HOSTS_KEY.search(source) is not None
    )


def _referenced_by_local_playbook(file: Path) -> bool:
    target = re.compile(
        r"(?m)^\s*-?\s*(?:import_playbook|import_tasks|include_tasks):\s*['\"]?"
        + re.escape(file.name)
        + r"(?=['\"\s]|$)"
    )
    for suffix in ("*.yml", "*.yaml"):
        for sibling in file.parent.glob(suffix):
            if sibling == file:
                continue
            try:
                source = sibling.read_text(encoding="utf-8")[:65536]
            except (OSError, UnicodeError):
                continue
            if _looks_like_playbook(source) and target.search(source):
                return True
    return False


def is_ansible_source(path: str) -> bool:
    """Select conventional Ansible files without claiming every YAML file."""
    file = Path(path)
    if file.suffix.lower() not in {".yml", ".yaml", ".j2"}:
        return False
    role = role_directory(path)
    if role is not None:
        if file.suffix.lower() != ".j2":
            return True
        return "templates" in file.relative_to(role).parts
    parts = file.parts
    if "playbooks" in parts and (file.suffix.lower() in {".yml", ".yaml"} or "templates" in parts):
        return True
    if file.suffix.lower() == ".j2":
        return False
    try:
        with file.open(encoding="utf-8") as source:
            prefix = source.read(65536)
    except (OSError, UnicodeError):
        return False
    return _looks_like_playbook(prefix) or _referenced_by_local_playbook(file)
