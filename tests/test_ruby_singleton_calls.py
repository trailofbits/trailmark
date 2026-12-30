"""Explicit constant receivers need a visible, unambiguous Ruby singleton."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_LIB = """class Api
  def self.alpha(n); n; end
  def alpha(n); n + 1; end
end
"""
_CALLER = """def route
  Api.alpha(7)
end
def control
  beta(8)
end
def beta(n); n + 1; end
"""
_LOAD = "require_relative 'lib'\n"


def _call(graph: CodeGraph, source: str, target: str | None) -> None:
    assert not graph.parse_diagnostics
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == source]
    assert edge.confidence == EdgeConfidence.INFERRED
    if target is None:
        assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    else:
        assert edge.target_id == target
        assert QueryEngine.from_graph(graph).paths_between(source, target) == [[source, target]]


@pytest.mark.parametrize("declaration", [_LIB, _LIB.replace("class Api", "module Api")])
def test_move_singleton_keeps_owner_site_and_independent_call(
    tmp_path: Path, declaration: str
) -> None:
    source = tmp_path / "pair.rb"
    # A different constant exposes the same singleton name in both layouts.
    (tmp_path / "decoy.rb").write_text(declaration.replace("Api", "Decoy"))
    source.write_text(declaration + _CALLER)
    local = parse_directory(str(tmp_path), "ruby", strict=True)
    provider = tmp_path / "lib.rb"
    standalone = parse_file(str(source), "ruby", strict=True)
    provider.write_text(declaration)
    source.write_text(_LOAD + _CALLER)
    moved = parse_directory(str(tmp_path), "ruby", strict=True)
    assert [(e.source_id, e.target_id) for e in moved.edges if e.kind == EdgeKind.IMPORTS] == [
        ("pair", "lib")
    ]
    for graph, module, line in ((standalone, "pair", 6), (local, "pair", 6), (moved, "lib", 3)):
        target = f"{module}:Api.self.alpha"
        _call(graph, "pair:route", target)
        assert graph.nodes[target].location.file_path == str(
            source if module == "pair" else provider
        )
        if graph is not standalone:
            assert "decoy:Decoy.self.alpha" in graph.nodes
        query = QueryEngine.from_graph(graph)
        assert not query.paths_between("pair:route", f"{module}:Api.alpha")
        (site,) = query.call_sites("pair:route")
        assert site["syntax"] == "Api.alpha(7)"
        assert site["location"]["start_line"] == line
        assert site["bindings"] == [{"target_id": target, "confidence": "inferred"}]
        assert query.call_sites("pair:control")[0]["bindings"] == [
            {"target_id": "pair:beta", "confidence": "certain"}
        ]
        assert QueryEngine.from_snapshot(query.to_snapshot()).call_sites("pair:route") == [site]

    source.write_text(_CALLER)
    missing = parse_directory(str(tmp_path), "ruby", strict=True)
    _call(missing, "pair:route", None)
    changes = QueryEngine.from_graph(missing).diff_against(QueryEngine.from_graph(moved))
    assert {e["target"] for e in changes["edges"]["removed"] if e["source"] == "pair:route"} == {
        "lib:Api.self.alpha"
    }


@pytest.mark.parametrize("default", ["private", "protected"])
@pytest.mark.parametrize("moved", [False, True])
def test_instance_visibility_default_does_not_affect_def_self(
    tmp_path: Path, default: str, moved: bool
) -> None:
    declaration = _LIB.replace("class Api", f"class Api\n  {default}")
    if moved:
        (tmp_path / "lib.rb").write_text(declaration)
    (tmp_path / "pair.rb").write_text((_LOAD if moved else declaration) + _CALLER)
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    owner = "lib:Api" if moved else "pair:Api"
    assert dict(graph.nodes[f"{owner}.alpha"].attributes)["ruby_visibility"] == default
    assert dict(graph.nodes[f"{owner}.self.alpha"].attributes)["ruby_visibility"] == "public"
    _call(graph, "pair:route", f"{owner}.self.alpha")


@pytest.mark.parametrize("default", ["private()", "self.private", "self.private()"])
def test_call_form_sets_the_singleton_visibility_default(tmp_path: Path, default: str) -> None:
    source = tmp_path / "pair.rb"
    source.write_text(
        f"class Api; class << self; {default}; def alpha(n); n; end; end; end\n" + _CALLER
    )
    graph = parse_file(str(source), "ruby", strict=True)
    assert dict(graph.nodes["pair:Api.self.alpha"].attributes)["ruby_visibility"] == "private"
    _call(graph, "pair:route", None)


def test_visibility_names_apply_in_source_order_to_the_correct_receiver(tmp_path: Path) -> None:
    source = tmp_path / "pair.rb"
    source.write_text(
        "class Api\n"
        "  def alpha(n); n; end\n"
        "  private def self.alpha(n); n; end\n"
        "  private def reset; end\n"
        "  def reset; end\n"
        "end\n" + _CALLER
    )
    graph = parse_file(str(source), "ruby", strict=True)
    assert dict(graph.nodes["pair:Api.alpha"].attributes)["ruby_visibility"] == "private"
    assert dict(graph.nodes["pair:Api.reset"].attributes)["ruby_visibility"] == "public"
    _call(graph, "pair:route", "pair:Api.self.alpha")


@pytest.mark.parametrize(
    ("statement", "visibility"),
    [
        ("class << self; private :alpha; end", "private"),
        ("class << self; protected 'alpha'; end", "protected"),
        ('class << self; private :"alpha"; end', "private"),
        ("class << self; private [:alpha]; end", "private"),
        ("private_class_method :alpha", "private"),
        ("private_class_method 'alpha'; public_class_method :alpha", "public"),
        ("class << self; private :alpha; public :alpha; end", "public"),
    ],
)
def test_named_visibility_changes_only_the_singleton(
    tmp_path: Path, statement: str, visibility: str
) -> None:
    (tmp_path / "lib.rb").write_text(
        _LIB.removesuffix("end\n") + f"  def self.keep(n); n; end\n  {statement}\nend\n"
    )
    (tmp_path / "pair.rb").write_text(_LOAD + _CALLER + "def kept; Api.keep(9); end\n")
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    assert dict(graph.nodes["lib:Api.alpha"].attributes)["ruby_visibility"] == "public"
    assert dict(graph.nodes["lib:Api.self.alpha"].attributes)["ruby_visibility"] == visibility
    _call(graph, "pair:route", "lib:Api.self.alpha" if visibility == "public" else None)
    _call(graph, "pair:kept", "lib:Api.self.keep")


def test_singleton_private_does_not_hide_a_rails_instance_action(tmp_path: Path) -> None:
    path = tmp_path / "pair.rb"
    path.write_text(
        "class PairController < ApplicationController\n"
        "  def show; end\n"
        "  def self.show; end\n"
        "  class << self; private :show; end\n"
        "  private_class_method def self.admin; end\n"
        "end\n"
    )
    graph = parse_file(str(path), "ruby", strict=True)
    for method in ("show", "admin"):
        assert (
            dict(graph.nodes[f"pair:PairController.self.{method}"].attributes)["ruby_visibility"]
            == "private"
        )
    query = QueryEngine.from_directory(str(tmp_path), language="ruby")
    assert {row["node_id"] for row in query.attack_surface()} == {"pair:PairController.show"}


@pytest.mark.parametrize(
    "change",
    [
        "class Other; def self.alpha(n); n+90; end; end; Api = Other",
        "class Other; def self.alpha(n); n+90; end; end; Api, Saved = Other, Api",
        "class Other; def self.alpha(n); n+90; end; end; (Api, Saved), X = [Other,Api], 1",
        "class Other; def self.alpha(n); n+90; end; end; Object::Api = Other",
        "class Api; def self.alpha(n); n+90; end; end",
        "class << Api; def alpha(n); n+90; end; end",
        "def Api.alpha(n); n+90; end",
        "Api.define_singleton_method(:alpha) { |n| n+90 }",
        "Api.private_class_method(:alpha)",
    ],
)
@pytest.mark.parametrize("through", ["direct", "nested"])
def test_loaded_mutations_block_a_stale_singleton(
    tmp_path: Path, change: str, through: str
) -> None:
    source = tmp_path / "pair.rb"
    lib = tmp_path / "lib.rb"
    patch = tmp_path / "patch.rb"
    source.write_text(_LOAD + _CALLER)
    lib.write_text(_LIB)
    patch.write_text(change + "\n")
    if not change.startswith("class Api;"):
        _call(
            parse_directory(str(tmp_path), "ruby", strict=True), "pair:route", "lib:Api.self.alpha"
        )
    include = "require_relative 'patch'\n"
    if through == "direct":
        source.write_text(_LOAD + include + _CALLER)
    else:
        lib.write_text(_LIB + include)
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    _call(graph, "pair:route", None)
    query = QueryEngine.from_graph(graph)
    assert not query.paths_between("pair:route", "lib:Api.self.alpha")
    assert query.paths_between("pair:control", "pair:beta") == [["pair:control", "pair:beta"]]


def test_cycle_only_supplies_conflicts_not_transitive_loads(tmp_path: Path) -> None:
    (tmp_path / "lib.rb").write_text(_LIB + "require_relative 'patch'\n")
    (tmp_path / "patch.rb").write_text("require_relative 'lib'\n")
    source = tmp_path / "pair.rb"
    source.write_text(_LOAD + _CALLER)
    _call(parse_directory(str(tmp_path), "ruby", strict=True), "pair:route", "lib:Api.self.alpha")
    source.write_text("require_relative 'patch'\n" + _CALLER)
    _call(parse_directory(str(tmp_path), "ruby", strict=True), "pair:route", None)


def test_conditional_override_cannot_promote_an_old_target(tmp_path: Path) -> None:
    (tmp_path / "pair.rb").write_text(_LOAD + "require_relative 'patch' if true\n" + _CALLER)
    (tmp_path / "lib.rb").write_text(_LIB)
    (tmp_path / "patch.rb").write_text(
        "class Other; def self.alpha(n); n+90; end; end; Api = Other"
    )
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.IMPORTS] == ["lib"]
    _call(graph, "pair:route", None)


@pytest.mark.parametrize("moved", [False, True])
def test_inherited_constant_precedes_root_but_not_lexical_or_absolute(
    tmp_path: Path, moved: bool
) -> None:
    definitions = _LIB + "class Parent\n" + _LIB.replace("; n;", "; n+90;") + "end\n"
    if moved:
        (tmp_path / "lib.rb").write_text(definitions)
    source = tmp_path / "pair.rb"
    source.write_text(
        (_LOAD if moved else definitions) + "class Child < Parent\n"
        "  def relative; Api.alpha(7); end\n"
        "  def absolute; ::Api.alpha(7); end\n"
        "end\n"
        "module Inner\n"
        "  class Api; def self.alpha(n); n+100; end; end\n"
        "  class Child < Parent; def relative; Api.alpha(7); end; end\n"
        "end\n"
    )
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    lib = "lib" if moved else "pair"
    _call(graph, "pair:Child.relative", f"{lib}:Parent.Api.self.alpha")
    _call(graph, "pair:Child.absolute", f"{lib}:Api.self.alpha")
    _call(graph, "pair:Inner.Child.relative", "pair:Inner.Api.self.alpha")


@pytest.mark.parametrize("name", ["Api", "self::Api", "Child::Api"])
def test_nested_constant_assignment_blocks_only_the_lexical_name(tmp_path: Path, name: str) -> None:
    (tmp_path / "lib.rb").write_text(_LIB)
    (tmp_path / "pair.rb").write_text(
        _LOAD + "class Other; def self.alpha(n); n+90; end; end\n"
        "class Child\n"
        f"  {name} = Other\n"
        "  def relative; Api.alpha(7); end\n"
        "  def absolute; ::Api.alpha(7); end\n"
        "end\n"
    )
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    _call(graph, "pair:Child.relative", None)
    _call(graph, "pair:Child.absolute", "lib:Api.self.alpha")


@pytest.mark.parametrize(
    "context",
    [
        "class Parent; end; Parent = Other; class Child < Parent",
        "def parent; Other; end; class Child < parent()",
        "module M; Api = Other::Api; end; class Child; include M",
    ],
)
def test_unproven_ancestor_blocks_relative_fallback_only(tmp_path: Path, context: str) -> None:
    source = tmp_path / "pair.rb"
    source.write_text(
        _LIB + "class Other; class Api; def self.alpha(n); n+90; end; end; end\n"
        f"{context}\n"
        "  def relative; Api.alpha(7); end\n"
        "  def absolute; ::Api.alpha(7); end\n"
        "end\n"
    )
    graph = parse_file(str(source), "ruby", strict=True)
    _call(graph, "pair:Child.relative", None)
    _call(graph, "pair:Child.absolute", "pair:Api.self.alpha")


def test_lexical_reassignment_of_superclass_hides_the_root_type(tmp_path: Path) -> None:
    path = tmp_path / "pair.rb"
    path.write_text(
        _LIB + "class Parent; end\n"
        "class Other; class Api; def self.alpha(n); n+90; end; end; end\n"
        "module Inner\n"
        "  Parent = Other\n"
        "  class Child < Parent; def relative; Api.alpha(7); end; end\n"
        "end\n"
        "class Child < Parent; def relative; Api.alpha(7); end; end\n"
    )
    graph = parse_directory(str(tmp_path), "ruby", strict=True)
    _call(graph, "pair:Inner.Child.relative", None)
    _call(graph, "pair:Child.relative", "pair:Api.self.alpha")


def test_standalone_and_directory_use_the_same_lexical_superclass(tmp_path: Path) -> None:
    path = tmp_path / "pair.rb"
    path.write_text(
        "class Parent; class Api; def self.alpha(n); n; end; end; end\n"
        "module Inner\n"
        "  class Parent; class Api; def self.alpha(n); n+90; end; end; end\n"
        "  class Child < Parent; def relative; Api.alpha(7); end; end\n"
        "end\n"
    )
    for graph in (
        parse_directory(str(tmp_path), "ruby", strict=True),
        parse_file(str(path), "ruby", strict=True),
    ):
        assert [e.target_id for e in graph.edges if e.kind == EdgeKind.INHERITS] == [
            "pair:Inner.Parent"
        ]
        _call(graph, "pair:Inner.Child.relative", "pair:Inner.Parent.Api.self.alpha")


@pytest.mark.parametrize(
    "extra",
    [
        "class Api; def self.alpha(n); n+90; end; end",
        "class Api; class << self; def other(n); n+90; end; alias_method :alpha, :other; end; end",
        "class << Api; def alpha(n); n+90; end; end",
        "Api = Object",
    ],
)
def test_same_file_replacements_are_not_proof_of_a_unique_target(
    tmp_path: Path, extra: str
) -> None:
    path = tmp_path / "pair.rb"
    path.write_text(_LIB + extra + "\n" + _CALLER)
    _call(parse_file(str(path), "ruby", strict=True), "pair:route", None)


@pytest.mark.parametrize(
    "extra",
    [
        "class << self; undef alpha; end",
        "class << self; name = :alpha; private name; end",
        "class << self; private :alpha if true; end",
        "class << self; define_method(:alpha) { |n| n+90 }; end",
        "class << self; if true; def alpha(n); n+90; end; end; end",
        "singleton_class.class_eval { private :alpha }",
        "name = :alpha; private_class_method name",
        "private_class_method :alpha if true",
        "if true; def self.alpha(n); n+90; end; end",
    ],
)
def test_untracked_singleton_changes_prevent_binding(tmp_path: Path, extra: str) -> None:
    path = tmp_path / "pair.rb"
    path.write_text(_LIB.removesuffix("end\n") + f"  {extra}\nend\n" + _CALLER)
    _call(parse_file(str(path), "ruby", strict=True), "pair:route", None)


def test_double_singleton_is_not_the_class_receiver(tmp_path: Path) -> None:
    path = tmp_path / "pair.rb"
    path.write_text("class Api; class << self; def self.alpha(n); n; end; end; end\n" + _CALLER)
    _call(parse_file(str(path), "ruby", strict=True), "pair:route", None)
