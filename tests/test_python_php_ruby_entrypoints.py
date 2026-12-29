"""Entrypoint detection on PHP, Python and Ruby declarations and registrations."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


def _engine(root: Path, **files: str) -> QueryEngine:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    return QueryEngine.from_directory(str(root), language="auto")


def test_python_suffix_imports_remain_candidates_only(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "site_one/urls.py": """
from django.urls import path
import views
from views import run
urlpatterns = [path('ping', views.ping)]
if __name__ == '__main__': run()
""",
            "site_two/views.py": "def ping(request): pass\ndef run(): pass\n",
        },
    )
    assert engine.attack_surface() == []
    candidates = engine.entrypoint_candidates()
    assert any(
        fact["rule"] == "python.callable_reference" and fact["node_id"] == "site_two.views:ping"
        for fact in candidates
    )
    assert any(
        fact["rule"] == "django.route" and fact["binding"] == "unresolved" for fact in candidates
    )


def test_python_src_imports_require_one_matching_module(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "urls.py": """
from django.urls import path
from api import views
from cli import start
from shared import helper
urlpatterns = [path('ping', views.ping), path('duplicate', helper)]
if __name__ == '__main__': start()
""",
            "src/api/views.py": "def ping(request): pass",
            "src/cli.py": "def start(): pass",
            "src/shared.py": "def helper(request): pass",
            "shared.py": "def helper(request): pass",
        },
    )
    assert {entry["node_id"] for entry in engine.attack_surface()} == {
        "src.api.views:ping",
        "src.cli:start",
    }


def test_python_relative_and_src_imports_stay_in_their_root(tmp_path: Path) -> None:
    for name in ("one", "two"):
        (tmp_path / name / "api").mkdir(parents=True)
        (tmp_path / name / "api/views.py").write_text("def show(request): pass")
    (tmp_path / "one/api/urls.py").write_text("""
from django.urls import path
from . import views
from .other import wrong
from cli import start
urlpatterns = [path('show', views.show), path('wrong', wrong)]
if __name__ == '__main__': start()
""")
    (tmp_path / "two/api/other.py").write_text("def wrong(request): pass")
    (tmp_path / "two/src").mkdir()
    (tmp_path / "two/src/cli.py").write_text("def start(): pass")
    policy = SourcePolicy(tuple(SourceRoot(str(tmp_path / n), n) for n in ("one", "two")))
    engine = QueryEngine.from_directory(str(tmp_path), source_policy=policy)
    assert [e["node_id"] for e in engine.attack_surface()] == ["one::api.views:show"]


def test_django_routes_follow_imports_without_calling_views(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app/urls.py": """
from django.urls import path as register, re_path
from . import views
alias = views.profile
urlpatterns = [
    register("account/", alias, name=views.other),
    re_path(r"^account/$", view=views.profile),
    register("unresolved/", missing),
]
def setup(register):
    register("local/", views.other)
""",
            "app/views.py": """
def profile(request): return render()
def other(request): pass
def render(): pass
""",
        },
    )
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "app.views:profile"
    assert entry["kind"] == "api"
    assert entry["trust_level"] == "untrusted_external"
    assert entry["asset_value"] == "high"
    facts = [f for f in engine.entrypoint_evidence() if f["rule"] == "django.route"]
    assert {f["symbol"] for f in facts} == {"alias", "views.profile", "missing"}
    assert all("runtime_activation" in f["unresolved"] for f in facts)
    assert len([f for f in facts if f["binding"] == "resolved"]) == 2
    [candidate] = [f for f in engine.entrypoint_candidates() if f["rule"] == "django.route"]
    assert candidate["node_id"] is None
    assert candidate["binding"] == "unresolved"
    assert engine.entrypoint_paths_to("render") == [["app.views:profile", "app.views:render"]]
    assert not any(node["id"] == "app.views:profile" for node in engine.callees_of("app.urls"))


@pytest.mark.parametrize(
    ("setup", "registration", "rule"),
    [
        ("from starlette.routing import Route as R", "R('/', endpoint=h)", "starlette"),
        ("import starlette.routing as r", "r.WebSocketRoute('/', h)", "starlette"),
        (
            "from flask import Flask\napp = Flask(__name__)",
            "app.add_url_rule('/', bad, h)",
            "flask",
        ),
        (
            "from flask import Blueprint\napp = Blueprint('app', __name__)",
            "app.add_url_rule('/', view_func=h)",
            "flask",
        ),
        (
            "from fastapi import APIRouter\napp = APIRouter()",
            "app.add_api_route('/', h, name=bad)",
            "fastapi",
        ),
        (
            "from fastapi import FastAPI\napp = FastAPI()",
            "app.add_api_websocket_route('/', endpoint=h)",
            "fastapi",
        ),
        ("from aiohttp import web", "web.get('/', h)", "aiohttp"),
        (
            "from aiohttp import web\napp = web.Application()",
            "app.router.add_route('POST', '/', h)",
            "aiohttp",
        ),
    ],
)
def test_python_registrations_bind_only_the_handler(
    tmp_path: Path, setup: str, registration: str, rule: str
) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": f"""
{setup}
def h(request): pass
def bad(): pass
{registration}
other.get('/', bad)
# {registration.replace(" h", " bad")}
"""
        },
    )
    assert [e["node_id"] for e in engine.attack_surface()] == ["app:h"]
    [fact] = [f for f in engine.entrypoint_evidence("h") if f["rule"] == f"{rule}.route"]
    assert fact["binding"] == "resolved"


def test_ambiguous_python_handlers_stay_candidates(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": """
from starlette.routing import Route
def one(request): pass
def two(request): pass
handler = one
if flag: handler = two
Route('/', handler)
def register(Route): Route('/', one)
callback = lambda Route: Route('/', one)
other = [Route('/', two) for Route in local]
Route = other
Route('/', two)
"""
        },
    )
    assert engine.attack_surface() == []
    facts = [e for e in engine.entrypoint_candidates() if e["rule"] == "starlette.route"]
    assert {f["binding"] for f in facts} == {"ambiguous"}
    assert {f["node_id"] for f in facts} == {"app:one", "app:two"}


def test_python_framework_declarations_use_bound_bases_and_decorators(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": """
from django.views.generic import View as Base
from django.views.decorators.http import require_GET as read
from rest_framework.decorators import api_view as expose
from rest_framework.viewsets import ModelViewSet
from aiohttp import web
from flask.views import MethodView
from starlette.endpoints import HTTPEndpoint
import hello_pb2_grpc as rpc
from click import command as cli
from celery import shared_task as job
@read
def profile(request): pass
@expose(['POST'])
def create(request): pass
@cli
def command(): pass
@job
def task(): pass
class Login(Base):
    def get(self, request): pass
    def helper(self, request): pass
class Items(ModelViewSet):
    def list(self, request): pass
    def save(self): pass
class Resource(MethodView):
    def put(self): pass
class Service(rpc.GreeterServicer):
    def SayHello(self, request, context): pass
    def Helper(self, request): pass
class Socket(HTTPEndpoint):
    async def options(self, request): pass
class Async(web.View):
    async def post(self): pass
def lambda_handler(event, context): pass
def wrapper():
    def lambda_handler(event, context): pass
class View: pass
class Other(View):
    def get(self, request): pass
    def lambda_handler(self, event, context): pass
"""
        },
    )
    kinds = {e["node_id"]: e["kind"] for e in engine.attack_surface()}
    assert kinds.pop("app:command") == "user_input"
    assert kinds.pop("app:task") == "third_party"
    assert set(kinds.values()) == {"api"}
    assert set(kinds) == {
        "app:profile",
        "app:create",
        "app:Login.get",
        "app:Items.list",
        "app:Resource.put",
        "app:Service.SayHello",
        "app:Socket.options",
        "app:Async.post",
        "app:lambda_handler",
    }


def test_celery_uses_the_binding_at_each_decorator(tmp_path: Path) -> None:
    source = """
from celery import shared_task
saved = shared_task
@shared_task
def early(): pass
@shared_task()
def later(): pass
@saved(name="last")
def last(): pass
"""
    before = _engine(tmp_path, **{"tasks.py": source})
    after = _engine(
        tmp_path,
        **{
            "tasks.py": source.replace(
                "@shared_task()", "def shared_task(): return lambda f: f\n@shared_task()"
            )
        },
    )
    assert before.parse_diagnostics() == after.parse_diagnostics() == []
    assert {e["node_id"]: e["kind"] for e in after.attack_surface()} == {
        "tasks:early": "third_party",
        "tasks:last": "third_party",
    }
    changes = after.diff_against(before)["entrypoints"]
    assert [e["id"] for e in changes["removed"]] == ["tasks:later"]
    assert changes["modified"] == changes["added"] == []


def test_local_decorators_do_not_imply_celery(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "local.py": """
def shared_task(f): return f
@shared_task
def helper(): pass
class Queue:
    def task(self, f): return f
app = Queue()
@app.task
def worker(): pass
""",
            "jobs.py": """
import celery as queue
from celery import shared_task as job
@job()
def first(): pass
job = lambda f: f
@job
def second(): pass
app = queue.Celery()
@app.task(bind=True)
def third(self): pass
class celery:
    def shared_task(f): return f
@celery.shared_task
def fourth(): pass
""",
        },
    )
    assert engine.parse_diagnostics() == []
    assert {entry["node_id"] for entry in engine.attack_surface()} == {"jobs:first", "jobs:third"}


def test_conditional_task_decorators_remain_candidates(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "jobs.py": """
from celery import shared_task as job, Celery
app = Celery()
if offline:
    job = local
    app = other
@job
def first(): pass
@app.task()
def second(): pass
"""
        },
    )
    assert engine.attack_surface() == []
    assert {
        (e["node_id"], e["details"]["receiver_binding"], e["location"]["start_line"])
        for e in engine.entrypoint_candidates()
        if e["rule"] == "python.decorator"
    } == {("jobs:first", "ambiguous", 7), ("jobs:second", "ambiguous", 9)}


def test_imported_task_receivers_preserve_registration_until_rebound(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "jobs.py": """
from project.extensions import celery_app
from project import tasks
@celery_app.task(name="compute")
def compute(): pass
@tasks.task(ignore_result=True)
def cleanup(): pass
class Local:
    def task(self, f): return f
tasks = Local()
@tasks.task
def helper(): pass
"""
        },
    )
    assert {e["node_id"]: e["kind"] for e in engine.attack_surface()} == {
        "jobs:compute": "third_party",
        "jobs:cleanup": "third_party",
    }


def test_task_member_replacement_follows_aliases_and_distinct_instances(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "local.py": """
from celery import Celery
app = Celery()
other = Celery()
alias = app
saved = app.task
alias.task = lambda f: f
@app.task
def helper(): pass
@other.task
def independent(): pass
@saved
def captured(): pass
""",
            "imported.py": """
from project import tasks
@tasks.task
def original(): pass
alias = tasks
alias.task = lambda f: f
@tasks.task
def replacement(): pass
""",
        },
    )
    assert engine.parse_diagnostics() == []
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "imported:original",
        "local:independent",
        "local:captured",
    }


def test_laravel_facade_bound_controller_callbacks_and_symfony_routes(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "routes/web.php": r"""<?php
use App\Http\Users as U;
use Illuminate\Support\Facades\Route as R;
R::get('/users', [U::class, 'index']);
R::match(['GET', 'POST'], '/users/{id}', [U::class, 'show']);
R::post('/private', [U::class, 'hidden']);
Route::any('/invoke', U::class);
Other::get('/other', [U::class, 'other']);
""",
            "Users.php": r"""<?php
namespace App\Http;
class Users {
    public function index() {}
    public function show() {}
    public function __invoke() {}
    public function other() {}
    private function hidden() {}
    #[\Symfony\Component\Routing\Attribute\Route('/symfony')]
    public function symfony() {}
}
""",
        },
    )
    entries = {e["node_id"]: e["description"] for e in engine.attack_surface()}
    assert entries.pop("Users:App.Http.Users.symfony") == "Symfony Route attribute"
    assert set(entries) == {"Users:App.Http.Users." + m for m in ("index", "show", "__invoke")}
    assert set(entries.values()) == {"Laravel route handler"}
    [fact] = [f for f in engine.entrypoint_candidates() if f["rule"] == "laravel.route"]
    assert fact["binding"] == "unresolved"


@pytest.mark.parametrize("method", ["get", "query", "QUERY"])
@pytest.mark.parametrize("handler", ["show", "edit"])
def test_laravel_query_routes_bind_the_registered_action(
    tmp_path: Path, method: str, handler: str
) -> None:
    action = f"[Users::class, '{handler}']"
    call = f"Routes::{method}('/users', {action})"
    engine = _engine(
        tmp_path,
        **{
            "routes/web.php": rf"""<?php
use Illuminate\Support\Facades\Route as Routes;
use App\Users;
{call};
""",
            "Users.php": """<?php namespace App;
class Users { public function show() {} public function edit() {} }
""",
        },
    )
    assert engine.parse_diagnostics() == []
    [entry] = engine.attack_surface()
    assert entry["node_id"] == f"Users:App.Users.{handler}"
    assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "api",
        "untrusted_external",
        "high",
    )
    [site] = [e for e in engine.entrypoint_evidence() if e["rule"] == "laravel.route"]
    assert (site["node_id"], site["symbol"], site["binding"]) == (
        entry["node_id"],
        action,
        "resolved",
    )
    assert site["reported"] is True
    assert site["location"] == {
        "file_path": str(tmp_path / "routes/web.php"),
        "start_line": 4,
        "end_line": 4,
        "start_col": 0,
        "end_col": len(call),
    }
    assert site["arguments"] == ["'/users'"]
    assert site["details"] == {"framework": "Laravel"}
    assert site["unresolved"] == ["registrar_semantics", "runtime_activation"]
    assert all(e["rule"] != "laravel.route" for e in engine.entrypoint_candidates())


def test_laravel_query_requires_a_facade_and_callable(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "routes/api.php": """<?php
Route::query('/search', fn() => 'ok');
Route::query('/private', [Queries::class, 'hidden']);
Route::query('/unknown', 'Missing@find');
Route::query('/incomplete');
class Queries { private function hidden() {} }
""",
            "routes/web.php": r"""<?php
use My\Route;
Route::query('/other', fn() => 'other');
""",
            "app.php": """<?php
Route::query('/other', fn() => 'other');
$db->query('/sql', fn() => 'sql');
""",
        },
    )
    assert engine.parse_diagnostics() == []
    [entry] = engine.attack_surface()
    assert entry["node_id"].startswith("routes.api:$lambda@2_")
    sites = [e for e in engine.entrypoint_evidence() if e["rule"] == "laravel.route"]
    assert len(sites) == 3
    [resolved] = [e for e in sites if e["reported"]]
    assert resolved["node_id"] == entry["node_id"]
    assert resolved["arguments"] == ["'/search'"]
    pending = [e for e in engine.entrypoint_candidates() if e["rule"] == "laravel.route"]
    assert all(e["binding"] == "unresolved" and e["node_id"] is None for e in pending)
    assert {e["symbol"]: e["arguments"] for e in pending} == {
        "[Queries::class, 'hidden']": ["'/private'"],
        "'Missing@find'": ["'/unknown'"],
    }


def test_php_ignores_namespaced_lookalikes_and_duplicate_declarations(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "routes/api.php": r"""<?php
use My\Route;
Route::get('/users', [Controller::class, 'index']);
\Illuminate\Support\Facades\Route::get('/dupe', [Duplicate::class, 'index']);
class Controller { public function index() {} }
""",
            "a.php": "<?php class Duplicate { public function index() {} }",
            "b.php": "<?php class Duplicate { public function index() {} }",
            "hooks.php": r"""<?php
namespace App;
function add_action($hook, $callback) {}
function cb() {}
add_action('wp_ajax_nopriv_login', 'App\cb');
""",
        },
    )
    assert engine.attack_surface() == []
    facts = [e for e in engine.entrypoint_candidates() if e["rule"] == "laravel.route"]
    assert {f["binding"] for f in facts} == {"ambiguous"}
    assert {f["node_id"] for f in facts} == {"a:Duplicate.index", "b:Duplicate.index"}


def test_wordpress_hooks_match_literal_request_names_and_callback_positions(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "hooks.php": r"""<?php
function login() {}
function render() {}
function other() {}
class Settings { public function save() {} }
add_action('wp_ajax_nopriv_login', 'login', 'other');
\add_filter('wp_ajax_render', render(...));
add_action('admin_post_save', [new Settings(), 'save']);
add_action('init', 'other');
register('wp_ajax_unrelated', 'other');
add_action("wp_ajax_$name", 'other');
"""
        },
    )
    entries = engine.attack_surface()
    assert {entry["node_id"] for entry in entries} == {
        "hooks:login",
        "hooks:render",
        "hooks:Settings.save",
    }
    assert {entry["asset_value"] for entry in entries} == {"medium"}


def test_ruby_public_instance_methods_on_jobs_and_rack(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.rb": """
class MailJob < ApplicationJob
  def perform(id); end
  def helper; end
end
class ProcessJob < ActiveJob::Base
  def perform(id); end
end
class Filter
  def call(env); end
  def self.call(env); end
end
class Private
  private def call(env); end
  def perform(id); end
end
class Other
  def call(payload); end
end
def call(env); end
"""
        },
    )
    entries = {e["node_id"]: e["kind"] for e in engine.attack_surface()}
    assert entries == {
        "app:MailJob.perform": "third_party",
        "app:ProcessJob.perform": "third_party",
        "app:Filter.call": "api",
    }


def test_php_inline_callbacks_bind_the_closure_without_executing_it(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "routes/api.php": r"""<?php
Route::get('/users', function () { return render(); });
Route::post('/users', static fn() => render());
add_action('wp_ajax_create', function() { render(); });
function render() {}
"""
        },
    )
    entries = engine.attack_surface()
    assert len(entries) == 3
    assert all(e["node_id"].startswith("routes.api:$lambda@") for e in entries)
    assert all(p[1] == "routes.api:render" for p in engine.entrypoint_paths_to("render"))
    facts = [f for f in engine.entrypoint_evidence() if f["rule"] == "laravel.route"]
    assert len(facts) == 2
    assert all(f["arguments"] == ["'/users'"] for f in facts)


@pytest.mark.parametrize(
    "invoke",
    [
        "launch()",
        "sys.exit(launch())",
        "exit_alias(launch())",
        "raise SystemExit(launch())",
        "asyncio.run(launch())",
    ],
)
def test_python_guarded_launch_preserves_stronger_handlers(tmp_path: Path, invoke: str) -> None:
    engine = _engine(
        tmp_path,
        **{
            "commands.py": "def start(): pass\n",
            "app.py": f"""
import sys
import asyncio
from sys import exit as exit_alias
from commands import start as launch
from starlette.routing import Route
def main(): pass
def web_handler(): pass
def other(): pass
Route('/', web_handler)
if ('__main__' == __name__):
    {invoke}
    web_handler()
    main()
    print(other())
else:
    other()
""",
        },
    )
    entries = {e["node_id"]: e for e in engine.attack_surface()}
    assert set(entries) == {"commands:start", "app:main", "app:web_handler"}
    assert entries["commands:start"]["kind"] == "user_input"
    assert entries["commands:start"]["trust_level"] == "trusted_internal"
    assert entries["commands:start"]["asset_value"] == "low"
    assert entries["app:main"]["description"] == "CLI main() entrypoint"
    assert entries["app:web_handler"]["kind"] == "api"
    [fact] = [e for e in engine.entrypoint_evidence("start") if e["rule"] == "python.main_guard"]
    assert fact["symbol"] == "launch"
    assert fact["source_id"] == "app"


def test_only_module_guard_equality_and_unambiguous_calls_count(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": """
def other(): pass
def outer():
    if __name__ == '__main__': other()
if __name__ != '__main__': other()
if '__main__' == something_else: other()
if __name__ == '__main__.py': other()
if __name__ == '__main__':
    def nested():
        other()
if condition: other = replacement
if __name__ == '__main__': other()
""",
            "bad.py": """
__name__ = '__main__'
def test(): pass
if __name__ == '__main__': test()
""",
        },
    )
    assert engine.attack_surface() == []


def test_sinatra_literal_route_blocks_own_their_calls(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "routes.rb": """
require 'sinatra'
get '/hello' do
  render()
end
post('/user/:id') { |id| update(id) }
def render; end
def update(id); end
get("/#{prefix}/dynamic") { ignored() }
client.get('/outgoing') { ignored() }
""",
            "service.rb": """
class Service < Sinatra::Base
  delete('/user/:id') do |id|
    remove(id)
  end
  def remove(id); end
end
class Other
  post('/helper') { ignored() }
end
""",
            "other.rb": """
require_relative 'sinatra'
loader.require('sinatra')
get('/helper') { ignored() }
""",
        },
    )
    entries = engine.attack_surface()
    assert len(entries) == 3
    handlers = {
        (e["attributes"]["ruby_sinatra_verb"], e["attributes"]["ruby_sinatra_path"]): e["node_id"]
        for e in entries
    }
    hello = handlers["get", "/hello"]
    update = handlers["post", "/user/:id"]
    delete = handlers["delete", "/user/:id"]
    assert hello.startswith("routes:$lambda@")
    assert delete.startswith("service:Service.$lambda@")
    assert engine.entrypoint_paths_to("render") == [[hello, "routes:render"]]
    assert engine.entrypoint_paths_to("update") == [[update, "routes:update"]]
    assert engine.entrypoint_paths_to("remove") == [[delete, "service:Service.remove"]]
    assert engine.callees_of("routes") == []


def test_python_view_ancestry_and_explicit_actions(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "base.py": """
from rest_framework import views, viewsets
class Base(views.APIView): pass
class Generic(viewsets.GenericViewSet): pass
class ViewSet: pass
""",
            "app.py": """
from base import Base, Generic, ViewSet
from rest_framework.decorators import action as expose
import example_pb2_grpc as rpc
class View(Base):
    def post(self, request): pass
    def get_permissions(self): pass
class Custom(Generic):
    def retrieve(self, request): pass
    def perform_update(self, serializer): pass
    @expose(detail=True)
    def refresh(self, request): pass
class FalsePositive(ViewSet):
    def retrieve(self, request): pass
    @other.action(detail=True)
    def refresh(self, request): pass
class Greeter(rpc.GreeterServicer):
    def Hello(self, request, unused_context): pass
    def Helper(self, request, options): pass
""",
        },
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:View.post",
        "app:Custom.retrieve",
        "app:Custom.refresh",
        "app:Greeter.Hello",
    }


def test_python_application_fields_require_one_constructor_binding(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": """
from aiohttp import web
from fastapi import APIRouter
class Application(web.Application): pass
def helper(request): pass
class Service:
    def __init__(self):
        self.app = Application()
        self.router = APIRouter()
    def register(self):
        async def handle(request): pass
        self.app.router.add_route("POST", "/", handle)
        self.router.add_api_route("/", self.show)
    def show(self): pass
    def configure(self, client):
        client.app.router.add_route("POST", "/", helper)
class Unrelated:
    def register(self): self.app.router.add_route("POST", "/", helper)
class Reassigned:
    def __init__(self): self.app = web.Application()
    def register(self, app):
        self.app = app
        self.app.router.add_get("/", helper)
class Conditional:
    def __init__(self):
        if enabled: self.app = web.Application()
    def register(self): self.app.router.add_get("/", helper)
class Mock:
    def __init__(self): self.app = Application()
    @staticmethod
    def register(self): self.app.router.add_get("/", helper)
"""
        },
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:Service.register.handle",
        "app:Service.show",
    }


def test_wordpress_magic_class_constant_binds_the_enclosing_class(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "hooks.php": """<?php
namespace Plugin;
class Notices {
    public static function register() {
        add_action('wp_ajax_dismiss', array(__CLASS__, 'dismiss'));
        add_action('wp_ajax_reset', [__CLASS__, 'reset']);
    }
    public static function dismiss() {}
    private static function reset() {}
}
class Other { public static function dismiss() {} }
"""
        },
    )
    assert [e["node_id"] for e in engine.attack_surface()] == ["hooks:Plugin.Notices.dismiss"]


def test_parameterized_drf_bases_require_a_resolved_import(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": """
from rest_framework import viewsets as sets
from rest_framework.generics import GenericAPIView
from rest_framework.viewsets import ModelViewSet as Base
class Items(Base[Item]):
    def create(self, request): pass
    def perform_create(self, serializer): pass
class ItemsReadOnly(sets.ReadOnlyModelViewSet[models.Item]):
    def list(self, request): pass
class Custom(sets.GenericViewSet[Item]):
    def retrieve(self, request): pass
class Detail(GenericAPIView[Item]):
    def get(self, request): pass
class Dynamic(Base[compute()]):
    def create(self, request): pass
class Base: pass
class Unrelated(Base[Item]):
    def create(self, request): pass
""",
        },
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:Items.create",
        "app:ItemsReadOnly.list",
        "app:Custom.retrieve",
        "app:Detail.get",
    }


def test_sinatra_namespace_requires_a_local_registration_and_literal_paths(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.rb": """
class Site < Sinatra::Base
  namespace '/before' do
    get('/ignored') { skip() }
  end
  register Sinatra::Namespace
  namespace '/v1' do
    get('/items') { list() }
    client.get('/other') { skip() }
    helpers do
      get('/hidden') { skip() }
    end
  end
  namespace "/#{dynamic}" do
    get('/ignored') { skip() }
  end
  def list; end
  def skip; end
end
class Other < Sinatra::Application
  client.register Sinatra::Namespace
  namespace '/v2' do
    get('/ignored') { skip() }
  end
end
""",
        },
    )
    [handler] = engine.attack_surface()
    assert handler["attributes"]["ruby_sinatra_path"] == "/v1/items"
    assert engine.entrypoint_paths_to("list") == [[handler["node_id"], "app:Site.list"]]
    assert not engine.entrypoint_paths_to("skip")


def test_explicit_absolute_imports_in_a_package_subdirectory(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path / "site" / "api",
        **{
            "base.py": """
from rest_framework.views import APIView
class LocalBase(APIView): pass
""",
            "views/handlers.py": """
from site.api.base import LocalBase
class Index(LocalBase):
    def get(self, request): pass
""",
            "cli.py": "def run(): pass\ndef other(): pass\n",
            "__main__.py": """
from site.api.cli import run
from unrelated.api.cli import other
if __name__ == '__main__':
    run()
    other()
""",
        },
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "views.handlers:Index.get",
        "cli:run",
    }
    [fact] = [e for e in engine.entrypoint_evidence() if e["rule"] == "python.main_guard"]
    assert fact["node_id"] == "cli:run"


def test_absolute_import_with_competing_exact_and_rooted_modules(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path / "pkg",
        **{
            "cli.py": "def run(): pass\n",
            "pkg/cli.py": "def run(): pass\n",
            "__main__.py": "from pkg.cli import run\nif __name__ == '__main__': run()\n",
        },
    )
    assert not engine.attack_surface()


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        ("__all__ = ('Item',)", {"Items.list", "Items.refresh"}),
        ("__all__ = ['Item', 'viewsets']", {"Items.refresh"}),
        ("__all__ = ['Item', 'action']", {"Items.list"}),
        ("__all__ = []\n__all__.append('action')", set()),
        ("if enabled: __all__ = []", set()),
        ("__all__ = names", set()),
        ("from .third import *", set()),
        ("", set()),
    ],
)
def test_drf_imports_after_a_wildcard_require_inspected_literal_exports(
    tmp_path: Path, provider: str, expected: set[str]
) -> None:
    files = {
        "app.py": """
from rest_framework import viewsets
from rest_framework.decorators import action
from models import *
class Items(viewsets.ViewSet):
    def list(self, request): pass
    @action(detail=False)
    def refresh(self, request): pass
""",
        "models/__init__.py": "from .items import *\nfrom .more import *\n",
        "models/more.py": "__all__ = ('Extra',)\n",
    }
    if provider:
        files["models/items.py"] = provider + "\n"
    engine = _engine(tmp_path, **files)
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:" + name for name in expected}


def test_python_class_conditional_methods_keep_their_owner(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "app.py": """
class Site:
    if available:
        @routes.get('/read')
        async def read(self, request):
            def nested(): pass
            return nested()
    elif fallback:
        def helper(self): pass
    else:
        @routes.get('/status')
        def status(self, request): pass
""",
        },
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "app:Site.read",
        "app:Site.status",
    }
    assert engine.entrypoint_paths_to("nested") == [["app:Site.read", "app:Site.read.nested"]]


def test_laravel_namespace_groups_bind_only_unambiguous_controller_actions(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        **{
            "routes/web.php": r"""<?php
use Illuminate\Support\Facades\Route as R;
R::group(['namespace' => 'App\Http'], static function () {
    R::group(['namespace' => 'PublicSite'], function () {
        R::get('/', ['uses' => 'Home@index', 'as' => 'home']);
        R::post('/save', 'Home@save');
        R::post('/unset', ['uses' => 'Home@other', 'uses' => $dynamic]);
        R::post('/bad', ['uses' => 'Home@helper']);
        R::post('/bare', ['uses' => 'other']);
        R::post('/method', 'other');
    });
});
R::group(['namespace' => $unknown], function () {
    R::get('/other', ['uses' => 'Home@other']);
});
Other::group(['namespace' => 'App\Http\PublicSite'], function () {
    R::get('/other', ['uses' => 'Home@other']);
});
""",
            "Controllers.php": r"""<?php
namespace App\Http\PublicSite;
class Home {
    public function index() {}
    public function save() {}
    public function other() {}
    private function helper() {}
}
""",
            "Other.php": """<?php
class Home { public function index() {} public function other() {} }
function other() {}
""",
        },
    )
    assert {e["node_id"] for e in engine.attack_surface()} == {
        "Controllers:App.Http.PublicSite.Home.index",
        "Controllers:App.Http.PublicSite.Home.save",
    }
    [fact] = [e for e in engine.entrypoint_evidence("index") if e["rule"] == "laravel.route"]
    assert fact["location"]["start_line"] == 5
    assert fact["binding"] == "resolved"
