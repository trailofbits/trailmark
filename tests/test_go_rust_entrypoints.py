"""Entrypoint registrations keep their source occurrence and handler identity."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_net_http_handles_multiline_mux_and_cross_file_routes() -> None:
    root = Path(__file__).parent / "fixtures/audit/go"
    engine = QueryEngine.from_directory(str(root), language="go")
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "http:directHandler",
        "http:multilineHandler",
        "http:muxHandler",
        "http:crossFileHandler",
    }
    evidence = [
        e for e in engine.entrypoint_evidence("crossFileHandler") if e["rule"] == "go.route"
    ]
    assert len(evidence) == 1
    assert Path(evidence[0]["location"]["file_path"]).name == "routes.go"
    assert evidence[0]["binding"] == "resolved"
    assert evidence[0]["details"]["framework"] == "net/http"


@pytest.mark.mutation_fast
def test_go_receiver_type_alias_and_registration_sites(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package api
import web "net/http"
type Users struct{}
type Other struct{}
func (u *Users) show() {}
func (u *Users) ServeHTTP(w web.ResponseWriter, r *web.Request) {}
func (o *Other) show() {}
func show() {}
func save() {}
func (u *Users) register(mux *web.ServeMux) {
    mux.HandleFunc("/user", u.show)
    web.Handle("/users", &Users{})
    web.Handle("/add", web.HandlerFunc(save))
    web.HandleFunc(`/save`, save)
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:Users.show",
        "app:Users.ServeHTTP",
        "app:save",
    }
    assert {
        e["arguments"][0] for e in engine.entrypoint_evidence("save") if e["rule"] == "go.route"
    } == {'"/add"', "`/save`"}


@pytest.mark.mutation_fast
def test_go_shadowed_identifiers_non_code_and_foreign_handlers(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package api
import "net/http"
func handler() {}
func notRegistered() {}
func register(handler func(), client Client) {
    // http.HandleFunc("/comment", notRegistered)
    _ = `http.HandleFunc("/string", notRegistered)`
    http.HandleFunc("/a", handler)
    http.HandleFunc("/b", other.notRegistered)
    client.GET("/c", notRegistered)
    http.Handle("/wrapped", client.HandlerFunc(notRegistered))
    http := fake{}
    http.HandleFunc("/d", notRegistered)
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert not engine.attack_surface()
    candidates = [e for e in engine.entrypoint_candidates() if e["rule"] == "go.route"]
    assert {e["symbol"] for e in candidates} == {
        "handler",
        "other.notRegistered",
        "client.HandlerFunc(notRegistered)",
    }
    assert all(e["binding"] == "unresolved" for e in candidates)


@pytest.mark.mutation_fast
def test_go_registration_only_binds_unique_same_package_targets(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package api
import "net/http"
func register() {
    http.HandleFunc("/a", handler)
    http.HandleFunc("/b", foreign)
}
""")
    for name in ("a", "b"):
        (tmp_path / f"{name}.go").write_text("package api\nfunc handler() {}\n")
    (tmp_path / "other.go").write_text("package other\nfunc foreign() {}\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert not engine.attack_surface()
    assert {
        (e["symbol"], e["node_id"], e["binding"])
        for e in engine.entrypoint_candidates()
        if e["rule"] == "go.route"
    } == {
        ("foreign", None, "unresolved"),
        ("handler", "a:handler", "ambiguous"),
        ("handler", "b:handler", "ambiguous"),
    }


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("package", "constructor", "method"),
    [
        ("github.com/go-chi/chi/v5", "chi.NewRouter()", "Get"),
        ("github.com/gofiber/fiber/v2", "fiber.New()", "Post"),
        ("github.com/labstack/echo/v4", 'echo.New().Group("/api")', "PUT"),
        ("github.com/gin-gonic/gin", "gin.Default()", "DELETE"),
        ("github.com/gorilla/mux", "mux.NewRouter()", "HandleFunc"),
    ],
)
def test_go_routers(tmp_path: Path, package: str, constructor: str, method: str) -> None:
    (tmp_path / "app.go").write_text(f"""
package api
import "{package}"
func route() {{}}
func register() {{
    r := {constructor}
    r.{method}("/users", route)
}}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert [e["node_id"] for e in engine.attack_surface()] == ["app:route"]


@pytest.mark.mutation_fast
def test_go_router_assignment_preserves_explicit_receiver_types(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package main
import (
    "github.com/gin-gonic/gin"
    web "net/http"
)
var r *gin.Engine
func handler(c *gin.Context) {}
func index(w web.ResponseWriter, req *web.Request) {}
func view(w web.ResponseWriter, req *web.Request) {}
func main() {
    r = gin.Default()
    r.GET("/x", handler)
    var mux *web.ServeMux
    mux = web.NewServeMux()
    mux.HandleFunc("/", index)
}
func routes(mux *web.ServeMux) {
    mux, r = web.NewServeMux(), gin.New()
    mux.HandleFunc("/view", view)
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert {
        (e["node_id"], e["details"]["framework"])
        for e in engine.entrypoint_evidence()
        if e["rule"] == "go.route"
    } == {("app:handler", "gin"), ("app:index", "net/http"), ("app:view", "net/http")}


@pytest.mark.mutation_fast
def test_go_package_router_declarations_can_follow_registration(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package app
import web "net/http"
func index(w web.ResponseWriter, req *web.Request) {}
func view(w web.ResponseWriter, req *web.Request) {}
func install() {
    mux, other = web.NewServeMux(), web.NewServeMux()
    mux.HandleFunc("/", index)
}
func register() { other.HandleFunc("/other", view) }
var ( mux, other *web.ServeMux )
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:index", "app:view"}


@pytest.mark.mutation_fast
def test_go_assignment_preserves_shadowing_and_callback_uncertainty(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package app
import "github.com/gin-gonic/gin"
var r *gin.Engine
func ignored(c *gin.Context) {}
func other(c *gin.Context) {}
func callback(c *gin.Context) {}
func install(r Client, replacement Client) {
    r = replacement
    r.GET("/client", ignored)
}
func register(client Client) {
    {
        r := client
        r = client
        r.GET("/shadow", ignored)
    }
    r = gin.Default()
    callback := ignored
    callback = other
    r.GET("/dynamic", callback)
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert not engine.attack_surface()
    assert [
        (e["symbol"], e["binding"]) for e in engine.entrypoint_evidence() if e["rule"] == "go.route"
    ] == [("callback", "unresolved")]


@pytest.mark.mutation_fast
def test_cobra_commands_require_the_imported_type_and_named_fields(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package cli
import cli "github.com/spf13/cobra"
func execute() {}
func printHelp() {}
func other() {}
var cmd = &cli.Command{RunE: execute, PreRun: other}
var help = cli.Command{Run: printHelp}
var unrelated = otherLib.Command{Run: other}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    surface = engine.attack_surface()
    assert {e["node_id"] for e in surface} == {"app:execute", "app:printHelp"}
    assert {(e["kind"], e["asset_value"]) for e in surface} == {("user_input", "medium")}


@pytest.mark.mutation_fast
def test_axum_route_chains_and_qualified_verbs(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("""
use axum::{routing::{get as read, post}, Router};
async fn index() {}
async fn save() {}
async fn remove() {}
fn routes() {
    Router::new()
        .route("/", read(index).post(save))
        .route("/save", post(save))
        .route("/delete", axum::routing::delete(remove));
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:index",
        "app:save",
        "app:remove",
    }
    routes = [e for e in engine.entrypoint_evidence("save") if e["rule"] == "axum.route"]
    assert len(routes) == 2
    assert all(e["details"]["method"] == "POST" for e in routes)


@pytest.mark.mutation_fast
def test_axum_requires_routing_imports_and_unshadowed_handlers(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("""
use axum::routing::get;
fn ignored() {}
fn routes(ignored: fn()) {
    router.route("/a", get(ignored));
    router.route("/b", get(other::ignored));
}
fn other() {
    let get = custom();
    router.route("/c", get(ignored));
}
fn local() {
    router.route("/d", get(ignored));
    fn ignored() {}
}
fn imported() {
    use other::get;
    router.route("/e", get(ignored));
}
mod unrelated {
    fn ignored() {}
    fn build() { router.route("/", get(ignored)); }
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert not engine.attack_surface()
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "axum.route"} == {
        "ignored",
        "other::ignored",
    }


@pytest.mark.mutation_fast
def test_rust_qualified_attributes_and_runtime_options(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("""
#[actix_web::route("/a", method = "GET")]
async fn index() {}
#[rocket::post("/b")]
fn save() {}
#[other::get("/c")]
fn ignored() {}
#[tokio::main(flavor = "current_thread")]
async fn main() {}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    surface = {e["node_id"]: e for e in engine.attack_surface()}
    assert set(surface) == {"app:index", "app:save", "app:main"}
    assert surface["app:main"]["trust_level"] == "untrusted_external"


@pytest.mark.mutation_fast
def test_go_callbacks_own_their_bodies_only(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package app
import (
    "net/http"
    "github.com/gin-gonic/gin"
    "github.com/spf13/cobra"
)
func work() {}
func register(r *gin.RouterGroup, mux *http.ServeMux, other Client) {
    r.GET("/health", func(c *gin.Context) { work() })
    mux.HandleFunc("/", func(w http.ResponseWriter, req *http.Request) { work() })
    other.GET("/", func() { work() })
}
var command = &cobra.Command{
    RunE: func(cmd *cobra.Command, args []string) error { work(); return nil },
    PreRun: func(cmd *cobra.Command, args []string) { work() },
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    surface = {e["node_id"]: e["kind"] for e in engine.attack_surface()}
    assert surface == {
        "app:register.$lambda@10_21": "api",
        "app:register.$lambda@11_24": "api",
        "app:$lambda@15_10": "user_input",
    }
    # The enclosing function reaches work only through deferred callbacks.
    assert not engine.paths_between("app:register", "app:work", max_depth=1)
    assert len(engine.paths_between("app:register", "app:work")) == 3
    assert {p[0] for p in engine.entrypoint_paths_to("work")} == surface.keys()


@pytest.mark.mutation_fast
def test_go_callbacks_use_file_and_position(tmp_path: Path) -> None:
    for name in ("one", "two"):
        (tmp_path / f"{name}.go").write_text(f"""
package app
import "net/http"
func {name}() {{ http.HandleFunc("/", func() {{}}) }}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert len(engine.attack_surface()) == 2


@pytest.mark.mutation_fast
def test_go_router_field_type_and_receiver_match(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package api
import "github.com/go-chi/chi/v5"
type Site struct {Router *chi.Mux}
type Store struct {Router *client.Mux}
func (s *Site) start() { s.Router.Get("/", s.show) }
func (s *Site) show() {}
func (s *Store) start() { s.Router.Get("/", s.show) }
func (s *Store) show() {}
func local() { type Store struct { Router *chi.Mux } }
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert [e["node_id"] for e in engine.attack_surface()] == ["app:Site.show"]


@pytest.mark.mutation_fast
def test_actix_web_to_registration_needs_provenance(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("""
use actix_web::{web,App};
async fn index() {}
async fn save() {}
async fn other() {}
fn setup() {
    App::new().route("/", web::get().to(index).wrap(middleware));
    cfg.route("/", actix_web::web::post().to(save));
    foreign::get().to(other);
    web::put().to(wrapper(other));
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:index", "app:save"}
    routes = [e for e in engine.entrypoint_evidence() if e["rule"] == "actix-web.route"]
    assert {(e["symbol"], e["binding"]) for e in routes} == {
        ("index", "resolved"),
        ("save", "resolved"),
        ("wrapper(other)", "unresolved"),
    }


@pytest.mark.mutation_fast
def test_axum_crate_modules_and_fallback_use_exact_imports(tmp_path: Path) -> None:
    (tmp_path / "src/handlers").mkdir(parents=True)
    (tmp_path / "src/other").mkdir()
    (tmp_path / "src/health.rs").write_text("pub async fn check() {}")
    (tmp_path / "src/handlers/status.rs").write_text("pub async fn index() {}")
    (tmp_path / "src/other/status.rs").write_text("pub async fn index() {}")
    (tmp_path / "src/routes.rs").write_text("""
use axum::{Router, routing::get};
use crate::handlers::{status as pages};
async fn not_found() {}
async fn ignored() {}
fn setup() {
    let routes = Router::new().route("/", get(pages::index));
    routes.route("/health", get(crate::health::check));
    routes.fallback(not_found);
    other.fallback(ignored);
    routes.route("/", get(status::index));
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "src.handlers.status:index",
        "src.health:check",
        "src.routes:not_found",
    }
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "axum.route"} == {
        "status::index"
    }


@pytest.mark.mutation_fast
def test_rust_glob_imports_do_not_guess_among_competing_modules(tmp_path: Path) -> None:
    (tmp_path / "handlers").mkdir()
    (tmp_path / "handlers/users.rs").write_text("pub async fn list() {}")
    (tmp_path / "lib.rs").write_text("""
use axum::routing::get;
use crate::handlers::*;
fn setup() { routes.route("/", get(users::list)); }
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert [e["node_id"] for e in engine.attack_surface()] == ["handlers.users:list"]
    (tmp_path / "lib.rs").write_text("use other::*;\n" + (tmp_path / "lib.rs").read_text())
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert not engine.attack_surface()


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("declaration", "handler"),
    [
        ('#[path = "actual.rs"] mod handlers;', "handlers::index"),
        ('#[path = "actual.rs"] mod handlers;', "self::handlers::index"),
        (
            '#[cfg_attr(test, path = "actual.rs")]\n/// Docs\nmod handlers;',
            "crate::handlers::index",
        ),
        ("mod handlers { pub async fn index() {} }", "crate::handlers::index"),
    ],
)
def test_rust_nonstandard_module_does_not_bind_conventional_file(
    tmp_path: Path, declaration: str, handler: str
) -> None:
    (tmp_path / "handlers.rs").write_text("pub async fn index() {}")
    (tmp_path / "actual.rs").write_text("pub async fn index() {}")
    (tmp_path / "lib.rs").write_text(
        f"{declaration}\nuse axum::routing::get;\n"
        f'fn setup() {{ routes.route("/", get({handler})); }}'
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert not engine.attack_surface()
    (fact,) = [e for e in engine.entrypoint_candidates() if e["rule"] == "axum.route"]
    assert fact["symbol"] == handler
    assert fact["binding"] == "unresolved" and fact["node_id"] is None
    assert "handler_binding" in fact["unresolved"]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("folder", ["src/bin", "examples", "tests", "benches"])
def test_rust_cargo_targets_do_not_import_the_library_handler(tmp_path: Path, folder: str) -> None:
    target = tmp_path / folder
    target.mkdir(parents=True)
    (tmp_path / "src").mkdir(exist_ok=True)
    (tmp_path / "src/handlers.rs").write_text("pub async fn show() {}")
    (target / "handlers.rs").write_text("pub async fn show() {}")
    (target / "server").mkdir()
    (target / "server/handlers.rs").write_text("pub async fn show() {}")
    (target / "server.rs").write_text("""
mod handlers;
use axum::routing::get;
fn setup() {
    routes.route("/root", get(crate::handlers::show));
    routes.route("/local", get(self::handlers::show));
    routes.route("/mod", get(handlers::show));
    routes.route("/parent", get(super::handlers::show));
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    expected = folder.replace("/", ".") + ".handlers:show"
    assert [item["node_id"] for item in engine.attack_surface()] == [expected]
    assert {
        e["symbol"] for e in engine.entrypoint_evidence(expected) if e["rule"] == "axum.route"
    } == {"crate::handlers::show", "self::handlers::show", "handlers::show"}
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "axum.route"} == {
        "super::handlers::show"
    }


@pytest.mark.mutation_fast
def test_axum_nested_binary_and_library_have_separate_crate_roots(tmp_path: Path) -> None:
    binary = tmp_path / "src/bin/server"
    binary.mkdir(parents=True)
    (tmp_path / "src/lib.rs").write_text("mod handlers;")
    (tmp_path / "src/handlers.rs").write_text("pub async fn show() {}")
    (binary / "main.rs").write_text("mod handlers; mod routes; fn main() {}")
    (binary / "handlers.rs").write_text("pub async fn show() {}")
    (binary / "routes.rs").write_text("""
use axum::routing::get;
use crate::handlers::show;
fn setup() { routes.route("/", get(show)); }
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    (fact,) = [f for f in engine.entrypoint_evidence() if f["rule"] == "axum.route"]
    assert fact["node_id"] == "src.bin.server.handlers:show"


@pytest.mark.mutation_fast
def test_binary_path_override_blocks_a_sibling_handler(tmp_path: Path) -> None:
    target = tmp_path / "src/bin"
    target.mkdir(parents=True)
    (target / "handlers.rs").write_text("pub async fn show() {}")
    (target / "server.rs").write_text("""
#[path = "other.rs"] mod handlers;
use axum::routing::get;
fn setup() { routes.route("/", get(crate::handlers::show)); }
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert not engine.attack_surface()
    assert any(f["rule"] == "axum.route" for f in engine.entrypoint_candidates())


@pytest.mark.mutation_fast
def test_rust_overridden_parent_blocks_imports_in_other_modules(tmp_path: Path) -> None:
    (tmp_path / "src/handlers").mkdir(parents=True)
    (tmp_path / "src/handlers/status.rs").write_text("pub async fn show() {}")
    (tmp_path / "src/users.rs").write_text("pub async fn list() {}")
    (tmp_path / "src/lib.rs").write_text(
        '#[path = "elsewhere.rs"] mod handlers;\nmod users;\nmod routes;'
    )
    (tmp_path / "src/routes.rs").write_text("""
use axum::routing::get;
use crate::handlers::status::show;
use crate::users::list;
fn setup() {
    routes.route("/status", get(show));
    routes.route("/users", get(list));
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert [entry["node_id"] for entry in engine.attack_surface()] == ["src.users:list"]
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "axum.route"} == {
        "show"
    }


@pytest.mark.mutation_fast
def test_go_grpc_requires_embedded_stub_and_exported_unary_signature(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package app
import (
    ctx "context"
    "example.org/api/v1"
    "example.org/other"
)
type (
    Books struct { api.UnimplementedBooksServer }
    Wrapper struct { Inner api.UnimplementedBooksServer }
)
func (b *Books) Lookup(c ctx.Context, r *api.In) (out *api.Out, err error) {return}
func (b *Books) List(ctx.Context, *other.Empty) (*api.Out, error) {return nil,nil}
func (b *Books) lookup(c ctx.Context, r *api.In) (*api.Out, error) {return nil,nil}
func (b *Books) Start() {}
func (b *Books) Wrong(c other.Context, r *api.In) (*api.Out, error) {return nil,nil}
func (b *Books) Extra(c ctx.Context, a,z *api.In) (*api.Out, error) {return nil,nil}
func (b *Books) Other(c ctx.Context, r *other.In) (*other.Out, error) {return nil,nil}
func (b *Books) Save(c ctx.Context, r *api.In) error {return nil}
func (w *Wrapper) Lookup(ctx.Context, *api.In) (*api.Out, error) {return nil,nil}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:Books.Lookup",
        "app:Books.List",
    }


@pytest.mark.mutation_fast
def test_warp_filter_callbacks_need_a_route_and_an_unshadowed_handler(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("""
use warp::{Filter, path as segment};
fn first() {}
fn second() {}
fn ignored() {}
fn build() {
    warp::post().and(warp::body::json()).map(first);
    segment!("books" / u64).and(warp::get()).and_then(second);
    warp::path("books").then(first);
    warp::any().map(ignored);
    items.iter().map(ignored);
    other::path("books").map(ignored);
    warp::get().map(first).map(ignored);
    let ignored = other;
    warp::get().map(ignored);
}
mod nested {
    mod warp { fn get() {} }
    fn ignored() {}
    fn build() { warp::get().map(ignored); }
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:first", "app:second"}
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "warp.route"} == {
        "ignored"
    }


@pytest.mark.mutation_fast
def test_go_packages_require_an_exact_selected_module_and_exported_name(tmp_path: Path) -> None:
    root = tmp_path / "app"
    (root / "internal/pages").mkdir(parents=True)
    (root / "internal/pages/list.go").write_text("""
package handlers
func List() {}
func hidden() {}
func Other() {}
""")
    (root / "routes.go").write_text("""
package app
import (
    "github.com/gin-gonic/gin"
    "example.org/app/v2/internal/pages"
    foreign "other.org/app/v2/internal/pages"
)
func register(r *gin.Engine) {
    r.GET("/", handlers.List)
    r.GET("/", handlers.hidden)
    r.GET("/", foreign.Other)
}
func shadow(r *gin.Engine, handlers Client) { r.GET("/", handlers.Other) }
""")
    manifest = tmp_path / "go.mod"
    manifest.write_text("module example.org/app/v2\n")
    assert not QueryEngine.from_directory(str(root), language="go").attack_surface()
    (root / "go.mod").symlink_to(manifest)
    assert not QueryEngine.from_directory(str(root), language="go").attack_surface()
    (root / "go.mod").unlink()
    (root / "go.mod").write_text("// Project\nmodule example.org/app/v2 // selected\n")
    engine = QueryEngine.from_directory(str(root), language="go")
    assert [e["node_id"] for e in engine.attack_surface()] == ["internal.pages.list:List"]
    assert [e["symbol"] for e in engine.entrypoint_evidence("List") if e["rule"] == "go.route"] == [
        "handlers.List"
    ]
    (root / "internal/go.mod").write_text("module example.org/app/v2/internal\n")
    assert not QueryEngine.from_directory(str(root), language="auto").attack_surface()


@pytest.mark.mutation_fast
def test_go_typed_wrapper_requires_forwarding_the_callback(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.org/site\n")
    (tmp_path / "views").mkdir()
    (tmp_path / "views/page.go").write_text("""
package views
func Show() {}
func Ignored() {}
""")
    (tmp_path / "router.go").write_text("""
package app
import (
    "github.com/gorilla/mux"
    pages "example.org/site/views"
)
func (s *Site) register(r *mux.Router) {
    r.Handle("/", s.wrap(pages.Show))
    r.Handle("/", s.discard(pages.Ignored))
    r.Handle("/", s.record(pages.Ignored))
    r.Handle("/", s.shadow(pages.Ignored))
    r.Handle("/", s.unknown(pages.Ignored))
}
""")
    (tmp_path / "wrapper.go").write_text("""
package app
import web "net/http"
type Site struct {}
func (s *Site) wrap(h web.HandlerFunc) web.HandlerFunc {
    return func(w web.ResponseWriter, r *web.Request) { s.dispatch(h, w, r) }
}
func (s *Site) discard(h web.HandlerFunc) web.HandlerFunc {
    return func(w web.ResponseWriter, r *web.Request) { s.dispatch(other, w, r) }
}
func (s *Site) record(h web.HandlerFunc) web.HandlerFunc {
    return func(w web.ResponseWriter, r *web.Request) { log(h) }
}
func (s *Site) shadow(h web.HandlerFunc) web.HandlerFunc {
    return func(h web.ResponseWriter, r *web.Request) { s.dispatch(other, h, r) }
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert [e["node_id"] for e in engine.attack_surface()] == ["views.page:Show"]


@pytest.mark.mutation_fast
def test_go_embedded_router_and_explicit_handler_conversion(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("""
package app
import (
    "github.com/gorilla/mux"
    "net/http"
)
type Site struct { *mux.Router }
type Other struct { Router *mux.Router }
func (s *Site) show() {}
func (s *Other) show() {}
func (s *Site) ignore() {}
func install(layer Middleware) {
    s := &Site{Router: mux.NewRouter()}
    s.Handle("/", layer.Wrap(http.HandlerFunc(s.show)))
    s.Handle("/", layer.Wrap(s.ignore))
    other := &Other{}
    other.Handle("/", layer.Wrap(http.HandlerFunc(other.show)))
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    assert [e["node_id"] for e in engine.attack_surface()] == ["app:Site.show"]


@pytest.mark.mutation_fast
def test_cobra_factory_tags_only_a_single_returned_literal(tmp_path: Path) -> None:
    (tmp_path / "command.go").write_text("""
package cmd
import "github.com/spf13/cobra"
func work() {}
func makeRun() func(*cobra.Command, []string) {
    return func(c *cobra.Command, args []string) { work() }
}
func choose(flag bool) func(*cobra.Command, []string) {
    if flag { return func(c *cobra.Command, args []string) {} }
    return func(c *cobra.Command, args []string) {}
}
var a = cobra.Command{Run: makeRun()}
var b = cobra.Command{Run: choose(false)}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="go")
    target = "command:makeRun.$lambda@6_11"
    assert [e["node_id"] for e in engine.attack_surface()] == [target]
    assert engine.entrypoint_paths_to("work") == [[target, "command:work"]]
    assert not engine.paths_between("makeRun", "work", max_depth=1)


@pytest.mark.mutation_fast
def test_axum_parent_module_and_fallback_only_when_both_branches_are_routers(
    tmp_path: Path,
) -> None:
    (tmp_path / "handlers").mkdir()
    (tmp_path / "handlers/status.rs").write_text("pub async fn check() {}")
    (tmp_path / "router.rs").write_text("""
use axum::{Router, routing::get};
use super::handlers;
async fn fallback() {}
async fn unrelated() {}
fn build(flag: bool) {
    let app = Router::new().route("/", get(handlers::status::check));
    let app = if flag { app } else { Router::new().nest("/extra", app) };
    app.fallback(fallback);
    let maybe = if flag { app } else { other() };
    maybe.fallback(unrelated);
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "handlers.status:check",
        "router:fallback",
    }


@pytest.mark.mutation_fast
def test_actix_adapter_requires_a_forwarding_handler_impl(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/routes.rs").write_text("""
use actix_web::web::{self, Data};
use crate::wrap::{Adapter as Outer, Other};
async fn first() {}
async fn second() {}
fn install() {
    web::post().to(Outer(first));
    web::post().to(Other(second));
}
""")
    (tmp_path / "src/wrap.rs").write_text("""
use actix_web::Handler;
pub struct Adapter<F>(pub F);
pub struct Other<F>(pub F);
impl<F> Handler<()> for Adapter<F> {
    fn call(&self, args: ()) -> Reply { self.0.call(args) }
}
impl<F> Handler<()> for Other<F> {
    fn call(&self, args: ()) -> Reply { default_handler(args) }
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert [e["node_id"] for e in engine.attack_surface()] == ["src.routes:first"]
    assert {
        e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "actix-web.route"
    } == {"Other(second)"}


@pytest.mark.mutation_fast
def test_warp_filter_closure_owns_body_and_rejects_iterator_map(tmp_path: Path) -> None:
    (tmp_path / "app.rs").write_text("""
use warp::Filter;
fn render(x: Item) {}
fn build() {
    let files = warp::fs::dir(root);
    let combined = files.or(fallback);
    warp::serve(combined.map(|item: Item| { render(item) }));
    items.iter().map(|item| render(item));
    let mut other = warp::get();
    other = custom();
    other.map(render);
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    surface = engine.attack_surface()
    assert len(surface) == 1
    target = surface[0]["node_id"]
    assert target.startswith("app:build.$lambda@7_")
    assert engine.entrypoint_paths_to("render") == [[target, "app:render"]]
    assert not engine.paths_between("build", "render", max_depth=1)


@pytest.mark.mutation_fast
def test_crate_root_name_does_not_bind_a_sibling_module(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "mod.rs").write_text("pub async fn show() {}")
    (src / "lib.rs").write_text("""
use axum::{Router, routing::get};
fn setup() { Router::new().route("/", get(crate::show)); }
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="rust")
    assert not engine.attack_surface()
    assert any(f["rule"] == "axum.route" for f in engine.entrypoint_candidates())
