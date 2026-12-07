"""Install static bulk field writers with the frozen dataclass constructor's public signature."""

from __future__ import annotations

import dataclasses
from functools import update_wrapper
from inspect import signature


def fast_init[T: type](cls: T) -> T:
    """Keep the dataclass initializer if its fields no longer match the bulk writer."""
    generated = cls.__init__
    writer = vars(cls)["_init_fields"]
    fields = dataclasses.fields(cls)  # ty: ignore[invalid-argument-type]
    if (
        hasattr(cls, "__post_init__")
        or "__slots__" in vars(cls)
        or any(
            not f.init or f.kw_only or f.default_factory is not dataclasses.MISSING for f in fields
        )
    ):
        return cls
    # Field order determines positional calls, and the generated defaults can include enums.
    if tuple(signature(writer).parameters) != tuple(signature(generated).parameters):
        return cls
    writer.__defaults__ = generated.__defaults__
    update_wrapper(writer, generated)
    cls.__init__ = writer
    return cls
