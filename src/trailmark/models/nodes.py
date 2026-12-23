"""Core node types for the code graph."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from trailmark.models._fast_init import fast_init

if TYPE_CHECKING:
    from trailmark.models.exceptions import ExceptionEvent

type AttributeValue = str | int | float | bool | None
type Attribute = tuple[str, AttributeValue]


class NodeKind(Enum):
    """The kind of code unit represented by a node."""

    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"
    MODULE = "module"
    STRUCT = "struct"
    INTERFACE = "interface"
    TYPE = "type"
    TRAIT = "trait"
    ENUM = "enum"
    NAMESPACE = "namespace"
    CONTRACT = "contract"
    STATE_VARIABLE = "state_variable"
    LIBRARY = "library"
    TEMPLATE = "template"
    SPECIFICATION = "specification"
    SCHEMA = "schema"
    TABLE = "table"
    VIEW = "view"
    PROCEDURE = "procedure"
    PROXY = "proxy"
    BINARY_REGION = "binary_region"
    PLAY = "play"
    ROLE = "role"
    TASK = "task"
    HANDLER = "handler"
    ARTIFACT = "artifact"
    CONFIG_VARIABLE = "config_variable"
    CONFIG_TEMPLATE = "config_template"


TYPE_KINDS = frozenset(
    {
        NodeKind.CLASS,
        NodeKind.STRUCT,
        NodeKind.INTERFACE,
        NodeKind.TYPE,
        NodeKind.TRAIT,
        NodeKind.ENUM,
        NodeKind.CONTRACT,
        NodeKind.LIBRARY,
        NodeKind.TEMPLATE,
        NodeKind.TABLE,
        NodeKind.VIEW,
    }
)


class NodeOrigin(Enum):
    """Where a node came from."""

    SOURCE = "source"
    PROXY = "proxy"
    BINARY = "binary"
    SYNTHETIC = "synthetic"


@fast_init
@dataclass(frozen=True)
class SourceLocation:
    """A span of source code in a file."""

    file_path: str
    start_line: int
    end_line: int
    start_col: int | None = None
    end_col: int | None = None

    def _init_fields(
        self,
        file_path: str,
        start_line: int,
        end_line: int,
        start_col: int | None,
        end_col: int | None,
    ) -> None:
        self.__dict__.update(
            {
                "file_path": file_path,
                "start_line": start_line,
                "end_line": end_line,
                "start_col": start_col,
                "end_col": end_col,
            }
        )


@fast_init
@dataclass(frozen=True)
class TypeRef:
    """A reference to a type, possibly with generic arguments."""

    name: str
    module: str | None = None
    generic_args: tuple[TypeRef, ...] = ()

    def _init_fields(
        self, name: str, module: str | None, generic_args: tuple[TypeRef, ...]
    ) -> None:
        self.__dict__.update({"name": name, "module": module, "generic_args": generic_args})


@fast_init
@dataclass(frozen=True)
class TypeParameter:
    """A generic type parameter declared by a code unit."""

    name: str
    constraints: tuple[TypeRef, ...] = ()
    default: TypeRef | None = None
    variance: str | None = None

    def _init_fields(
        self,
        name: str,
        constraints: tuple[TypeRef, ...],
        default: TypeRef | None,
        variance: str | None,
    ) -> None:
        self.__dict__.update(
            {"name": name, "constraints": constraints, "default": default, "variance": variance}
        )


@fast_init
@dataclass(frozen=True)
class Parameter:
    """A function or method parameter."""

    name: str
    type_ref: TypeRef | None = None
    default: str | None = None

    def _init_fields(self, name: str, type_ref: TypeRef | None, default: str | None) -> None:
        self.__dict__.update({"name": name, "type_ref": type_ref, "default": default})


@fast_init
@dataclass(frozen=True)
class BranchInfo:
    """Metadata about a branch within a function."""

    location: SourceLocation
    condition: str
    complexity_contribution: int = 1

    def _init_fields(
        self, location: SourceLocation, condition: str, complexity_contribution: int
    ) -> None:
        self.__dict__.update(
            {
                "location": location,
                "condition": condition,
                "complexity_contribution": complexity_contribution,
            }
        )


@fast_init
@dataclass(frozen=True)
class CodeUnit:
    """A node in the code graph: function, method, class, or module."""

    id: str
    name: str
    kind: NodeKind
    location: SourceLocation
    parameters: tuple[Parameter, ...] = ()
    return_type: TypeRef | None = None
    exception_types: tuple[TypeRef, ...] = ()
    type_parameters: tuple[TypeParameter, ...] = ()
    cyclomatic_complexity: int | None = None
    branches: tuple[BranchInfo, ...] = ()
    docstring: str | None = None
    origin: NodeOrigin = NodeOrigin.SOURCE
    attributes: tuple[Attribute, ...] = ()
    exception_events: tuple[ExceptionEvent, ...] = ()

    def _init_fields(
        self,
        id: str,
        name: str,
        kind: NodeKind,
        location: SourceLocation,
        parameters: tuple[Parameter, ...],
        return_type: TypeRef | None,
        exception_types: tuple[TypeRef, ...],
        type_parameters: tuple[TypeParameter, ...],
        cyclomatic_complexity: int | None,
        branches: tuple[BranchInfo, ...],
        docstring: str | None,
        origin: NodeOrigin,
        attributes: tuple[Attribute, ...],
        exception_events: tuple[ExceptionEvent, ...],
    ) -> None:
        self.__dict__.update(
            {
                "id": id,
                "name": name,
                "kind": kind,
                "location": location,
                "parameters": parameters,
                "return_type": return_type,
                "exception_types": exception_types,
                "type_parameters": type_parameters,
                "cyclomatic_complexity": cyclomatic_complexity,
                "branches": branches,
                "docstring": docstring,
                "origin": origin,
                "attributes": attributes,
                "exception_events": exception_events,
            }
        )
