"""The attribute's type and declaring namespace determine its framework."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoint_candidates import discover_entrypoint_candidates
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_WORKER = "Microsoft.Azure.Functions.Worker"
_JOBS = "Microsoft.Azure.WebJobs"
_MVC = "Microsoft.AspNetCore.Mvc"
_CLOUD = "Azure Function"
_HTTP = "ASP.NET Core HTTP handler"


def _check(root: Path, files: dict[str, str], expected: dict[str, str]) -> None:
    for filename, source in files.items():
        (root / filename).write_text(source + "\n")
    graph = parse_directory(str(root), language="auto")
    assert not graph.parse_diagnostics
    methods = {u.id for u in graph.nodes.values() if u.kind == NodeKind.METHOD}
    assert methods.issuperset(expected)
    assert any(m.endswith(".First") for m in methods)
    graph.entrypoints.update(detect_entrypoints(graph, str(root)))
    discover_entrypoint_candidates(graph)
    query = QueryEngine.from_graph(graph)
    assert {
        row["node_id"]: (
            row["description"],
            row["kind"],
            row["trust_level"],
            row["asset_value"],
        )
        for row in query.attack_surface()
    } == {
        node: (description, "api", "untrusted_external", "high")
        for node, description in expected.items()
    }
    assert sorted(
        (row["node_id"], row["location"]["start_line"])
        for row in query.entrypoint_evidence()
        if row["reported"]
    ) == sorted((node, graph.nodes[node].location.start_line) for node in expected)


def _source(vb: bool, header: str, marker: str, *, second: bool = False) -> str:
    def method(name: str, selected: bool) -> str:
        if vb:
            attr = f'    <{marker}("run")>\n' if selected else ""
            return f"{attr}    Public Sub {name}()\n    End Sub"
        attr = f'    [{marker}("run")]\n' if selected else ""
        return f"{attr}    public void {name}() {{}}"

    methods = method("First", not second) + "\n" + method("Second", second)
    if vb:
        return f"{header}\nPublic Class Worker\n{methods}\nEnd Class"
    return f"{header}\npublic class Worker {{\n{methods}\n}}"


@pytest.mark.parametrize("vb", [False, True])
@pytest.mark.parametrize(
    ("package", "export", "description"),
    [
        (_WORKER, "Function", _CLOUD),
        (_JOBS, "FunctionName", _CLOUD),
        (_MVC, "HttpGet", _HTTP),
    ],
)
@pytest.mark.parametrize("namespace", [False, True])
def test_alias_tracks_the_imported_type_and_the_annotated_method(
    tmp_path: Path, vb: bool, package: str, export: str, description: str, namespace: bool
) -> None:
    file = "App.vb" if vb else "App.cs"
    value = package if namespace else f"{package}.{export}Attribute"
    header = f"Imports Entry = {value}" if vb else f"using Entry = global::{value};"
    marker = "eNTRY" if vb else "Entry"
    if namespace:
        marker += "." + (export.lower() if vb else export)
    for second in (False, True):
        owner = "Second" if second else "First"
        _check(
            tmp_path,
            {file: _source(vb, header, marker, second=second)},
            {f"App:Worker.{owner}": description},
        )
    _check(tmp_path, {file: _source(vb, header.replace(package, "Other"), marker)}, {})


@pytest.mark.parametrize(
    ("header", "marker", "expected"),
    [
        (f"using HttpGet = {_WORKER}.FunctionAttribute;", "HttpGet", _CLOUD),
        (f"using Function = {_MVC}.HttpGetAttribute;", "Function", _HTTP),
        (f"using Fn = {_WORKER}.FunctionAttribute;", "fn", None),
        (f"using FnAttribute = {_WORKER}.FunctionAttribute;", "Fn", _CLOUD),
        (f"using W = {_WORKER};", "W::Function", _CLOUD),
        (f"using {_WORKER};", "@FunctionAttribute", _CLOUD),
        (f"using {_WORKER};", "@Function", None),
        ("using FunctionAttribute = Other.FunctionAttribute;", "Function", None),
        ("using Function = Other.FunctionAttribute;", "Function", None),
        ("using FunctionName = Other.FunctionNameAttribute;", "FunctionName", None),
        ("using HttpGet = Other.HttpGetAttribute;", "HttpGet", None),
        ("using Microsoft = Other;", f"{_WORKER}.Function", None),
        ("using Microsoft = Other;", f"global::{_WORKER}.Function", _CLOUD),
        ("", f"{_WORKER}.FunctionName", None),
        ("", f"{_JOBS}.Function", None),
        ("", f"{_JOBS}.FunctionNameAttribute", _CLOUD),
        ("", "Function", _CLOUD),
        ("", "Other.Function", None),
    ],
)
def test_csharp_attribute_identity(
    tmp_path: Path, header: str, marker: str, expected: str | None
) -> None:
    _check(
        tmp_path,
        {"App.cs": _source(False, header, marker)},
        {"App:Worker.First": expected} if expected else {},
    )


@pytest.mark.parametrize(
    ("header", "marker", "expected"),
    [
        (f"Imports {_WORKER}", "[Function]", _CLOUD),
        (f"Imports EntryAttribute = {_WORKER}.FunctionAttribute", "eNTRY", _CLOUD),
        ("Imports FunctionAttribute = Other.FunctionAttribute", "[Function]", None),
        ("Imports [Function] = Other.FunctionAttribute", "[Function]", None),
        ("Imports FunctionName = Other.FunctionNameAttribute", "functionname", None),
        (f"Imports Other, C = {_JOBS}, Third", "c.functionnameattribute", _CLOUD),
        ("Imports Microsoft = Other", f"{_WORKER}.Function", None),
        ("Imports Microsoft = Other", f"gLoBaL.{_WORKER}.Function", _CLOUD),
        ("", f"{_JOBS}.Function", None),
        ("", f"{_WORKER}.FunctionName", None),
        ("", "functionname", _CLOUD),
        ("", "other.function", None),
    ],
)
def test_vb_escaped_names_and_casefolding(
    tmp_path: Path, header: str, marker: str, expected: str | None
) -> None:
    _check(
        tmp_path,
        {"App.vb": _source(True, header, marker)},
        {"App:Worker.First": expected} if expected else {},
    )


@pytest.mark.parametrize("vb", [True, False])
@pytest.mark.parametrize("name", ["Function", "FunctionName", "HttpGet"])
def test_imported_attribute_declared_in_another_file(tmp_path: Path, vb: bool, name: str) -> None:
    if vb:
        ext, header = "vb", "Imports LocaL"
        local = f"""Namespace Local
Public Class {name}Attribute
    Inherits System.Attribute
End Class
End Namespace"""
    else:
        ext, header = "cs", "using Local;"
        local = f"namespace Local {{ public class {name}Attribute : System.Attribute {{}} }}"
    marker = name if not vb or name != "Function" else "[Function]"
    files = {f"App.{ext}": _source(vb, header, marker), f"Local.{ext}": local}
    _check(tmp_path, files, {})
    files[f"App.{ext}"] = _source(vb, "", marker)
    _check(tmp_path, files, {"App:Worker.First": _HTTP if name == "HttpGet" else _CLOUD})


def test_csharp_inner_alias_is_local_to_its_namespace(tmp_path: Path) -> None:
    src = f"""using F = {_JOBS}.FunctionNameAttribute;
namespace Web {{
    using F = Other.FunctionNameAttribute;
    public class One {{ [F("one")] public void First() {{}} }}
}}
namespace Jobs {{
    public class Two {{ [F("two")] public void Second() {{}} }}
}}"""
    _check(tmp_path, {"App.cs": src}, {"App:Jobs.Two.Second": _CLOUD})
