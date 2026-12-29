"""libuv's callback argument binds one same-file definition at its source site."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_READ = "uv_stream_t *stream, ssize_t count, const uv_buf_t *buf"
_LISTEN = "uv_stream_t *stream, int status"


def _query(folder: Path, language: str, source: str) -> QueryEngine:
    (folder / f"stream.{language}").write_text(source)
    q = QueryEngine.from_directory(str(folder), language=language)
    assert not q.parse_diagnostics()
    return q


def _registrations(engine: QueryEngine) -> list[dict]:
    return [m for m in engine.entrypoint_evidence() if m["rule"] == "libuv.stream"]


@pytest.mark.parametrize("language", ["c", "cpp"])
@pytest.mark.parametrize(
    ("api", "second", "signature"),
    [
        ("uv_read_start", "allocate", _READ),
        ("uv_read_start", "allocate", "uv_stream_t *, ssize_t, const uv_buf_t *"),
        ("uv_read_start", "allocate", "uv_stream_t *, ssize_t count, const uv_buf_t *"),
        (
            "uv_read_start",
            "allocate",
            "uv_stream_t *const s, const ssize_t count, uv_buf_t const *b",
        ),
        ("uv_read_start", "allocate", "uv_stream_t *s, ssize_t count, const uv_buf_t buf[]"),
        ("uv_listen", "1", _LISTEN),
        ("uv_listen", "1", "uv_stream_t (*s), int status"),
        ("uv_listen", "1", "uv_stream_t *, int"),
        ("uv_listen", "1", "uv_stream_t *, int /* ... */ status"),
    ],
)
def test_libuv_keeps_handler_ownership_after_removing_names_or_adding_groups(
    tmp_path: Path, language: str, api: str, second: str, signature: str
) -> None:
    sites = [
        f"{api}(s, {second}, {handler})"
        for handler in ("serve", "(( /* chosen */ spare ))", "( & (serve) )")
    ]
    source = f"""#include <uv.h>
static void serve({signature}) {{}}
static void spare({signature}) {{}}
void setup(uv_stream_t *s) {{
    {sites[0]};
    {sites[1]};
    {sites[2]};
}}
"""
    engine = _query(tmp_path, language, source)
    module = rf"stream\.{language}:"
    for q in (engine, QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)):
        assert {s["node_id"] for s in q.attack_surface()} == {module + "serve", module + "spare"}
        marks = _registrations(q)
        assert len(marks) == 3
        for line, (mark, site, name) in enumerate(
            zip(marks, sites, ("serve", "spare", "serve"), strict=True), 5
        ):
            assert mark["node_id"] == module + name
            assert mark["source_id"] == module + "setup"
            assert mark["symbol"] == name
            assert (mark["binding"], mark["reported"]) == ("resolved", True)
            assert mark["details"] == {"registrar": api}
            assert mark["unresolved"] == ["runtime_activation"]
            assert mark["location"] == {
                "file_path": str(tmp_path / f"stream.{language}"),
                "start_line": line,
                "start_col": 4,
                "end_line": line,
                "end_col": 4 + len(site),
            }
            assert not q.paths_between(module + "setup", module + name)


@pytest.mark.parametrize("language", ["c", "cpp"])
@pytest.mark.parametrize(
    ("api", "second", "result", "signature"),
    [
        ("uv_listen", "1", "void", _LISTEN + ", int"),
        ("uv_listen", "1", "void", _LISTEN + ", ..."),
        ("uv_listen", "1", "void", "uv_stream_t **stream, int status"),
        ("uv_listen", "1", "void", "const uv_stream_t *stream, int status"),
        ("uv_listen", "1", "void", "uv_stream_t *stream, int *status"),
        ("uv_listen", "1", "void *", _LISTEN),
        ("uv_read_start", "allocate", "void", _READ + ", ..."),
        ("uv_read_start", "allocate", "void", _READ + ", int"),
        ("uv_read_start", "allocate", "void", _READ.replace("const ", "")),
        ("uv_read_start", "allocate", "void", _READ.replace("ssize_t count", "ssize_t *count")),
        ("uv_read_start", "allocate", "void", _READ.replace("*buf", "**buf")),
        ("uv_read_start", "allocate", "void *", _READ),
    ],
)
def test_libuv_rejects_incompatible_callback_declarators(
    tmp_path: Path, language: str, api: str, second: str, result: str, signature: str
) -> None:
    body = "return 0;" if result == "void *" else ""
    q = _query(
        tmp_path,
        language,
        f"""#include <uv.h>
static {result} serve({signature}) {{ {body} }}
void setup(uv_stream_t *s) {{
    {api}(s, {second}, serve);
}}
""",
    )
    assert not q.attack_surface()
    assert [
        (m["symbol"], m["node_id"], m["binding"], m["reported"], m["unresolved"])
        for m in _registrations(q)
    ] == [("serve", None, "unresolved", False, ["handler_binding", "runtime_activation"])]


@pytest.mark.parametrize("language", ["c", "cpp"])
def test_libuv_grouping_does_not_escape_shadowing_or_unwrap_computations(
    tmp_path: Path, language: str
) -> None:
    q = _query(
        tmp_path,
        language,
        """#include <uv.h>
static void serve(uv_stream_t *, int) {}
static void spare(uv_stream_t *, int) {}
void setup(uv_stream_t *s, uv_connection_cb serve) {
    uv_listen(s, 1, ((serve)));
    {
        uv_connection_cb spare = serve;
        uv_listen(s, 1, (spare));
    }
    uv_listen(s, 1, (s ? serve : spare));
    uv_listen(s, 1, (spare));
}
""",
    )
    target = rf"stream\.{language}:spare"
    assert [s["node_id"] for s in q.attack_surface()] == [target]
    assert [
        (m["location"]["start_line"], m["node_id"], m["binding"]) for m in _registrations(q)
    ] == [(5, None, "unresolved"), (8, None, "unresolved"), (11, target, "resolved")]


def test_cpp_grouped_libuv_registration_keeps_the_whole_call(tmp_path: Path) -> None:
    expression = "((uv_listen))(s, 1, serve)"
    q = _query(
        tmp_path,
        "cpp",
        f"""#include <uv.h>
static void serve({_LISTEN}) {{}}
void setup(uv_stream_t *s) {{
    {expression};
}}
""",
    )
    assert [
        (m["node_id"], m["location"]["start_col"], m["location"]["end_col"])
        for m in _registrations(q)
    ] == [(r"stream\.cpp:serve", 4, 4 + len(expression))]


def test_cpp_only_the_matching_overload_gets_the_registration(tmp_path: Path) -> None:
    for first, second, line in (("long", "int", 3), ("int", "long", 2)):
        q = _query(
            tmp_path,
            "cpp",
            f"""#include <uv.h>
static void serve(uv_stream_t *, {first}) {{}}
static void serve(uv_stream_t *, {second}) {{}}
void setup(uv_stream_t *s) {{ uv_listen(s, 1, &serve); }}
""",
        )
        target = rf"stream\.cpp:serve@{line}_0"
        assert [tag["node_id"] for tag in q.attack_surface()] == [target]
        assert [
            (m["node_id"], m["source_id"], m["location"]["start_line"]) for m in _registrations(q)
        ] == [(target, r"stream\.cpp:setup", 4)]
