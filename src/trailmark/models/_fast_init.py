"""Faster ``__init__`` for plain frozen dataclasses built in large numbers.

A frozen dataclass's generated ``__init__`` assigns each field through
``object.__setattr__``. For a dataclass whose fields are all positional init
fields with plain (immutable) defaults and no ``__post_init__``, filling
``__dict__`` in field order builds the same instance: same attributes, same
``__dict__`` order, and the same signature, defaults and argument validation.
"""

from __future__ import annotations

import dataclasses
import sys
from typing import Any


def fast_init[T: type](cls: T) -> T:
    """Replace ``cls.__init__`` when it is equivalent to fill ``__dict__`` directly."""
    fields = dataclasses.fields(cls)  # ty: ignore[invalid-argument-type]
    if (
        hasattr(cls, "__post_init__")
        or "__slots__" in cls.__dict__
        or any(
            not field.init
            or field.kw_only
            or field.default_factory is not dataclasses.MISSING
            or field.name.startswith("__")
            for field in fields
        )
    ):
        return cls
    namespace: dict[str, object] = {}
    parameters = []
    defaults = []
    for field in fields:
        parameters.append(field.name)
        if field.default is not dataclasses.MISSING:
            defaults.append(field.default)
    assignments = ", ".join(f"{field.name!r}: {field.name}" for field in fields)
    signature = ", ".join(parameters)
    source = f"def __init__(self, {signature}):\n    self.__dict__.update({{{assignments}}})"
    exec(  # noqa: S102 - parameters come from the dataclass's own field names
        source, vars(sys.modules[cls.__module__]), namespace
    )
    init: Any = namespace["__init__"]
    init.__defaults__ = tuple(defaults) or None
    init.__annotations__ = cls.__init__.__annotations__.copy()
    init.__qualname__ = f"{cls.__qualname__}.__init__"
    init.__module__ = cls.__module__
    cls.__init__ = init
    return cls
