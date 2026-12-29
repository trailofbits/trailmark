"""Identify Android lifecycle overrides from direct base and parameter types."""

from __future__ import annotations

from collections.abc import Mapping

from tree_sitter import Node

from trailmark.models.nodes import CodeUnit
from trailmark.parsers._common import first_child_by_type, node_text
from trailmark.parsers._jvm import _base_names

_ACTIVITY = {
    "onCreate": (("Bundle",), ("Bundle", "PersistableBundle")),
    "onStart": ((),),
    "onResume": ((),),
    "onNewIntent": (("Intent",), ("Intent", "ComponentCaller")),
    "onActivityResult": (("int", "int", "Intent"), ("int", "int", "Intent", "ComponentCaller")),
}
_SERVICE = {
    "onCreate": ((),),
    "onStart": (("Intent", "int"),),
    "onStartCommand": (("Intent", "int", "int"),),
}
_BIND = {"onBind": (("Intent",),)}
_JOBS = {"onStartJob": (("JobParameters",),), "onStopJob": (("JobParameters",),)}
_COMPONENTS = {
    "Activity": _ACTIVITY,
    "ComponentActivity": _ACTIVITY,
    "AppCompatActivity": _ACTIVITY,
    "FragmentActivity": _ACTIVITY,
    "Application": {"onCreate": ((),)},
    "ContentProvider": {"onCreate": ((),)},
    "BroadcastReceiver": {"onReceive": (("Context", "Intent"),)},
    "Service": {**_SERVICE, **_BIND},
    "IntentService": {**_SERVICE, **_BIND, "onHandleIntent": (("Intent",),)},
    # JobService.onBind is final.
    "JobService": {**_SERVICE, **_JOBS},
}
ANDROID_METHODS = frozenset(name for methods in _COMPONENTS.values() for name in methods)
_PLATFORM_TYPES = {
    "android.app.Activity",
    "android.app.Application",
    "android.app.ComponentCaller",
    "android.app.IntentService",
    "android.app.Service",
    "android.app.job.JobParameters",
    "android.app.job.JobService",
    "android.content.BroadcastReceiver",
    "android.content.ContentProvider",
    "android.content.Context",
    "android.content.Intent",
    "android.os.Bundle",
    "android.os.PersistableBundle",
    "android.support.v4.app.FragmentActivity",
    "android.support.v7.app.AppCompatActivity",
    "androidx.activity.ComponentActivity",
    "androidx.appcompat.app.AppCompatActivity",
    "androidx.core.app.ComponentActivity",
    "androidx.fragment.app.FragmentActivity",
}


def _resolve(spelling: str, imports: Mapping[str, str | None]) -> str:
    if "." in spelling:
        return spelling
    return imports.get(spelling, spelling) or ""


def _parameter(spelling: str, imports: Mapping[str, str | None], kotlin: bool) -> str:
    name = _resolve(spelling.removesuffix("?") if kotlin else spelling, imports)
    if kotlin and name in {"Int", "kotlin.Int"}:
        return "" if spelling.endswith("?") else "int"
    return name.rsplit(".", 1)[-1] if name in _PLATFORM_TYPES else name


def _vararg(method: Node) -> bool:
    params = first_child_by_type(method, "function_value_parameters")
    return params is not None and any(
        node_text(modifier) == "vararg"
        for child in params.named_children
        if child.type == "parameter_modifiers"
        for modifier in child.named_children
    )


def android_callback(
    unit: CodeUnit,
    method: Node,
    owner: Node,
    imports: Mapping[str, str | None],
    *,
    kotlin: bool,
    protected: bool,
) -> bool:
    """Prefer a known base over the weaker Activity suffix convention."""
    if kotlin and (method.child_by_field_name("receiver") or _vararg(method)):
        return False
    for clause in owner.named_children:
        if clause.type not in {"superclass", "delegation_specifier"}:
            continue
        for spelling in _base_names(clause):
            base = _resolve(spelling, imports)
            name = base.rsplit(".", 1)[-1]
            if name not in _COMPONENTS:
                if spelling in _COMPONENTS:
                    return False
                continue
            if "." in base and base not in _PLATFORM_TYPES:
                return False
            shapes = _COMPONENTS[name].get(unit.name)
            if shapes is None:
                return False
            args = tuple(
                _parameter(param.type_ref.name, imports, kotlin) if param.type_ref else ""
                for param in unit.parameters
            )
            if args not in shapes:
                return False
            # The second Activity overload, where present, requires public visibility.
            return (
                not protected
                or (_COMPONENTS[name] is _ACTIVITY and args == shapes[0])
                or unit.name == "onHandleIntent"
            )
    return unit.name not in _JOBS and any(
        child.type in {"identifier", "type_identifier"} and node_text(child).endswith("Activity")
        for child in owner.named_children
    )
