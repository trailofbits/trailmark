"""NestJS markers use declaration-time value bindings on the decorated method."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_HTTP = "NestJS controller method"
_SOCKET = "NestJS WebSocket handler"
_MESSAGE = "NestJS microservice message handler"


def _engine(root: Path, source: str, suffix: str = "ts") -> QueryEngine:
    (root / f"app.{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(root), language="auto")
    assert engine.parse_diagnostics() == []
    return engine


def _surface(engine: QueryEngine) -> dict[str, str]:
    return {item["node_id"]: item["description"] for item in engine.attack_surface()}


@pytest.mark.parametrize("suffix", ["js", "jsx", "mjs", "ts", "tsx"])
@pytest.mark.parametrize("method", ["read", "write"])
def test_nest_alias_follows_the_decorated_method(tmp_path: Path, suffix: str, method: str) -> None:
    src = "import { Get as Read } from '@nestjs/common';\nclass Users {\n"
    for name in ("read", "write"):
        if method == name:
            src += "  @Read('ok')\n"
        # The method parameter does not shadow the decorator's import.
        src += f"  {name}(Read) {{}}\n"
    engine = _engine(tmp_path, src + "}\n", suffix)
    node = f"app:Users.{method}"
    assert _surface(engine) == {node: _HTTP}
    for name in ("read", "write"):
        assert engine._store.find_node_id(f"app:Users.{name}") == f"app:Users.{name}"
    [evidence] = engine.entrypoint_evidence(node)
    assert (evidence["rule"], evidence["binding"], evidence["reported"]) == (
        "source_pattern",
        "resolved",
        True,
    )
    assert evidence["unresolved"] == ["runtime_activation"]
    line = 4 if method == "read" else 5
    assert evidence["location"] == {
        "file_path": str(tmp_path / f"app.{suffix}"),
        "start_line": line if suffix in {"ts", "tsx"} else line - 1,
        "start_col": 2,
        "end_line": line,
        "end_col": len(f"  {method}(Read) {{}}"),
    }


@pytest.mark.parametrize(
    ("package", "export", "description"),
    [
        *(
            ("common", name, _HTTP)
            for name in ("Get", "Post", "Put", "Delete", "Patch", "Options", "Head", "All", "Sse")
        ),
        ("websockets", "SubscribeMessage", _SOCKET),
        ("microservices", "MessagePattern", _MESSAGE),
        ("microservices", "EventPattern", _MESSAGE),
    ],
)
def test_nest_alias_and_namespace_choose_the_export_policy(
    tmp_path: Path, package: str, export: str, description: str
) -> None:
    alias = "Get" if description != _HTTP else "MessagePattern"
    source = f"""
import {{ {export} as {alias} }} from '@nestjs/{package}';
import * as Decorators from '@nestjs/{package}';
class App {{
  @{alias}('first') one() {{}}
  @Decorators.{export}('second') two() {{}}
  plain() {{}}
}}
"""
    engine = _engine(tmp_path, source)
    assert _surface(engine) == {"app:App.one": description, "app:App.two": description}
    policy = (
        ("third_party", "semi_trusted_external", "medium")
        if description == _MESSAGE
        else ("api", "untrusted_external", "high")
    )
    for entry in engine.attack_surface():
        assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == policy
    replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert replay.attack_surface() == engine.attack_surface()


@pytest.mark.parametrize(
    "binding",
    [
        "import { Get } from './other.js';",
        "import { Get } from '@nestjs/websockets';",
        "import { Get } from '@nestjs/common-extra';",
        "import { Controller as Get } from '@nestjs/common';",
        "import Get from '@nestjs/common';",
        "import * as Get from '@nestjs/common';",
        "import type { Get } from '@nestjs/common';",
        "import { type Get, Post } from '@nestjs/common';",
        "import { Get } from '@nestjs/common'; import { Get } from './other.js';",
        "const Get = () => () => {};",
        "function Get() { return () => {}; }",
        "const { Get } = require('./other.js');",
        "const { Get } = require(pkg);",
        "const Get = registry.Get;",
        "const Get = require('./other.js').Get;",
        "const Get = require('@nestjs/common').Controller;",
        "const { Get } = require('@nestjs/common', extra);",
        "const { Get } = load('@nestjs/common');",
        "let { Get } = require('@nestjs/common');",
        "import Get = Other.Decorator;",
        "import Get = require('other');",
        "declare function Get(): MethodDecorator;",
        "abstract class Get {}",
        "enum Get {}",
        "namespace Get {}",
        "class Get {}",
    ],
)
def test_nest_rejects_conflicting_or_type_only_bindings(tmp_path: Path, binding: str) -> None:
    engine = _engine(tmp_path, binding + "\nclass App { @Get('ok') read() {} }")
    assert engine._store.find_node_id("app:App.read") == "app:App.read"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence("app:App.read") == []


@pytest.mark.parametrize("suffix", ["js", "ts"])
@pytest.mark.parametrize("decorator", ["Get", "Web.Get"])
def test_nest_local_shadow_is_limited_to_its_own_scope(
    tmp_path: Path, suffix: str, decorator: str
) -> None:
    source = f"""
import {{ Get }} from '@nestjs/common';
import * as Web from '@nestjs/common';
class Public {{ @{decorator}('ok') show() {{}} }}
function scoped(Get, Web) {{
  class Local {{ @{decorator}('no') show() {{}} }}
}}
function nested() {{
  const Get = fake, Web = other;
  class Other {{ @{decorator}('no') show() {{}} }}
}}
"""
    engine = _engine(tmp_path, source, suffix)
    for owner in ("scoped.Local", "nested.Other"):
        node = "app:" + owner + ".show"
        assert engine._store.find_node_id(node) == node
    assert _surface(engine) == {"app:Public.show": _HTTP}


@pytest.mark.parametrize("suffix", ["cjs", "ts"])
def test_nest_literal_commonjs_decorators_require_a_visible_loader(
    tmp_path: Path, suffix: str
) -> None:
    source = """
const { Get, Post: Save } = require('@nestjs/common');
const Bus = require('@nestjs/microservices');
const Stream = require('@nestjs/common').Sse;
class App {
  @Get('read') read() {}
  @Save('write') write() {}
  @Bus.MessagePattern('msg') receive() {}
  @Stream('events') events() {}
}
function scoped(require) {
  const { Get } = require('@nestjs/common');
  class Hidden { @Get('no') hidden() {} }
}
"""
    engine = _engine(tmp_path, source, suffix)
    assert _surface(engine) == {
        "app:App.read": _HTTP,
        "app:App.write": _HTTP,
        "app:App.receive": _MESSAGE,
        "app:App.events": _HTTP,
    }


def test_nest_bare_fallback_does_not_guess_unknown_namespaces(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
class Example {
  @Get('ok') serve() {}
  @Unknown.Get('no') helper() {}
  @Unrelated('no') other() {}
}
""",
    )
    assert _surface(engine) == {"app:Example.serve": _HTTP}


def test_nest_import_initialization_order_and_conflicting_imported_loader(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
class Before {
  @Read('yes') visible() {}
  @Write('no') hidden() {}
}
import { Get as Read } from '@nestjs/common';
const { Post: Write } = require('@nestjs/common');
class After { @Write('yes') visible() {} }
""",
    )
    assert _surface(engine) == {"app:Before.visible": _HTTP, "app:After.visible": _HTTP}
    other = _engine(
        tmp_path,
        """
import {require} from './other';
const { Get } = require('@nestjs/common');
class After { @Get('no') hidden() {} }
""",
    )
    assert other.attack_surface() == []


def test_nest_import_assignment_shadows_only_the_inner_namespace(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """
import { Get } from '@nestjs/common';
namespace Local { export function Get(name: string) { return () => {}; } }
namespace Nested {
  import Get = Local.Get;
  class Private { @Get('private') show() {} }
}
class Public { @Get('public') show() {} }
""",
    )
    assert engine._store.find_node_id("app:Nested.Private.show") == "app:Nested.Private.show"
    assert _surface(engine) == {"app:Public.show": _HTTP}
