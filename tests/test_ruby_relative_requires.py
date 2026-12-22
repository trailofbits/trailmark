"""Only direct public singleton calls follow a selected relative require."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_directory

_API = "module Lib; class Api; def self.run; end; def run; end; end; end"
_CLIENT = "module Lib; class Client; def entry; Api.run; end; end; end"


@pytest.mark.mutation_fast
@pytest.mark.parametrize("receiver", ["Api", "Lib::Api", "::Lib::Api"])
def test_literal_relative_require_links_public_singleton_in_lexical_namespace(
    tmp_path: Path, receiver: str
) -> None:
    (tmp_path / "api.rb").write_text(_API)
    (tmp_path / "client").mkdir()
    (tmp_path / "client/entry.rb").write_text(
        "require_relative '../api.rb'\n" + _CLIENT.replace("Api.run", receiver + ".run")
    )
    graph = parse_directory(str(tmp_path), language="auto")
    imported = next(e for e in graph.edges if e.kind == EdgeKind.IMPORTS)
    assert (imported.source_id, imported.target_id) == ("client.entry", "api")
    assert imported.location is not None and imported.location.start_line == 1
    call = next(e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert call.target_id == "api:Lib.Api.self.run"
    assert call.confidence == EdgeConfidence.INFERRED
    assert call.location is not None and call.location.start_line == 2


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "setup",
    [
        "",
        "require 'api'",
        "require_relative 'other'",
        "require_relative name",
        "require_relative 'api' if condition",
        "loader.require_relative 'api'",
        "def require_relative(name); end; require_relative 'api'",
        "require_relative 'api'; module Lib; Api = Other; end",
        "require_relative 'api'; Lib.const_set(:Api, Other)",
        "require_relative 'api'; module Lib; class Client; class Api; end; end; end",
    ],
)
def test_relative_require_needs_explicit_file_and_unshadowed_constant(
    tmp_path: Path, setup: str
) -> None:
    (tmp_path / "api.rb").write_text(_API)
    (tmp_path / "other.rb").write_text("class Api; end")
    (tmp_path / "client.rb").write_text(setup + "\n" + _CLIENT)
    graph = parse_directory(str(tmp_path), language="ruby")
    call = next(
        e
        for e in graph.edges
        if e.source_id == "client:Lib.Client.entry" and e.kind == EdgeKind.CALLS
    )
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "declaration",
    [
        "def run; end",
        "def Other.run; end",
        "class << self; private; def run; end; end",
        "def self.run; end; private_class_method :run",
        "def self.run; end; def self.run; end",
        "def self.run; end; end; class Api",
    ],
)
def test_singleton_target_needs_one_public_definition(tmp_path: Path, declaration: str) -> None:
    (tmp_path / "api.rb").write_text(f"module Lib; class Api; {declaration}; end; end")
    (tmp_path / "client.rb").write_text("require_relative 'api'\n" + _CLIENT)
    graph = parse_directory(str(tmp_path), language="ruby")
    call = next(
        e
        for e in graph.edges
        if e.source_id == "client:Lib.Client.entry" and e.kind == EdgeKind.CALLS
    )
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
