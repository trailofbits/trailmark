"""A faster ``dataclasses.replace`` for trailmark's plain frozen dataclasses.

``dataclasses.replace`` rebuilds an instance through ``__init__``, which is
costly on hot paths that create one modified copy per edge or unit. For a
dataclass instance whose state lives in ``__dict__``, whose fields are all
init fields, and with no ``__post_init__``, a copy of that state with the
changed fields is exactly what ``__init__`` would build. Anything else, including
unknown field names, goes through ``dataclasses.replace`` and its errors.
"""

from __future__ import annotations

import dataclasses
from functools import cache
from typing import Any


@cache
def _plain(cls: type) -> frozenset[str] | None:
    """Field names of a dataclass that a state copy can reproduce, else None."""
    if not dataclasses.is_dataclass(cls) or hasattr(cls, "__post_init__"):
        return None
    if "__slots__" in cls.__dict__:
        return None
    fields = dataclasses.fields(cls)
    if any(not field.init for field in fields):
        return None
    return frozenset(field.name for field in fields)


def replace[T](obj: T, /, **changes: Any) -> T:  # noqa: ANN401 - mirrors dataclasses.replace
    """Return ``dataclasses.replace(obj, **changes)``."""
    names = _plain(type(obj))
    state = getattr(obj, "__dict__", None)
    if names is None or state is None or len(state) != len(names) or not names.issuperset(changes):
        return dataclasses.replace(obj, **changes)  # ty: ignore[invalid-argument-type]
    new = object.__new__(type(obj))
    new.__dict__.update(state)
    new.__dict__.update(changes)
    return new
