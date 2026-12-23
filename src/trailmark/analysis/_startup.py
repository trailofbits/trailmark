"""Recognize program startup conventions on declarations and script bodies."""

from __future__ import annotations

from pathlib import Path

from trailmark._paths import lower_suffix
from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.models.nodes import CodeUnit, NodeKind

# These frontends have specific declaration roles. A field, private helper or
# policy named "main" does not become a CLI just because of its spelling.
_NO_CLI = frozenset(
    {
        ".proto",
        ".thrift",
        ".graphql",
        ".gql",
        ".graphqls",
        ".sql",
        ".rego",
        ".sol",
        ".ak",
        ".move",
        ".tact",
        ".masm",
        ".erl",
    }
)

_INTERPRETERS = {
    ".bash": {"bash"},
    ".sh": {"sh", "bash", "dash", "ksh", "zsh"},
    ".jl": {"julia"},
    ".lua": {"lua", "lua5.1", "lua5.2", "lua5.3", "lua5.4", "luajit"},
    ".pl": {"perl"},
    ".ps1": {"pwsh", "powershell"},
    ".r": {"Rscript"},
    ".php": {"php"},
}


def is_script_entry(unit: CodeUnit, extension: str) -> bool:
    """Recognize an interpreter directive on the outer file body only."""
    if extension not in _INTERPRETERS or not unit.id.endswith(":" + unit.name):
        return False
    if unit.name != ("<chunk>" if extension == ".lua" else "<script>"):
        return False
    if extension == ".ps1" and unit.parameters:
        return True
    try:
        with Path(unit.location.file_path).open("rb") as source:
            line = source.readline(512)
    except OSError:
        return False
    if not line.startswith(b"#!"):
        return False
    words = line[2:].decode("utf-8", errors="replace").split()
    if not words:
        return False
    command = Path(words[0]).name
    if command == "env":
        args = words[1:]
        if args and args[0] == "-S":
            args = args[1:]
        if not args:
            return False
        command = Path(args[0]).name
    return command in _INTERPRETERS[extension]


def is_main(unit: CodeUnit, declarations: DeclarationCache) -> bool:
    """Apply language startup rules before the generic lowercase main fallback."""
    if unit.kind not in {NodeKind.FUNCTION, NodeKind.METHOD}:
        return False
    attributes = dict(unit.attributes)
    if attributes.get("executable") is False or attributes.get("assumed"):
        return False
    extension = lower_suffix(unit.location.file_path)
    if extension in _NO_CLI:
        return False
    if extension == ".vb":
        return attributes.get("vb_main") is True
    if extension == ".cs":
        return attributes.get("csharp_main") is True
    if extension == ".dfy":
        return attributes.get("declaration_role") == "method" and bool(
            attributes.get("dafny_main", unit.name == "Main")
        )
    if extension == ".lean":
        return (
            attributes.get("lean_qualified_name") == "main"
            and attributes.get("lean_declaration") in {"def", "opaque", "abbrev"}
            and not attributes.get("lean_private")
        )
    if extension in {".c", ".cc", ".cpp", ".cxx", ".m", ".mm"}:
        return unit.kind == NodeKind.FUNCTION and (
            unit.name in {"main", "wmain"}
            or (unit.name in {"WinMain", "wWinMain"} and len(unit.parameters) == 4)
        )
    if extension in {".ps1", ".psm1"}:
        return unit.kind == NodeKind.FUNCTION and unit.name.casefold() == "main"
    if unit.name != "main":
        return False
    if extension == ".jl":
        return attributes.get("julia_main") is True
    if extension in {".fst", ".fsti"}:
        return not attributes.get("signature") and extension == ".fst"
    if extension in {".mlw", ".why"}:
        return attributes.get("declaration_role") in {"let", "recursive_binding"}
    if extension == ".go":
        return (
            unit.kind == NodeKind.FUNCTION
            and attributes.get("go_package") == "main"
            and not unit.parameters
            and unit.return_type is None
        )
    if extension == ".zig":
        return unit.kind == NodeKind.FUNCTION and bool(attributes.get("zig_public"))
    if extension == ".rs":
        node = declarations.declaration(unit)
        return unit.kind == NodeKind.FUNCTION and (
            node is None or node.parent == declarations.syntax_root(unit.location.file_path)
        )
    if extension in {".dart", ".hs"}:
        return unit.kind == NodeKind.FUNCTION and unit.id.endswith(":main")
    return True
