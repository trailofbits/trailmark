"""Run a component's unit tests first, retaining every collected test as fallback."""

from __future__ import annotations

from pathlib import Path


def prioritize_tests(source: str, node_ids: list[str]) -> list[str]:
    """Reorder only: an uncaught mutant still runs the entire selected suite."""
    path = Path(source)
    parts = path.parts
    if "tree_sitter_custom" in parts:
        language = parts[parts.index("tree_sitter_custom") + 1]
        preferred = [
            "test_native_grammar.py",
            f"test_{language}_grammar.py",
            f"test_{language}_parser.py",
        ]
    elif "parsers" in parts and path.parent.name != "parsers":
        language = path.parent.name
        preferred = [
            f"test_{language}_local_items.py",
            f"test_{language}_parser.py",
            f"test_{language}_rule_references.py",
            f"test_{language}_verus_regressions.py",
        ]
        if path.name not in {"parser.py", "_scopes.py"}:
            preferred.insert(0, f"test_{language}_{path.stem.removeprefix('_')}.py")
    elif path.name == "_common.py":
        preferred = ["test_common_parser.py", "test_source_context.py", "test_directory_linking.py"]
    elif path.name == "_source_context.py":
        preferred = ["test_source_context.py", "test_common_parser.py", "test_directory_linking.py"]
    elif path.name == "_declarations.py":
        preferred = ["test_declaration_identity.py"]
    elif "models" in parts:
        preferred = {
            "_fast_init.py": ["test_fast_init.py", "test_models.py"],
            "snapshot.py": ["test_snapshots.py", "test_binary_snapshots.py", "test_models.py"],
            "binary.py": ["test_binary_models.py", "test_models.py"],
        }.get(path.name, ["test_models.py"])
    elif "storage" in parts:
        preferred = (
            ["test_binary_models.py", "test_binary_commit_validation.py"]
            if path.name == "binary_index.py"
            else ["test_storage.py", "test_storage_edge_cases.py"]
        )
    elif "query" in parts:
        preferred = ["test_query.py", "test_query_edge_cases.py", "test_hidden_apis.py"]
    elif path.name == "_python_decorators.py":
        preferred = ["test_python_decorator_bindings.py", "test_entrypoints.py"]
    elif path.name == "_callable_references.py":
        preferred = [
            "test_callable_references.py",
            "test_callable_binding_boundaries.py",
            "test_php_callables.py",
        ]
    else:
        preferred = [f"test_{path.stem.removeprefix('_')}.py"]
    ranks = {name: rank for rank, name in enumerate(preferred)}
    return sorted(
        node_ids, key=lambda node: ranks.get(Path(node.split("::", 1)[0]).name, len(ranks))
    )


def relative_node_ids(node_ids: list[str], root: Path) -> list[str]:
    """Keep parameter IDs verbatim; uppercase IDs are real pytest parameters."""
    result = []
    for node_id in node_ids:
        file, separator, test = node_id.partition("::")
        path = Path(file)
        if path.is_absolute() and path.is_relative_to(root):
            file = path.relative_to(root).as_posix()
        result.append(file + separator + test)
    return result
