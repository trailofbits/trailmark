"""Windows startup arity counts all declared C parameters, independently of names."""

from pathlib import Path

import pytest

from trailmark.analysis._entrypoint_declarations import DeclarationCache
from trailmark.parse import parse_file
from trailmark.parsers.c.parser import fixed_parameter_count
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _load(folder: Path, source: str) -> QueryEngine:
    (folder / "program.c").write_text(source)
    engine = QueryEngine.from_directory(str(folder), language="c")
    assert not engine.parse_diagnostics()
    return engine


@pytest.mark.parametrize(("name", "command"), [("WinMain", "char *"), ("wWinMain", "wchar_t *")])
def test_windows_startup_ignores_parameter_names(tmp_path: Path, name: str, command: str) -> None:
    for parameters in (
        f"void *a, void *b, {command}text, int n",
        f"void *, void *, {command}, int",
        f"void *a, /* unused */ void *, {command}text, int",
        f"void *, void *, {command}, int /* ... */",
    ):
        source = f"int __stdcall {name}({parameters}) {{ return 17; }}"
        q = _load(tmp_path, source + "\n")
        owner = rf"program\.c:{name}"
        for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
            tags = engine.attack_surface()
            assert len(tags) == 1
            tag = tags[0]
            assert (tag["node_id"], tag["kind"], tag["trust_level"], tag["asset_value"]) == (
                owner,
                "user_input",
                "trusted_internal",
                "low",
            )
            (mark,) = engine.entrypoint_evidence()
            assert (mark["node_id"], mark["rule"], mark["unresolved"]) == (
                owner,
                "main_name",
                ["runtime_activation"],
            )
            assert mark["location"] == {
                "file_path": str(tmp_path / "program.c"),
                "start_line": 1,
                "start_col": 0,
                "end_line": 1,
                "end_col": len(source),
            }


@pytest.mark.parametrize("name", ["WinMain", "wWinMain"])
@pytest.mark.parametrize(
    "parameters",
    [
        "void *, void *, char *",
        "void *a, void *b, char *c, int n, int",
        "void *a, void *b, char *c, int n, ...",
        "void *a, void *b, char *c, ...",
    ],
)
def test_windows_startup_requires_fixed_arity(tmp_path: Path, name: str, parameters: str) -> None:
    q = _load(tmp_path, f"int {name}({parameters}) {{ return 11; }}\n")
    assert not q.attack_surface()
    assert not q.entrypoint_evidence()


def test_windows_guarded_alternatives_use_their_own_declarator(tmp_path: Path) -> None:
    q = _load(
        tmp_path,
        """#if PRIMARY
int WinMain(void *, void *, char *, int) { return 11; }
#elif OTHER
int WinMain(void *a, void *b, char *text, int n, int) { return 31; }
#else
int WinMain(void *, void *, char *text, int) { return 17; }
#endif
""",
    )
    assert sorted((r["node_id"], r["location"]["start_line"]) for r in q.entrypoint_evidence()) == [
        (r"program\.c:WinMain@2_0", 2),
        (r"program\.c:WinMain@6_0", 6),
    ]


def test_windows_startup_keeps_expanded_parameter_list(tmp_path: Path) -> None:
    q = _load(
        tmp_path,
        """#define ARGS void *a, void *b, char *text, int show
int WinMain(ARGS) { return show; }
""",
    )
    assert [tag["node_id"] for tag in q.attack_surface()] == [r"program\.c:WinMain"]


def test_damaged_windows_parameter_list_cannot_establish_startup(tmp_path: Path) -> None:
    (tmp_path / "program.c").write_text("""int read_code(int code) { return code; }
int WinMain(void *a, void *b,, char *text, int show) { return read_code(show); }
int wWinMain(void *a, void *b, unsigned short *text, int show) { return show; }
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="c")
    [diagnostic] = engine.parse_diagnostics()
    assert (diagnostic["kind"], diagnostic["location"]["start_line"]) == ("syntax_error", 2)
    assert [site["syntax"] for site in engine.call_sites("WinMain")] == ["read_code(show)"]
    assert [tag["node_id"] for tag in engine.attack_surface()] == [r"program\.c:wWinMain"]


def test_fixed_arity_distinguishes_void_unnamed_and_expanded_lists(tmp_path: Path) -> None:
    source = tmp_path / "program.c"
    source.write_text("""#define PAIR int first, int second
int empty(void) { return 0; }
int unnamed(int) { return 1; }
int named(int n) { return n; }
int pair(PAIR) { return first + second; }
""")
    graph = parse_file(str(source))
    assert not graph.parse_diagnostics
    cache = DeclarationCache()
    for name, parameters, count in (
        ("empty", [], 0),
        ("unnamed", [], 1),
        ("named", ["n"], 1),
        ("pair", ["first", "second"], 2),
    ):
        unit = graph.nodes[f"program:{name}"]
        assert [parameter.name for parameter in unit.parameters] == parameters
        node = cache.declaration(unit)
        assert node is not None
        assert fixed_parameter_count(node, len(unit.parameters)) == count
