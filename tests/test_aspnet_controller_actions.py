"""ASP.NET Core MVC action ownership through declarations, aliases and inheritance."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_HTTP = "ASP.NET Core HTTP handler"
_CONVENTION = "ASP.NET Core MVC action (convention)"
_BASE = """using Microsoft.AspNetCore.Mvc;
namespace Site;
public abstract class CrudController : ControllerBase {
    [HttpGet("list")] public virtual IActionResult List() => Ok();
}
"""


def _actions(root: Path) -> dict[str, str]:
    engine = QueryEngine.from_directory(str(root), "c_sharp", strict=True)
    assert not engine.parse_diagnostics()
    tags = {t["node_id"]: t["description"] for t in engine.attack_surface()}
    locations = {m["node_id"]: m["location"] for m in engine.call_metrics()}
    reported = [e for e in engine.entrypoint_evidence() if e["reported"]]
    assert {e["node_id"]: e["location"] for e in reported} == {key: locations[key] for key in tags}
    assert len(reported) == len(tags)
    return tags


def test_adding_concrete_controllers_exposes_one_declaring_method(tmp_path: Path) -> None:
    (tmp_path / "Base.cs").write_text(_BASE)
    child = tmp_path / "Child.cs"
    child.write_text("namespace Site; public abstract class MiddleController : CrudController {}")
    assert _actions(tmp_path) == {}
    with child.open("a") as file:
        file.write("\npublic class UsersController : MiddleController {}\n")
    expected = {"Base:Site.CrudController.List": _HTTP}
    assert _actions(tmp_path) == expected
    with child.open("a") as file:
        file.write("public class BooksController : CrudController {}\n")
    assert _actions(tmp_path) == expected
    assert (
        QueryEngine.from_directory(str(tmp_path), "c_sharp").entrypoint_evidence(
            "Base:Site.CrudController.List"
        )[0]["location"]["start_line"]
        == 4
    )


@pytest.mark.parametrize(
    "child",
    [
        "public abstract class UsersController : CrudController {}",
        "public class UsersController<T> : CrudController {}",
        "internal class UsersController : CrudController {}",
        "public class Outer { public class UsersController : CrudController {} }",
        "[Hide] public class UsersController : CrudController {}",
        "public class UsersController : Other.CrudController {}",
    ],
)
def test_ineligible_or_unrelated_child_cannot_expose_the_base_action(
    tmp_path: Path, child: str
) -> None:
    (tmp_path / "App.cs").write_text(
        "using Hide = Microsoft.AspNetCore.Mvc.NonControllerAttribute;\n" + _BASE + child
    )
    (tmp_path / "Other.cs").write_text("namespace Other; public class CrudController {}")
    assert _actions(tmp_path) == {}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("public override IActionResult List() => Ok();", {"UsersController.List": _HTTP}),
        ("[Skip] public override IActionResult List() => Ok();", {}),
        (
            "public IActionResult List(int id) => Ok();",
            {
                "CrudController.List": _HTTP,
                "UsersController.List": _CONVENTION,
            },
        ),
        (
            "public new IActionResult List() => Ok();",
            {
                "CrudController.List": _HTTP,
                "UsersController.List": _CONVENTION,
            },
        ),
    ],
)
def test_overrides_replace_the_implementation_but_new_methods_do_not(
    tmp_path: Path, body: str, expected: dict[str, str]
) -> None:
    (tmp_path / "App.cs").write_text(
        "using Skip = Microsoft.AspNetCore.Mvc.NonActionAttribute;\n"
        + _BASE
        + f"public class UsersController : CrudController {{ {body} }}"
    )
    assert _actions(tmp_path) == {"App:Site." + key: tag for key, tag in expected.items()}


@pytest.mark.parametrize("marker", ["NonController", "NonAction"])
def test_exclusions_are_inherited_through_a_concrete_override(tmp_path: Path, marker: str) -> None:
    source = f"using Hidden = Microsoft.AspNetCore.Mvc.{marker}Attribute;\n" + _BASE
    before = "public abstract class" if marker == "NonController" else "[HttpGet"
    path = tmp_path / "App.cs"
    source += """public class UsersController : CrudController {
        [HttpPost] public override IActionResult List() => Ok();
    }
    """
    path.write_text(source)
    assert _actions(tmp_path) == {"App:Site.UsersController.List": _HTTP}
    path.write_text(source.replace(before, "[Hidden] " + before))
    assert _actions(tmp_path) == {}


@pytest.mark.parametrize("route", ["", 'HttpGet("lookup"), '])
@pytest.mark.parametrize("marker", ["NonAction", "NonController"])
def test_convention_and_http_rules_share_resolved_exclusions(
    tmp_path: Path, route: str, marker: str
) -> None:
    source = """using Microsoft.AspNetCore.Mvc;
using Skip = Microsoft.AspNetCore.Mvc.MARKERAttribute;
CLASS public class BooksController : ControllerBase {
    [ROUTEACTION] public IActionResult Lookup() => Ok();
}
public class PeerController : ControllerBase {
    [Custom.NonAction] public IActionResult Read() => Ok();
}
"""
    source = (
        source.replace("MARKER", marker)
        .replace("CLASS", "[Skip]" if marker == "NonController" else "")
        .replace("ROUTEACTION", route + ("Skip" if marker == "NonAction" else "Custom.Filter"))
    )
    path = tmp_path / "App.cs"
    path.write_text(source)
    stable = {"App:PeerController.Read": _CONVENTION}
    assert _actions(tmp_path) == stable
    path.write_text(
        source.replace(f"Microsoft.AspNetCore.Mvc.{marker}Attribute", f"Custom.{marker}Attribute")
    )
    assert _actions(tmp_path) == {
        **stable,
        "App:BooksController.Lookup": _HTTP if route else _CONVENTION,
    }


def test_overrides_follow_written_parameter_types_across_renames(tmp_path: Path) -> None:
    path = tmp_path / "App.cs"
    source = """using Microsoft.AspNetCore.Mvc;
namespace Site;
public abstract class CrudController : ControllerBase {
    [HttpGet("list")] public virtual IActionResult List(int id) => Ok();
    [NonAction] public virtual IActionResult List(string name) => Ok();
}
public class UsersController : CrudController {
    public override IActionResult List(int index) => Ok();
    [HttpPost] public override IActionResult List(string title) => Ok();
}
"""
    path.write_text(source)
    assert _actions(tmp_path) == {"App:Site.UsersController.List@8_4": _HTTP}
    path.write_text(source.replace("int id", "string id").replace("string name", "int name"))
    assert _actions(tmp_path) == {"App:Site.UsersController.List@9_4": _HTTP}


def test_conventional_inherited_action_requires_an_eligible_concrete_class(tmp_path: Path) -> None:
    path = tmp_path / "App.cs"
    source = _BASE.replace('[HttpGet("list")] ', "")
    path.write_text(source)
    assert _actions(tmp_path) == {}
    path.write_text(source + "public class BooksController : CrudController {}")
    assert _actions(tmp_path) == {"App:Site.CrudController.List": _CONVENTION}
    path.write_text(source.replace("abstract ", "") + "public class ControllerBase {}")
    assert _actions(tmp_path) == {}
