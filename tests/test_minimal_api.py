"""ASP.NET Core Minimal API registrations and conventional MVC actions."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(tmp_path: Path, source: str) -> QueryEngine:
    (tmp_path / "Program.cs").write_text(source)
    return QueryEngine.from_directory(str(tmp_path), language="auto")


def test_top_level_minimal_api_callbacks_and_named_handlers(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
var builder = WebApplication.CreateBuilder(args);
var app = builder.Build();
var routes = app.MapGroup("/v1");
routes.MapGet("/", () => Helper()).WithName("Index");
app.MapPost("/new", Create);
app.MapPut("/update", Create);
routes.MapDelete("/delete", Actions.Remove);
string Create() => Helper();
string Helper() => "ok";
class Actions {
    public static string Remove() => "removed";
    public static string Create() => "unrelated";
}
""",
    )
    by_id = {e["node_id"]: e for e in engine.attack_surface()}
    assert by_id.pop("Program:<top-level>")["kind"] == "user_input"
    surface = by_id.values()
    assert len(surface) == 3
    assert all(entry["kind"] == "api" for entry in surface)
    assert all(entry["trust_level"] == "untrusted_external" for entry in surface)
    assert all(entry["asset_value"] == "high" for entry in surface)
    assert all(entry["description"] == "ASP.NET Core Minimal API handler" for entry in surface)
    targets = {entry["node_id"] for entry in surface}
    assert targets == {"Program:$lambda@5_19", "Program:Create", "Program:Actions.Remove"}
    assert {p[0] for p in engine.entrypoint_paths_to("Helper")} == targets - {
        "Program:Actions.Remove"
    }
    facts = [e for e in engine.entrypoint_evidence("Program:Create") if e["rule"] == "aspnet.route"]
    assert {(e["details"]["method"], e["location"]["start_line"]) for e in facts} == {
        ("MapPost", 6),
        ("MapPut", 7),
    }
    assert all("runtime_activation" in e["unresolved"] for e in facts)


def test_scoped_handlers_and_builder_parameters(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
class Setup {
    void Register(Microsoft.AspNetCore.Routing.IEndpointRouteBuilder endpoints) {
        endpoints.MapMethods("/run", new[] { "POST" }, Run);
        endpoints.MapPatch("/patch", Patch);
        string Patch() => "local";
    }
    void More(WebApplicationBuilder builder) {
        var app = builder.Build();
        var named = (string value) => value;
        app.MapPost("/echo", named);
    }
    string Run() => "ok";
    string Patch() => "unrelated";
}
""",
    )
    nodes = {entry["node_id"] for entry in engine.attack_surface()}
    assert nodes == {
        "Program:Setup.Run",
        "Program:Setup.Register.Patch",
        "Program:Setup.More.$lambda@10_20",
    }
    assert not engine.paths_between("Setup.Register", "Setup.Run")


@pytest.mark.parametrize(
    "receiver",
    [
        "WebApplication.Create()",
        "WebApplication.CreateBuilder(args).Build()",
        "Microsoft.AspNetCore.Builder.WebApplication.CreateSlimBuilder().Build()",
    ],
)
@pytest.mark.parametrize("declaration_first", [True, False])
def test_direct_receivers(tmp_path: Path, receiver: str, declaration_first: bool) -> None:
    registration = f'{receiver}.MapGet("/", Local);'
    local = 'string Local() => "ok";'
    engine = _engine(tmp_path, local + registration if declaration_first else registration + local)
    assert {entry["node_id"]: entry["kind"] for entry in engine.attack_surface()} == {
        "Program:<top-level>": "user_input",
        "Program:Local": "api",
    }
    assert not engine.paths_between("Program:<top-level>", "Program:Local")


def test_web_application_field_uses_declared_type_and_respects_shadowing(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
using Microsoft.AspNetCore.Builder;
class Startup {
    private WebApplication server;
    void Start() {
        server = WebApplication.CreateBuilder().Build();
        server.MapGet("/", Run);
        server.MapPost("/", Run);
    }
    void Stop() { server = null; }
    void Configure(Client server) { server.MapGet("/", Other); }
    string Run() => "ok";
    string Other() => "unused";
}
""",
    )
    assert [e["node_id"] for e in engine.attack_surface()] == ["Program:Startup.Run"]
    assert {
        e["details"]["method"] for e in engine.entrypoint_evidence() if e["rule"] == "aspnet.route"
    } == {"MapGet", "MapPost"}


@pytest.mark.parametrize(
    ("program", "top_level"),
    [
        ('Other.CreateBuilder().Build().MapGet("/", () => 1);', True),
        ('WebApplication.CreateBuilder().MapGet("/", () => 1);', True),
        ('WebApplication.Create().Plugin().MapGet("/", () => 1);', True),
        ('var app = WebApplication.Create(); app = other; app.MapGet("/", () => 1);', True),
        ('WebApplication.Create().MapGet("/", () => 1); class WebApplication {}', True),
        ('class C { void F(Other.WebApplication app) { app.MapGet("/", () => 1); } }', False),
        (
            "class C { void F(WebApplication app) { "
            'xs.Select(app => app.MapGet("/", () => 1)); } }',
            False,
        ),
        (
            'var app = WebApplication.Create(); class C { void F() { app.MapGet("/", () => 1); } }',
            True,
        ),
        (
            'var app = WebApplication.Create(); void F(Other app) { app.MapGet("/", () => 1); }',
            True,
        ),
        ('var app = WebApplication.Create(); /* app.MapGet("/", () => 1); */', True),
        ('var app = WebApplication.Create(); app.MapGetSomething("/", () => 1);', True),
        ('class C { WebApplication app; void F() { app.MapGet("/", () => 1); } }', False),
        (
            "using Microsoft.AspNetCore.Builder; class WebApplication {} "
            'class C { WebApplication app; void F() { app.MapGet("/", () => 1); } }',
            False,
        ),
        (
            "using Microsoft.AspNetCore.Builder; "
            'class C { Other.WebApplication app; void F() { app.MapGet("/", () => 1); } }',
            False,
        ),
    ],
)
def test_receiver_provenance(tmp_path: Path, program: str, top_level: bool) -> None:
    engine = _engine(tmp_path, program)
    expected = {"Program:<top-level>"} if top_level else set()
    assert {e["node_id"] for e in engine.attack_surface()} == expected
    assert not [e for e in engine.entrypoint_evidence() if e["rule"] == "aspnet.route"]


def test_overload_shadow_and_dynamic_targets_stay_unresolved(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
class Setup {
    void Register(WebApplication app, Func<string> shadow) {
        app.MapGet("/", Run);
        app.MapPost("/", shadow);
        app.MapGet("/other", other.Run);
        app.MapGet("/factory", BuildHandler(Run));
        app.MapGet("/missing", Missing);
    }
    string Run() => "first";
    string Run(int i) => "second";
    string shadow() => "unrelated";
}
""",
    )
    assert not engine.attack_surface()
    facts = [e for e in engine.entrypoint_candidates() if e["rule"] == "aspnet.route"]
    assert {e["symbol"] for e in facts} == {
        "Run",
        "shadow",
        "other.Run",
        "BuildHandler(Run)",
        "Missing",
    }
    assert all("handler_binding" in e["unresolved"] for e in facts)
    assert all(e["binding"] == "unresolved" for e in facts if e["symbol"] != "Run")
    overloads = [e for e in facts if e["symbol"] == "Run"]
    assert len({e["node_id"] for e in overloads}) == 2
    assert all(e["binding"] == "ambiguous" for e in overloads)


@pytest.mark.parametrize("base", ["Controller", "ControllerBase", "SiteController"])
def test_conventional_mvc_action_preserves_explicit_route_tags(tmp_path: Path, base: str) -> None:
    engine = _engine(
        tmp_path,
        """
using Microsoft.AspNetCore.Mvc;
public partial class ReportController : SiteController {
    [CustomFilter] public virtual IActionResult Index() => View();
    [HttpPost] public IActionResult Submit() => View();
    [Filter, Microsoft.AspNetCore.Mvc.NonActionAttribute]
    public IActionResult Helper() => View();
    private IActionResult Private() => View();
    public static IActionResult Static() => null;
    public IActionResult Generic<T>() => null;
    public string Text() => "";
}
""".replace("SiteController", base),
    )
    assert {e["node_id"]: e["description"] for e in engine.attack_surface()} == {
        "Program:ReportController.Index": "ASP.NET Core MVC action (convention)",
        "Program:ReportController.Submit": "ASP.NET Core HTTP handler",
    }
    assert not [e for e in engine.entrypoint_evidence() if e["rule"] == "aspnet.route"]


@pytest.mark.parametrize(
    "header",
    [
        "[NonController] public class HomeController : Controller",
        "[Filter, NonControllerAttribute] public class HomeController : Controller",
        "public abstract class HomeController : Controller",
        "public class HomeController<T> : Controller",
        "internal class HomeController : ControllerBase",
        "public class Report : Controller",
        "public class HomeController : Service",
        "public class HomeController : IController",
        "using IActionResult = Other.Result; public class HomeController : Controller",
        "using Controller = Other.Base; public class HomeController : Controller",
        "public class HomeController",
    ],
)
def test_conventional_mvc_rejects_ineligible_types(tmp_path: Path, header: str) -> None:
    source = (
        "using Microsoft.AspNetCore.Mvc;\n" + header + " { public IActionResult Show() => null; }"
    )
    assert not _engine(tmp_path, source).attack_surface()


def test_conventional_mvc_requires_an_actual_import(tmp_path: Path) -> None:
    source = "// using Microsoft.AspNetCore.Mvc;\npublic class PageController : Controller"
    assert not _engine(
        tmp_path, source + " { public IActionResult Show() => null; }"
    ).attack_surface()
