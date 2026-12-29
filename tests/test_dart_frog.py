"""Dart Frog routes bind a top-level handler to a request context."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_FROG = "import 'package:dart_frog/dart_frog.dart'"
_REQUEST = "Response onRequest(RequestContext ctx) => Response();"
_QUALIFIED = "api.Response onRequest(api.RequestContext ctx) => api.Response();"


def _engine(root: Path, source: str, path: str = "routes/users.dart") -> QueryEngine:
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(source + "\n")
    engine = QueryEngine.from_directory(str(root), "dart", strict=True)
    assert engine.parse_diagnostics() == []
    return engine


def _absent(engine: QueryEngine, owner: str = "routes.users:onRequest") -> None:
    assert engine._store.find_node_id(owner) == owner
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []
    assert engine.entrypoint_candidates() == []


def test_moving_route_to_middleware_removes_only_its_tag(tmp_path: Path) -> None:
    source = f"{_FROG};\n{_REQUEST}\nHandler middleware(Handler handler) => handler;"
    file = tmp_path / "routes/admin/_users.dart"
    engine = _engine(tmp_path, source, "routes/admin/_users.dart")
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "routes.admin._users:onRequest"
    for dest in ("routes/admin/_middleware.dart", "routes/_middleware.dart", "lib/users.dart"):
        path = tmp_path / dest
        path.parent.mkdir(exist_ok=True)
        file.rename(path)
        engine = QueryEngine.from_directory(str(tmp_path), "dart", strict=True)
        assert engine.parse_diagnostics() == []
        _absent(engine, dest.removesuffix(".dart").replace("/", ".") + ":onRequest")
        file = path


@pytest.mark.parametrize(
    ("header", "handler"),
    [
        ("", _REQUEST),
        (_FROG + ";", _REQUEST),
        (_FROG + " show RequestContext, Response;", _REQUEST),
        (_FROG + " as api;", _QUALIFIED),
        (_FROG + " as __;", _QUALIFIED.replace("api.", "__.")),
        ("// @dart=3.6\n" + _FROG + " as _;", _QUALIFIED.replace("api.", "_.")),
        (_FROG + " as api show Response, RequestContext;", _QUALIFIED),
        (_FROG + " as api hide Handler show RequestContext, Response;", _QUALIFIED),
        ('import "package:dart_frog/dart_frog.dart" as api hide Handler;', _QUALIFIED),
        ("import r'package:dart_frog/dart_frog.dart' as api;", _QUALIFIED),
        (_FROG + " as api;\nclass RequestContext {}", _QUALIFIED),
        ("import 'dart:async';\n" + _FROG + ";", _REQUEST),
        (_FROG + ";", "Response onRequest([RequestContext? ctx]) => Response();"),
        (_FROG + ";", "Response onRequest(/* first */ RequestContext? ctx) => Response();"),
    ],
)
def test_context_binding_and_evidence(tmp_path: Path, header: str, handler: str) -> None:
    engine = _engine(tmp_path, header + "\n" + handler)
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "routes.users:onRequest"
    assert entry["description"] == "Dart Frog request handler"
    assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "api",
        "untrusted_external",
        "high",
    )
    [fact] = engine.entrypoint_evidence()
    assert fact["node_id"] == entry["node_id"]
    assert (fact["rule"], fact["binding"], fact["reported"]) == ("source_pattern", "resolved", True)
    assert fact["location"]["file_path"] == str(tmp_path / "routes/users.dart")
    assert fact["location"]["start_line"] == 2 + header.count("\n")
    assert fact["location"]["start_col"] == 0
    assert fact["unresolved"] == ["runtime_activation"]
    assert engine.entrypoint_candidates() == []


def test_prefixed_dynamic_route_owns_the_tag_after_replay(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        f"{_FROG} as web;\n"
        "Future<web.Response> onRequest(web.RequestContext ctx, String id) async "
        "=> web.Response(body: id);",
        "routes/[id].dart",
    )
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "routes.[id]:onRequest"
    replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert replay.attack_surface() == engine.attack_surface()
    assert replay.entrypoint_evidence() == engine.entrypoint_evidence()


@pytest.mark.parametrize(
    "header",
    [
        "class RequestContext {}",
        "enum RequestContext { member }",
        "mixin RequestContext {}",
        "extension type RequestContext(int id) {}",
        "class Other {}\ntypedef RequestContext = Other;",
    ],
)
def test_local_context_shadows_the_import(tmp_path: Path, header: str) -> None:
    _absent(_engine(tmp_path, f"{_FROG};\n{header}\n{_REQUEST}"))


@pytest.mark.parametrize(
    ("imports", "handler"),
    [
        (_FROG + " as api;", _REQUEST),
        (_FROG + " as other;", _QUALIFIED),
        (_FROG + " as _;", _QUALIFIED.replace("api.", "_.")),
        ("// @dart=3.7\n" + _FROG + " as _;", _QUALIFIED.replace("api.", "_.")),
        ("/// @dart=3.6\n" + _FROG + " as _;", _QUALIFIED.replace("api.", "_.")),
        (_FROG + " hide RequestContext;", _REQUEST),
        (_FROG + " show Response;", _REQUEST),
        (_FROG + " as api show Response;", _QUALIFIED),
        (_FROG + " as api show Response, RequestContext hide RequestContext;", _QUALIFIED),
        ("import 'other.dart';", _REQUEST),
        ("import 'other.dart' as api;", _QUALIFIED),
        (_FROG + ";\nimport 'other.dart' show RequestContext;", _REQUEST),
        (_FROG + " as api;\nimport 'other.dart' as api;", _QUALIFIED),
        (_FROG + " if (dart.library.io) 'other.dart';", _REQUEST),
        ("part of 'app.dart';", _REQUEST),
        ("", _QUALIFIED),
    ],
)
def test_unavailable_or_ambiguous_context(tmp_path: Path, imports: str, handler: str) -> None:
    _absent(_engine(tmp_path, imports + "\n" + handler))


@pytest.mark.parametrize(
    "signature",
    [
        "onRequest()",
        "onRequest<RequestContext>(RequestContext c)",
        "onRequest({required RequestContext c})",
        "onRequest(String id, RequestContext c)",
        "onRequest(RequestContext c(String name))",
        "onRequest(RequestContext Function(String) c)",
        "onRequest(RequestContext<int> c)",
        "onRequest(dynamic c)",
    ],
)
def test_first_positional_context_is_required(tmp_path: Path, signature: str) -> None:
    _absent(_engine(tmp_path, f"{_FROG};\nResponse {signature} => Response();"))


@pytest.mark.parametrize(
    ("source", "member"),
    [
        ("void install() { " + _REQUEST + " }", "install.onRequest"),
        ("class Host { static " + _REQUEST + " }", "Host.onRequest"),
        (_REQUEST.replace("onRequest", "helper"), "helper"),
    ],
)
def test_route_must_be_a_top_level_function(tmp_path: Path, source: str, member: str) -> None:
    _absent(_engine(tmp_path, f"{_FROG};\n{source}"), "routes.users:" + member)


def test_middleware_exclusion_leaves_vm_callback_detection_intact(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        f"{_FROG};\n@pragma('vm:entry-point')\n{_REQUEST}",
        "routes/_middleware.dart",
    )
    [entry] = engine.attack_surface()
    assert entry["node_id"] == "routes._middleware:onRequest"
    assert entry["description"] == "Dart @pragma('vm:entry-point') native callback"
