"""A selected Python gRPC registration table identifies its service's RPC methods."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_APP = """import demo_pb2_grpc as api
class Impl(api.PingServicer):
    def Get(self, message, state): return message
    def Help(self, message, context): return message
    def Extra(self, message, ctx): return message

def install(server):
    api.add_PingServicer_to_server(Impl(), server)
"""


def _service(name: str, method: str, shape: str = "unary_unary") -> str:
    return f"""
class {name}Servicer:
    def {method}(self, request, context): pass

def add_{name}Servicer_to_server(servicer, server):
    rpc_method_handlers = {{
        '{method}': grpc.{shape}_rpc_method_handler(servicer.{method}),
    }}
    generic_handler = grpc.method_handlers_generic_handler('demo.{name}', rpc_method_handlers)
    server.add_generic_rpc_handlers((generic_handler,))
    server.add_registered_method_handlers('demo.{name}', rpc_method_handlers)
"""


def _engine(root: Path, app: str = _APP, table: str | None = None) -> QueryEngine:
    (root / "app.py").write_text(app)
    if table is not None:
        (root / "demo_pb2_grpc.py").write_text("import grpc\n" + table)
    engine = QueryEngine.from_directory(str(root), "python", strict=True)
    assert engine.parse_diagnostics() == []
    return engine


def _check_method(engine: QueryEngine, path: Path, owner: str, line: int) -> None:
    [entry] = engine.attack_surface()
    assert entry["node_id"] == owner
    assert entry["description"] == "gRPC servicer method"
    assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "api",
        "untrusted_external",
        "high",
    )
    [fact] = engine.entrypoint_evidence()
    assert fact["node_id"] == owner
    assert fact["rule"] == "source_pattern"
    assert fact["binding"] == "resolved"
    assert fact["reported"] is True
    assert fact["location"]["file_path"] == str(path)
    assert fact["location"]["start_line"] == line
    assert fact["location"]["start_col"] == 4
    assert fact["unresolved"] == ["runtime_activation"]
    assert engine.entrypoint_candidates() == []


def test_swapping_service_methods_changes_the_owner(tmp_path: Path) -> None:
    for selected, unrelated, line in (("Get", "Help", 3), ("Help", "Get", 4)):
        table = _service("Ping", selected) + _service("Other", unrelated)
        engine = _engine(tmp_path, table=table)
        _check_method(engine, tmp_path / "app.py", "app:Impl." + selected, line)
        for method in ("Get", "Help", "Extra"):
            member = "app:Impl." + method
            assert engine._store.find_node_id(member) == member
        assert engine.paths_between("install", "app:Impl." + selected) == []
        replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
        assert replay.entrypoint_evidence() == engine.entrypoint_evidence()


@pytest.mark.parametrize("shape", ["unary_unary", "unary_stream", "stream_unary", "stream_stream"])
def test_imported_base_and_lowercase_rpc(tmp_path: Path, shape: str) -> None:
    table = _service("Ping", "walk", shape)
    engine = _engine(
        tmp_path,
        """from demo_pb2_grpc import PingServicer as Base
class Impl(Base):
    def walk(self, messages, state): return messages
    def Walk(self, messages, context): return messages
""",
        table,
    )
    _check_method(engine, tmp_path / "app.py", "app:Impl.walk", 3)


def test_other_generated_file_and_local_base_do_not_supply_methods(tmp_path: Path) -> None:
    (tmp_path / "other_pb2_grpc.py").write_text("import grpc\n" + _service("Ping", "Get"))
    engine = _engine(
        tmp_path,
        """import demo_pb2_grpc as api
class PingServicer: pass
class Local(PingServicer):
    def Get(self, request, context): pass
class Impl(api.PingServicer):
    def Get(self, request, state): pass
    def Help(self, request, state): pass
""",
        _service("Ping", "Help"),
    )
    _check_method(engine, tmp_path / "app.py", "app:Impl.Help", 7)
    for method in ("app:Local.Get", "app:Impl.Get", "other_pb2_grpc:PingServicer.Get"):
        assert engine._store.find_node_id(method) == method


def test_absent_generated_table_keeps_the_naming_convention(tmp_path: Path) -> None:
    (tmp_path / "other_pb2_grpc.py").write_text("import grpc\n" + _service("Ping", "Get"))
    engine = _engine(tmp_path, _APP.replace("    def Extra", "    def extra"))
    _check_method(engine, tmp_path / "app.py", "app:Impl.Help", 4)
    assert engine._store.find_node_id("Impl.Get") == "app:Impl.Get"


def test_generic_registration_only_and_indirect_base(tmp_path: Path) -> None:
    # Older generators installed only the generic handler.
    table = _service("Ping", "Get").split("    server.add_registered_method_handlers")[0]
    table = "import grpc as runtime\n" + table.replace("grpc.", "runtime.")
    source = _APP.replace(
        "class Impl(api.PingServicer):", "class Base(api.PingServicer): pass\nclass Impl(Base):"
    )
    engine = _engine(tmp_path, source, table)
    _check_method(engine, tmp_path / "app.py", "app:Impl.Get", 4)


@pytest.mark.parametrize("change", ["grpc = other\n", "import other as grpc\n", "duplicate"])
def test_ambiguous_or_replaced_registrar_does_not_supply_a_method(
    tmp_path: Path, change: str
) -> None:
    table = _service("Ping", "Get")
    table = table + table if change == "duplicate" else change + table
    source = _APP.replace("message, context", "message, state").replace(
        "message, ctx", "message, state"
    )
    engine = _engine(tmp_path, source, table)
    assert engine._store.find_node_id("Impl.Get") == "app:Impl.Get"
    assert engine.attack_surface() == []


@pytest.mark.parametrize(
    "signature",
    [
        "def Get(instance, request, rpc_state, /)",
        "def Get(self, request: object, state: object = None)",
        "@staticmethod\n    def Get(request, state)",
        "@classmethod\n    def Get(cls, request, state)",
    ],
)
def test_two_positional_arguments_after_binding(tmp_path: Path, signature: str) -> None:
    source = (
        "import demo_pb2_grpc as api\nclass Impl(api.PingServicer):\n    " + signature + ": pass\n"
    )
    engine = _engine(tmp_path, source, _service("Ping", "Get"))
    _check_method(engine, tmp_path / "app.py", "app:Impl.Get", 3 + signature.count("\n"))


@pytest.mark.parametrize(
    "signature",
    [
        "def Get(self, request, *, context)",
        "def Get(self, request, *ctx)",
        "def Get(self, request, *ctx: object)",
        "def Get(self, request, **context)",
        "def Get(self, context)",
        "def Get(self, request, context, extra)",
        "@property\n    def Get(self, request, context)",
        "@staticmethod\n    def Get(self, request, context)",
    ],
)
def test_matching_name_requires_the_rpc_call_shape(tmp_path: Path, signature: str) -> None:
    source = (
        "import demo_pb2_grpc as api\nclass Impl(api.PingServicer):\n    " + signature + ": pass\n"
    )
    engine = _engine(tmp_path, source, _service("Ping", "Get"))
    assert engine._store.find_node_id("Impl.Get") == "app:Impl.Get"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("demo.Ping", "demo.Other"),
        ("servicer.Get", "servicer.Extra"),
        ("servicer.Get", "other.Get"),
        ("grpc.unary_unary_rpc_method_handler", "other.unary_unary_rpc_method_handler"),
        ("grpc.unary_unary_rpc_method_handler", "grpc.unknown_rpc_method_handler"),
        ("server.add_generic_rpc_handlers", "server.record"),
        ("server.add_registered_method_handlers", "server.record"),
        ("(generic_handler,)", "(other,)"),
        ("rpc_method_handlers)", "other)"),
        ("(servicer, server)", "(other, server)"),
        ("add_PingServicer_to_server", "add_OtherServicer_to_server"),
        ("def Get(", "def Other("),
    ],
)
def test_lookalike_table_does_not_expand_detection(tmp_path: Path, old: str, new: str) -> None:
    app = _APP.replace("message, context", "message, state")
    app = app.replace("message, ctx", "message, state")
    engine = _engine(tmp_path, app, _service("Ping", "Get").replace(old, new))
    assert engine._store.find_node_id("Impl.Get") == "app:Impl.Get"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence() == []
