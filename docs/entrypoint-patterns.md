# Entrypoint Detection Patterns

Reference for implementing framework-aware entrypoint detectors in Trailmark. Each entry specifies the syntactic marker, scope (function/class/module), Trailmark enum defaults, a grep-ready pattern, and known gotchas.

This file includes frameworks that Trailmark does not detect yet. For what is detected today, see the [framework coverage table](entrypoints.md#framework-coverage); the detection pass starts in `src/trailmark/analysis/entrypoints.py`.

**Enum legend** (from `src/trailmark/models/annotations.py`):

- `EntrypointKind`: `user_input`, `api`, `database`, `file_system`, `third_party`
- `TrustLevel`: `untrusted_external`, `semi_trusted_external`, `trusted_internal`
- `AssetValue`: `high`, `medium`, `low`

**Detection strategy.** Use parser metadata and the syntax tree for the
inspected file. Match attributes to the declaration at the callable’s source
position. For registrations, resolve the receiver and the handler argument
separately. The grep patterns below are search aids for detector authors.

---

## Python

### Flask

`@app.route(path, methods=[...])` and shortcut decorators `@app.get/post/put/patch/delete`. The receiver is conventionally named `app` but may be a blueprint (`@bp.route(...)`).

```python
from flask import Flask
app = Flask(__name__)

@app.route("/login", methods=["POST"])
def login():
    ...
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*@\s*([A-Za-z_][\w.]*)\.(route|get|post|put|patch|delete|head|options|websocket)\b`
- **Gotcha:** receiver name is not always `app`; match the attribute suffix.
- **Source:** <https://flask.palletsprojects.com/en/latest/quickstart/#routing>

### FastAPI

`@app.get/post/put/delete/patch/head/options(...)` and `@router.<method>(...)` for `APIRouter` instances. `@app.websocket(...)` is also a handler.

```python
from fastapi import FastAPI
app = FastAPI()

@app.post("/auth")
async def auth(body: AuthRequest):
    ...
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*@\s*([A-Za-z_][\w.]*)\.(get|post|put|patch|delete|head|options|websocket|api_route)\b`
- **Gotcha:** collides with Flask syntactically; disambiguate by looking for `FastAPI()` or `APIRouter()` in the same file.
- **Source:** <https://fastapi.tiangolo.com/tutorial/first-steps/>

### Django views

Look for a registered function, a view decorator or an HTTP method on a resolved
view base. A `views.py` filename alone is insufficient.

```python
from django.urls import path
from rest_framework.views import APIView

def profile(request):
    ...

urlpatterns = [path("profile/", profile)]

class LoginView(APIView):
    def post(self, request):
        ...
```

- **Scope:** function or class method (`get`/`post`/`put`/`delete`/`patch` inside a view class)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Follow the view argument to `path` or `re_path` through imports and aliases.
- **Source:** <https://docs.djangoproject.com/en/5.0/topics/http/views/>

### Django REST Framework

Trailmark recognizes the imported `@action` decorator and standard viewset
actions such as `list`, `create` and `retrieve`. It also follows a single
type argument on imported `GenericAPIView`, `GenericViewSet`, `ModelViewSet`
and `ReadOnlyModelViewSet` bases. The type argument must be a name or a
dotted name. Helpers such as `get_queryset` do not qualify on that basis.

A later wildcard import can hide an earlier base or decorator import.
Include the provider in the scan so Trailmark can check its literal
`__all__` list or tuple. If a package initializer only re-exports names
through wildcard imports, include each of those modules too. Missing or
dynamic export lists leave the earlier binding uncertain.

```python
from rest_framework.viewsets import ModelViewSet
from .models import Item

class Items(ModelViewSet[Item]):
    def list(self, request):
        return super().list(request)

    def get_queryset(self):
        return Item.objects.all()
```

### aiohttp

`@routes.get/post/...` where `routes = web.RouteTableDef()`, or classes subclassing `web.View` with `async def get(self)`.

```python
from aiohttp import web
routes = web.RouteTableDef()

@routes.get("/status")
async def status(request):
    ...
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Look for verb decorators or route helpers such as `web.get` and
  `app.router.add_route`. Imports distinguish the helpers from similar calls
  on unrelated objects.
- **Source:** <https://docs.aiohttp.org/en/stable/web_quickstart.html>

### Starlette

`Starlette(routes=routes)` accepts a list of route objects. Resolve the endpoint
argument of `Route` or `WebSocketRoute` even when the handler has no decorator.

```python
from starlette.routing import Route
routes = [Route("/", homepage), Route("/user/{id}", user_detail)]
```

- **Scope:** function (referenced from `Route(...)` calls)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `Route\(\s*"[^"]+"\s*,\s*([A-Za-z_]\w*)\b` — extract handler name.
- **Gotcha:** no decorator marker; must parse the `Route(...)` call list.
- **Source:** <https://www.starlette.io/routing/>

### Celery

Trailmark recognizes `@shared_task`, `@shared_task()` and aliases imported
from Celery. It also recognizes `@app.task` on a Celery instance. Projects
can export a configured app or wrapper, so `.task` on an imported receiver
remains a heuristic. Check the imported object when its origin is unclear.

```python
from celery import Celery
app = Celery()

@app.task
def send_email(to, body):
    ...
```

- **Scope:** function
- **Kind:** `third_party` · **Trust:** `semi_trusted_external` (queue may be internal) · **Asset:** `medium`
- A local definition replaces an imported decorator only for subsequent uses.
- **Source:** <https://docs.celeryq.dev/en/stable/userguide/tasks.html>

### AWS Lambda (Python)

Function named per the handler string (e.g., `lambda_handler` by convention, or whatever the deployment manifest specifies in `Runtime.handler`). Signature is `def handler(event, context)`.

```python
def lambda_handler(event, context):
    ...
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Trailmark recognizes the module-level `lambda_handler(event, context)`
  convention. Use an override for a handler configured under another name.
- **Source:** <https://docs.aws.amazon.com/lambda/latest/dg/python-handler.html>

### Click / Typer

`@click.command()`, `@click.group()`, `@<group>.command(...)` (Click) or `@app.command()` on a `typer.Typer()` instance (Typer).

```python
import click
@click.command()
@click.argument("name")
def greet(name):
    click.echo(f"Hello {name}")
```

- **Scope:** function
- **Kind:** `user_input` · **Trust:** `untrusted_external` · **Asset:** `medium`
- **Pattern:** `^\s*@\s*click\.(command|group)\b` or `^\s*@\s*([A-Za-z_][\w.]*)\.command\b` (Typer).
- **Source:** <https://click.palletsprojects.com/en/stable/>, <https://typer.tiangolo.com/>

### gRPC servicer

Class inheriting from `<Service>Servicer` (generated from `.proto`). Methods correspond to RPC methods.

```python
import greeter_pb2_grpc

class GreeterServicer(greeter_pb2_grpc.GreeterServicer):
    def SayHello(self, request, context):
        ...
```

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- For a resolved `*_pb2_grpc` base, Trailmark checks the selected module's
  [generated registration function](https://grpc.io/docs/languages/python/generated-code/).
  The `add_<Service>Servicer_to_server` table must bind each RPC name to the
  corresponding method on that servicer. A method listed for another service
  does not qualify. Both unary and streaming methods take two positional
  arguments after binding. The first receives a request or request iterator,
  the second receives the context. Parameter names and RPC capitalization
  can vary.
- Without a recognized table, Trailmark uses the uppercase initial and
  [context name convention](entrypoints.md#framework-coverage). Calling the
  registration function alone does not reveal its RPC names. Trailmark
  does not infer handlers on unrelated classes or verify server activation.
- **Source:** <https://grpc.io/docs/languages/python/basics/>

### `if __name__ == "__main__"` block

Follow immediate calls inside a module-level guard. Resolve an imported or
local target only when its binding is unique.

- **Kind:** `user_input` · **Trust:** `trusted_internal` · **Asset:** `low`
- Trailmark also recognizes a wrapped call such as `sys.exit(run())`.
  Nested definitions and the guard’s `else` branch do not qualify.

---

## JavaScript / TypeScript

For registrations, first identify the receiver, then resolve each handler.
See [JavaScript and TypeScript](entrypoints.md#javascript-and-typescript)
for shared binding rules, including explicit relative ES imports.
In TypeScript, `import { status } from "./checks.js"` can bind a handler
in `checks.ts` when `checks.js` is outside the selection. If both `checks.ts`
and `checks.tsx` are selected, the fallback is ambiguous and the handler
remains unresolved.

### Elysia

`new Elysia().get/post/...(path, handler)` and
`app.route(method, path, handler)` register HTTP handlers.

```ts
import { Elysia as Web } from 'elysia';
const app = new Web();
app.get('/health', () => ({ ok: true }));
function status() { return 'ok'; }
app.group('/v1', child => child.guard({}, router => router.get('/status', status)));
```

- **Scope:** the handler callable, including inline arrows/function expressions
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** HTTP method calls on receivers traced through local `const`
  bindings and known builder chains to an Elysia ES import and construction.
  Inline group and guard callbacks receive a child router. The example
  records `/status` at the inner `get` call without expanding the `/v1` prefix.
- **Gotcha:** matching `.get`/`.post` alone also matches HTTP clients and other
  libraries. Respect lexical shadowing, and do not treat plugin callbacks or
  static response values as HTTP handlers. Registration is not a call edge.
- **Coverage:** see [Elysia detection limits](entrypoints.md#elysia).
- **Source:** [Routing](https://elysiajs.com/essential/route) and
  [grouped guards](https://elysiajs.com/essential/plugin)

### Express

Trace the receiver to `express()` or `Router()` from `express`.

```js
const express = require("express");
const router = express.Router();
router.route("/health").get((req, res) => res.send("ok"));
```

- **Scope:** function (the handler callback or named function referenced)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Trailmark recognizes verb calls, `.route(path)` chains and `.use` middleware
  with or without a path. The one-argument `app.get(setting)` is a getter.
- **Source:** <https://expressjs.com/en/guide/routing.html>

### Koa

Use `app.use(middleware)` on a `koa` instance or register routes on
`@koa/router` or `koa-router`.

```js
import Router from "@koa/router";
const router = new Router();
router.get("/health", ctx => { ctx.body = "ok"; });
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Router calls can include a route name before a literal path.
- **Source:** <https://koajs.com/>

### Custom routers

A project can define its own router on top of a framework. Trailmark
recognizes this convention without assigning a framework name.

```ts
import Router from "./router";
import { RouteType } from "./types";
const api = new Router(RouteType.Api);
api.get("/info", async () => ({ ready: true }));
export default api;
```

Both imports must be relative runtime imports. The local `const` router
must be the default export. Trailmark requires `RouteType.Api` or
`RouteType.API`, a literal path and an inline callback. The callback
receives `api`, `untrusted_external`, `high`. The `router.route` evidence
leaves registration semantics and activation unverified.

An injected CommonJS router can produce a candidate instead.

```js
const tools = require("./wrappers");
module.exports = function (app, controllers) {
  app.get("/info", tools.wrap(controllers.info));
};
```

The first parameter must be `app` or `router`. A helper from a relative
module wraps a member of another parameter. Trailmark records
`receiver_binding`, `handler_binding` and `wrapper_result` as unresolved.
The candidate does not establish which function receives requests.

### Fastify

Register a handler through a verb call or a literal route options object.

```js
import fastify from "fastify";
const route = { method: "GET", url: "/ping", handler: async () => "pong" };
fastify().register(async server => {
  server.route(route);
});
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- An imported `FastifyInstance` parameter type can identify the receiver.
  So can the first parameter of an inline plugin passed to a known
  Fastify instance's `register` method.
- An options object can be a literal, a local `const` or a named `const`
  export. For imported options, the handler must be inline in the object.
  Trailmark follows at most one explicit named re-export. It skips objects
  with spreads, computed keys or duplicate fields.
- **Source:** <https://fastify.dev/docs/latest/Reference/Routes/>

### Hono

Trailmark recognizes `Hono` from `hono` and `OpenAPIHono` from
`@hono/zod-openapi`. Imported parameter types can identify either receiver.

```ts
import type { Hono } from "hono";
function install(app: Hono) {
  app.get("/health", c => c.text("ok"));
}
```

Verb and middleware callbacks receive `api`, `untrusted_external`, `high`.
Mounting a router with `app.route(path, child)` does not register the child
object as a handler.

With `OpenAPIHono`, Trailmark also recognizes the second argument of
`app.openapi(config, handler, hook)`. The optional validation hook and
middleware inside the configuration receive no tag from this rule.

```ts
import { OpenAPIHono, createRoute } from "@hono/zod-openapi";
const app = new OpenAPIHono();
const route = createRoute({
  method: "get", path: "/users/{id}", responses: { 200: { description: "OK" } }
});
app.openapi(route, c => c.text("ok"));
```

The configuration must expose `method` and `path` in a local object literal
or a call to the imported `createRoute` helper. Both forms can use an
unmodified local `const`. The `hono.route` evidence retains the written path
template before Hono rewrites parameters or adds a base path. It marks
dynamic methods and paths as uncertain. Imported configurations, spreads,
computed keys and `openapiRoutes` batches are outside this rule.

See the [OpenAPIHono example](https://hono.dev/examples/hono-openapi)
and [registration implementation](https://github.com/honojs/middleware/blob/main/packages/zod-openapi/src/index.ts).

### Node.js HTTP and HTTPS

Trailmark recognizes `createServer` from `http`, `https`, `node:http` and
`node:https` through ES imports or CommonJS `require` bindings.

```js
import { createServer as serve } from "node:http";
serve((req, res) => res.end("ok"));
```

The listener can appear alone or after an options argument. It receives
`api`, `untrusted_external`, `high`. Each registration produces separate
`node.route` evidence even when several servers share a listener.

### Next.js (Pages API)

Trailmark checks for a callable exported as `default` or `handler` under
`pages/api/`.

```ts
// pages/api/auth.ts
export default function handler(req, res) { res.json({ ok: true }); }
```

- **Scope:** the exported callable
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Source:** <https://nextjs.org/docs/pages/building-your-application/routing/api-routes>

### Next.js (App Router)

Named exports `GET`/`POST`/`PUT`/`DELETE`/`PATCH`/`HEAD`/`OPTIONS` in `app/**/route.{ts,js}`.

```ts
// app/api/health/route.ts
export async function GET() { return new Response("ok"); }
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Trailmark uses the `route.` filename prefix and the exported name.
  Both `export const GET = wrap(localHandler)` and
  `export const GET = wrap({ handler: async req => respond(req) })`
  retain indirect export evidence. The wrapper's behavior remains unknown.
  The named argument must refer to a function declaration or a callable
  `const`. A nested callback in another options field does not qualify.
  If a local synchronous factory directly returns an inline function,
  Trailmark uses that function in preference to its arguments.
- **Source:** <https://nextjs.org/docs/app/building-your-application/routing/route-handlers>

### SvelteKit

The same HTTP verb names identify exported handlers in `+server.js` and
`+server.ts`. A local alias such as `export { show as GET }` qualifies.

```ts
// src/routes/health/+server.ts
export const GET = async () => new Response("ok");
```

These handlers receive `api`, `untrusted_external`, `high`. The file rule
excludes `+page.server.*` modules and unexported helpers.

### NestJS

Trailmark reads decorators on the method declaration. It follows named
imports, aliases and namespace imports from `@nestjs/common` for HTTP and
server-sent events, `@nestjs/websockets` for `SubscribeMessage` and
`@nestjs/microservices` for message and event patterns. The imported
export determines the handler kind, even if the local alias names a
different decorator.

A direct `const` binding to a literal `require` can also select a namespace,
a property or a destructured name. A local binding or a type-only import
blocks the bare-name convention. A method parameter does not shadow its
own decorator. Trailmark does not follow re-exports or require the enclosing
class to have `@Controller()`. A source match does not establish that the
compiler emits the legacy decorators NestJS expects.

```ts
@Controller("users")
export class UsersController {
  @Get(":id")
  findOne(@Param("id") id: string) { return { id }; }
}
```

- **Scope:** class method
- `@Get`, `@Post`, `@Put`, `@Delete`, `@Patch`, `@Options`, `@Head`, `@All`,
  `@Sse` and `@SubscribeMessage` receive `api`, `untrusted_external`, `high`.
- `@MessagePattern` and `@EventPattern` receive `third_party`,
  `semi_trusted_external`, `medium`.
- **Source:** <https://docs.nestjs.com/controllers>

### AWS Lambda (Node.js)

CommonJS assignments and named ES exports can identify Lambda handlers.

```js
exports.handler = async () => ({ statusCode: 200, body: "ok" });
```

- **Scope:** function (exported under a handler name)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Trailmark checks the exported names `handler` and `lambdaHandler`, including
  aliases such as `export { run as handler }`. It does not read a deployment
  manifest or infer which function a wrapper returns.
- **Source:** <https://docs.aws.amazon.com/lambda/latest/dg/nodejs-handler.html>

### Cloudflare Workers

Trailmark recognizes a default-exported object literal or a local `const`
object exported as the default. It skips service-worker `addEventListener`
registrations.

```ts
export default {
  async fetch(request: Request) { return new Response(request.method); }
};
```

- Handler fields include `fetch`, `scheduled`, `queue`, `email`, `tail` and `trace`.
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Trailmark requires an `ExportedHandler` annotation, assertion or `satisfies`
  clause, or at least one recognizable handler signature. Examples include
  `fetch(request)` and `scheduled(event, env, ctx)`. Getters, spreads,
  duplicate keys and computed keys prevent a match.
- **Source:** <https://developers.cloudflare.com/workers/runtime-apis/handlers/fetch/>

### Deno.serve / Bun.serve

`Deno.serve((req) => ...)`, `Bun.serve({ fetch(req) { ... } })`.

- **Scope:** function (the callback)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- The globals must be unshadowed. `Deno.serve` takes a handler alone or
  after options. `Bun.serve` requires a literal object with a `fetch` field.
- A named `serve` import from `https://deno.land/std/http/server.ts` or
  `https://deno.land/std/http/mod.ts` takes the handler first. The import
  may include a version such as `std@0.224.0`.
- For `Bun.serve({ fetch: makeHandler() })`, a local synchronous factory
  can directly return a function expression or arrow. A block body must
  end in a single return following only variable declarations or expression
  statements. Multiple return paths and async factories stay unresolved.
- **Source:** <https://docs.deno.com/runtime/manual/runtime/http_server_apis/>, <https://bun.sh/docs/api/http>

---

## Dart

### VM entry pragmas

An enabled [Dart VM entry pragma](https://github.com/dart-lang/sdk/blob/main/runtime/docs/compiler/aot/entry_point_pragma.md)
marks the function or method it annotates as an external API callback.
Trailmark preserves `runtime_activation` uncertainty. Retention in an AOT
snapshot alone cannot establish that a host invokes the callback.

```dart
@pragma('vm:entry-point', /* disabled */ false)
void disabled() {}

@pragma('vm:entry-point', const bool.fromEnvironment('ENABLE'))
void conditional() {}
```

For ordinary procedures, omitting the second argument or supplying `null`,
`true`, `'get'` or `'call'` enables the marker. A literal `false` disables it.
Trailmark accepts raw and adjacent plain strings, comments, parentheses,
Boolean negation and simple `&&` or `||` expressions. A top-level function
can also use a file-local constant with a literal value. Explicit
`dart:core` prefixes, `show`, `hide` and local types can change which
`pragma` a name denotes. From Dart 3.7, [`as _`](https://dart.dev/language/libraries)
is a wildcard. Trailmark accepts `_.pragma` from a core import only if a
leading [language version comment](https://dart.dev/language/versioning)
such as `// @dart=3.6` selects Dart 2.12 through 3.6. It does not read
the package's default language version.

When the marker name is known but the option depends on a build flag
or an unsupported expression, the annotation produces a
`dart.vm_entry_point` candidate with `build_condition` or
`unsupported_expression`. The candidate identifies the declaration.
Imported constant evaluation, interpolation, class-member constants
and full library resolution remain outside this check. Flutter lifecycle
methods such as `build`, `initState` and `dispose` need independent entry
evidence or an explicit override.

---

## PHP

### Laravel

The Laravel `Route` facade registers a callable. A controller needs a resolved
callback, even if it inherits from an application controller.

```php
Route::get('/users/{id}', [UserController::class, 'show']);
```

- Match the controller method, invokable controller or closure at the registration.
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Search for `Route::(get|post|put|patch|delete|options|query|any|match)\s*\(`.
  A bare facade alias is recognized in `routes/web.php` and `routes/api.php`.
- Laravel [13.35.0](https://github.com/laravel/framework/releases/tag/v13.35.0)
  introduced `Route::query` for the HTTP `QUERY` method. Trailmark records
  the source registration without checking the installed Laravel version
  or whether the application loads the route.
- A literal `'Home@index'` can appear directly or in a `'uses'` entry.
  Trailmark combines literal `namespace` options on enclosing `Route::group`
  calls to find a unique public method. Dynamic namespaces and duplicate
  option keys prevent that match. A bare action name cannot identify a
  global function.
- **Source:** <https://laravel.com/docs/routing>

### Symfony

Trailmark resolves PHP 8 route attributes and legacy `@Route` annotations
on controller methods using PHP class imports. An alias applies only after
its import and within the same namespace block.

```php
use Symfony\Component\Routing\Attribute\Route as Endpoint;

class Products {
    #[Endpoint('/products', methods: ['GET'])]
    public function list(): Response { ... }
}
```

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `Symfony\Component\Routing\Attribute\Route` or the older
  `Symfony\Component\Routing\Annotation\Route`. Grouped imports and
  qualified names work for attributes and `@Route(...)` annotations.
  In PHPDoc, Trailmark also recognizes the legacy
  [Sensio annotation](https://symfony.com/bundles/SensioFrameworkExtraBundle/current/annotations/routing.html)
  `Sensio\Bundle\FrameworkExtraBundle\Configuration\Route`. A PHP 8 attribute
  using that legacy class does not qualify.
  A bare `Route` in the global namespace remains a convention unless an
  import or a declared type identifies another class. A class attribute
  alone does not mark its methods.
- **Sources:** [Symfony routing](https://symfony.com/doc/current/routing.html),
  [Symfony 5.x routing](https://symfony.com/doc/5.x/routing.html) and
  [PHP name resolution](https://www.php.net/manual/en/language.namespaces.rules.php)

### WordPress hooks

`add_action` and `add_filter` register callbacks. Trailmark checks for literal
hook names starting with `wp_ajax_` or `admin_post_`.

```php
add_action('wp_ajax_my_handler', 'my_callback');
add_action('wp_ajax_nopriv_my_handler', 'my_callback');  // unauth
```

- Match the callback argument, including closures and method arrays such as
  `[new Foo(), 'save']` and `[__CLASS__, 'save']`.
- **Kind:** `api` · **Trust:** `untrusted_external` (especially `nopriv_`) · **Asset:** `medium`
- **Pattern:** `add_(action|filter)\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]?([A-Za-z_]\w*)`; extract callback name.
- **Source:** <https://developer.wordpress.org/plugins/hooks/>

### Direct superglobal access

Superglobal reads can occur in helpers. Trailmark does not promote a function
solely because it reads a superglobal. The following pattern is a proposal.

- **Scope:** function
- **Kind:** `user_input` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** function bodies containing `\$_(GET|POST|REQUEST|COOKIE|SERVER|FILES)\b`.
- **Gotcha:** this is a taint *source* more than an attack surface — the function being the entrypoint depends on where it's called from.
- **Source:** <https://www.php.net/manual/en/language.variables.superglobals.php>

---

## Ruby

### Rails controllers

Look for public instance methods other than `initialize` on classes inheriting
from `ApplicationController`, `ActionController::Base` or `ActionController::API`.
This convention does not establish that a route exists in `config/routes.rb`.

```ruby
class UsersController < ApplicationController
  def show
    @user = User.find(params[:id])
  end
end
```

- **Scope:** class method (public instance methods on controllers)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** classes matching `class \w+Controller\s*<\s*(ApplicationController|ActionController::\w+)`.
- **Source:** <https://guides.rubyonrails.org/action_controller_overview.html>

### Sinatra

Sinatra registers a block for a bare verb and a literal slash path.

```ruby
require 'sinatra'

get '/hello' do
  "Hello, #{params[:name]}"
end
```

- Each route block has its own anonymous callable.
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*(get|post|put|patch|delete|options|head)\s+['"][^'"]+['"]\s+do\b`.
- Check for a preceding `require 'sinatra'` or direct inheritance from
  `Sinatra::Base` or `Sinatra::Application`. In a subclass, an explicit
  `register Sinatra::Namespace` enables one literal namespace prefix.
- **Source:** <http://sinatrarb.com/intro.html>

Trailmark combines the literal namespace and route into `/v1/status` here.
Interpolated paths and verbs inside unrelated blocks stay unresolved.

```ruby
require 'sinatra/base'
require 'sinatra/namespace'

class Service < Sinatra::Base
  register Sinatra::Namespace
  namespace '/v1' do
    get('/status') { 'ready' }
  end
end
```

### Sidekiq worker

Classes including `Sidekiq::Worker` or `Sidekiq::Job` expose the public
instance method `perform`. The
[Sidekiq processor](https://github.com/sidekiq/sidekiq/blob/v8.1.8/lib/sidekiq/processor.rb#L227-L229)
calls `instance.perform` from outside the worker.

```ruby
class SendEmailJob
  include Sidekiq::Job
  def perform(user_id, subject)
    ...
  end
end
```

- **Scope:** the `perform` method
- **Kind:** `third_party` · **Trust:** `semi_trusted_external` · **Asset:** `medium`
- **Pattern:** class body contains `include\s+Sidekiq::(Worker|Job)`.
- **Source:** <https://github.com/sidekiq/sidekiq/wiki/Getting-Started>

### Rails Active Job

[Active Job](https://github.com/rails/rails/blob/v8.1.4.1/activejob/lib/active_job/execution.rb#L65-L69)
calls `perform` on the current job instance. Public, protected and private
definitions qualify. Singleton methods do not.

```ruby
class SendReceipt < ActiveJob::Base
  private

  def perform(order_id)
    deliver(order_id)
  end
end
```

Trailmark follows a unique chain of inspected base classes. It recognizes
`ActiveJob::Base` and the conventional `ApplicationJob` when the base lies
outside the inspected source. An unresolved qualified name such as
`Other::ApplicationJob` is insufficient. The method receives `third_party`,
`semi_trusted_external` and `medium`. This identifies a callback without
establishing whether a job is enqueued.

### Rack middleware

Classes with `call(env)` method. Any Rack app's top-level `call` is the request entrypoint.

- **Scope:** `call` method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** class defines `def call(env)`.
- **Source:** <https://github.com/rack/rack/blob/main/SPEC.rdoc>

---

## R

### Plumber routes

Begin [Plumber annotations](https://www.rplumber.io/articles/annotations.html)
with `#*` or `#'` in column one. A verb such as `@get` or `@post` needs a
path. Use `@use` for all supported HTTP methods. Blank lines and comments
starting in column one can separate the annotations from a file-level
function. An intervening expression or indented comment ends the block.

```r
#* @get /status

#' @post /check
status <- function() 'ok'
```

Both annotations identify `status`. Check `script.handler` evidence for
the two source locations. Trailmark skips mixed endpoint and filter, asset
or router modifier annotations. It does not evaluate expressions to find
dynamically constructed handlers.

### Shiny gadgets

A gadget can define its own server and pass it to `shinyApp` or directly
to `runGadget`. The server receives `api`, `untrusted_external`, `high`.
The enclosing function and UI receive no tag from this registration.

Trailmark matches named arguments before positional ones, including
unambiguous partial names. Calls with ambiguous or repeated names,
omitted slots or forwarded `...` remain unresolved. When
[`runGadget`](https://shiny.posit.co/r/reference/shiny/latest/rungadget.html)
receives an existing `shinyApp`, the app's server takes precedence over
any separate `server` argument. The inner call supplies the source site.

```r
launch <- function(ui) {
  server <- function(input, output, session) {}
  shiny::runGadget(shiny::shinyApp(ui, server))
}
```

---

## Perl

Dancer, Dancer2 and Mojolicious::Lite require a framework import in the
declaring package. A qualified callback can refer to an inspected package
without importing its symbols.

```perl
use Dancer2;
use Pages ();
get '/status' => \&Pages::show;
```

With one `Pages.pm` declaring `package Pages` and one `sub show` body,
`script.handler` points to the route and a `references` edge points from
the script to `Pages::show`. A top-level [`use`](https://perldoc.perl.org/functions/use)
loads the package at compile time, even below the route. A direct
[`require Pages`](https://perldoc.perl.org/functions/require) must appear
before the reference. Trailmark cannot determine whether a later runtime
load completes before the callback runs. An empty import list on the
framework itself, as in `use Dancer2 ()`, does not import the route verbs.

### Mojolicious routers

In an application method, look for a direct `$self->routes` call or a
local router assigned from it. The anonymous subroutine receives `api`,
`untrusted_external`, `high`. Replacing the router with an unknown value
invalidates the binding.

```perl
package Site;
use Mojo::Base 'Mojolicious';
sub startup {
    my $self = shift;
    my $routes = $self->routes;
    $routes->get('/status' => sub { shift->render(text => 'ready') });
}
```

In this application, `$routes->get('/')->to('home_page#index')` can select
`index` in `Site::Controller::HomePage`. Include the matching
`Site/Controller/HomePage.pm` with `use Mojo::Base 'Mojolicious::Controller'`.
Routing helpers below the application package need a `Mojolicious::Plugin`
import. Custom controller namespaces and dynamic actions stay unresolved.

---

## C / C++

### `main`

Trailmark recognizes free functions named `main` or `wmain` and four-argument
`WinMain` or `wWinMain` functions. The startup tag defaults to `user_input`,
`trusted_internal`, `low`.

For C definitions of `WinMain` and `wWinMain`, Trailmark counts all four
parameters, including unnamed parameters in C23. A fifth parameter or
an ellipsis disqualifies the definition. This source rule leaves the
calling convention, subsystem and actual startup selection to the build.

- **Scope:** function
- **Pattern:** `^\s*int\s+main\s*\(` at file scope.
- **Source:** C11 §5.1.2.2.1

### `extern "C"` / exported library functions

Trailmark checks for explicit export markers on function definitions and
for enclosing `extern "C"` blocks in C++.

```c
__attribute__((visibility("default")))
int my_api_call(const char *input, size_t len);
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` (callers can be any linked binary) · **Asset:** `high`
- Look for `extern "C"`, `__attribute__((visibility("default")))` or Windows
  `__declspec(dllexport)`. The absence of `static` alone does not establish an export.
- **Source:** C11 §6.2.2

### libuv stream callbacks

`uv_read_start(stream, allocate, on_read)` registers `on_read` for incoming
data. The second argument supplies buffers.
`uv_listen(stream, backlog, on_connection)` registers a connection callback.
Both accept a direct function name or its address, including a grouped
expression such as `(&on_read)`.

The `libuv.stream` rule checks for a unique same-file `void` function with a
fixed parameter list. Unnamed parameters count toward the signature.
Reads take `uv_stream_t *`, `ssize_t` and `const uv_buf_t *`. Connections take
`uv_stream_t *` and `int`. The check also accepts equivalent array parameters.
Matching handlers receive `api`, `untrusted_external`, `high`. Indirect
callback values and cross-file definitions stay unresolved. The source
registration alone cannot establish runtime activation.

### Qt user actions

```cpp
connect(button, &QPushButton::clicked, this, &Window::save);
QObject::connect(action, &QAction::triggered, this, [this] { refresh(); });
```

The `qt.connect` rule recognizes button clicks, triggered actions, activated
shortcuts, line edits (`returnPressed` and `textEdited`) and dialog button
acceptance or rejection. It requires a pointer to a recognized signal and
`this` as the context. The fourth argument can be a lambda or a pointer to
a unique member of the enclosing class in the same directory. The handler
receives `user_input`, `untrusted_external`, `medium`. Ambiguous overloads
remain candidates. String-based connections and custom signals do not match.

### IOCTL handlers (kernel)

Functions of shape `long my_ioctl(struct file *, unsigned int cmd, unsigned long arg)` registered in a `file_operations` struct.

- **Scope:** function (referenced from a `file_operations` initializer)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `\.unlocked_ioctl\s*=\s*(\w+)` in a `file_operations` struct literal.
- **Source:** <https://www.kernel.org/doc/html/latest/filesystems/vfs.html>

### Syscall handlers

`SYSCALL_DEFINE<N>(name, ...)` macros in Linux kernel.

- **Pattern:** `^\s*SYSCALL_DEFINE\d\s*\(`.
- **Source:** <https://www.kernel.org/doc/html/latest/process/adding-syscalls.html>

---

## C#

### ASP.NET Core controllers

For an HTTP attribute, Trailmark checks the declaring class and method
in C# and VB.NET. A [`NonController` class](https://learn.microsoft.com/en-us/dotnet/api/microsoft.aspnetcore.mvc.noncontrollerattribute)
and a [`NonAction` method](https://learn.microsoft.com/en-us/dotnet/api/microsoft.aspnetcore.mvc.nonactionattribute)
are excluded. The detector skips nested, explicitly internal and open
generic controllers, generic methods and explicitly nonpublic or static
methods. An abstract class cannot serve as the concrete controller.

For a class whose name ends in `Controller` or that has a `Controller` or
`ApiController` attribute, the class and action must be public. A C# class
method defaults to private. A VB.NET class method defaults to public.
A partial class can declare its visibility in a different file. Standalone
HTTP attributes in snippets without a controller name or marker retain
their heuristic tags when visibility is omitted.

In C#, a concrete controller can inherit a public HTTP action from an
inspected base class. The tag stays on the declaring method unless a
matching override supplies the action. Trailmark compares the method
name, written parameter types and passing modes. If `UsersController`
inherits `List` from an abstract `CrudController`, look for the tag on
`CrudController.List`. Several controllers can expose the same source
method, which gets one tag. Ambiguous or generic base classes, custom
controller discovery and deployed routes require separate checks.

A public instance method returning `IActionResult` can match by convention.
The file must import `Microsoft.AspNetCore.Mvc`. The enclosing public
top-level class must end in `Controller` and its first base must be
`ControllerBase` or have a controller class name. A concrete controller
can inherit this method too. Both C# action checks honor aliases for `NonAction`
and `NonController`. Trailmark does not infer a route from the name.

`[ApiController]` + `[Route(...)]` on classes; `[HttpGet]`, `[HttpPost]`, `[HttpPut]`, `[HttpDelete]`, `[HttpPatch]`, `[Route]` on methods.

```csharp
[ApiController]
[Route("api/[controller]")]
public class UsersController : ControllerBase {
    [HttpGet("{id}")]
    public IActionResult Get(int id) { ... }
}
```

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** method attribute `^\s*\[\s*(HttpGet|HttpPost|HttpPut|HttpDelete|HttpPatch|HttpHead|HttpOptions|Route)\b`.
- **Source:** <https://learn.microsoft.com/en-us/aspnet/core/mvc/controllers/actions>

### ASP.NET Core Minimal APIs

A field typed `WebApplication` needs a file-level
`Microsoft.AspNetCore.Builder` import or a fully qualified type.
A local variable with the same name shadows the field.

`app.MapGet`, `app.MapPost`, etc. called on a `WebApplication`.

```csharp
var app = WebApplication.Create();
app.MapGet("/hello", () => "Hello World!");
```

- **Scope:** lambda or method group referenced
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `\b([A-Za-z_]\w*)\.Map(Get|Post|Put|Delete|Patch|Methods)\s*\(`.
- **Source:** <https://learn.microsoft.com/en-us/aspnet/core/fundamentals/minimal-apis>

### Azure Functions

The isolated worker uses `Microsoft.Azure.Functions.Worker.Function`.
The legacy in-process model uses `Microsoft.Azure.WebJobs.FunctionName`.
The two names are specific to their namespaces.

C# and VB.NET method attributes can use a namespace or type alias in the
same file. This also applies to ASP.NET method attributes. A known
alias takes precedence over the local spelling. For example, an alias
named `HttpGet` that points to `FunctionAttribute` marks an Azure method.
VB.NET names are case-insensitive and can use brackets such as
`<[Function]("run")>`.

```csharp
using Microsoft.Azure.Functions.Worker;
using Entry = Microsoft.Azure.Functions.Worker.FunctionAttribute;

public class UserFunctions {
    [Entry("GetUser")]
    public string Run([HttpTrigger(AuthorizationLevel.Anonymous, "get")] string req) => "ok";
}
```

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Source:** [Isolated worker guide](https://learn.microsoft.com/en-us/azure/azure-functions/dotnet-isolated-process-guide)

A bare name can still match by convention. An inspected
`FunctionAttribute` class in an imported namespace blocks that
assumption. Trailmark does not reconstruct build-wide imports, project
references or generated metadata. A method marker alone does not establish
public accessibility, a valid trigger or deployment.

---

## Java and Kotlin

Both languages support Spring and JAX-RS annotations, including explicit
imports and Kotlin aliases. Trailmark checks the annotated method. A
class-level mapping alone does not select individual methods.

### Spring MVC / WebFlux

Classes annotated `@Controller` / `@RestController`; methods annotated `@RequestMapping`, `@GetMapping`, `@PostMapping`, `@PutMapping`, `@DeleteMapping`, `@PatchMapping`.

```java
@RestController
@RequestMapping("/api/users")
public class UserController {
    @GetMapping("/{id}")
    public User get(@PathVariable long id) { ... }
}
```

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** method annotation `^\s*@\s*(Request|Get|Post|Put|Delete|Patch)Mapping\b`.
- **Source:** <https://docs.spring.io/spring-framework/reference/web/webmvc/mvc-controller.html>

### Spring GraphQL

Methods marked `@QueryMapping`, `@MutationMapping` or `@SubscriptionMapping`
receive `api`, `untrusted_external`, `high`. The rule checks the annotation
independently of any GraphQL schema file.

```java
import org.springframework.graphql.data.method.annotation.QueryMapping;

class Catalog {
    @QueryMapping String version() { return "1"; }
}
```

### JAX-RS

Classes annotated `@Path(...)`; methods annotated `@GET`, `@POST`, `@PUT`, `@DELETE`, `@PATCH`, `@HEAD`, `@OPTIONS`.

```java
@Path("/users")
public class UserResource {
    @GET
    @Path("/{id}")
    public User get(@PathParam("id") long id) { ... }
}
```

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** method annotation `^\s*@\s*(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\b`.
- Explicit Retrofit imports and `retrofit2.http.*` distinguish client
  methods from JAX-RS handlers.
- **Source:** <https://eclipse-ee4j.github.io/jakartaee-tutorial/jaxrs.html>

### Servlets

Java checks the declaring class and its resolved bases for `HttpServlet`.
HTTP callbacks must be public or protected instance methods returning
`void`, with `HttpServletRequest` and `HttpServletResponse` parameters in
that order. Both Java EE and Jakarta EE also dispatch through the public
`service(ServletRequest, ServletResponse)` overload.

Trailmark checks the base and parameter namespaces separately. An explicit
import or a qualified type takes precedence over a wildcard. A visible
source type or type parameter can hide a platform type. Simple parameter
names with no conflicting declaration still match by convention.

[Jakarta Servlet 6.1](https://jakarta.ee/specifications/servlet/6.1/jakarta-servlet-spec-6.1)
added `PATCH` dispatch. Trailmark tags `doPatch` on a Jakarta servlet
and leaves `servlet_version` unresolved. The same source can compile
against Jakarta Servlet 6.0 without handling PATCH requests. The legacy
`javax.servlet` API has no `doPatch` callback. Trailmark does not inspect
the deployed classpath or container routing.

- **Scope:** class method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Look for `service` or `do(Get|Post|Put|Delete|Head|Options|Trace|Patch)`.
- **Source:** <https://jakarta.ee/specifications/servlet/>

### Spring messaging listeners

Method annotations `@KafkaListener`, `@RabbitListener`, `@JmsListener` and
`@SqsListener` identify message consumers. The two supported explicit SQS imports are
`io.awspring.cloud.sqs.annotation.SqsListener` and
`io.awspring.cloud.messaging.listener.annotation.SqsListener`.

With a class-level `@RabbitListener`, only methods marked `@RabbitHandler`
qualify through that class annotation. A nested class needs its own listener.

```java
import org.springframework.amqp.rabbit.annotation.RabbitHandler;
import org.springframework.amqp.rabbit.annotation.RabbitListener;

@RabbitListener(queues = "jobs")
class Worker {
    @RabbitHandler public void consume(String item) { process(item); }
    private void process(String item) {}
}
```

- **Scope:** method
- **Kind:** `third_party` · **Trust:** `semi_trusted_external` · **Asset:** `medium`
- **Source:** <https://docs.spring.io/spring-kafka/reference/kafka/receiving-messages/listener-annotation.html>

### Android component callbacks

Trailmark checks the direct component base, method visibility and
parameter list in Java and Kotlin. Qualified types, explicit imports and
Kotlin aliases can identify a platform type. A same-file top-level type
can rule out a match on a bare name. In this example, only the first
method receives the Android tag.

```kotlin
import android.app.Activity as Screen
import android.content.Intent

class Detail : Screen() {
    override fun onNewIntent(intent: Intent) {}
    fun onResume(count: Int) {}
}
```

| Direct component | Callbacks |
| --- | --- |
| [Activity](https://developer.android.com/reference/android/app/Activity), ComponentActivity, AppCompatActivity, FragmentActivity | `onCreate`, `onStart`, `onResume`, `onNewIntent`, `onActivityResult` |
| [Service](https://developer.android.com/reference/android/app/Service) | `onCreate`, `onStart`, `onStartCommand`, `onBind` |
| IntentService | Service callbacks and `onHandleIntent` |
| [JobService](https://developer.android.com/reference/android/app/job/JobService) | Service callbacks except the final `onBind`, plus `onStartJob` and `onStopJob` |
| BroadcastReceiver | `onReceive(Context, Intent)` |
| Application, ContentProvider | `onCreate()` |

The Activity rule includes the API 35 overloads with a trailing
`ComponentCaller`. The source alone cannot establish the runtime API
level, manifest registration or actual dispatch. Trailmark does not
validate return types or follow arbitrary component hierarchies.

When a component base is unknown, the legacy class-name convention can
still tag instance methods on classes ending in `Activity` by name alone.
This fallback excludes the two job callbacks. Check the declaration
before relying on a name-only match.

### Ktor server routes

```kotlin
import io.ktor.server.routing.*

fun Route.pages() {
    route("/pages") {
        get { listPages() }
    }
}
```

Trailmark tags the trailing verb lambda as `api`, `untrusted_external`, `high`.
The verb must resolve through `io.ktor.server.routing` or `io.ktor.routing`
inside a `routing` block or a `Route` or `Routing` extension. The rule accepts
nested `route` blocks and `authenticate` from Ktor's auth package.
An explicitly imported verb can also appear in `with(server)` when
`server` is a named function parameter with a declared type whose name
does not contain `Client`. This heuristic does not resolve Kotlin dispatch.

If a project defines its own builder, include its declaration in the
selection. For example, `fun Route.guard(block: Route.() -> Unit)` can
supply the scope for `guard { get("/") { home() } }`. The call must import
the builder explicitly and supply just the trailing lambda. Trailmark checks
for a unique top-level extension with a Ktor receiver and a single receiver
block. Overloads, unknown builders and explicit receivers such as
`client.get` do not qualify.

---

## Go

### `main`

In Go, startup requires `func main()` in `package main` with no parameters
or return value. The default tag is `user_input`, `trusted_internal`, `low`.

- **Scope:** function
- **Pattern:** `^func main\s*\(\s*\)` in a file with `package main`.
- **Source:** <https://go.dev/ref/spec#Program_execution>

### `net/http` handlers

The `go.route` rule recognizes `HandleFunc` and `Handle` on `net/http`
and its `ServeMux`. It can bind a function, a method value, a direct
function literal, or a local type's `ServeHTTP` method for `Handle`.

```go
http.HandleFunc("/auth", authHandler)
```

- **Scope:** handler function or method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `\bhttp\.(HandleFunc|Handle)\s*\(\s*"[^"]+"\s*,\s*(\w+)\b`.
- **Source:** <https://pkg.go.dev/net/http#HandleFunc>

### Gin, Chi, Echo, Fiber and Gorilla mux

Gin and Echo use uppercase verbs such as `GET`. Chi and Fiber use names
such as `Get`. Gorilla mux supports `Handle` and `HandleFunc`. Trailmark
checks the router import and follows local constructors, typed parameters,
simple typed fields and embedded routers. A variable or parameter with
an explicit router type in the same file keeps that type across a plain
assignment such as `r = gin.Default()`.
A direct inline callback binds by its source position. A bare function
name resolves in the same package and directory.

Grouping parentheses preserve the HTTP handler binding. Trailmark also
follows one local alias such as `h := serve` or `var h http.HandlerFunc = serve`.
The initializer must name a function or method value. Evidence keeps the
written argument and registration span. A write to the alias or taking
its address blocks resolution, even inside a branch or closure. Package
variables, alias chains and custom named function types remain unresolved.
A local type or alias cannot supply the fields or methods of a package namesake.

For an exported function such as `pages.Show`, Trailmark checks the import
path against the inspected package's directory and module name. It honors
import aliases. Both packages must share the same nearest `go.mod` within
the selected source root. Trailmark reads a regular file of at most 1 MiB
with one unquoted `module` directive. A symlink or unreadable manifest
stops the search. External modules and `replace` directives stay unresolved.

```go
r := gin.Default()
r.GET("/ping", pingHandler)
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- `\.(GET|Get|POST|Post|Handle|HandleFunc)\s*\(` finds common registrations.
- Trailmark takes the last argument for Gin and Fiber and the second
  argument for Echo, Chi and Gorilla mux.
- For `Handle`, Trailmark recognizes `http.HandlerFunc(f)`, including
  inside one method call on a typed middleware receiver. It can also
  follow a local method that takes and returns an `http.HandlerFunc`
  when the returned closure forwards the callback, writer and request
  in a single call.
- **Source:** <https://gin-gonic.com/docs/>, <https://github.com/go-chi/chi>, <https://echo.labstack.com/>

### gRPC server

Trailmark checks exported unary methods on a struct that embeds an imported
`pb.Unimplemented<Service>Server` in the same file. A matching method
takes `context.Context` and a request pointer, then returns a response
pointer and `error`. Both message types must come from imported packages.
At least one must come from the stub package. Streaming methods and
ordinary lifecycle methods fall outside this rule.

- **Scope:** struct method
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- `\bUnimplemented\w+Server\b` locates candidate stubs.
- **Source:** <https://grpc.io/docs/languages/go/basics/>

### Cobra commands

The `cobra.command` rule matches the `Run` and `RunE` fields of an imported
`cobra.Command` literal. A named handler or a direct function literal can
bind. A same-file factory can also bind when its only statement returns
a function literal. The returned callback receives the tag. A factory
that chooses between callbacks stays unresolved.

- **Scope:** function
- **Kind:** `user_input` · **Trust:** `untrusted_external` · **Asset:** `medium`
- **Pattern:** struct literal `cobra.Command{` with `Run:` or `RunE:` field.
- **Source:** <https://github.com/spf13/cobra>

---

## Rust

### `main`

The file-level `fn main()` receives `user_input`, `trusted_internal`, `low`
by default. An async main attribute on `async fn main()` changes the trust
level to `untrusted_external` and the asset value to `high`.
Trailmark recognizes the `main` macros from [Tokio](https://docs.rs/tokio/latest/tokio/attr.main.html),
[async-std](https://docs.rs/async-std/latest/async_std/attr.main.html),
[Actix Web](https://docs.rs/actix-web/latest/actix_web/attr.main.html),
[Actix Runtime](https://docs.rs/actix-rt/latest/actix_rt/attr.main.html)
and [Rocket](https://docs.rs/rocket/latest/rocket/attr.main.html).
`#[actix_rt::main]` and `#[rocket::main]` follow the same binding rules.
For example, `#[::tokio::main(flavor = "current_thread")]` and the alias below
both select the Tokio policy.

```rust
use tokio::main as launch;

#[launch(flavor = "current_thread")]
async fn main() {}
```

Trailmark follows qualified paths, visible imports and aliases in the same
file. A local module can hide a crate name. An absolute path beginning with
`::` bypasses that shadow. An unrelated attribute, an ambiguous import or a
launcher supplied only through `cfg_attr` leaves the default policy in place.
Trailmark does not expand macros or evaluate build configuration.

### axum

The `axum.route` rule follows imported or qualified `axum::routing` verbs
and chained verbs. A fallback also qualifies when the receiver traces
to `axum::Router::new()`. For an immutable binding initialized by an
`if` expression, both branches must lead to a router.

```rust
use axum::{routing::get, Router};
let app = Router::new()
    .route("/users", get(list_users).post(create_user))
    .fallback(not_found);
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `\.route\s*\(\s*"[^"]+"\s*,\s*(get|post|put|delete|patch|head|options|any)\s*\(\s*(\w+)`.
- **Source:** <https://docs.rs/axum/latest/axum/>

### actix-web

Trailmark recognizes handler attributes such as `#[actix_web::get("/path")]`
and `#[get("/path")]`. The `actix-web.route` rule also handles builders such
as `web::post().to(create_user)` when `web` resolves to `actix_web::web`.
For `.to(Adapter(f))`, Trailmark can follow a single-field tuple struct
when its inspected `actix_web::Handler` implementation forwards `call`
directly to `self.0.call(...)`.

```rust
#[get("/users/{id}")]
async fn get_user(path: web::Path<u64>) -> impl Responder { ... }
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*#\[\s*(get|post|put|delete|patch|head|options|connect|trace)\s*\(`.
- **Source:** <https://actix.rs/docs/handlers/>

### rocket

Procedural macro `#[get("/")]`, `#[post("/")]`, etc.

```rust
#[get("/users/<id>")]
fn get_user(id: u32) -> String { ... }
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Search for `^\s*#\[\s*(rocket::)?(get|post|put|delete|patch|head|options|route)\s*\(`.
- Bare verb attributes also match actix-web. Trailmark reports a generic
  HTTP handler for these attributes.
- **Source:** <https://rocket.rs/v0.5/guide/>

### warp

The `warp.route` rule follows direct filter chains such as
`warp::path!("users" / u32).and(warp::get()).map(handler)`. The chain
must start with a warp path or verb filter, `warp::fs::dir` or
`warp::fs::file`. Trailmark follows immutable local bindings and filter
composition through `and`, `or`, `boxed` and `unify`. An ordinary
iterator's `.map(handler)` is insufficient.

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- Search for `\.(map|then|and_then)\s*\(\s*([\w:]+)\s*\)`.
- For warp, axum and actix-web, named handlers can resolve locally or
  through `crate`, `self` or `super` module paths in inspected files.
  Trailmark treats single-file Cargo targets under `src/bin`, `examples`,
  `tests` and `benches` as independent crate roots. For example,
  `crate::handlers::show` in `src/bin/server.rs` looks for the handler
  under `src/bin`. A multi-file target such as `src/bin/server/main.rs`
  uses its own directory. Custom target paths in Cargo manifests are
  outside this rule.
  Direct closures inside functions bind by source position.
  Grouping parentheses around a handler or route builder preserve the
  written registration. For a single immutable local such as
  `let selected = page::show;`, Trailmark resolves `page::show` at the
  initializer and keeps `selected` in the registration evidence. Mutable
  bindings, alias chains and computed handler values stay unresolved.
- **Source:** <https://docs.rs/warp/latest/warp/>

### clap derive

The binary's file-level `main` is the startup entrypoint, even when a
helper calls `Args::parse()`. Deriving `Parser` or `Subcommand` on a type
creates no additional callable entrypoint.

- **Source:** <https://docs.rs/clap/latest/clap/>

### FFI exports

Trailmark recognizes public `extern "C"` functions and explicit
`no_mangle` or `export_name` attributes, including Rust 2024 forms
such as `#[unsafe(export_name = "symbol")]`.

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*(?:#\[[^\]]+\]\s*)*pub\s+extern\s+"C"\s+fn\b` or preceded by `#[no_mangle]`.
- **Source:** <https://doc.rust-lang.org/nomicon/ffi.html>

---

## Solidity

### External / public functions

Functions with visibility `external` or `public` in a contract are callable from outside. `internal` and `private` are not entrypoints.

```solidity
contract Vault {
    function withdraw(uint256 amount) external { ... }
    function deposit() public payable { ... }
    function _internal() internal { ... }  // NOT an entrypoint
}
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** function signature containing `\b(external|public)\b` between the parameter list and the opening brace (excluding parameter types).
- **Gotcha:** pre-0.5.0 Solidity defaulted to `public` when visibility was omitted; modern compilers require explicit visibility.
- **Source:** <https://docs.soliditylang.org/en/latest/contracts.html#visibility-and-getters>

### `fallback()` and `receive()`

Special functions that handle ETH transfers and calls to undefined functions.

```solidity
receive() external payable { ... }
fallback() external payable { ... }
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*(receive|fallback)\s*\(\s*\)`.
- **Source:** <https://docs.soliditylang.org/en/latest/contracts.html#special-functions>

---

## Cairo / StarkNet

### Contract entrypoints

Attributes `#[external(v0)]`, `#[view]`, `#[l1_handler]`, `#[constructor]`.

```cairo
#[starknet::contract]
mod MyContract {
    #[external(v0)]
    fn transfer(ref self: ContractState, to: ContractAddress, amount: u256) { ... }

    #[constructor]
    fn constructor(ref self: ContractState) { ... }
}
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^\s*#\[\s*(external|view|l1_handler|constructor)\b`.
- **Source:** <https://book.cairo-lang.org/ch14-00-starknet-smart-contracts.html>

---

## Circom

### `component main`

The circuit's root component declaration, represented in the graph as a
synthetic `main` function with a call edge to its template.

```circom
component main = MyTemplate();
component main {public [in_signal]} = MyTemplate();
```

- **Scope:** synthetic function
- **Kind:** `user_input` · **Trust:** `untrusted_external` (prover controls inputs) · **Asset:** `high`
- **Pattern:** the parser's synthetic `main` function for `component main`.
- **Source:** <https://docs.circom.io/circom-language/the-main-component/>

---

## Haskell

### `main`

Top-level `main :: IO ()` binding.

- **Scope:** function
- **Kind:** `user_input` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** `^main\s*::` or `^main\s*=`.
- **Source:** <https://www.haskell.org/onlinereport/modules.html>

### Servant

API types in a DSL (`type API = "users" :> Capture "id" Int :> Get '[JSON] User`). Handlers implement the type via `server :: Server API`.

- **Scope:** function (the handler)
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- A result of type `Server api` or `ServerT api m` identifies the server
  binding when the module imports that type from `Servant`, `Servant.Server`
  or `Servant.Server.Internal`. Qualified `Servant.Server` also matches
  when the import exposes it. Trailmark follows aliases, explicit import
  lists, `hiding`, grouping parentheses and shared signatures. For example,
  after `import qualified Servant as Http`, both names in
  `a, b :: Config -> (Http.Server Api)` match. A server in argument position
  does not. Trailmark does not expand type synonyms or project re-exports
  or resolve individual endpoints inside a composed server.
- **Source:** <https://docs.servant.dev/>

### Yesod

For a single inline `mkYesod` declaration with a flat `parseRoutes` table,
Trailmark uses the listed resources and methods. A route without a method
uses the `handle` prefix. Resource names need no final `R`.

```haskell
import Yesod.Core
mkYesod "Site" [parseRoutes|
/health Health GET
/ping   PingR
|]
```

This table selects `getHealth` and `handlePingR`. A helper named `getPingR`
does not match. With an external route file, subsites, multiple splices or
an unsupported table, Trailmark falls back to the verb naming convention
and a Yesod import. In modules under `Handler.*` that import the project
prelude `Import`, it also checks for a `Handler` result.

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Fallback pattern:** functions named `(get|post|put|delete|patch|head|options)[A-Z]\w*R`.
- **Source:** <https://www.yesodweb.com/book/routing-and-handlers>

---

## Erlang

### `-export`

Module-level `-export([fn/arity, ...]).` declarations mark functions callable externally.
An unconditional [compiler option](https://www.erlang.org/doc/apps/compiler/compile.html)
such as `-compile([debug_info, export_all]).` exports each unguarded function
definition. Nested literal option lists also work. A warning setting such
as `nowarn_export_all` does not enable exports. Trailmark does not evaluate
compile options supplied by macros, build scripts or command-line flags.

```erlang
-module(auth).
-export([login/2, logout/1]).
```

- **Scope:** function
- **Kind:** `api` · **Trust:** `semi_trusted_external` (other Erlang processes) · **Asset:** `medium`
- **Pattern:** `^-\s*export\s*\(\s*\[([^\]]+)\]\s*\)\s*\.` — parse the function/arity list.
- **Source:** <https://www.erlang.org/doc/reference_manual/modules.html>

### OTP `gen_server`

Modules implementing `gen_server` behaviour have callbacks `init/1`, `handle_call/3`, `handle_cast/2`, `handle_info/2`, `terminate/2`, `code_change/3`. Message-borne data enters via `handle_call`/`handle_cast`.

- **Scope:** function
- **Kind:** `third_party` · **Trust:** `semi_trusted_external` · **Asset:** `medium`
- The module declares `gen_server` and exports `handle_call/3`, `handle_cast/2` or `handle_info/2`.
- Redundant atom quotes work in behaviour, export and function declarations.
- **Source:** <https://www.erlang.org/doc/apps/stdlib/gen_server.html>

### Cowboy handlers

Modules declaring `cowboy_handler` or `cowboy_websocket` can export `init/2`.
A `cowboy_websocket` module can also export `websocket_handle/2`.

- **Scope:** function
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `high`
- The module must export the exact callback name and arity. Route activation stays uncertain.
- **Source:** <https://ninenines.eu/docs/en/cowboy/2.10/guide/>

---

## Miden Assembly

### `begin ... end` program block

Top-level `begin ... end` defines the program's entrypoint.

```masm
use.std::sys

begin
    push.1 push.2 add
    # ...
end
```

- **Scope:** module
- **Kind:** `user_input` · **Trust:** `untrusted_external` · **Asset:** `high`
- **Pattern:** file contains a top-level `^begin\s*$`.
- **Source:** <https://0xmiden.github.io/miden-vm/user_docs/assembly/main.html>

### Exported procedures

`pub proc foo` declarations make procedures callable from other modules.

```masm
pub proc verify
    # ...
end
```

- **Scope:** procedure
- **Kind:** `api` · **Trust:** `untrusted_external` · **Asset:** `medium`
- **Pattern:** parser-owned public-procedure visibility metadata.

---

## Implementation notes for detectors

Reuse `DeclarationCache` for source trees and declaration markers. Keep the
owning declaration’s line and column together so that two methods on one
line cannot inherit each other’s attributes. When the parser already records
visibility, use that metadata.

Match known registrar bindings before looking up callbacks. Record the
registration span and the handler binding in `EntrypointEvidence`. Preserve
ambiguous or unresolved references without choosing a target. A route may be
registered more than once. Each occurrence can supply evidence, while the
handler keeps one effective tag. Registration alone creates no call edge.

Add positive and negative parser-to-query tests. Include unrelated receivers,
shadowed names and neighboring declarations. Document the supported subset
and its limits in the [coverage table](entrypoints.md#framework-coverage).
