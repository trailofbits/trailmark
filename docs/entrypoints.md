# Entrypoints

An entrypoint is a function where outside data enters the program, such as an
HTTP handler, a CLI `main`, or a public contract function. Trailmark tags each
entrypoint with three values:

| Field | Values |
| --- | --- |
| `kind` | `user_input`, `api`, `database`, `file_system`, `third_party` |
| `trust_level` | `untrusted_external`, `semi_trusted_external`, `trusted_internal` |
| `asset_value` | `high`, `medium`, `low` |

Entrypoints feed `attack_surface()`, `entrypoint_paths_to()`, the `data-flow`
diagram, `trailmark diff`, and the preanalysis passes. `QueryEngine.from_directory()`
runs detection automatically; `parse_directory()` and `QueryEngine.from_graph()`
do not.

```bash
trailmark entrypoints --language auto path/to/project
```

## Evidence and candidates

`QueryEngine.entrypoint_evidence()` reports each discovery observation with its
source span, target binding, rule, basis, and unresolved facts. Multiple source
occurrences can reference the same handler. `entrypoint_candidates()` returns
observations whose targets are outside the reported attack surface, including
unresolved references with no target node. Both accept an optional node name.

```bash
trailmark entrypoints --language auto --evidence path/to/project
trailmark entrypoints --language auto --candidates path/to/project
```

These JSON outputs expose evidence separately from the existing entrypoint tags.
Candidate discovery never promotes a reference to an entrypoint. A `resolved`
binding identifies a source declaration; external invocation can still be
unknown. Ordinary call paths follow `calls` edges, so `references` edges do not
establish execution or authentication. The evidence model and source-selection
contract apply to every supported frontend; automatic reference extraction is
currently bounded to the forms described below.

- [Lua](languages.md#lua) records `lua.dofile` candidates at direct
  literal loads. A source-root match leaves `working_directory`,
  `builtin_binding` and `runtime_activation` unresolved.
- Python decorator lookup follows imports, aliases, enclosing bindings and
  literal path constants. Unrelated key-based decorators and provable local
  identity decorators are excluded. Existing HTTP method conventions retain
  their heuristic tags for unknown arguments and conditional bindings, with
  the uncertainty recorded in evidence. Even a matching path is a heuristic:
  registrar semantics and runtime activation remain unknown. Binding analysis
  does not model arbitrary dynamic writes or monkeypatches from other files.
  Future imports and conditional bindings do not establish definite decorator
  provenance. Deferred scopes may use a sole unconditional enclosing binding.
  Celery detection uses the binding at each decorator. A local `shared_task`
  or a local object's `task` method can shadow a real registrar. Conditional
  replacements remain candidates in `entrypoint_candidates()`.
- ECMAScript file-route conventions start from a module-level export.
  Aliases use the exported name. Default and CommonJS exports retain their
  source occurrences. Indirect exports through wrappers record `export_value` uncertainty.
  Their descriptions identify the convention without assigning a framework.
- Python and PHP callable arguments and collection values retain references,
  including supported aliases, imports and statically qualified members.
  PHP `namespace\` prefixes resolve first-class function and method references
  in the current namespace.
  PHP partial application records `partial_application` references separately
  from the call edges made by explicit inline invocation or a pipe stage.
  Dynamic member dispatch stays unresolved. The framework rules below describe
  which registration arguments Trailmark recognizes in each language.
- Executable file bodies, including PHP `.phtml` templates, retain evidence of
  unknown invocation context, even when a startup rule applies. Their direct
  calls remain queryable. Anchored PHP includes can link to inspected
  executable bodies through normal call edges.
- Qualified symbol and file references in GraphQL values and selected
  JSON, YAML, XML and TOML values are matched against inspected declarations.
  Keys, comments and descriptions are excluded. Multiple exact qualified matches
  stay ambiguous; terminal names alone never bind a declaration.
  Relative `./` and `../` file references use their declaring file's directory;
  suffix-only file matches retain `target_selection` uncertainty. Schema or
  configuration references do not identify the runtime method a loader invokes.
  Invalid or unsupported file syntax and unreadable/oversized files are reported
  as unresolved scan evidence.

Unmatched qualified strings are retained, so ordinary metadata such as hostnames
can also appear among unresolved candidates. Review their consumer before
treating them as code references. Data files with matched references gain a
synthetic module node for provenance, which is included in graph node counts.

The data reader accepts UTF-8 files up to 8 MiB. Unsupported literal forms,
including custom XML entities and YAML block indentation indicators, are not
resolved. It never expands custom or external XML entities,
loads objects from YAML tags, or executes application code. Candidate strings may
be ordinary data; reviewing their consumer semantics is required.
XML numeric references accept leading zeroes but reject invalid code points
before converting oversized significant digits to integers.

### Native startup candidates

- The `c.constructor` and `cpp.constructor` rules record an explicit
  [GCC or Clang constructor attribute](https://clang.llvm.org/docs/AttributeReference.html#constructor-destructor)
  on a free function or an inline static member definition. For example,
  `__attribute__((constructor)) static void boot(void) {}` makes `boot`
  a candidate. The evidence points to `constructor`. Trailmark also accepts
  `[[gnu::constructor]]` before the declaration or after its name. A prior
  prototype requires a single matching `void` definition with no arguments
  in the same file and lexical scope. Macros, templates and cross-file
  redeclarations can hide a hook.
- In Objective-C and Objective-C++, `objc.load` points to the selector
  in an implemented [`+load` class method](https://developer.apple.com/documentation/objectivec/nsobject-swift.class/load%28%29).
  A category implementation retains its category name. Trailmark skips
  declarations, instance methods, `+initialize` and multiple implementations
  that share one graph node.

These native hooks leave `runtime_activation` unresolved. Markers in headers
or conditional branches also leave `build_configuration` unresolved. They
add no call edges or entrypoint tags. Check `entrypoint_evidence()` for hooks
already tagged by another rule, such as an exported symbol. Trailmark does
not determine link inclusion, target support for priorities or startup order.

## Detection layers

Detection runs four layers. When two layers tag the same function, the later
one wins.

1. **Program startup.** The fallback matches functions or methods named
   `main`, except declarations explicitly marked non-executable. Language
   rules below narrow or replace that convention. Startup functions default
   to `user_input`, `trusted_internal`, `low`.
2. **Language and framework markers.** Trailmark checks declarations, script
   bodies, and registrations. The table below describes what qualifies.
3. **Python package scripts.** Targets in `[project.scripts]` and
   `[project.gui-scripts]` in `pyproject.toml` receive `user_input`,
   `untrusted_external`, `medium`. A target must identify a Python module
   function. An ambiguous path suffix stays unresolved.
4. **Your overrides in `.trailmark/entrypoints.toml`.** These take precedence
   over every automatic rule.

## Framework coverage

The [entrypoint study](../tests/fixtures/entrypoints/README.md) lists the
projects and source conventions we checked. It reports declaration matches,
registration evidence and remaining gaps separately.

| Language | Detected |
| --- | --- |
| Python | Flask, FastAPI, aiohttp, Starlette, Django and Django REST Framework, Pyramid, gRPC servicers, Click, Typer, Celery, `lambda_handler(event, context)`, script guards and `__main__.py` |
| R | Plumber route comments, Shiny server functions and Rscript bodies |
| JavaScript | Module launch guards, Express, Fastify, Koa, Hono and Elysia HTTP registrations, Node.js HTTP and HTTPS listeners, Deno and Bun servers, Cloudflare Workers, Lambda exports, Next.js and SvelteKit file routes |
| TypeScript | JavaScript conventions plus typed Fastify and Hono receivers and NestJS HTTP, WebSocket and message decorators |
| PHP | Symfony Route attributes and annotations, Laravel routes, WordPress AJAX and admin-post hooks, PHP CLI scripts |
| Perl | Mojolicious routers, Mojolicious::Lite, Dancer and Dancer2 routes, Perl scripts |
| Ruby | Rails controller actions, Active Job and Sidekiq `perform`, Rack `call(env)`, Sinatra route blocks |
| Lua | Lua script chunks and selected LÖVE callbacks such as `love.run`, `love.update` and `love.draw` in `main.lua` |
| C | Free `main`, `wmain`, four-argument `WinMain` and `wWinMain`, explicit default visibility, `dllexport` and libuv stream callbacks |
| Bash | Named `main` and shell scripts with a matching shebang |
| C++ | C startup names at global scope, including four-parameter `WinMain` and `wWinMain` definitions with unnamed parameters, C export conventions, `extern "C"`, GNU visibility attributes, libuv stream callbacks and Qt user actions |
| C# | Top-level statements, static `Main` with a supported signature, ASP.NET Core controllers and Minimal APIs, Azure Functions |
| PowerShell | Case-insensitive `main`, parameterized or shebang-marked scripts, literal `Export-ModuleMember -Function` exports and implicit script module export candidates |
| Java | Java 25+ `main` signatures, Spring MVC, WebFlux and GraphQL, JAX-RS, messaging listeners, HTTP servlets and Android component methods |
| VB.NET | ASP.NET and Azure Functions attributes, explicit Module/Shared Main methods with a supported signature |
| Go | Package `main` startup, net/http, Gin, Echo, Chi, Fiber, Gorilla mux, unary gRPC methods and Cobra commands |
| Rust | File-level `main`, async main attributes, actix-web, Rocket, axum, warp and FFI exports |
| Solidity | Contract constructors, public and external functions, fallback and receive |
| Aiken | Validator `mint`, `spend`, `withdraw`, `publish`, `vote`, `propose` and explicit `else` handlers, including purpose functions in legacy anonymous validators |
| Cairo | StarkNet embedded ABI methods and `#[external]`, `#[view]`, `#[l1_handler]`, `#[constructor]` |
| Circom | Synthetic `main` for `component main`, tagged `user_input`, `untrusted_external`, `high` |
| Haskell | Top-level `main`, typed Servant servers and Yesod verb handlers such as `getUsersR` |
| Lean 4 | Public root `main` definitions and explicit `@[export symbol]` functions |
| Dafny | A unique executable method marked `{:main}`, or a unique `Main` when no method is marked |
| F* | Executable `main` implementations. Signatures, assumptions and proof declarations are excluded |
| Rocq/Coq | Specification declarations have no automatic runtime entrypoints |
| WhyML | Executable `main` program bindings. Ghost bindings and signatures are excluded |
| TLA+ | Specification operators have no automatic runtime entrypoints |
| Tamarin | Model rules and symbols have no automatic runtime entrypoints |
| ProVerif | Model processes and symbols have no automatic runtime entrypoints |
| Julia | Julia scripts, HTTP.jl server functions and listener `do` blocks |
| Erlang | Exact name/arity exports, with separate classifications for OTP gen_server messages and Cowboy requests |
| Miden Assembly | `begin` program blocks and `pub proc <name>` procedures |
| Swift | Explicit type `main` methods in `@main` types, SwiftUI app startup and URL callbacks, UIKit and AppKit delegates, and Vapor routes |
| Objective-C | UIKit, scene and AppKit delegate selectors, including URL, file and remote notification callbacks |
| Kotlin | Kotlin/JVM `main` launchers, Spring and JAX-RS annotations, Ktor route lambdas, messaging listeners and Android component methods |
| Dart | Top-level `main`, enabled `@pragma('vm:entry-point')` callbacks and Dart Frog `onRequest(RequestContext …)` under `routes/` |
| Move | Unrestricted `public` or `entry` functions. Package and friend access alone do not qualify |
| Tact | Contract `init`, `receive`, `external`, `bounced` and explicit getters |
| Func | `main` and `recv_internal` both receive internal messages at [method ID 0](https://docs.ton.org/languages/func/special-functions). Both receive the API tag. Other entrypoints include `recv_external`, `run_ticktock` and functions declared with `method_id` |
| Sway | Public functions, public impl methods and ABI methods |
| Zig | Public free `main` and explicit `export fn` declarations |
| Rego | Decisions named `allow`, `deny`, `violation` or `warn` without function parameters, plus Regal `report contains` rules in `regal.rules.*` packages |
| Proto | Service RPCs |
| Thrift | Service functions |
| GraphQL | Root operation fields |
| SQL | Stored functions and procedures, tagged `database`, `semi_trusted_external`, `medium` |

A field called `main` in a schema cannot become a CLI through the fallback.
Contract visibility and explicit handler roles also take precedence over that
name. SQL tags identify routine declarations. Trailmark does not evaluate
database grants, deployment settings or the identity of callers.

### Registrations and bindings

Trailmark records a registration separately from the handler declaration.
For example, two routes can share a handler.

```javascript
import express from "express";
const app = express();
function status(req, res) { res.send("ok"); }
app.get("/health", status);
app.get("/ready", status);
```

Here `status` has one entrypoint tag and two `express.route` observations.
Registration does not create a call edge to the handler. A recognized
registration can have an unresolved or ambiguous target. Check
`entrypoints --candidates` for those observations. Unsupported receiver
expressions can prevent detection entirely. These rules do not establish
whether a route is mounted or a server starts.

- **PostgreSQL.** A top-level [`CREATE TRIGGER`](https://www.postgresql.org/docs/current/sql-createtrigger.html)
  can add `postgresql.trigger` evidence to a stored function. Both
  `EXECUTE FUNCTION` and the older `EXECUTE PROCEDURE` spelling name a
  zero-argument function returning `trigger`. The registration records the
  trigger name, relation and argument count. Trigger arguments do not
  select an overload. A qualified name requires a matching written schema
  within the same source root. Unqualified names retain `search_path`
  uncertainty. Competing declarations can leave an ambiguous target.
  Trailmark records individual statements, including those inside a
  transaction. It does not apply migrations or infer whether they commit.
  If a quoted routine hides the next trigger declaration during parsing,
  Trailmark reparses the top-level trigger statement. It retains the original
  diagnostics and requires a complete, error-free trigger declaration.
  Dynamic SQL, event triggers and database-qualified targets are outside
  this rule. Stored routine tags stay the same.
- **[JavaScript and TypeScript](#javascript-and-typescript).** Trailmark
  traces receivers to package imports, literal CommonJS `require` calls,
  supported parameter types or runtime globals. It can bind a handler in
  another file through an explicit relative ES import.
- **Python.** Trailmark resolves named handlers for Django `path` and
  `re_path`, Starlette `Route` and `WebSocketRoute`, Flask `add_url_rule`,
  FastAPI `add_api_route` and aiohttp route helpers. An app or router can
  be a field assigned once in `__init__`. For routes, view bases and startup
  guards, an explicit import can include the package prefix of the selected
  root. For example, with a root ending in `site/api`, `site.api.views` can
  name `views.py` directly under that root. Competing matches stay unresolved.
  Trailmark recognizes Django REST Framework actions, including imported
  `@action` and standard methods on `ModelViewSet[Model]`. A parameterized
  [view base](entrypoint-patterns.md#django-rest-framework) must resolve to
  a supported import. Functions and methods decorated with `pyramid.view.view_config`
  must resolve to that import.
  When a [generated gRPC servicer](entrypoint-patterns.md#grpc-servicer)
  has a recognized registration table in the selected files, its RPC names
  determine which methods qualify. Without that table, look for an uppercase
  initial and two arguments after `self`, with `context`, `_context`, `unused_context`
  or `ctx` last.
- **PHP.** [Symfony route markers](entrypoint-patterns.md#symfony) use the class
  imports visible at the method, including aliases and grouped imports.
  Laravel facade calls can register a controller callback or closure.
  Trailmark resolves [literal controller actions](entrypoint-patterns.md#laravel)
  through nested `Route::group` namespaces. Bare `Route` also works in
  `routes/web.php` and `routes/api.php`. WordPress
  requires a literal hook name beginning with `wp_ajax_` or `admin_post_`.
  Callback arrays can use `__CLASS__` for the enclosing class.
- **Dart Frog.** A [route](https://dart-frog.dev/basics/routes/) under
  `routes/` needs a top-level `onRequest` whose first positional parameter
  has type `RequestContext` or `RequestContext?`. The generator reserves
  [`_middleware.dart`](https://dart-frog.dev/basics/middleware/) at every
  depth. Other underscore-prefixed filenames still qualify. A direct import
  of `package:dart_frog/dart_frog.dart` can use `show`, `hide` or a prefix
  such as `api` in `api.RequestContext`. Trailmark treats
  [`as _`](https://dart.dev/language/libraries) as a wildcard unless a
  leading language comment selects Dart 2.12 through 3.6. It checks local
  type names and accepts a bare `RequestContext` in snippets without imports.
  It does not read package language defaults, follow type aliases, re-exports
  or conditional imports, or verify the generated server and its arguments.
- **Ruby.** Sinatra requires a bare verb block with a literal slash path
  after `require 'sinatra'` or in a direct subclass of `Sinatra::Base` or
  `Sinatra::Application`. After `register Sinatra::Namespace`, a subclass
  can wrap routes in one literal `namespace` block. Rails controller,
  Rack and Sidekiq callbacks must be public instance methods.
  [Rails Active Job](entrypoint-patterns.md#rails-active-job) can also
  invoke protected or private `perform` methods on job instances.
- **Go.** Trailmark checks router imports, constructors, typed parameters,
  fields and embedded routers. An exported function in another inspected
  package can bind when the import matches its path under the same
  [Go module](entrypoint-patterns.md#gin-chi-echo-fiber-and-gorilla-mux).
  Direct inline callbacks bind by source position. HTTP registration
  evidence keeps the written site, including grouping parentheses and
  [stable local aliases](entrypoint-patterns.md#gin-chi-echo-fiber-and-gorilla-mux).
  HTTP registrations use `go.route` evidence. Cobra uses `cobra.command`
  for the `Run` and `RunE` fields of a `cobra.Command` literal, including callbacks returned by
  [simple factories](entrypoint-patterns.md#cobra-commands). Unary gRPC
  methods require an embedded server stub in the same file and a matching
  [method signature](entrypoint-patterns.md#grpc-server).
- **Rust.** Trailmark follows imported or qualified axum verbs in
  `.route(path, get(f).post(g))` and recognizes `.fallback(f)` on an axum
  router. It also matches actix-web builders such as `web::get().to(f)`
  and warp path, verb or filesystem filters ending in `map`, `then` or
  `and_then`.
  The evidence rules are `axum.route`, `actix-web.route` and `warp.route`.
  Named handlers can resolve locally or through `crate`, `self` or `super`
  paths into inspected modules. Inline modules and path overrides block
  conventional file lookup. Direct closures bind by source position.
  For these three frameworks, grouping parentheses preserve registration.
  An immutable local alias can bind to the named handler at its initializer.
- **C and C++.** The `libuv.stream` rule checks the third argument of
  `uv_read_start` and `uv_listen` against same-file callback signatures.
  In C++, `qt.connect` matches selected Qt input signals with `this` as
  the context. A lambda binds by position.
  Parentheses can group the registrar, signal, context or callback.
  For a member pointer, write `(&Window::submit)`. C++ rejects
  `&(Window::submit)` for a nonstatic member function.
  A member pointer must identify
  a unique method of the enclosing class in the same directory.
- **C# and VB.NET.** ASP.NET and Azure method attributes support groups,
  qualified names, local namespace and type aliases, and the `Attribute`
  suffix. ASP.NET also checks `NonAction`. The HTTP attribute rule checks
  the method and its enclosing class. `NonController` excludes the class.
  See [controller eligibility](entrypoint-patterns.md#aspnet-core-controllers)
  for visibility and generic declarations. In C#, a concrete controller
  can expose a public HTTP action declared on an inspected base class.
  C# can also recognize a conventional
  [MVC action](entrypoint-patterns.md#aspnet-core-controllers) without
  inferring a route. Minimal API detection follows local builders, route
  groups, `WebApplication` fields and typed endpoint parameters
  for positional `MapGet`, `MapPost`, `MapPut`, `MapDelete`, `MapPatch` and
  `MapMethods` calls. Same-file method groups, local functions and lambdas
  can bind. Ambiguous overloads remain candidates under `aspnet.route`.
- **Java and Kotlin.** Explicit imports and Kotlin aliases disambiguate
  annotations, including Retrofit clients. Bare annotations can still
  match by convention. Java [servlet callbacks](entrypoint-patterns.md#servlets)
  include the public `service` overload and Jakarta Servlet 6.1 `doPatch`.
  Spring GraphQL recognizes `@QueryMapping`,
  `@MutationMapping` and `@SubscriptionMapping`. Kafka, RabbitMQ, JMS and
  SQS listeners receive `third_party`, `semi_trusted_external`, `medium`.
  A `@RabbitHandler` method needs `@RabbitListener` on its declaring class.
  [Android callbacks](entrypoint-patterns.md#android-component-callbacks)
  use the direct component base and parameter types. A class name ending
  in `Activity` can still match by convention when the base is unknown.
  Trailmark does not check the manifest. Ktor requires a routing import
  and a trailing verb lambda inside `routing` or a `Route` or `Routing`
  extension. Nested `route` and imported Ktor `authenticate` blocks qualify.
  Trailmark also checks the signatures of [imported route builders](entrypoint-patterns.md#ktor-server-routes).
  The `ktor.route` evidence records the verb and its call site. Explicit
  client receivers and unknown builders fall outside this rule.
- **R.** Plumber route annotations can span blank lines and comments
  starting in column one. An indented comment or an intervening expression
  breaks the association with the next file-level function.
  Shiny accepts inline servers or functions bound earlier in the same body
  for `shinyApp`, `shinyServer` and `runGadget`. Use `shiny::`, `library`,
  `require` or an attached roxygen import. A supplied `shinyApp` keeps its
  own server even when `runGadget` also receives a `server` argument.
  See [R registration examples](entrypoint-patterns.md#plumber-routes).
- **Perl.** Dancer, Dancer2 and Mojolicious::Lite routes accept anonymous
  subs or [qualified references](entrypoint-patterns.md#perl) to functions
  in a uniquely identified package. The route DSL must be imported, but
  the referenced function need only be loaded.
  Dancer2 also supports `require_login` from `Dancer2::Plugin::Auth::Extensible`.
  A Mojolicious application can register an inline callback on
  `$self->routes` or a local router assigned directly from it. A literal
  [controller action](entrypoint-patterns.md#mojolicious-routers) such as
  `->to('home#index')` needs a unique controller in the same package tree.
- **Swift.** With `import SwiftUI`, `swiftui.open_url` binds an
  `.onOpenURL` callback in the body of a view, scene, app or view modifier.
  Use a trailing closure or pass a closure or a unique same-type method
  taking a URL to `perform:`. Grouping parentheses preserve the callback.
  Trailmark skips a direct call on a newly constructed local type that defines
  its own `onOpenURL` in the same file and declares no SwiftUI conformance.
  With `import Vapor`,
  `vapor.route` checks typed router parameters and direct immutable
  `.grouped` bindings. It accepts `RoutesBuilder` directly, with `any`
  or `some`, or as a generic constraint. Routes can use a trailing closure
  or a `handler:` reference. The HTTP helpers `get`, `post`, `put`,
  `patch`, `delete` and `on` also accept a final `use:` closure or reference,
  as in `routes.get(use: index)`. The `on` helper needs an HTTP method first.
  Both labels require a unique same-type method taking one `Request` for
  a named callback. For `webSocket`, `onUpgrade:` accepts a closure or a
  unique same-type method taking `Request` then `WebSocket` and returning
  `Void`. The registration cannot establish that an upgrade occurred.
  Parentheses can group a callback. A local binding can hide `index` while
  `self.index` still names the method. Each registration keeps its own source
  location.
- **Julia.** Script and module functions named `main` qualify for startup.
  A local function inside another function does not. For HTTP.jl,
  import the module or the server function before the registration.
  Module-level calls to `HTTP.serve`, `HTTP.serve!`, `HTTP.listen` or `HTTP.listen!`
  can name a unique preceding local function. All four calls also accept
  `do` blocks, including in a function body. Explicit imports such as
  `import HTTP as H` and `import HTTP: listen! as start` work in the declaring
  module. A local parameter or binding can hide the imported name.
  The handler must accept one positional request or stream without mandatory
  keywords. Trailmark checks the source signature. Runtime type dispatch,
  imported handlers and overload selection remain unresolved.
- **Erlang.** The declaring module's behaviour and export arity distinguish
  OTP `handle_call/3`, `handle_cast/2` and `handle_info/2` from ordinary
  exports. Cowboy recognizes `init/2` and WebSocket `websocket_handle/2`.
  A quoted behaviour such as `-behaviour('gen_server').` and a quoted
  export such as `-export(['handle_cast'/2]).` match their bare spellings.
  A literal, unconditional `-compile(export_all).` also exports the
  unguarded functions defined in the same module.
- **Haskell.** Servant uses the imported name of `Server` or `ServerT`
  in result position, including qualified aliases. Yesod can match the
  handlers listed in a [flat inline route table](entrypoint-patterns.md#yesod).
  Otherwise it accepts a conventional verb name with a Yesod import.
  A `Handler.*` module using the project prelude `Import` must also
  declare a `Handler` result.

### Go and Erlang initialization

`entrypoint_evidence()` retains initialization hooks without adding
attack-surface tags or caller edges. A hook appears in
`entrypoint_candidates()` unless another rule already reports its target.

- `go.init` identifies each package-level `init` declaration with a body,
  no type parameters, no arguments and no results. This includes library
  packages, repeated declarations in one file and separate files. Receiver
  methods named `init` do not qualify. Check build selection and
  [package initialization](https://go.dev/ref/spec#Package_initialization)
  before relying on execution or ordering.
- `erlang.on_load` points from a literal `-on_load(Name/0).` directive to
  the zero-argument function in the same module, even without an export.
  A literal `{Name,0}` pair also qualifies. If the local target is missing,
  the evidence keeps the directive and leaves the target unresolved.
  Macros and multiple directives are outside this rule. Check conditional
  compilation and [module loading](https://www.erlang.org/doc/system/code_loading.html#running-a-function-when-a-module-is-loaded)
  before assuming activation.

### Script lifecycle hooks

Lifecycle evidence adds no entrypoint tags or call edges. Use
`entrypoint_candidates()` to review untagged callbacks and
`entrypoint_evidence()` to include callbacks that other rules already tag.
The source span covers the registration or block. A resolved binding
identifies a declaration in the graph. Execution still depends on the runtime.

- `php.register_shutdown_function` checks the global registrar, including
  imported aliases and namespace fallback. It binds the first callback
  argument to a function, closure or public static method. First-class and
  partial expressions that acquire the registrar do not register a callback.
- `bash.trap_exit` follows the last direct, foreground `EXIT` or `0` trap
  with a single literal command name. A reset clears it. A unique local
  function can bind even when defined later. Expansions, sourced scripts
  and aliases can prevent a match. A later trap can replace the handler.
- `ruby.at_exit` recognizes a top-level block on `at_exit` or `Kernel.at_exit`.
  It records direct calls to unique local methods in the block. The file
  module owns the registration. Receiver dispatch remains uncertain.
- `perl.BEGIN` records a top-level `sub BEGIN` or direct calls in a `BEGIN`
  block to local subroutines already compiled at that point. Ruby and Perl
  blocks without a bound target retain their source sites.
- `r.onLoad` resolves the binding to a direct, two-parameter `.onLoad`
  declaration in its source file. The candidate retains unresolved
  `package_context` and `namespace_loading`. Sourcing a file alone does not
  establish that R loads it as part of a package namespace.

### LÖVE callbacks

In `main.lua`, Trailmark matches direct function declarations and assignments
on the LÖVE table. A local capture such as `local game = love` or
`local love = require("love")` keeps the table identity. A fresh table named
`love` does not qualify. If a field is redefined, the last unconditional
definition owns the tag. The earlier body keeps its own calls.

```lua
local game = love
function game.draw() render() end
local love = {}
function love.draw() preview() end
```

Here only `game.draw` receives a LÖVE tag. A conditional replacement,
a dynamic field write or a later assignment of `nil` can remove a match.
Trailmark skips nested function bodies and files with syntax errors for this
rule. It does not execute the game, follow metatables or infer assignments
made by other modules. A custom run loop may never invoke a registered name.

The recognized names come from the [LÖVE 11.5 event handlers and default loop](https://github.com/love2d/love/blob/11.5/src/modules/love/callbacks.lua).

- The loop uses `run`, `load`, `update`, `draw` and `quit`.
- Window and system handlers include `resize`, `focus`, `visible`, `displayrotated`,
  `filedropped`, `directorydropped`, `lowmemory` and `threaderror`.
- Keyboard and text handlers include `keypressed`, `keyreleased`, `textinput` and `textedited`.
- Pointer handlers include `mousepressed`, `mousereleased`, `mousemoved`, `mousefocus`,
  `wheelmoved`, `touchpressed`, `touchreleased` and `touchmoved`.
- Controller handlers include `gamepadpressed`, `gamepadreleased`, `gamepadaxis`,
  `joystickpressed`, `joystickreleased`, `joystickaxis`, `joystickhat`,
  `joystickadded` and `joystickremoved`.

### Startup and callback limits

Dart requires a top-level [`main` function](https://dart.dev/language/functions#the-main-function).
Trailmark checks that the [first positional parameter](https://dart.dev/tools/diagnostics/main_first_positional_parameter_type)
can receive a `List<String>`, even when that parameter is optional.
Recognized forms include untyped arguments, `Object`, `Iterable<String>`
and simple file-local aliases. A launcher can have
[at most two required positional parameters](https://dart.dev/tools/diagnostics/main_has_too_many_required_positional_parameters)
and [no required named parameters](https://dart.dev/tools/diagnostics/main_has_required_named_parameters).
An explicit native callback marker remains independent. Imported aliases,
generic instantiation and the runtime value of a second argument need
separate verification.

A matching interpreter shebang marks the outer script body in Bash, Julia,
Lua, Perl, PHP, PowerShell and R. Direct interpreter paths, `env` and `env -S`
are recognized. A PowerShell `.ps1` with script parameters also qualifies.
Other executable bodies remain candidates unless another rule applies.

Julia retains the `main_name` heuristic for script and module methods,
including older scripts that call `exit(main(ARGS))` explicitly.
[Julia 1.11 introduced a launcher opt-in](https://docs.julialang.org/en/v1/manual/command-line-interface/#The-Main.main-entry-point).
For a unique method, `julia.main` records the first unshadowed `@main`
marker on its declaration or a subsequent standalone marker. The marker
does not add a call from the script. The launcher version, availability
of the binding in `Main`, dispatch on `ARGS` and runtime activation remain
unresolved. Trailmark keeps overloaded methods separate.

Python recognizes direct calls to uniquely resolved functions in a module-level
`if __name__ == "__main__"` guard, including calls wrapped by `sys.exit`,
`SystemExit` or `asyncio.run`. Existing `main` and framework tags take precedence.

JavaScript and TypeScript recognize direct calls in a module-level
`if (import.meta.main)` guard, including `await run()`. The
`ecmascript.main_guard` evidence links each call site to its function.
Trailmark accepts a function declaration, an earlier callable `const`
or a direct relative import of either. It skips nested conditions,
callbacks, generators and reassigned names. Existing `main` and framework
tags keep their priority.

[Node.js](https://nodejs.org/api/esm.html#importmetamain) added the flag
in 22.18 and 24.2. [Bun](https://bun.com/docs/runtime/module-resolution)
and [Deno](https://docs.deno.com/api/web/~/ImportMeta.main) also expose it.
The rule includes JSX and TSX for hosts that can load them, and skips
`.cjs`. Trailmark leaves `module_loader`, `launcher_version` and
`runtime_activation` unresolved. It does not infer a module system from
`package.json` or choose a runtime.

When [Python launches a package](https://docs.python.org/3/library/__main__.html#main-py-in-python-packages)
with `python -m pkg`, it can run `pkg/__main__.py` without a guard. Trailmark
uses the same startup heuristic for direct call statements at the top level
of a file named `__main__.py`, including a directory launcher. The evidence
rule `python.main_module` identifies the call site and target. A call under
a recognized guard keeps `python.main_guard`. Calls inside assignments,
other conditions and nested definitions do not qualify through the filename.
Module selection and runtime activation remain unknown.

C# [top-level statements](https://learn.microsoft.com/en-us/dotnet/csharp/fundamentals/program-structure/top-level-statements)
take precedence over static `Main`. For example, `Program.cs` gets a
`Program:<top-level>` entrypoint. An explicit `Main` stays in the graph.
Trailmark groups files under the nearest single `.csproj` within a selected
root. Loose files share a program within one directory. If several projects
share that directory, precedence applies only within the same file.
The `csharp.top_level` evidence leaves `project_membership` unresolved.
Trailmark does not evaluate MSBuild item lists, build symbols or startup
overrides. Without top-level code, C# checks static `Main` with no arguments
or one string array and a return type of `void`, `int`, `Task` or `Task<int>`.

For C# 9+, `csharp.module_initializer` records the
[module initializer attribute](https://learn.microsoft.com/en-us/dotnet/api/system.runtime.compilerservices.moduleinitializerattribute)
at the written attribute site. It adds no attack-surface tag or caller edge.
The target must be an ordinary, nonvirtual `static void` method with a
body and no parameters. The method and its enclosing types must be
nongeneric and accessible from the module. A bodyless partial declaration
does not identify a separate implementation.

The detector accepts `System.Runtime.CompilerServices.ModuleInitializerAttribute`
with the optional `Attribute` suffix, including `global::` qualification.
It checks visible namespace imports, explicit aliases and competing
source types for short names, including inherited types on inspected base
edges. Global imports use the same project groups as C# startup detection.
Generated imports, assembly references and build symbols remain unverified.
The evidence leaves `attribute_binding` and `conditional_compilation`
unresolved. A matching method may be omitted from a build or suppressed
by `Conditional`.

See [VB.NET](languages.md#vbnet) for the corresponding VB rules.

Kotlin follows the [Kotlin/JVM runner](https://github.com/JetBrains/kotlin/blob/v2.5.0/compiler/cli/cli-runner/src/org/jetbrains/kotlin/runner/runners.kt#L46-L65).
In a `.kt` file, a [top-level `main`](https://kotlinlang.org/docs/basic-syntax.html#program-entry-point)
can take no arguments or one string array. The array form takes precedence
in the same file. Trailmark recognizes `vararg` strings, array receivers,
simple file aliases and compiler bridges for eligible `suspend` functions.
An object or companion method needs [`@JvmStatic`](https://kotlinlang.org/docs/java-to-kotlin-interop.html#static-methods)
and a string array signature. A local function, ordinary instance method
or `.kts` declaration alone does not qualify. A Java launcher can select
other methods under its own rules. Verify inferred expression results,
cross-file type aliases, generated bytecode and launch targets separately.

Java follows the [Java 25 launcher rules](https://docs.oracle.com/javase/specs/jls/se25/html/jls-12.html#jls-12.1.4).
A non-private `void main` can be static or an instance method. A single
`String[]` or `String...` parameter takes precedence over a no-argument
method on the same launch type. An inherited method keeps its declaring
node. Instance startup requires a usable zero-argument constructor.
Trailmark checks inspected declarations, including local types that shadow
`java.lang.String`. The `java.main` evidence leaves `classpath` unresolved.
Instance methods also require `instance_construction`, and native methods
depend on a `native_implementation`. Forms beyond the public static array
signature depend on `launcher_version`. Older launchers
without preview features require that classic signature. Trailmark does
not model all generic substitutions or classes outside the inspected sources.

Swift startup follows the [`@main` type](https://github.com/swiftlang/swift-evolution/blob/main/proposals/0281-main-attribute.md).
When a source directory has one top-level `@main` type with a zero-argument
type method `main`, only that method keeps the Swift `main_name` fallback.
Trailmark checks methods on the type and linked extensions in that directory.
A method declared directly on the type also receives the Swift app tag.
Without a selected startup, the name alone can still produce a low-value
CLI tag, even in a library that would fail to link as an executable.
Separate directories keep their own candidates. Directory boundaries
approximate build targets.

SwiftUI can supply a [default main method](https://developer.apple.com/documentation/swiftui/app).
For a top-level `@main` type that directly lists `App` or `SwiftUI.App`,
`swiftui.app` records the attribute on the type as a startup candidate.
Trailmark requires `import SwiftUI` or `import protocol SwiftUI.App` in that
file. An explicit zero-argument type method `main` takes precedence. The
graph adds no method or call for an implementation supplied by SwiftUI.
Selecting this default also removes unrelated Swift CLI fallbacks in the
same directory.

A visible type or alias named `App` in the same source directory blocks
the bare spelling. Qualify the protocol as `SwiftUI.App` to distinguish it.
This heuristic does not resolve build targets, indirect conformances or
runtime activation. Use an override for those cases. Delegate detection
checks Swift argument labels and the first parameter type or an Objective-C
selector. It does not prove protocol conformance.

Apple delegate callbacks require instance methods. Objective-C class
methods and Swift `static`, `class` and `@nonobjc` methods do not qualify.
Swift `@objc` and `@MainActor` can appear on a matching instance method.
Swift accepts the first parameter types `Foundation.Notification`,
`AppKit.NSApplication`, `UIKit.UIApplication` and `UIKit.UIScene` with or
without the module name. Both languages recognize UIKit callbacks for
launch preparation and completion, background fetch, remote notification
registration or failure, and scene configuration.

See [entrypoint patterns](entrypoint-patterns.md) for example syntax and
proposed extensions. Use the override file for project-specific conventions.

### Dafny startup

Trailmark follows the [Dafny selection order](https://dafny.org/latest/DafnyRef/DafnyRef#sec-compilation)
within each inspected program. Trailmark groups files in an `include` cycle
before identifying roots. Each root forms a program with all inspected files
it includes directly or indirectly. Importing a module does not include a
file with the same name. Unresolved includes leave visible startup methods
eligible. A file outside the selection may change which method the compiler
chooses.

A marked method takes precedence over `Main`.
The [Dafny 4.11 compiler](https://github.com/dafny-lang/dafny/blob/v4.11.0/Source/DafnyCore/Backends/SinglePassCodeGenerator/SinglePassCodeGenerator.cs#L1772)
checks for the attribute's presence, so `{:main false}` also marks a method.
Abstract modules are skipped. Competing methods at the winning priority or
an invalid chosen method leave the program without a startup tag.

The check excludes ghost methods, generic methods, non-ghost outputs and
incompatible built-in argument types. It allows one `seq<string>` input
and ignores ghost formals. For unmarked methods it also excludes `requires`
and `modifies`. Instance methods in classes with constructors are ineligible.
Named input types can be aliases. Resolving them, checking type initialization,
grouping unrelated files named on a command line and applying compiler
overrides still require the build configuration or compiler.

### JavaScript and TypeScript

Route registrations can bind inline callbacks, local named functions and
`const` aliases. Trailmark can also identify a callback returned directly
by a local synchronous factory. The return must be an inline function or
arrow with no alternate return path. The callback receives the tag.

Grouping a known registration method preserves its receiver. For example,
`(app.get)('/ok', serve)` selects the same handler as `app.get('/ok', serve)`.
The evidence spans the full call, including the parentheses. A TypeScript
assertion on the method, such as `app.get!`, also preserves that binding.
Computed keys and conditional method selection stay unresolved.

For a relative ES import such as `import { status } from "./checks.js"`,
the exact inspected file takes precedence. If the `.js` file is absent from
the selection, a TypeScript importer can match a single inspected `.ts` or `.tsx`
file with the same stem. The file must directly export the handler as a
function or callable `const`. Type-only imports, re-exported handlers,
wrapped imports, dynamic member dispatch and imported router instances
remain unresolved.

- **Routers.** Express supports verb calls, `.route(path).get(handler)`
  chains and `.use` middleware. Express factories and routers may use `let`
  if initialized before use and never reassigned. Koa supports
  `.use`, `@koa/router` and `koa-router`. Hono and `OpenAPIHono` support verbs
  and middleware. For [OpenAPIHono](entrypoint-patterns.md#hono), the second
  argument to `app.openapi` supplies the request handler. See
  [TypeScript](languages.md#typescript) for parameter types and
  [Elysia](#elysia) for builder chains.
- **[Fastify](entrypoint-patterns.md#fastify).** Trailmark recognizes
  shorthand methods, `.route({method, url, handler})` and the first parameter
  of an inline `.register` callback. A named import of a `const` options
  object with an inline handler can pass through one named re-export.
  The same TypeScript path rule applies to these imports.
- **[Custom routers](entrypoint-patterns.md#custom-routers).** Trailmark
  recognizes the `new Router(RouteType.Api)` convention on a default-exported
  router. A setup function that receives both the router and a collection
  of controllers through injected arguments can produce candidate evidence
  when a wrapper obscures the handler.
- **Servers.** Node.js `http.createServer` and `https.createServer` take
  a listener alone or after options. Both bare and `node:` imports work.
  A `let` or `var` module binding must precede use and remain unmodified.
  `Deno.serve` and `Bun.serve({fetch})` require unshadowed globals. Legacy
  Deno standard library `serve` imports take the handler first.
- **Exports.** Lambda uses direct exports named `handler` or `lambdaHandler`.
  Cloudflare Workers require a default-exported object and either a
  recognizable handler signature or an `ExportedHandler` type. See the
  [Worker rules](entrypoint-patterns.md#cloudflare-workers) for details.
  HTTP method exports in `route.*`, `+server.js` and `+server.ts` identify
  file routes. In `route.*`, a known local factory return takes precedence
  over the arguments. For an unknown wrapper, `export const GET = wrap(localHandler)`
  requires a function declaration or a callable `const` as the sole named
  argument. A single options object can supply an explicit inline `handler`
  field instead. Both forms retain `export_value` uncertainty because the
  wrapper may return a different function.
- **NestJS.** HTTP decorators, `@Sse` and `@SubscribeMessage` mark API
  methods. `@MessagePattern` and `@EventPattern` mark `third_party` handlers.
  [Decorator imports](entrypoint-patterns.md#nestjs) select the handler kind
  by export name. Unbound bare names still match by convention.

### Elysia

JavaScript/TypeScript HTTP handlers registered with `get`, `post`, `put`,
`patch`, `delete`, `head`, `options`, `all`, or `route(method, path, handler)`
are tagged `api`, `untrusted_external`, `high`. The receiver must trace to an
ES import from `elysia`. Trailmark accepts default imports, named `Elysia`
imports with optional aliases and namespace members `Elysia` or `default`.
It follows local `const` aliases and chains through known Elysia builder
methods. Type-only imports and shadowed names cannot identify a constructor.

```typescript
import { Elysia } from 'elysia';
function status() { return 'ok'; }
new Elysia().get('/status', status).post('/echo', ({ body }) => body);
```

Inside `group(prefix, run)`, `group(prefix, options, run)` and
`guard(options, run)`, Trailmark follows the child router passed to `run`.
Use a synchronous inline arrow or function expression with a plain,
untyped first parameter. Options must be an object literal or a local
`const` alias to one. For example, `app.group('/v1', child =>
child.get('/status', status))` registers `status` at the local path
`/status`. Neither the group callback nor a guard hook becomes a handler.

Each registration produces `elysia.route` evidence with its source location,
HTTP method and local path expression. Repeated registrations of one handler
retain separate evidence. Trailmark records literal paths without expanding
prefixes and marks dynamic paths and methods as uncertain. Static responses
have no handler node. Registration does not create a call edge to the handler.

The [relative import and local factory rules](#javascript-and-typescript)
apply to Elysia handlers. Trailmark does not follow router values between
files or resolve member dispatch, mutable bindings, CommonJS constructors,
computed method names, named group or guard callback references, spread
arguments to these builders, or WebSocket and lifecycle callbacks.
A recognized registration with an unresolved handler
remains a candidate. Trailmark skips unrecognized receivers.

Detection does not establish mounting, listening, middleware, authentication
or runtime activation. A write anywhere in the file blocks resolution of
that name. Trailmark does not model arbitrary property mutation or
monkeypatching. Alias and builder traversal stops at 64 resolution steps.
Use `.trailmark/entrypoints.toml` for handlers outside these bounds.

### PowerShell script modules

`powershell.implicit_export` records direct functions and
filters in a `.psm1` module that relies on default exports. It adds no
entrypoint tag. Top-level `script:`, `local:` and `private:` declarations can
belong to the module. A `global:` declaration belongs to the global scope.
The candidate identifies the declaration and leaves `manifest_exports`,
`import_selection` and `runtime_activation` unresolved. For example, importing
a manifest with `FunctionsToExport = @()` can hide every function visible
when importing the script module directly.

An empty `Export-ModuleMember` disables default exports. Dynamic setup,
conditional exports and wildcards can prevent a match. A direct
`Export-ModuleMember -Function` with literal names still tags the selected
functions. Each name must exist at that site. A later declaration of the
same kind updates the exported body. Switching between function and filter
creates a separate command and preserves the earlier explicit export.

### Solidity

Solidity detection uses parser metadata instead of matching signatures:

- Interfaces are excluded. A contract constructor is a deployment entrypoint.
- `public` and `external` functions are entrypoints, including `view` and
  `pure` functions and bodyless functions declared in abstract contracts.
  `attack_surface()` returns their `solidity_visibility` and
  `solidity_mutability` attributes, so you can separate read-only exposure.
- `fallback` and `receive` are entrypoints regardless of visibility.
- When a derived contract overrides a function, the base implementation stays
  an entrypoint and gains a `solidity_overridden_by` attribute rather than being
  removed. Filter on it to hide overridden bases.

`attack_surface()` includes any parser attributes attached to an entrypoint's
node, not just Solidity's.

For `contract C { uint public counter; }`, `entrypoint_candidates("C.counter")`
returns `solidity.getter` evidence on the existing state variable. The
[compiler generates the getter](https://docs.soliditylang.org/en/v0.9.0/contracts.html#getter-functions).
Trailmark records the `public` token and leaves `getter_abi` and
`runtime_activation` unresolved. It adds no method, call, storage access
or entrypoint tag. Public constants, immutables and transient variables
have no [persistent storage node](languages.md#solidity-persistent-state).
Use `entrypoint_candidates()` without a name to find their unresolved
records. Each includes the qualified symbol and the declaring contract
or library in `source_id`.

The rule checks types declared in the same file. It follows array elements
and mapping values. A struct getter omits array and mapping fields and
needs at least one returnable member. A nested struct returned as a tuple
must be acyclic and contain no mappings. Imported types, inherited type
lookup and full ABI construction remain outside this check.
[Solidity 0.8](https://docs.soliditylang.org/en/v0.8.30/layout-of-source-files.html#abi-coder-pragma)
defaults to ABI coder v2. Trailmark skips tuple returns with an explicit
v1 pragma or a pre-0.8 version reference without an explicit v2 choice.
Legacy settings leave `compiler_version` unresolved.
[Solidity 0.9](https://docs.soliditylang.org/en/v0.9.0/090-breaking-changes.html)
removed ABI coder v1 and the experimental v2 pragma.

### Sui Move

The `sui.init` rule records a candidate at a private module initializer
such as `fun init(ctx: &mut TxContext) {}`. Sui can invoke it during
[initial package publication](https://move-book.com/programmability/module-initializer/).
Package upgrades do not trigger it. The source function gains no entrypoint
tag or synthetic caller. Existing Move `public` and `entry` tags are unchanged.

The initializer needs a unique body, no type parameters or return values,
and a final mutable or immutable reference to `sui::tx_context::TxContext`.
Trailmark checks explicit imports and aliases, the framework address `0x2`
and the implicit imports in Sui Move 2024. A local type can shadow the
implicit name. An optional first parameter must be the module's own
[one-time witness](https://move-book.com/programmability/one-time-witness/)
passed by value. Test-only declarations, macros and native signatures are
excluded. The evidence leaves `move_dialect`, `module_publication` and
`runtime_activation` unresolved. Trailmark does not evaluate package
manifests, named addresses, bytecode verification or deployment history.

## `.trailmark/entrypoints.toml`

Use this file for anything the heuristics miss or misclassify. Each
`[[entrypoint]]` table either names one node or describes a rule that matches
many functions.

```toml
# One node, by node ID (or "module.path:function" for Python)
[[entrypoint]]
node = "my_module:handle_request"
kind = "api"
trust = "untrusted_external"
asset_value = "high"
description = "HTTP POST /auth"

# Every function in PHP files under public_html/
[[entrypoint]]
file_glob = "public_html/**/*.php"
kind = "user_input"
trust = "untrusted_external"
asset_value = "high"
description = "Web-exposed PHP script"

# Every function with a parameter of this declared type
[[entrypoint]]
param_type = "ServerRequestInterface"
kind = "api"
description = "PSR-7 HTTP handler"

# Every function whose name matches a regular expression
[[entrypoint]]
name_regex = "^handle_"
kind = "api"

# Conditions in one table are combined with AND
[[entrypoint]]
file_glob = "public/*.py"
name_regex = "^handle_"
kind = "api"
```

| Key | Meaning | Default |
| --- | --- | --- |
| `node` | A node ID. For Python files, a `module.path:function` reference as in `[project.scripts]` also works | |
| `file_glob` | Glob over source paths; `**` matches any number of directories, `*` and `?` stay within one | |
| `param_type` | Exact name of a declared parameter type | |
| `name_regex` | Python regular expression searched in the function name | |
| `kind` | Entrypoint kind | `user_input` |
| `trust` | Trust level | `untrusted_external` |
| `asset_value` | Asset value | `medium` |
| `description` | Free text shown in reports | none |

Rules (`file_glob`, `param_type`, `name_regex`) match only functions, methods,
and SQL procedures. File globs match slash-bounded suffixes of paths relative
to the configuration root, so `handlers/*.py` and `*.py` both match
`src/handlers/api.py`. Directory names above the configuration root never
affect a match. When two entries tag the same node, the later entry
wins, so put broad rules first and specific corrections after them.

**Where the file is read from.** Trailmark walks up from the analyzed directory
and uses the first directory that contains either `pyproject.toml` or
`.trailmark/entrypoints.toml` as the configuration root. In a repository with
several `pyproject.toml` files, put the override file next to the one closest to
the directory you analyze.

**Invalid entries are skipped.** Malformed TOML, unknown `kind`, `trust`, or
`asset_value` values, and invalid regular expressions cause the entry (or, for
malformed TOML, the whole file) to be skipped silently. A field with the wrong
TOML type also skips the whole entry, so an invalid condition cannot broaden a
rule. Explicit `node` references that match nothing are skipped with a warning.
Run `trailmark entrypoints` after editing the file to confirm the result.

An explicit override `node` key that matches no declaration emits a warning.
Rebuild overrides after parser identity changes; see [skills compatibility](skills-compatibility.md).
