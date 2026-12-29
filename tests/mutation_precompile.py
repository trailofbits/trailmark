"""Compile ordinary instrumented modules once in the runner's private directory."""

from __future__ import annotations

import hashlib
import inspect
import json
import marshal
import sys
import warnings
from pathlib import Path
from types import CodeType

import pytest
from pytest_gremlins.instrumentation import origin_finder


def _job_code(
    entries: dict[str, tuple[str, str, str]], origin: str, encoded: str
) -> CodeType | None:
    """Embedded in both pinned loaders. Only the producer supplies the trusted digests."""
    import hashlib
    import marshal
    from pathlib import Path

    entry = entries.get(origin)
    if entry is None:
        return None
    path, tree_digest, code_digest = entry
    if hashlib.sha256(encoded.encode()).hexdigest() != tree_digest:
        return None
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() != code_digest:
        return None
    # Exact bytes produced locally by this interpreter for this tree and origin.
    return marshal.loads(data)  # noqa: S302


def _compile(origin: str, encoded_tree: str | None) -> bytes | None:
    # Use the plugin's final tree, including its import-time ACTIVE_GREMLIN switch.
    # The incoming transformer tree does not yet contain that initialization.
    if encoded_tree is None:
        return None
    tree = origin_finder.GremlinLoader._unpickle_tree(encoded_tree)
    if tree is None:
        return None
    with warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        try:
            code = compile(tree, origin, "exec", dont_inherit=True)
            if not emitted:
                return marshal.dumps(code)
        except (RecursionError, SyntaxError, ValueError, TypeError, OverflowError):
            pass
    # Preserve the child interpreter's warning filters and fallback behavior.
    return None


def precompile(directory: Path) -> int:
    """Only consume the fresh sources file just written by pytest-gremlins."""
    if sys.implementation.name != "cpython":
        return 0
    entries = {}
    sources = json.loads((directory / "sources.json").read_text())
    for entry in sources.values():
        data = _compile(entry["origin"], entry.get("tree"))
        if data is None:
            continue
        code_digest = hashlib.sha256(data).hexdigest()
        path = directory / code_digest
        path.write_bytes(data)
        entries[entry["origin"]] = (
            str(path),
            hashlib.sha256(entry["tree"].encode()).hexdigest(),
            code_digest,
        )
    if not entries:
        return 0

    # The bootstrap and spawn hook embed the same origin finder. Either may
    # install it first. Keep the upstream path for rewritten assertions, other
    # Python builds, optimization levels, compiler flags, aliases and cache misses.
    finder = inspect.getsource(origin_finder)
    original = "        tree = self._unpickle_tree(self._encoded_tree)"
    if finder.count(original) != 1:
        raise pytest.UsageError("Revalidate the pinned instrumented loader")
    lookup = """        if not self._original_loader_is_rewrite_hook():
            code = _job_code(_job_entries, module.__spec__.origin, self._encoded_tree)
            if code is not None:
                return code
"""
    identity = "(sys.version, sys.executable, sys.flags.optimize, sys._xoptions)"
    producer = (sys.version, sys.executable, sys.flags.optimize, sys._xoptions)
    adapted = (
        finder.replace(original, lookup + original)
        + "\n"
        + inspect.getsource(_job_code)
        + f"\n_job_entries = {entries!r} if {identity} == {producer!r} else {{}}\n"
    )
    for name, before, after in (
        ("gremlin_bootstrap.py", finder, adapted),
        ("spawn_hook/sitecustomize.py", repr(finder), repr(adapted)),
    ):
        path = directory / name
        source = path.read_text()
        if source.count(before) != 1:
            raise pytest.UsageError(f"Revalidate the pinned mutation loader in {name}")
        path.write_text(source.replace(before, after))
    return len(entries)
