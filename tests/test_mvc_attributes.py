"""MVC action eligibility for HTTP attributes in C# and Visual Basic."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _inspect(path: Path, source: str, *methods: str) -> dict[str, str]:
    path.write_text(source)
    engine = QueryEngine.from_directory(str(path.parent), language="auto")
    assert not engine.parse_diagnostics()
    locations = {m["node_id"]: m["location"] for m in engine.call_metrics()}
    assert set(methods) <= locations.keys()
    tags = {row["node_id"]: row["description"] for row in engine.attack_surface()}
    reported = [e for e in engine.entrypoint_evidence() if e["reported"]]
    assert {e["node_id"]: e["location"] for e in reported} == {
        node: locations[node] for node in tags
    }
    return tags


_HTTP = "ASP.NET Core HTTP handler"
_CS = """using Microsoft.AspNetCore.Mvc;
namespace Site {
public class BookController : ControllerBase {
    [HttpGet] public string Read() => "book";
}
public class StableController : ControllerBase {
    [HttpGet] public string Read() => "stable";
}
}
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("public class Book", "[NonController] public class Book"),
        (
            "public class Book",
            "[ApiController, global::Microsoft.AspNetCore.Mvc.NonControllerAttribute] "
            "public class Book",
        ),
        ("public class Book", "internal class Book"),
        ("public class Book", "class Book"),
        ("public class Book", "public abstract class Book"),
        ("BookController", "BookController<T>"),
        ("public string Read", "string Read"),
        ("Read()", "Read<T>()"),
        ("HttpGet", "HttpGet, NonActionAttribute"),
    ],
)
def test_excluded_action_does_not_hide_its_neighbor(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "App.cs"
    stable = {"App:Site.StableController.Read": _HTTP}
    assert _inspect(path, _CS) == {"App:Site.BookController.Read": _HTTP, **stable}
    assert _inspect(path, _CS.replace(old, new, 1), "App:Site.BookController.Read") == stable


_VB = """Imports Microsoft.AspNetCore.Mvc
Namespace Site
Public Class BookController
    Inherits ControllerBase
    <HttpGet>
    Public Function Read() As String
        Return "book"
    End Function
End Class
Public Class StableController
    Inherits ControllerBase
    <HttpGet>
    Function Read() As String
        Return "stable"
    End Function
End Class
End Namespace
"""


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Public Class Book", "<NonController>\nPublic Class Book"),
        (
            "Public Class Book",
            "<ApiController, Global.Microsoft.AspNetCore.Mvc.nOnControllerATTRIBUTE>\n"
            "Public Class Book",
        ),
        ("Public Class Book", "Friend Class Book"),
        ("Public Class Book", "Class Book"),
        ("Public Class Book", "Public MustInherit Class Book"),
        ("BookController", "BookController(Of T)"),
        ("Read()", "Read(Of T)()"),
        ("Public Function", "Private Function"),
        ("HttpGet", "HttpGet, nOnAcTiOn"),
    ],
)
def test_vb_default_public_method_and_controller_scope(tmp_path: Path, old: str, new: str) -> None:
    path = tmp_path / "App.vb"
    stable = {"App:Site.StableController.Read": _HTTP}
    assert _inspect(path, _VB) == {"App:Site.BookController.Read": _HTTP, **stable}
    assert _inspect(path, _VB.replace(old, new, 1), "App:Site.BookController.Read") == stable


def test_unrelated_attributes_and_other_handlers_are_independent(tmp_path: Path) -> None:
    source = """using Microsoft.AspNetCore.Mvc;
[Custom.NonController]
public class ItemController : ControllerBase {
    [HttpPost, Local.NonAction] public void Save() {}
}
[NonController]
public class Importer {
    [HttpPut] public void Save() {}
    [Function("jobs")] public void Import() {}
}
"""
    assert _inspect(tmp_path / "App.cs", source) == {
        "App:ItemController.Save": _HTTP,
        "App:Importer.Import": "Azure Function",
    }


def test_vb_owner_attribute_stops_at_the_next_declaration(tmp_path: Path) -> None:
    source = _VB.replace(
        "Public Class Book",
        "<Custom.NonController>\nPublic Class Book",
    ).replace(
        "Public Class Stable",
        "<NonControllerAttribute>\n' Controller documentation\nPublic Class Stable",
    )
    assert _inspect(tmp_path / "App.vb", source) == {"App:Site.BookController.Read": _HTTP}


def test_nested_controller_cannot_be_activated_as_a_top_level_type(tmp_path: Path) -> None:
    source = """using Microsoft.AspNetCore.Mvc;
public class Container {
    public class BookController : ControllerBase {
        [HttpGet] public string Read() => "book";
    }
}
"""
    assert not _inspect(tmp_path / "App.cs", source, "App:Container.BookController.Read")


@pytest.mark.parametrize("owner", ["struct", "interface"])
def test_http_attribute_requires_a_class_method(tmp_path: Path, owner: str) -> None:
    source = f"""using Microsoft.AspNetCore.Mvc;
public {owner} DataController {{
    [HttpGet] public int Read() => 1;
}}
"""
    assert not _inspect(tmp_path / "App.cs", source, "App:DataController.Read")


def test_type_marker_and_partial_declaration_control_visibility(tmp_path: Path) -> None:
    source = """using Microsoft.AspNetCore.Mvc;
public partial class BooksController {}
partial class BooksController {
    [HttpGet] public string List() => "books";
}
[Controller]
public class Shelf {
    [HttpPost] string Add() => "new";
}
"""
    assert _inspect(tmp_path / "App.cs", source, "App:Shelf.Add") == {
        "App:BooksController.List": _HTTP
    }
