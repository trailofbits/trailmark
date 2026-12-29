"""R web registrations retain the selected function and the precise source marker."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _handlers(root: Path, source: str, framework: str) -> dict[str, list[tuple[int, str]]]:
    path = root / "app.R"
    path.write_bytes(source.encode())
    engine = QueryEngine.from_directory(str(root), language="r")
    assert engine.parse_diagnostics() == []
    surface = engine.attack_surface()
    assert all(row["description"] == f"{framework} HTTP handler" for row in surface)
    sites = {row["node_id"]: [] for row in surface}
    lines = path.read_bytes().splitlines()
    for fact in engine.entrypoint_evidence():
        if fact["rule"] != "script.handler":
            continue
        assert fact["binding"] == "resolved"
        assert fact["reported"]
        assert fact["details"]["framework"] == framework
        assert fact["unresolved"] == ["runtime_activation"]
        loc = fact["location"]
        assert Path(loc["file_path"]) == path
        line = loc["start_line"]
        assert loc["end_line"] == line
        text = lines[line - 1][loc["start_col"] : loc["end_col"]].decode()
        sites[fact["node_id"]].append((line, text))
    return {name: sorted(locations) for name, locations in sites.items()}


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("gap", ["", "\n", " \t\n\n", "# ordinary\n\n#* description\n"])
def test_plumber_keeps_multiple_markers_across_blank_lines(
    tmp_path: Path, gap: str, newline: str
) -> None:
    get, post = "#* @get /ok", "#' @post /other"
    source = f"{get}\n{gap}{post}\n{gap}serve <- function() 'ok'\nother <- function() 'other'\n"
    assert _handlers(tmp_path, source.replace("\n", newline), "Plumber") == {
        "app:serve": [(1, get), (2 + gap.count("\n"), post)]
    }


@pytest.mark.parametrize(
    ("definition", "owner"),
    [
        ("serve = function() 1", "app:serve"),
        ("serve <- (function() 1)", "app:serve"),
        ("(function() 1) -> serve", "app:serve"),
        ("(serve <- function() 1)", "app:serve"),
        ("function() 1", "app:<script>.<lambda>@"),
    ],
)
def test_plumber_binds_the_first_file_expression(
    tmp_path: Path, definition: str, owner: str
) -> None:
    marker = "#' @use endpoint"
    prefix = f"before <- function() 0\n{marker}\n\n"
    if owner.endswith("@"):
        owner += str(len(prefix.encode()))
    assert _handlers(tmp_path, prefix + definition + "\nafter <- function() 2\n", "Plumber") == {
        owner: [(2, marker)]
    }


@pytest.mark.parametrize(
    "prefix",
    [
        "#* @get /ok\nvalue <- 1",
        "#* @get /ok\nmessage('other')",
        "#* @get /ok\n  # indented",
        " #* @get /ok",
        "x <- 1 #* @get /ok",
        "#* @get /ok\n#* @post",
        "#' @filter access\n#* @get /ok",
        "#* @get /ok\n#' @plumber",
        "#* @get /ok\n#* @assets /static public",
        "#* @get /ok\n;",
        "#* @getter /ok",
        "#* @GET /ok",
        "#* @get",
        "label <- '#* @get /ok'",
    ],
)
def test_plumber_does_not_cross_expressions_or_incompatible_annotations(
    tmp_path: Path, prefix: str
) -> None:
    assert _handlers(tmp_path, prefix + "\nserve <- function() 1\n", "Plumber") == {}


def test_plumber_blank_lines_do_not_extend_roxygen_imports(tmp_path: Path) -> None:
    source = """#' @importFrom shiny shinyServer

launch <- function() {
#* @get /nested
  serve <- function(input, output) {}
  shinyServer(serve)
}
"""
    assert _handlers(tmp_path, source, "Shiny") == {}


_SERVERS = """ui <- function(req) NULL
serve <- function(input, output) 'ok'
decoy <- function(input, output) 'other'
"""


@pytest.mark.parametrize(
    "registration",
    [
        "shiny::shinyApp(onStart = NULL, ui, serve)",
        "shiny::shinyApp(ui = ui, options = list(), (serve))",
        "shiny::shinyApp(ui, ser = serve)",
        "shiny::shinyApp(uiPattern = '/', u = ui, ser = serve)",
        "shiny::shinyApp(ui, `server` = serve)",
        "shiny::shinyApp('server' = serve, ui)",
        "shiny::shinyServer(fu = serve)",
        "shiny::runGadget(viewer = NULL, ui, serve)",
        "shiny::runGadget(port = 1234, app = ui, serve)",
    ],
)
def test_shiny_named_arguments_reserve_slots_before_positionals(
    tmp_path: Path, registration: str
) -> None:
    assert _handlers(tmp_path, _SERVERS + registration, "Shiny") == {
        "app:serve": [(4, registration)]
    }


@pytest.mark.parametrize(
    "outer",
    [
        "shiny::runGadget({app})",
        "shiny::runGadget({app}, server = decoy)",
        "shiny::runGadget(viewer = NULL, {app}, decoy)",
        "shiny::runGadget(server = decoy, app = ({app}))",
        "widget <- {app}\nshiny::runGadget(widget, server = decoy)",
    ],
)
def test_gadget_keeps_the_server_of_the_supplied_app(tmp_path: Path, outer: str) -> None:
    inner = "shiny::shinyApp(ui, serve)"
    assert _handlers(tmp_path, _SERVERS + outer.format(app=inner), "Shiny") == {
        "app:serve": [(4, inner)]
    }


@pytest.mark.parametrize(
    "registration",
    [
        "shiny::shinyApp(ui, serve, server = decoy, server = serve)",
        "shiny::shinyApp(ui, serve, unknown = NULL)",
        "shiny::shinyApp('`server`' = serve, ui)",
        "shiny::shinyApp(ui, ser = serve, s = decoy)",
        "shiny::shinyApp(ui, server = serve, ser = decoy)",
        "shiny::shinyApp(ui, server = )",
        "shiny::shinyApp(ui, serve, ...)",
        "shiny::shinyApp(u = ui, serve)",
        "shiny::shinyApp(ui, , serve)",
        "shiny::shinyApp(server = serve)",
        "shiny::shinyServer(serve, decoy)",
        "shiny::runGadget(server = serve)",
        "shiny::runGadget(ui, s = serve)",
        "shiny::runGadget(shiny::shinyAppDir('app'), server = decoy)",
        "widget <- shiny::shinyAppFile('app.R')\nshiny::runGadget(widget, server = decoy)",
        "shiny::runGadget(shiny::as.shiny.appobj(widget), server = decoy)",
        "shiny::runGadget(shiny::shinyApp(ui, unknown), server = decoy)",
        "shiny::runGadget(shiny::shinyApp(ui, serve, ...), server = decoy)",
        "shiny::runGadget(other::shinyApp(ui, serve), server = decoy)",
    ],
)
def test_shiny_does_not_guess_ambiguous_servers(tmp_path: Path, registration: str) -> None:
    assert _handlers(tmp_path, _SERVERS + registration, "Shiny") == {}


def test_shiny_rhs_uses_prior_binding_and_retains_later_shadow(tmp_path: Path) -> None:
    call = "shiny::shinyApp(ui, serve)"
    source = _SERVERS + f"serve <- {call}\nshiny::runGadget(serve, server = decoy)\n"
    assert _handlers(tmp_path, source, "Shiny") == {"app:serve": [(4, call)]}
