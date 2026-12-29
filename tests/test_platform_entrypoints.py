"""Language startup, platform callbacks and declaration ownership."""

from __future__ import annotations

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import NodeKind
from trailmark.parse import parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(tmp_path: Path, filename: str, source: str) -> QueryEngine:
    target = tmp_path / filename
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(source + "\n")
    return QueryEngine.from_directory(str(tmp_path), language="auto")


@pytest.mark.parametrize(
    ("extension", "scope", "owner"),
    [
        ("cpp", "namespace Auxiliary { %s }", "Auxiliary"),
        ("cc", "namespace { %s }", "$anonymous"),
        ("cxx", "namespace A { namespace B { %s } }", "A.B"),
        ("hpp", "namespace A::B { %s }", "A.B"),
        ("h", "namespace A { %s }", "A"),
        ("hh", "namespace A { %s }", "A"),
        ("hxx", "namespace A { %s }", "A"),
    ],
)
def test_cpp_startup_excludes_namespace_functions(
    tmp_path: Path, extension: str, scope: str, owner: str
) -> None:
    path = tmp_path / f"cli.test.{extension}"
    for helper in ("worker", "main"):
        nested = scope % f"int {helper}() {{ return 31; }}"
        path.write_text(nested + "\nint main() { return 17; }\n")
        graph = parse_file(str(path), language="cpp", strict=True)
        module = "cli.test"
        assert graph.nodes[f"{module}:{owner}.{helper}"].kind == NodeKind.FUNCTION
        tags = detect_entrypoints(graph, str(tmp_path))
        assert list(tags) == [f"{module}:main"]


@pytest.mark.parametrize(
    "signature",
    [
        "main()",
        "wmain()",
        "WinMain(void *a, void *b, char *c, int d)",
        "wWinMain(void *, void *, wchar_t *, int)",
    ],
)
def test_cpp_startup_keeps_both_guarded_globals(tmp_path: Path, signature: str) -> None:
    source = f"""namespace N {{ int {signature} {{return 31;}} }}
#if FIRST
int {signature} {{return 17;}}
#else
int {signature} {{return 19;}}
#endif"""
    engine = _engine(tmp_path, "main.cpp", source)
    assert not engine.parse_diagnostics()
    name = signature.partition("(")[0]
    assert sorted(t["node_id"] for t in engine.attack_surface()) == [
        rf"main\.cpp:{name}@3_0",
        rf"main\.cpp:{name}@5_0",
    ]


@pytest.mark.parametrize(
    "signature",
    [
        "WinMain(void *a, void *b, char *c, int d, int)",
        "wWinMain(void *a, void *b, wchar_t *c, int d, ...)",
        "WinMain(void *, void *, char *)",
    ],
)
def test_cpp_startup_requires_exactly_four_windows_parameters(
    tmp_path: Path, signature: str
) -> None:
    engine = _engine(tmp_path, "app.cpp", f"int {signature} {{return 17;}}")
    assert not engine.parse_diagnostics()
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    ("filename", "source", "target"),
    [
        ("win.c", "int wmain(int argc, wchar_t **argv) {return 0;}", "wmain"),
        ("win.cpp", "int WinMain(void *a, void *b, char *c, int d) {return 0;}", "WinMain"),
        (
            "app.cs",
            "class C { static async Task<int> Main(string[] args) { return 0; } }",
            "C.Main",
        ),
        ("app.cs", "class C { static void Main() {} }", "C.Main"),
        ("app.cs", "class C { static int Main(System.String[] args) => 0; }", "C.Main"),
        ("app.dfy", "method Main() {} ghost method Fake() {}", "Main"),
        ("app.dfy", "method {:main} Start() {} method {:main false} Main() {}", "Start"),
        ("app.ps1", "function MAIN { return 1 }", "MAIN"),
        ("app.fst", "module App\nlet main () : Tot unit = ()", "App.main"),
        ("app.mlw", "module App\nlet main () = ()\nend", "App.main"),
    ],
)
def test_startup_signatures(tmp_path: Path, filename: str, source: str, target: str) -> None:
    engine = _engine(tmp_path, filename, source)
    assert [
        (e["node_id"].split(":")[-1], e["kind"], e["trust_level"]) for e in engine.attack_surface()
    ] == [(target, "user_input", "trusted_internal")]


@pytest.mark.parametrize(
    ("filename", "source"),
    [
        ("win.cpp", "class T { int main() { return 0; } }; int WinMain() {return 0;}"),
        ("app.cs", "class C { void Main() {} static bool Main(string[] args) => false; }"),
        ("app.cs", "class C { static void Main<T>() {} static void Main(int x) {} }"),
        ("app.cs", "class C { static async void Main() {} static void Main(ref string[] a) {} }"),
        ("app.go", "package library\nfunc main() {}"),
        ("app.go", "package main\ntype App struct {}\nfunc (app App) main() {}"),
        ("app.rs", "struct T; impl T { fn main() {} }"),
        ("app.zig", "const T = struct { pub fn main() void {} };"),
        ("app.dart", "class A { void main() {} }"),
        ("app.sol", "interface I { function main() external; }"),
        ("app.move", "module 0x1::m { fun main() {} }"),
        ("app.masm", "proc main\n nop\nend"),
        ("app.erl", "-module(app).\nmain() -> ok."),
        ("app.rego", "package app\nmain if { true }"),
        ("app.ak", "fn main() { True }"),
        ("app.tact", "contract Wallet { fun main() {} }"),
        ("app.proto", 'syntax = "proto3"; message T { int32 main = 1; }'),
        ("app.thrift", "struct Type { 1: i32 main }"),
        ("app.graphql", "type Object { main: String }"),
        ("app.lean", "theorem main : True := by trivial"),
        ("app.lean", "namespace Foo\ndef main : IO Unit := pure ()\nend Foo"),
        ("app.dfy", "ghost method Main() {}"),
        ("app.fst", "module App\nlet main () : Lemma True = ()"),
        ("app.fsti", "module App\nval main: unit -> Tot unit"),
        ("app.mlw", "module App\nlet ghost main () = ()\nend"),
        ("app.v", "Definition main := 0."),
        ("app.tla", "---- MODULE App ----\nmain == TRUE\n===="),
        ("app.spthy", "theory App\nbegin\nrule main: [ ] --> [ ]\nend"),
        ("app.pv", "let main = 0.\nprocess main"),
    ],
)
def test_lookalike_declarations_do_not_trigger_cli(
    tmp_path: Path, filename: str, source: str
) -> None:
    path = tmp_path / filename
    path.write_text(source + "\n")
    graph = parse_file(str(path), "rocq" if filename.endswith(".v") else None)
    assert any(n.name.casefold() in {"main", "winmain"} for n in graph.nodes.values())
    assert not detect_entrypoints(graph, str(tmp_path))


@pytest.mark.parametrize(
    ("filename", "shebang", "body"),
    [
        ("tool.bash", "/bin/bash", "echo ok"),
        ("tool.sh", "/usr/bin/env -S bash -e", "echo ok"),
        ("tool.lua", "/usr/bin/env lua", "print('ok')"),
        ("tool.pl", "/usr/bin/perl -w", 'print "ok";'),
        ("tool.jl", "/usr/bin/env julia", "module Inner\nfoo() = 1\nend"),
        ("tool.R", "/usr/bin/Rscript", "print(1)"),
        ("tool.ps1", "/usr/bin/env pwsh", "Write-Host ok"),
        ("tool.php", "/usr/bin/php", "<?php echo 1;"),
    ],
)
def test_script_entry_and_unconfirmed_body(
    tmp_path: Path, filename: str, shebang: str, body: str
) -> None:
    engine = _engine(tmp_path, filename, f"#!{shebang}\n{body}")
    expected = "tool:<chunk>" if filename.endswith(".lua") else "tool:<script>"
    assert [(e["node_id"], e["kind"]) for e in engine.attack_surface()] == [
        (expected, "user_input")
    ]
    assert any(
        e["rule"] == "executable_file_body" and e["reported"] for e in engine.entrypoint_evidence()
    )
    other = _engine(tmp_path, filename, f"#!/usr/bin/env unrelated\n{body}")
    assert not other.attack_surface()
    assert any(e["rule"] == "executable_file_body" for e in other.entrypoint_candidates())


@pytest.mark.parametrize(
    ("filename", "source", "expected"),
    [
        ("app.ps1", "param([string]$name)\nWrite-Host $name", "app:<script>"),
        (
            "main.lua",
            "function love.keypressed(k) end\nfunction other.keypressed(k) end",
            "main:love.keypressed",
        ),
        (
            "app.lean",
            "@[export native_foo] def foo : IO Unit := pure ()\ndef helper := 1",
            "app:foo",
        ),
        (
            "app.c",
            '__attribute__((used,visibility("default"))) void api() {} '
            'static __attribute__((visibility("default"))) void local() {}',
            r"app\.c:api",
        ),
        (
            "app.cpp",
            '[[gnu::visibility("default")]] void api() {} void helper() {}',
            r"app\.cpp:api",
        ),
        ("app.sw", "library; fn hidden() {} pub\nfn api() {} fn helper() {}", "app:api"),
        (
            "app.sol",
            "contract C { constructor() {} function main() internal {} }",
            "app:C.constructor",
        ),
        (
            "app.tact",
            "contract C { get fun balance(): Int {return 1;} fun other() {} }",
            "app:C.balance",
        ),
        (
            "app.move",
            "module 0x1::m { public(friend) fun f() {} "
            "public(package) fun g() {} public fun h() {} }",
            "app:0x1::m:h",
        ),
        ("app.rego", 'package app\nwarn[msg] if {msg := "x"}\nallow(x) if {true}', "app:warn"),
        (
            "app.hs",
            "module App where\nimport Yesod.Core\ngetFooR = undefined\ngetFoo = undefined",
            "app:getFooR",
        ),
        (
            "app.dart",
            '@pragma("vm:entry-point", false) void skip() {}\n'
            '@pragma("vm:entry-point", true) void run() {}',
            "app:run",
        ),
        (
            "routes/users.dart",
            "Future<Response> onRequest(RequestContext context) async { return Response(); }",
            "routes.users:onRequest",
        ),
    ],
)
def test_language_markers(tmp_path: Path, filename: str, source: str, expected: str) -> None:
    engine = _engine(tmp_path, filename, source)
    assert [entry["node_id"] for entry in engine.attack_surface()] == [expected]


def test_sql_routines_use_database_classification_and_respect_overrides(tmp_path: Path) -> None:
    source = """
CREATE TABLE main(id INT);
CREATE FUNCTION lookup() RETURNS INT LANGUAGE SQL AS $$ SELECT 1; $$;
CREATE PROCEDURE run() LANGUAGE SQL AS $$ SELECT 2; $$;
"""
    engine = _engine(tmp_path, "queries.sql", source)
    assert {(e["node_id"], e["kind"], e["trust_level"]) for e in engine.attack_surface()} == {
        ("queries:lookup", "database", "semi_trusted_external"),
        ("queries:run", "database", "semi_trusted_external"),
    }
    (tmp_path / ".trailmark").mkdir()
    (tmp_path / ".trailmark/entrypoints.toml").write_text(
        '[[entrypoint]]\nname_regex = "^run$"\nkind = "third_party"\n'
    )
    updated = QueryEngine.from_directory(str(tmp_path), language="sql")
    assert {e["node_id"]: e["kind"] for e in updated.attack_surface()} == {
        "queries:lookup": "database",
        "queries:run": "third_party",
    }


def test_otp_and_cowboy_dispatch_respects_file_and_arity(tmp_path: Path) -> None:
    (tmp_path / "worker.erl").write_text("""
-module(worker).
-behaviour(gen_server).
-export([handle_call/3, handle_call/1]).
handle_call(_,_,_) -> ok.
handle_call(_) -> ok.
handle_info(_,_) -> ok.
""")
    (tmp_path / "web.erl").write_text("""
-module(web).
-behavior(cowboy_handler).
-export([init/2, handle_cast/2]).
init(_,_) -> ok.
handle_cast(_,_) -> ok.
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="erlang")
    assert {e["node_id"]: e["description"] for e in engine.attack_surface()} == {
        "worker:handle_call/3": "OTP gen_server message callback",
        "worker:handle_call/1": "Erlang -export declaration",
        "web:init/2": "Cowboy request handler",
        "web:handle_cast/2": "Erlang -export declaration",
    }


def test_jvm_explicit_imports_aliases_and_owner_scope(tmp_path: Path) -> None:
    (tmp_path / "Routes.java").write_text("""
import retrofit2.http.GET;
class Routes {
    @GET("/remote") void client() {}
    @jakarta.ws.rs.POST void update() {}
    @org.springframework.graphql.data.method.annotation.QueryMapping String home() {return "";}
    @RabbitListener(queues = "jobs") void process() {}
    @custom.GetMapping("/internal") void local() {}
    void onCreate() {}
}
class Receiver extends android.content.BroadcastReceiver {
    public void onReceive(Context ctx, Intent intent) {}
    private void onStart() {}
}
""")
    (tmp_path / "K.kt").write_text("""
import org.springframework.web.bind.annotation.GetMapping as Read
import jakarta.ws.rs.GET
class K {
  @Read("/") fun read() {}
  @GET fun get() {}
  @KafkaListener(topics = ["jobs"]) fun consume() {}
}
class Demo : Activity() {
  override fun onCreate(state: Bundle?) {}
}
fun onReceive() {}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    surface = {e["node_id"]: e for e in engine.attack_surface()}
    assert {key: ep["description"] for key, ep in surface.items()} == {
        "Routes:Routes.update": "JAX-RS handler",
        "Routes:Routes.home": "Spring GraphQL handler",
        "Routes:Routes.process": "RabbitMQ listener",
        "Routes:Receiver.onReceive": "Android component lifecycle method",
        "K:K.read": "Spring MVC/WebFlux handler (Kotlin)",
        "K:K.get": "JAX-RS handler",
        "K:K.consume": "Kafka listener",
        "K:Demo.onCreate": "Android component lifecycle method",
    }
    for name in ("K:K.consume", "Routes:Routes.process"):
        assert surface[name]["kind"] == "third_party"
        assert surface[name]["trust_level"] == "semi_trusted_external"


def test_dotnet_attribute_groups_and_non_actions(tmp_path: Path) -> None:
    (tmp_path / "App.cs").write_text("""
[Route("/")]
public class App {
    [Microsoft.AspNetCore.Mvc.HttpPostAttribute] public void Post() {}
    [NonAction, Route("hidden")] public void Helper() {}
    [Other.HttpGet] public void Ignore() {}
    [Microsoft.Azure.Functions.Worker.Function("run")] public void Run() {}
    public void Local() {}
}
""")
    (tmp_path / "Routes.vb").write_text("""
Class Routes
    <Authorize, httpgetATTRIBUTE>
    Public Sub List()
    End Sub
    <HttpPost, NonAction>
    Public Sub Skip()
    End Sub
    <FunctionName("update")>
    Public Sub Update()
    End Sub
End Class
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert {e["node_id"]: e["description"] for e in engine.attack_surface()} == {
        "App:App.Post": "ASP.NET Core HTTP handler",
        "App:App.Run": "Azure Function",
        "Routes:Routes.List": "ASP.NET Core HTTP handler",
        "Routes:Routes.Update": "Azure Function",
    }


def test_swift_and_objc_delegate_selectors(tmp_path: Path) -> None:
    (tmp_path / "App.swift").write_text("""
class AppDelegate: UIResponder, UIApplicationDelegate {
    func application(_ app: UIApplication, open url: URL, options: [String: Any]) -> Bool {true}
    func application(_ app: UIApplication, check url: URL, options: [String: Any]) -> Bool {true}
}
class SceneDelegate: UISceneDelegate {
    func scene(_ scene: UIScene, openURLContexts contexts: Set<UIOpenURLContext>) {}
}
class Helper {
    func scene(_ scene: String, openURLContexts contexts: Set<String>) {}
}
""")
    (tmp_path / "Other.m").write_text("""
@implementation Other
- (void)scene:(UIScene *)scene openURLContexts:(NSSet *)contexts {}
- (void)scene:(UIScene *)scene unrelated:(NSSet *)contexts {}
@end
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert sorted(e["description"] for e in engine.attack_surface()) == [
        "Objective-C UISceneDelegate lifecycle method",
        "Swift UIApplicationDelegate lifecycle method",
        "Swift UISceneDelegate lifecycle method",
    ]


def test_no_neighbouring_framework_hints(tmp_path: Path) -> None:
    (tmp_path / "other.hs").write_text("module Other where\nimport Yesod\nhelper = undefined\n")
    (tmp_path / "plain.hs").write_text("module Plain where\ngetUsersR = undefined\n")
    (tmp_path / "utils.dart").write_text("void onRequest(RequestContext context) {}")
    (tmp_path / "tool.lua").write_text("function love.load() end")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    ("filename", "source"),
    [
        ("app.kt", 'import retrofit2.http.*\ninterface Client {\n @GET("/") fun list(): String\n}'),
        ("app.java", 'import retrofit2.http.*; interface Client { @GET("/") String list(); }'),
        ("app.kt", "class CustomerService {\n fun onCreate(c: Customer) {}\n}"),
        ("app.kt", "class AppActivity {\n private fun onCreate() {}\n}"),
        ("app.java", "class CustomerService { public void onCreate(Customer c) {} }"),
        (
            "app.cs",
            "class App { [HttpGet] protected void Read() {} [Route] private void Run() {} }",
        ),
        ("app.rs", "mod internal { fn main() {} }"),
        ("app.rs", "struct App; impl App { #[tokio::main] async fn main() {} }"),
    ],
)
def test_client_and_helper_lookalikes(tmp_path: Path, filename: str, source: str) -> None:
    engine = _engine(tmp_path, filename, source)
    assert engine.summary()["functions"] > 0
    assert not engine.attack_surface()


def test_project_scripts_select_python_module_functions_only(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project.gui-scripts]\nlaunch = "gui:run"\n'
        '[project.scripts]\nforeign = "worker:task"\nwrong = "gui:helper"\n'
    )
    (tmp_path / "worker.js").write_text("function task() {}")
    (tmp_path / "gui.py").write_text("def run(): pass\nclass App:\n    def helper(self): pass\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert [e["node_id"] for e in engine.attack_surface()] == ["gui:run"]
    assert {
        e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "pyproject_script"
    } == {"worker:task", "gui:helper"}
