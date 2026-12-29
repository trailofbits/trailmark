"""File-level route markers bind only the declaration that owns the handler."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine


def _engine(root: Path, suffix: str, source: str) -> QueryEngine:
    (root / f"app.{suffix}").write_text(source)
    return QueryEngine.from_directory(str(root), language="auto")


@pytest.mark.mutation_fast
def test_plumber_anonymous_and_named_handlers(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "R",
        """
#* @get /status
#* @serializer json
function(req, res) { return("ok") }
#* @post /submit
submit <- function(x) { x }
#* @get /helper

helper <- function() { "#* @delete /example" }
unrelated <- 1 #* @get /trailing
ignored <- function() {}
""",
    )
    surface = engine.attack_surface()
    assert len(surface) == 3
    assert {e["description"] for e in surface} == {"Plumber HTTP handler"}
    assert {e["node_id"].split("@")[0] for e in surface} == {
        "app:submit",
        "app:helper",
        "app:<script>.<lambda>",
    }
    assert {
        e["location"]["start_line"]
        for e in engine.entrypoint_evidence()
        if e["rule"] == "script.handler"
    } == {2, 5, 7}


@pytest.mark.mutation_fast
def test_shiny_registration_binding(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "r",
        """
ui <- function() {}
server <- function(input, output) {}
shiny::shinyApp(server = server, ui = ui)
library(shiny)
shinyServer(function(input, output) {})
unrelated <- function(input, output) {}
shinyApp <- function(ui, server) {}
shinyApp(ui, unrelated)
""",
    )
    surface = engine.attack_surface()
    assert len(surface) == 2
    assert {e["node_id"].split("@")[0] for e in surface} == {"app:server", "app:<script>.<lambda>"}
    assert {e["description"] for e in surface} == {"Shiny HTTP handler"}


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("suffix", "framework"), [("pl", "Mojolicious::Lite"), ("pm", "Dancer2")])
def test_perl_route_import_and_package_scope(tmp_path: Path, suffix: str, framework: str) -> None:
    engine = _engine(
        tmp_path,
        suffix,
        f"""
package App;
use {framework};
get '/' => sub {{ show() }};
post("/save" => sub {{ save() }});
other '/no' => sub {{ hidden() }};
package Other;
get '/outside' => sub {{ hidden() }};
""",
    )
    surface = engine.attack_surface()
    assert len(surface) == 2
    assert {e["description"] for e in surface} == {f"{framework} HTTP handler"}
    assert all(e["node_id"].startswith("app:<script>.<lambda>@") for e in surface)


@pytest.mark.mutation_fast
def test_powershell_function_exports_ignore_aliases_and_dynamic_names(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "psm1",
        """
function Get-ItemA { 'a' }
function Set-ItemA { param($x) }
function Add-ItemA { 'b' }
filter Format-ItemA { }
function Helper { }
function Outer {
    function Nested { }
    Export-ModuleMember -Function Helper
}
export-modulemember -FUNCTION Get-ItemA, set-itema -Alias Helper
Export-ModuleMember -Alias Helper -Function @("Add-ItemA", 'Format-ItemA')
Export-ModuleMember -Function Nested
Export-ModuleMember -Function $names
Export-ModuleMember -Function "A,Helper,B"
Export-ModuleMember -Function *
""",
    )
    surface = engine.attack_surface()
    assert {e["node_id"] for e in surface} == {
        "app:Get-ItemA",
        "app:Set-ItemA",
        "app:Add-ItemA",
        "app:Format-ItemA",
    }
    assert {e["asset_value"] for e in surface} == {"medium"}


@pytest.mark.mutation_fast
def test_julia_http_handlers_do_not_cross_modules(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "jl",
        """
using HTTP
function respond(req::HTTP.Request)
    HTTP.Response(200)
end
HTTP.serve(respond, "localhost", 8080)
module Other
    respond(req) = "other"
    HTTP.serve(respond)
end
module App
    import HTTP
    status(req) = HTTP.Response(200)
    HTTP.serve!(status, host, port)
end
""",
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:respond", "app:App.status"}


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        ("jl", "using HTTP\nf(r::A)=1\nf(r::B)=2\nHTTP.serve(f)\n"),
        ("jl", "f(r)=1\nHTTP.serve(f)\n"),
        ("jl", "using JSON\nf(r)=1\nHTTP.serve(f)\n"),
        ("jl", "import Other\nHTTP.listen(8080) do stream\n work(stream)\nend\n"),
        ("pm", "use Dancer2 ();\nget '/' => sub { 42 };\n"),
        ("pm", "use Dancer;\nsub get {}\nget '/' => sub { 42 };\n"),
        ("pl", "get '/' => sub { 42 };\n"),
        (
            "psm1",
            "function Export-ModuleMember {}\nfunction F {}\nExport-ModuleMember -Function F\n",
        ),
        ("r", "server <- function() {}\nshinyApp(ui, server)\n"),
        ("r", "server <- function() {}\nserver <- 1\nshiny::shinyApp(ui, server)\n"),
    ],
)
def test_ambiguous_or_unrelated_handlers(tmp_path: Path, suffix: str, source: str) -> None:
    assert not _engine(tmp_path, suffix, source).attack_surface()


@pytest.mark.mutation_fast
def test_r_shiny_gadgets_keep_bindings_local(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "R",
        """
#' @import shiny
first <- function() {
  server <- function(input, output) {}
  app <- shinyApp(ui, server = server)
  runGadget(app)
}
second <- function() {
  server <- function(input, output) {}
  shiny::runGadget(shiny::shinyApp(ui, server))
}
named <- function() {
  server <- function(input, output) {}
  shiny::runGadget(viewer = viewer, app = shiny::shinyApp(ui, server))
}
#' @importFrom shiny runGadget
third <- function() {
  runGadget(ui, server = function(input, output) {})
}
other <- function() {
  server <- function(input, output) {}
  runGadget(ui, server)
}
#' @import shiny
shadowed <- function(shinyApp) {
  server <- function(input, output) {}
  shinyApp(ui, server)
}
""",
    )
    assert {e["node_id"].split("@")[0] for e in engine.attack_surface()} == {
        "app:first.server",
        "app:second.server",
        "app:named.server",
        "app:third.<lambda>",
    }


@pytest.mark.mutation_fast
def test_perl_imported_dancer_callbacks(tmp_path: Path) -> None:
    package = tmp_path / "App"
    package.mkdir()
    (package / "Pages.pm").write_text(
        "package App::Pages; sub show {} sub helper {} sub duplicate {} sub duplicate {} 1;"
    )
    engine = _engine(
        tmp_path,
        "pm",
        r"""
package App;
use Dancer2;
get '/before' => \&App::Pages::helper;
use App::Pages;
get '/show' => \&App::Pages::show;
get '/duplicate' => \&App::Pages::duplicate;
other '/elsewhere' => \&App::Pages::helper;
""",
    )
    # The provider loads at compile time, including for the earlier registration.
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "App.Pages:App.Pages.show",
        "App.Pages:App.Pages.helper",
    }
    sites = [e for e in engine.entrypoint_evidence() if e["rule"] == "script.handler"]
    assert sorted((e["location"]["start_line"], e["node_id"]) for e in sites) == [
        (4, "App.Pages:App.Pages.helper"),
        (6, "App.Pages:App.Pages.show"),
    ]
    assert all(e["location"]["file_path"].endswith("app.pm") for e in sites)


@pytest.mark.mutation_fast
def test_perl_wrapper_requires_dancer_plugin_in_same_package(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "pm",
        """
package Site;
use Dancer2;
get '/before' => require_login sub { 1 };
use Dancer2::Plugin::Auth::Extensible;
get '/account' => require_login sub { 2 };
get '/unrelated' => other sub { 3 };
package Other;
use Dancer2;
get '/other' => require_login sub { 4 };
""",
    )
    [entry] = engine.attack_surface()
    assert entry["description"] == "Dancer2 HTTP handler"
    [site] = [e for e in engine.entrypoint_evidence() if e["rule"] == "script.handler"]
    assert site["location"]["start_line"] == 6


@pytest.mark.mutation_fast
def test_perl_mojolicious_routers_are_local_to_an_application_method(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "pm",
        """
package Site;
use Mojo::Base 'Mojolicious', -signatures;
sub startup {
    my $self = shift;
    my $r = $self->routes->namespaces(['Site::Controller']);
    $r->get('/read' => sub { 1 });
    $self->routes->post('/write' => sub { 2 });
    $client->get('/other' => sub { 3 });
    $r = $client;
    $r->get('/replaced' => sub { 4 });
}
sub other { $r->get('/outside' => sub { 5 }); }
package Other;
sub startup { $self->routes->get('/unbound' => sub { 6 }); }
""",
    )
    assert {
        e["location"]["start_line"]
        for e in engine.entrypoint_evidence()
        if e["rule"] == "script.handler"
    } == {7, 8}
    assert {e["description"] for e in engine.attack_surface()} == {"Mojolicious HTTP handler"}


@pytest.mark.mutation_fast
def test_mojolicious_controller_strings_require_a_matching_package_tree(tmp_path: Path) -> None:
    for scope in ("Site", "Other"):
        directory = tmp_path / scope / "Controller"
        directory.mkdir(parents=True)
        (directory / "HomePage.pm").write_text(f"""
package {scope}::Controller::HomePage;
use Mojo::Base 'Mojolicious::Controller';
sub index {{}}
sub helper {{}}
""")
    (tmp_path / "Site/Controller/Local.pm").write_text(
        "package Site::Controller::Local; sub index {}"
    )
    (tmp_path / "Site/Routes.pm").write_text("""
package Site::Routes;
use Mojolicious::Plugin::Example;
sub setup {
    my $self = shift;
    my $router = $self->routes;
    $router->get('/')->to('home_page#index');
    $client->get('/')->to('home_page#helper');
    $router->get('/other')->to('local#index');
    $router->get('/dynamic')->to("home_page#$action");
    my $maybe = $self->routes;
    if ($flag) { $maybe = $client; }
    $maybe->get('/conditional')->to('home_page#helper');
    $router->namespaces(['Other::Controller']);
    $router->get('/custom')->to('home_page#helper');
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="perl")
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "Site.Controller.HomePage:Site.Controller.HomePage.index"
    [fact] = [e for e in engine.entrypoint_evidence() if e["rule"] == "script.handler"]
    assert fact["location"]["start_line"] == 7
    assert fact["location"]["file_path"].endswith("Site/Routes.pm")


@pytest.mark.mutation_fast
def test_mojolicious_application_uses_only_its_own_controller_namespace(tmp_path: Path) -> None:
    (tmp_path / "App/Controller").mkdir(parents=True)
    (tmp_path / "App/Controller/Home.pm").write_text("""
package App::Controller::Home;
use Mojo::Base 'Mojolicious::Controller';
sub show {}
sub helper {}
""")
    (tmp_path / "App.pm").write_text("""
package App;
use Mojo::Base 'Mojolicious';
sub startup {
    my $self = shift;
    my $r = $self->routes;
    my $child = $r->under('/')->to('auth#check');
    if ($flag) { $r = $child; }
    $r->get('/')->to('home#show');
}
""")
    (tmp_path / "App/Other.pm").write_text("""
package App::Other;
use Mojo::Base 'Mojolicious';
sub startup {
    my $self = shift;
    $self->routes->get('/')->to('home#helper');
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="perl")
    assert [e["node_id"] for e in engine.attack_surface()] == [
        "App.Controller.Home:App.Controller.Home.show"
    ]
