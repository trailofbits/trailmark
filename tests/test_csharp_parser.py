"""Tests for the C# language parser."""

from __future__ import annotations

import os
import tempfile
from hashlib import sha256
from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind
from trailmark.parsers.csharp.parser import CSharpParser, _recover_conditional_fragments
from trailmark.query.api import QueryEngine

SAMPLE_CODE = """\
using System;
using System.Collections.Generic;

namespace Animals
{
    /// <summary>Defines animal behavior.</summary>
    public interface IAnimal
    {
        string Speak();
    }

    /// <summary>A dog that implements IAnimal.</summary>
    public class Dog : IAnimal
    {
        private string name;

        public Dog(string name)
        {
            this.name = name;
        }

        public string Speak()
        {
            return "woof";
        }

        public bool Fetch(string item, int count)
        {
            if (string.IsNullOrEmpty(item))
            {
                throw new ArgumentException("empty");
            }
            for (int i = 0; i < count; i++)
            {
                Console.WriteLine(item);
            }
            return true;
        }
    }

    public class Puppy : Dog
    {
        public Puppy(string name) : base(name) {}

        public string Play()
        {
            if (name != null)
            {
                return "playing";
            }
            return "sleeping";
        }
    }

    public enum AnimalType
    {
        Dog,
        Cat,
        Bird
    }
}
"""


def _parse_sample() -> tuple[CSharpParser, CodeGraph]:
    parser = CSharpParser()
    with tempfile.NamedTemporaryFile(
        suffix=".cs",
        mode="w",
        delete=False,
    ) as f:
        f.write(SAMPLE_CODE)
        f.flush()
        graph = parser.parse_file(f.name)
    os.unlink(f.name)
    return parser, graph


@pytest.mark.mutation_fast
def test_unresolved_base_still_allows_exception_alias_lookup(tmp_path: Path) -> None:
    source = tmp_path / "app.cs"
    source.write_text(
        "using Failure = System.InvalidOperationException;\n"
        "class App : ExternalBase { void Run() { throw new Failure(); } }\n"
    )
    # Both the namespace search and the enclosing-type search must terminate.
    graph, _ = count_work(lambda: CSharpParser().parse_file(str(source)), max_work=20_000)
    assert not graph.parse_diagnostics
    assert not any(edge.kind == EdgeKind.INHERITS for edge in graph.edges)
    assert graph.error_evidence["app:App.Run"].imports == (
        ("Failure", "System.InvalidOperationException"),
    )


class TestCSharpParserNodes:
    @pytest.mark.mutation_fast
    def test_finds_module(self) -> None:
        _, graph = _parse_sample()
        modules = [n for n in graph.nodes.values() if n.kind == NodeKind.MODULE]
        assert len(modules) == 1

    @pytest.mark.mutation_fast
    def test_finds_namespace(self) -> None:
        _, graph = _parse_sample()
        namespaces = [n for n in graph.nodes.values() if n.kind == NodeKind.NAMESPACE]
        names = {n.name for n in namespaces}
        assert "Animals" in names

    @pytest.mark.mutation_fast
    def test_finds_interface(self) -> None:
        _, graph = _parse_sample()
        interfaces = [n for n in graph.nodes.values() if n.kind == NodeKind.INTERFACE]
        names = {i.name for i in interfaces}
        assert "IAnimal" in names

    def test_finds_classes(self) -> None:
        _, graph = _parse_sample()
        classes = [n for n in graph.nodes.values() if n.kind == NodeKind.CLASS]
        names = {c.name for c in classes}
        assert "Dog" in names
        assert "Puppy" in names

    def test_finds_enum(self) -> None:
        _, graph = _parse_sample()
        enums = [n for n in graph.nodes.values() if n.kind == NodeKind.ENUM]
        names = {e.name for e in enums}
        assert "AnimalType" in names

    @pytest.mark.mutation_fast
    def test_finds_methods(self) -> None:
        _, graph = _parse_sample()
        methods = [n for n in graph.nodes.values() if n.kind == NodeKind.METHOD]
        names = {m.name for m in methods}
        assert "Speak" in names
        assert "Fetch" in names
        assert "Play" in names


class TestCSharpParserParameters:
    @pytest.mark.mutation_fast
    def test_typed_parameters(self) -> None:
        _, graph = _parse_sample()
        fetch = next(n for n in graph.nodes.values() if n.name == "Fetch")
        assert len(fetch.parameters) == 2
        param_names = {p.name for p in fetch.parameters}
        assert "item" in param_names
        assert "count" in param_names

    @pytest.mark.mutation_fast
    def test_parameter_types(self) -> None:
        _, graph = _parse_sample()
        fetch = next(n for n in graph.nodes.values() if n.name == "Fetch")
        params = {p.name: p for p in fetch.parameters}
        assert params["item"].type_ref is not None
        assert params["item"].type_ref.name == "string"
        assert params["count"].type_ref is not None
        assert params["count"].type_ref.name == "int"

    @pytest.mark.mutation_fast
    def test_return_type(self) -> None:
        _, graph = _parse_sample()
        fetch = next(n for n in graph.nodes.values() if n.name == "Fetch")
        assert fetch.return_type is not None
        assert fetch.return_type.name == "bool"


class TestCSharpParserComplexity:
    def test_simple_method_complexity(self) -> None:
        _, graph = _parse_sample()
        speak = next(
            n for n in graph.nodes.values() if n.name == "Speak" and n.kind == NodeKind.METHOD
        )
        assert speak.cyclomatic_complexity == 1

    @pytest.mark.mutation_fast
    def test_branching_method_complexity(self) -> None:
        _, graph = _parse_sample()
        fetch = next(n for n in graph.nodes.values() if n.name == "Fetch")
        assert fetch.cyclomatic_complexity is not None
        assert fetch.cyclomatic_complexity >= 3

    def test_branches_tracked(self) -> None:
        _, graph = _parse_sample()
        fetch = next(n for n in graph.nodes.values() if n.name == "Fetch")
        assert len(fetch.branches) > 0


class TestCSharpParserEdges:
    def test_contains_edges(self) -> None:
        _, graph = _parse_sample()
        contains = [e for e in graph.edges if e.kind == EdgeKind.CONTAINS]
        assert len(contains) > 0

    @pytest.mark.mutation_fast
    def test_inherits_edge(self) -> None:
        _, graph = _parse_sample()
        inherits = [e for e in graph.edges if e.kind == EdgeKind.INHERITS]
        assert len(inherits) >= 1

    @pytest.mark.mutation_fast
    def test_call_edges(self) -> None:
        _, graph = _parse_sample()
        calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
        assert len(calls) > 0

    def test_exception_type(self) -> None:
        _, graph = _parse_sample()
        fetch = next(n for n in graph.nodes.values() if n.name == "Fetch")
        assert len(fetch.exception_types) >= 1

    @pytest.mark.mutation_fast
    def test_edge_confidence(self) -> None:
        _, graph = _parse_sample()
        calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
        certain = [e for e in calls if e.confidence == EdgeConfidence.CERTAIN]
        inferred = [e for e in calls if e.confidence == EdgeConfidence.INFERRED]
        assert len(certain) > 0 or len(inferred) > 0


class TestCSharpParserDependencies:
    @pytest.mark.mutation_fast
    def test_imports_tracked(self) -> None:
        _, graph = _parse_sample()
        assert "System" in graph.dependencies


GENERIC_CS_CODE = """\
using System.Collections.Generic;

namespace Generics
{
    public class Container
    {
        public List<int> GetItems(Dictionary<string, int> lookup)
        {
            return new List<int>();
        }
    }
}
"""


def _parse_generic() -> CodeGraph:
    parser = CSharpParser()
    with tempfile.NamedTemporaryFile(
        suffix=".cs",
        mode="w",
        delete=False,
    ) as f:
        f.write(GENERIC_CS_CODE)
        f.flush()
        graph = parser.parse_file(f.name)
    os.unlink(f.name)
    return graph


class TestCSharpGenericTypes:
    @pytest.mark.mutation_fast
    def test_generic_parameter_type(self) -> None:
        graph = _parse_generic()
        get_items = next(n for n in graph.nodes.values() if n.name == "GetItems")
        assert len(get_items.parameters) == 1
        param = get_items.parameters[0]
        assert param.type_ref is not None
        assert param.type_ref.name == "Dictionary"
        assert len(param.type_ref.generic_args) == 2

    def test_generic_return_type(self) -> None:
        graph = _parse_generic()
        get_items = next(n for n in graph.nodes.values() if n.name == "GetItems")
        assert get_items.return_type is not None
        assert get_items.return_type.name == "List"
        assert len(get_items.return_type.generic_args) == 1


FILE_SCOPED_NAMESPACE_CODE = """\
using System;

namespace Animals;

/// <summary>Defines animal behavior.</summary>
public interface IAnimal
{
    string Speak();
}

/// <summary>A dog that implements IAnimal.</summary>
public class Dog : IAnimal
{
    public string Speak()
    {
        return "woof";
    }
}
"""


def _parse_file_scoped_namespace() -> tuple[str, CodeGraph]:
    parser = CSharpParser()
    with tempfile.NamedTemporaryFile(
        suffix=".cs",
        mode="w",
        delete=False,
    ) as f:
        f.write(FILE_SCOPED_NAMESPACE_CODE)
        f.flush()
        graph = parser.parse_file(f.name)
    os.unlink(f.name)
    return f.name, graph


def _contains_count(graph: CodeGraph, source_id: str, target_id: str) -> int:
    return sum(
        1
        for e in graph.edges
        if e.kind == EdgeKind.CONTAINS and e.source_id == source_id and e.target_id == target_id
    )


class TestCSharpFileScopedNamespace:
    def test_finds_namespace(self) -> None:
        _, graph = _parse_file_scoped_namespace()
        namespaces = [n for n in graph.nodes.values() if n.kind == NodeKind.NAMESPACE]
        names = {n.name for n in namespaces}
        assert "Animals" in names

    @pytest.mark.mutation_fast
    def test_module_contains_namespace(self) -> None:
        path, graph = _parse_file_scoped_namespace()
        module = next(n for n in graph.nodes.values() if n.kind == NodeKind.MODULE)
        namespace = next(n for n in graph.nodes.values() if n.kind == NodeKind.NAMESPACE)
        assert namespace.id == f"{module.id}:Animals"
        assert namespace.location.file_path == path
        assert _contains_count(graph, module.id, namespace.id) == 1

    def test_class_attributed_to_namespace(self) -> None:
        path, graph = _parse_file_scoped_namespace()
        module = next(n for n in graph.nodes.values() if n.kind == NodeKind.MODULE)
        namespace = next(n for n in graph.nodes.values() if n.kind == NodeKind.NAMESPACE)
        dog = next(n for n in graph.nodes.values() if n.name == "Dog")
        assert dog.id == f"{namespace.id}.Dog"
        assert dog.location.file_path == path
        assert _contains_count(graph, namespace.id, dog.id) == 1
        assert _contains_count(graph, module.id, dog.id) == 0

    def test_interface_attributed_to_namespace(self) -> None:
        _, graph = _parse_file_scoped_namespace()
        module = next(n for n in graph.nodes.values() if n.kind == NodeKind.MODULE)
        namespace = next(n for n in graph.nodes.values() if n.kind == NodeKind.NAMESPACE)
        animal = next(n for n in graph.nodes.values() if n.name == "IAnimal")
        assert animal.id == f"{namespace.id}.IAnimal"
        assert _contains_count(graph, namespace.id, animal.id) == 1
        assert _contains_count(graph, module.id, animal.id) == 0

    def test_using_before_namespace_still_imported(self) -> None:
        _, graph = _parse_file_scoped_namespace()
        assert "System" in graph.dependencies

    def test_method_still_found(self) -> None:
        _, graph = _parse_file_scoped_namespace()
        methods = [n for n in graph.nodes.values() if n.kind == NodeKind.METHOD]
        names = {m.name for m in methods}
        assert "Speak" in names


class TestCSharpParseDirectory:
    @pytest.mark.mutation_fast
    def test_parses_multiple_files(self) -> None:
        parser = CSharpParser()
        code_a = "class FromA {}\n"
        code_b = "class FromB {}\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            for name, code in [("a.cs", code_a), ("b.cs", code_b)]:
                path = os.path.join(tmpdir, name)
                with open(path, "w") as f:
                    f.write(code)
            graph = parser.parse_directory(tmpdir)
        assert graph.language == "csharp"
        assert graph.root_path == tmpdir
        names = {n.name for n in graph.nodes.values()}
        assert "FromA" in names
        assert "FromB" in names

    def test_ignores_wrong_extensions(self) -> None:
        parser = CSharpParser()
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "skip.txt")
            with open(path, "w") as f:
                f.write("not source code")
            graph = parser.parse_directory(tmpdir)
        assert len(graph.nodes) == 0


@pytest.mark.mutation_fast
def test_explicit_constructions_keep_sites_and_constructor_targets(tmp_path: Path) -> None:
    from trailmark.query.api import QueryEngine

    source = tmp_path / "construct.cs"
    source.write_text(
        "namespace Demo {\n"
        " class Packet { public Packet() {} }\n"
        " class Builder {\n"
        "  Packet Make() { return new Packet(); }\n"
        "  void Fail() { throw new System.InvalidOperationException(); }\n"
        " }\n"
        "}\n"
    )
    graph = CSharpParser().parse_directory(str(tmp_path))
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    make = next(e for e in calls if e.source_id.endswith("Builder.Make"))
    assert make.target_id == "construct:Demo.Packet.Packet"
    assert make.confidence == EdgeConfidence.INFERRED
    assert make.location and make.location.start_line == 4
    fail = next(e for e in calls if e.source_id.endswith("Builder.Fail"))
    assert graph.nodes[fail.target_id].kind == NodeKind.PROXY
    assert fail.confidence == EdgeConfidence.UNCERTAIN
    assert fail.location and fail.location.start_line == 5
    engine = QueryEngine.from_graph(graph)
    assert {n["id"] for n in engine.callers_of(make.target_id)} == {make.source_id}


@pytest.mark.mutation_fast
def test_static_implicit_and_overloaded_constructors_are_not_conflated(tmp_path: Path) -> None:
    source = tmp_path / "construct.cs"
    source.write_text(
        "class StaticOnly { static StaticOnly() {} }\n"
        "class Both { static Both() {} public Both() {} }\n"
        "class Overloaded { public Overloaded() {} public Overloaded(int x) {} }\n"
        "class Builder { void Run() {\n"
        " new StaticOnly(); new Both(); new Overloaded(); new External();\n"
        "} }\n"
    )
    graph = CSharpParser().parse_directory(str(tmp_path))
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 4
    resolved = [e for e in calls if graph.nodes[e.target_id].kind != NodeKind.PROXY]
    assert len(resolved) == 1
    assert resolved[0].target_id.startswith("construct:Both.Both@")
    assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in calls if e not in resolved)


@pytest.mark.mutation_fast
def test_constructor_alias_and_namespace_imports_block_outer_namesakes(tmp_path: Path) -> None:
    source = tmp_path / "construct.cs"
    source.write_text(
        "class Packet { public Packet() {} }\n"
        "namespace Aliased { using Packet = External.Packet;\n"
        " class Builder { object Make() => new Packet(); } }\n"
        "namespace Imported { using External;\n"
        " class Builder { object Make() => new Packet();\n"
        " object Known() => new global::Packet(); } }\n"
    )
    graph = CSharpParser().parse_directory(str(tmp_path))
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 3
    for call in calls:
        if call.source_id.endswith(".Known"):
            assert call.target_id == "construct:Packet.Packet"
        else:
            assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_generic_type_parameters_do_not_bind_outer_constructor(tmp_path: Path) -> None:
    source = tmp_path / "construct.cs"
    source.write_text(
        "class Packet { public Packet() {} }\n"
        "class Builder<Packet> where Packet : new() { Packet Make() => new Packet(); }\n"
        "class Methods { Packet Make<Packet>() where Packet : new() => new Packet(); }\n"
    )
    graph = CSharpParser().parse_directory(str(tmp_path))
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in calls)


def test_file_scoped_namespace_constructor_alias_is_a_barrier(tmp_path: Path) -> None:
    source = tmp_path / "construct.cs"
    source.write_text(
        "namespace Consumer;\nusing Alias = External.Packet;\n"
        "class Packet { public Packet() {} }\n"
        "class Builder { object Make() => new Alias(); }\n"
    )
    graph = CSharpParser().parse_directory(str(tmp_path))
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 1
    assert graph.nodes[calls[0].target_id].kind == NodeKind.PROXY
    assert dict(calls[0].attributes)["constructor_binding_blocked"] is True


_CONDITIONAL_READER = """\
enum Phase {
   Start,
#if EXTRAS
   Middle,
#endif
   End
}
class Reader {
  static void Mark() {}
  void Read(bool flag, bool second, Phase stage) {
    if (flag) { Mark(); }
#if EXTRAS
    else if (second) { Mark(); }
#endif
    else { Mark(); }
    switch (stage) {
       case Phase.Start: Mark(); break;
#if EXTRAS
       case Phase.Middle: Mark(); break;
#endif
       default:
#if EXTRAS
          if (flag) { Mark(); } else
#endif
          { Mark(); }
          break;
    }
  }
  void Later() { /* é */ Mark(); }
}
"""


@pytest.mark.mutation_fast
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_conditional_fragments_preserve_callers_and_source(tmp_path: Path, newline: str) -> None:
    path = tmp_path / "Input.cs"
    source = _CONDITIONAL_READER.replace("\n", newline).encode()
    path.write_bytes(source)
    parser = CSharpParser()
    original = parser._parser.parse(source).root_node
    graph = parser.parse_directory(str(tmp_path))
    assert bool(graph.parse_diagnostics) == original.has_error
    engine = QueryEngine.from_graph(graph)
    for caller, lines in (("Read", [11, 13, 15, 17, 19, 23, 25]), ("Later", [29])):
        sites = engine.call_sites(f"Input:Reader.{caller}")
        assert [s["location"]["start_line"] for s in sites] == lines
        for site in sites:
            loc = site["location"]
            assert site["source_sha256"] == sha256(source).hexdigest()
            assert site["syntax"] == "Mark()"
            assert ("source_parse_errors" in site["gaps"]) == original.has_error
            assert (
                source.splitlines()[loc["start_line"] - 1][loc["start_col"] : loc["end_col"]]
                == b"Mark()"
            )
            assert [b["target_id"] for b in site["bindings"]] == ["Input:Reader.Mark"]


@pytest.mark.parametrize(
    ("existing", "replacement"),
    [
        ("#if EXTRAS", "#if !EXTRAS"),
        ("#if EXTRAS", "#if EXTRAS && OTHER"),
        ("   Middle,", "   Middle,\n#else\n   Other,"),
        ("   Middle,", "   Middle,\n#elif OTHER\n   Other,"),
        ("   Middle,", "#if OTHER\n   Middle,\n#endif"),
        ("void Later()", "void Later("),
    ],
)
def test_conditional_recovery_rejects_ambiguous_or_broken_retry(
    existing: str, replacement: str
) -> None:
    source = _CONDITIONAL_READER.replace(existing, replacement).encode()
    parser = CSharpParser()._parser
    original = parser.parse(source).root_node
    assert _recover_conditional_fragments(parser, source, original) == original
