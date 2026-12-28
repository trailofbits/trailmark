"""Protobuf type uses depend on lexical scope and per-file imports."""

from __future__ import annotations

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import TypeRef
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _uses(graph: CodeGraph) -> list[tuple[str, str, str]]:
    assert not graph.parse_diagnostics
    uses = []
    for edge in graph.edges:
        if edge.kind == EdgeKind.TYPE_USES:
            assert edge.confidence == EdgeConfidence.CERTAIN
            spelling = dict(edge.attributes)["type_name"]
            assert isinstance(spelling, str)
            uses.append((edge.source_id, edge.target_id, spelling))
    return sorted(uses)


def test_absolute_name_bypasses_nested_shadow(tmp_path: Path) -> None:
    schema = tmp_path / "model.proto"
    schema.write_text(
        'syntax = "proto3"; package example; message Item {} '
        "message Outer { Item local = 1; .example.Item global = 2; }"
    )
    absolute = ("example:Outer.global", "example:Item", ".example.Item")
    before = parse_file(str(schema))
    assert _uses(before) == [
        absolute,
        ("example:Outer.local", "example:Item", "Item"),
    ]
    restored = QueryEngine.from_snapshot(QueryEngine.from_graph(before).to_snapshot())

    schema.write_text(
        'syntax = "proto3"; package example; message Outer { '
        "message Item {} message example { message Item {} } "
        "Item local = 1; .example.Item global = 2; } message Item {}"
    )
    graph = parse_file(str(schema))
    assert _uses(graph) == [absolute, ("example:Outer.local", "example:Outer.Item", "Item")]
    assert graph.nodes["example:Outer.global"].return_type == TypeRef(".example.Item")
    assert graph.nodes["example:Outer.local"].return_type == TypeRef("Item")
    changes = QueryEngine.from_graph(graph).diff_against(restored)["edges"]
    assert [
        (action, edge["source"], edge["target"])
        for action in ("removed", "added")
        for edge in changes[action]
        if edge["kind"] == "type_uses"
    ] == [
        ("removed", "example:Outer.local", "example:Item"),
        ("added", "example:Outer.local", "example:Outer.Item"),
    ]


def test_imports_are_file_scoped_even_with_duplicate_names(tmp_path: Path) -> None:
    for folder, package in (("first", "a"), ("second", "b")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "data.proto").write_text(
            f'syntax = "proto3"; package {package}; message Item {{}}'
        )
    client = tmp_path / "client.proto"
    source = (
        'syntax = "proto3"; package c; import "first/data.proto"; import "second/data.proto"; '
        "message Pair { .a.Item left = 1; .b.Item right = 2; }"
    )
    client.write_text(source)
    (tmp_path / "peer.proto").write_text(
        'syntax = "proto3"; package c; message Other { a.Item hidden = 1; }'
    )
    graph = parse_directory(str(tmp_path), "proto")
    left = ("c:Pair.left", "a:Item", ".a.Item")
    assert _uses(graph) == [left, ("c:Pair.right", "b:Item", ".b.Item")]
    assert graph.nodes["c:Pair.left"].return_type == TypeRef(".a.Item")
    assert graph.nodes["c:Pair.right"].return_type == TypeRef(".b.Item")

    client.write_text(source.replace("second/data.proto", "data.proto"))
    assert _uses(parse_directory(str(tmp_path), "proto")) == [left]
    client.write_text(source.replace('import "first/data.proto"; ', "").replace("second/", ""))
    assert _uses(parse_directory(str(tmp_path), "proto")) == []


def test_public_import_preserves_parent_package_types_after_move(tmp_path: Path) -> None:
    (tmp_path / "client.proto").write_text(
        'syntax = "proto3"; package corp.v1; import "api.proto"; '
        "message List { oneof choice { Item item = 1; } map<string, Item.State> states = 2; } "
        "service Inspect { rpc Peek (stream Item) returns (.corp.Item.Detail); }"
    )
    definition = (
        'syntax = "proto3"; package corp; '
        "message Item { enum State { UNKNOWN = 0; } message Detail {} }"
    )
    api = tmp_path / "api.proto"
    api.write_text(definition)
    expected = [
        ("corp.v1:Inspect.Peek", "corp:Item", "Item"),
        ("corp.v1:Inspect.Peek", "corp:Item.Detail", ".corp.Item.Detail"),
        ("corp.v1:List.item", "corp:Item", "Item"),
        ("corp.v1:List.states", "corp:Item.State", "Item.State"),
    ]
    assert _uses(parse_directory(str(tmp_path), "proto")) == expected

    (tmp_path / "model.proto").write_text(definition)
    (tmp_path / "bridge.proto").write_text('syntax = "proto3"; import public "model.proto";')
    api.write_text('syntax = "proto3"; import public "bridge.proto";')
    graph = parse_directory(str(tmp_path), "proto")
    assert _uses(graph) == expected
    assert graph.nodes["corp.v1:List.states"].return_type == TypeRef(
        "map", generic_args=(TypeRef("string"), TypeRef("Item.State"))
    )
    rpc = graph.nodes["corp.v1:Inspect.Peek"]
    assert rpc.parameters[0].type_ref == TypeRef("Item")
    assert rpc.return_type == TypeRef(".corp.Item.Detail")

    api.write_text('syntax = "proto3"; import "bridge.proto";')
    assert _uses(parse_directory(str(tmp_path), "proto")) == []


def test_relative_name_stops_at_first_visible_component(tmp_path: Path) -> None:
    schema = tmp_path / "scope.proto"
    source = (
        'syntax = "proto3"; package corp; message Base { message Child {} } '
        "message Derived { Base.Child hidden = 1; .corp.Base.Child exact = 2; }"
    )
    schema.write_text(source)
    absolute = ("corp:Derived.exact", "corp:Base.Child", ".corp.Base.Child")
    assert _uses(parse_file(str(schema))) == [
        absolute,
        ("corp:Derived.hidden", "corp:Base.Child", "Base.Child"),
    ]
    schema.write_text(source.replace("Derived {", "Derived { message Base {}"))
    assert _uses(parse_file(str(schema))) == [absolute]


def test_no_package_uses_root_scope_and_preserves_scalar_types(tmp_path: Path) -> None:
    (tmp_path / "models.proto").write_text('syntax = "proto3"; message Item {} message string {}')
    client = tmp_path / "client.proto"
    source = (
        'syntax = "proto3"; import "models.proto"; message Client { '
        ".Item exact = 1; string text = 2; .string value = 3; Item relative = 4; }"
    )
    client.write_text(source)
    expected = [
        ("client:Client.exact", "models:Item", ".Item"),
        ("client:Client.relative", "models:Item", "Item"),
        ("client:Client.value", "models:string", ".string"),
    ]
    assert _uses(parse_directory(str(tmp_path), "proto")) == expected
    client.write_text(source.replace("}", ".models.Item wrong = 5; }"))
    assert _uses(parse_directory(str(tmp_path), "proto")) == expected


def test_repeated_import_paths_and_conflicting_declarations(tmp_path: Path) -> None:
    definition = 'syntax = "proto3"; package api . types; message Item {}'
    (tmp_path / "types.proto").write_text(definition)
    bridge = tmp_path / "bridge.proto"
    bridge.write_text('syntax = "proto3"; import public "types.proto";')
    spelling = ".api /* keep  this */ .types.Item"
    (tmp_path / "client.proto").write_text(
        'syntax = "proto3"; package app; import "types.proto"; import "bridge.proto"; '
        f"service Shop {{ rpc Echo ({spelling}) returns (.api.types.Item); }}"
    )
    graph = parse_directory(str(tmp_path), "proto")
    assert _uses(graph) == [("app:Shop.Echo", "api.types:Item", spelling)]
    rpc = graph.nodes["app:Shop.Echo"]
    assert rpc.parameters[0].type_ref == TypeRef(spelling)
    assert rpc.return_type == TypeRef(".api.types.Item")

    # Two visible files now declare the same name. Neither is a unique target.
    bridge.write_text(definition)
    assert _uses(parse_directory(str(tmp_path), "proto")) == []


def test_merged_id_cannot_redirect_an_import_to_an_unseen_definition(tmp_path: Path) -> None:
    definition = 'syntax = "proto3"; package api; message Item {}'
    original = tmp_path / "a.proto"
    original.write_text(definition)
    (tmp_path / "client.proto").write_text(
        'syntax = "proto3"; package app; import "a.proto"; message Client { .api.Item item = 1; }'
    )
    assert _uses(parse_directory(str(tmp_path), "proto")) == [
        ("app:Client.item", "api:Item", ".api.Item")
    ]
    # Only a.proto was imported, but the graph now stores the later definition.
    duplicate = tmp_path / "z.proto"
    duplicate.write_text(definition)
    graph = parse_directory(str(tmp_path), "proto")
    assert graph.nodes["api:Item"].location.file_path == str(duplicate)
    assert _uses(graph) == []
