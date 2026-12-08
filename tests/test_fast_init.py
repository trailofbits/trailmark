"""Bulk constructors preserve dataclass defaults and decline incompatible records."""

from dataclasses import dataclass, field
from inspect import unwrap

import pytest

from trailmark.models._fast_init import fast_init

pytestmark = pytest.mark.mutation_fast


def test_bulk_writer_inherits_defaults_and_preserves_constructor_metadata() -> None:
    @dataclass(frozen=True)
    class Record:
        value: str
        enabled: bool = True

        def _init_fields(self, value: str, enabled: bool = False) -> None:
            self.__dict__.update(value=value, enabled=enabled)

    generated = Record.__init__
    assert fast_init(Record) is Record
    assert Record.__init__ is Record._init_fields
    assert unwrap(Record.__init__) is generated
    assert Record("value").enabled is True
    assert Record("value", False).enabled is False
    assert Record(value="value", enabled=False).value == "value"


@pytest.mark.parametrize(
    "incompatible", ["post_init", "slots", "init", "kw_only", "factory", "order"]
)
def test_incompatible_fields_retain_the_generated_constructor(incompatible: str) -> None:
    namespace = {}
    if incompatible == "post_init":
        namespace["__post_init__"] = lambda self: object.__setattr__(self, "value", "checked")

    def writer(self: object, value: str, other: int = 2) -> None:
        raise AssertionError("An incompatible bulk writer must never run")

    # The order case has the same fields but a different positional binding contract.
    namespace["_init_fields"] = writer
    namespace["__annotations__"] = {"value": str, "other": int}
    namespace["other"] = 2
    namespace["value"] = (
        field(default="default", init=False)
        if incompatible == "init"
        else field(default="default", kw_only=True)
        if incompatible == "kw_only"
        else field(default_factory=lambda: "default")
        if incompatible == "factory"
        else "default"
    )
    if incompatible == "order":
        namespace["__annotations__"] = {"other": int, "value": str}
    record = dataclass(frozen=True, slots=incompatible == "slots")(type("Record", (), namespace))
    generated = record.__init__
    assert fast_init(record) is record
    assert record.__init__ is generated
    assert record().value == ("checked" if incompatible == "post_init" else "default")
