"""C# failure traces must keep external exception bases out of the source graph."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _source(imports: str, base: str, caught: str, suffix: str = "") -> str:
    return f"""{imports}
class NotFound : {base} {{}}
class App {{
    void Run() {{
        try {{ throw new NotFound(); }}
        catch ({caught}) {{}}
    }}
}}
{suffix}
"""


def _paths(engine: QueryEngine, method: str) -> list[tuple[str, list[tuple[str, str, int]]]]:
    return [
        (
            row["outcome"],
            [(s["action"], s["confidence"], s["location"]["start_line"]) for s in row["steps"]],
        )
        for row in engine.error_trace(method)["paths"]
    ]


@pytest.mark.parametrize(
    ("imports", "base", "caught"),
    [
        ("using System;", "InvalidOperationException", "InvalidOperationException"),
        (
            "using System; namespace Site;",
            "System.InvalidOperationException",
            "InvalidOperationException",
        ),
        ("", "global::System.InvalidOperationException", "System.InvalidOperationException"),
        ("using S = System;", "S::InvalidOperationException", "S.InvalidOperationException"),
        (
            "using Fail = System.InvalidOperationException;",
            "Fail",
            "System.InvalidOperationException",
        ),
        (
            "using Fail = System.InvalidOperationException;",
            "System.InvalidOperationException",
            "Fail",
        ),
    ],
)
def test_external_base_is_caught_without_linking_an_unrelated_class(
    tmp_path: Path, imports: str, base: str, caught: str
) -> None:
    main = tmp_path / "Main.cs"
    main.write_text(_source(imports, base, caught))
    (tmp_path / "Decoy.cs").write_text("namespace Other; class InvalidOperationException {}")
    prefix = "Main:Site." if "namespace" in imports else "Main:"
    for graph in (
        parse_file(str(main), "c_sharp", strict=True),
        parse_directory(str(tmp_path), "c_sharp", strict=True),
    ):
        assert not graph.parse_diagnostics
        assert not [e for e in graph.edges if e.kind == EdgeKind.INHERITS]
        assert dict(graph.nodes[prefix + "NotFound"].attributes)["csharp_exception_base"] == (
            "System.InvalidOperationException"
        )
        engine = QueryEngine.from_graph(graph)
        for q in (engine, QueryEngine.from_snapshot(engine.to_snapshot())):
            assert _paths(q, prefix + "App.Run") == [
                ("caught", [("throw", "certain", 5), ("catch", "inferred", 6)])
            ]


@pytest.mark.parametrize("prefix", ["", "namespace Site;"])
def test_local_base_shadows_system_import_but_not_qualified_catch(
    tmp_path: Path, prefix: str
) -> None:
    main = tmp_path / "Main.cs"
    owner = "Main:Site." if prefix else "Main:"
    for caught, expected in (
        ("InvalidOperationException", "caught"),
        ("System.InvalidOperationException", "graph_boundary"),
    ):
        main.write_text(
            _source(
                "using System; " + prefix,
                "InvalidOperationException",
                caught,
                "class InvalidOperationException : System.Exception {}",
            )
        )
        graph = parse_directory(str(tmp_path), "c_sharp", strict=True)
        assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.INHERITS] == [
            (owner + "NotFound", owner + "InvalidOperationException")
        ]
        assert "csharp_exception_base" not in dict(graph.nodes[owner + "NotFound"].attributes)
        engine = QueryEngine.from_graph(graph)
        assert [outcome for outcome, _ in _paths(engine, owner + "App.Run")] == [expected]


@pytest.mark.parametrize(
    ("imports", "base", "caught", "extra"),
    [
        (
            "using System; using Missing;",
            "InvalidOperationException",
            "InvalidOperationException",
            "",
        ),
        (
            "using System; using Other;",
            "InvalidOperationException",
            "InvalidOperationException",
            "namespace Other { class InvalidOperationException : System.Exception {} }",
        ),
        ("using System;", "InvalidOperationException", "InvalidOperationException) when (true", ""),
        ("using System;", "InvalidOperationException", "ArgumentException", ""),
    ],
)
def test_ambiguous_filtered_or_unknown_match_still_has_a_bypass(
    tmp_path: Path, imports: str, base: str, caught: str, extra: str
) -> None:
    (tmp_path / "Main.cs").write_text(_source(imports, base, caught, extra))
    engine = QueryEngine.from_directory(str(tmp_path), "c_sharp", strict=True)
    assert not engine.parse_diagnostics()
    assert _paths(engine, "Main:App.Run") == [
        ("caught", [("throw", "certain", 5), ("catch", "uncertain", 6)]),
        ("graph_boundary", [("throw", "certain", 5), ("possible_bypass", "uncertain", 6)]),
    ]
