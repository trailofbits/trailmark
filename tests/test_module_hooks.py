"""Implicit initialization candidates are source observations, not caller edges."""

from dataclasses import asdict
from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models import EdgeKind, SourceLocation
from trailmark.models.entrypoints import EntrypointEvidence
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _candidate(expected: EntrypointEvidence) -> dict[str, object]:
    return {
        **asdict(expected),
        "id": expected.id,
        "details": {},
        "arguments": [],
        "unresolved": list(expected.unresolved),
        "reported": False,
    }


def _engine(folder: Path, lang: str) -> QueryEngine:
    graph = parse_directory(str(folder), language=lang, strict=True)
    nodes, edges = set(graph.nodes), list(graph.edges)
    graph.entrypoints.update(detect_entrypoints(graph, str(folder)))
    evidence = dict(graph.entrypoint_evidence)
    assert detect_entrypoints(graph, str(folder)) == graph.entrypoints
    assert graph.entrypoint_evidence == evidence
    assert set(graph.nodes) == nodes
    assert graph.edges == edges
    assert not any(
        edge.kind in {EdgeKind.CALLS, EdgeKind.REFERENCES} and edge.target_id == fact.node_id
        for fact in evidence.values()
        if fact.rule in {"go.init", "erlang.on_load"}
        for edge in graph.edges
    )
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.entrypoint_evidence() == engine.entrypoint_evidence()
    return restored


def test_go_initializers_retain_each_site_and_callee_across_files(tmp_path: Path) -> None:
    path = tmp_path / "app.go"
    other = tmp_path / "other.go"
    first = "func init() { one() }"
    second = "func init(/* empty */) () { two() }"
    body = "package main\nfunc one() {}\nfunc two() {}\nfunc main() {}\n"
    path.write_text(body + first + "\n" + second + "\n")
    together = _engine(tmp_path, "go")
    path.write_text(body + second + "\n" + first + "\n")
    reordered = _engine(tmp_path, "go")
    path.write_text(body + first + "\n")
    other.write_text("package main\n" + second + "\n")
    split = _engine(tmp_path, "go")

    for engine, a, b in (
        (together, ("app:init@5_0", path, 5), ("app:init@6_0", path, 6)),
        (reordered, ("app:init@6_0", path, 6), ("app:init@5_0", path, 5)),
        (split, ("app:init", path, 5), ("other:init", other, 2)),
    ):
        assert [tag["node_id"] for tag in engine.attack_surface()] == ["app:main"]
        assert {site["node_id"] for site in engine.entrypoint_candidates()} == {a[0], b[0]}
        for (owner, file, line), text, callee in ((a, first, "app:one"), (b, second, "app:two")):
            [site] = engine.entrypoint_evidence(owner)
            expected = EntrypointEvidence(
                owner,
                "language",
                "go.init",
                SourceLocation(str(file), line, line, 0, len(text)),
                source_id=file.stem,
                symbol="init",
                unresolved=("build_selection", "package_initialization", "runtime_activation"),
            )
            assert site == _candidate(expected)
            assert engine.callers_of(owner) == []
            assert [unit["id"] for unit in engine.callees_of(owner)] == [callee]


def test_go_library_initializer_is_distinct_from_receiver_or_helper(tmp_path: Path) -> None:
    path = tmp_path / "lib.go"
    for name in ("init", "helper"):
        path.write_text(
            "package lib\ntype T struct{}\nfunc (T) init() {}\n"
            f"func {name}() {{}}\nfunc invoke(init func()) {{ init() }}\n"
        )
        engine = QueryEngine.from_directory(str(tmp_path), "go", strict=True)
        assert not engine.attack_surface()
        assert [f["node_id"] for f in engine.entrypoint_candidates()] == (
            ["lib:init"] if name == "init" else []
        )
        assert engine.entrypoint_evidence("lib:T.init") == []


@pytest.mark.parametrize(
    "signature",
    [
        "(int) {}",
        "(x ...int) {}",
        "() int { return 1 }",
        "() (n int) { return }",
        "[T any]() {}",
        "()",
    ],
)
def test_go_requires_a_parameterless_nongeneric_body(tmp_path: Path, signature: str) -> None:
    (tmp_path / "bad.go").write_text("package demo\nfunc init" + signature + "\n")
    engine = _engine(tmp_path, "go")
    assert not engine.entrypoint_evidence()


def test_erlang_loader_retargets_only_the_named_local_zero_arity(tmp_path: Path) -> None:
    path = tmp_path / "app.erl"
    other = tmp_path / "other.erl"
    other.write_text("-module(other).\nboot() -> ok.\nload() -> ok.\n")
    for name in ("boot", "load", None):
        marker = f"-on_load({name}/0)." if name else "% -on_load(boot/0)."
        path.write_text(
            f"-module(app).\n{marker}\n"
            "boot() -> first().\nboot(X) -> X.\nload() -> second().\n"
            "first() -> ok.\nsecond() -> ok.\n"
        )
        engine = _engine(tmp_path, "erlang")
        assert not engine.attack_surface()
        assert [u["id"] for u in engine.callees_of("app:boot/0")] == ["app:first/0"]
        assert [u["id"] for u in engine.callees_of("app:load/0")] == ["app:second/0"]
        if name is None:
            assert not engine.entrypoint_evidence()
            continue
        [site] = engine.entrypoint_candidates()
        expected = EntrypointEvidence(
            f"app:{name}/0",
            "language",
            "erlang.on_load",
            SourceLocation(str(path), 2, 2, 0, len(marker)),
            source_id="app",
            symbol=f"{name}/0",
            unresolved=("build_selection", "module_loading", "runtime_activation"),
        )
        assert site == _candidate(expected)
        assert engine.entrypoint_evidence(f"other:{name}/0") == []
        assert engine.entrypoint_evidence("app:boot/1") == []


@pytest.mark.parametrize(
    "directive",
    ["-on_load({boot,0}).", "-on_load('boot'/00).", "-'on_load'((boot/16#0)).", "-on_load boot/0."],
)
def test_erlang_export_is_independent_of_loader_evidence(tmp_path: Path, directive: str) -> None:
    (tmp_path / "app.erl").write_text(
        f"-module(app).\n{directive}\n-export([boot/0]).\nboot() -> ok.\n"
    )
    engine = _engine(tmp_path, "erlang")
    assert [tag["node_id"] for tag in engine.attack_surface()] == ["app:boot/0"]
    assert {(s["rule"], s["reported"]) for s in engine.entrypoint_evidence("app:boot/0")} == {
        ("source_pattern", True),
        ("erlang.on_load", True),
    }
    assert not engine.entrypoint_candidates()


@pytest.mark.parametrize(("name", "owner"), [("'boot'", "boot"), ("'Boot'", "'Boot'")])
def test_erlang_quoted_loader_declaration(tmp_path: Path, name: str, owner: str) -> None:
    (tmp_path / "app.erl").write_text(
        f"-module(app).\n-on_load({name}/0).\n{name}() -> ok.\nboot(X) -> X.\n"
    )
    engine = _engine(tmp_path, "erlang")
    (site,) = engine.entrypoint_candidates()
    assert (site["rule"], site["binding"], site["node_id"]) == (
        "erlang.on_load",
        "resolved",
        f"app:{owner}/0",
    )


def test_erlang_missing_local_loader_stays_unresolved(tmp_path: Path) -> None:
    (tmp_path / "app.erl").write_text(
        "-module(app).\n-on_load(boot/0).\n-import(other,[boot/0]).\nboot(X) -> X.\n"
    )
    (tmp_path / "other.erl").write_text("-module(other).\n-export([boot/0]).\nboot() -> ok.\n")
    engine = _engine(tmp_path, "erlang")
    [site] = engine.entrypoint_candidates()
    assert site["node_id"] is None
    assert site["binding"] == "unresolved"
    assert site["source_id"] == "app"
    assert site["symbol"] == "boot/0"
    assert site["rule"] == "erlang.on_load"
    assert "target_selection" in site["unresolved"]
    assert [s["rule"] for s in engine.entrypoint_evidence("other:boot/0")] == ["source_pattern"]


@pytest.mark.parametrize(
    "directive",
    [
        "-on_load(boot/1).",
        "-on_load(boot+0).",
        "-on_load(boot).",
        "-on_load({boot,1}).",
        "-on_load(boot/0).\n-on_load(boot/0).",
        "-custom(boot/0).",
    ],
)
def test_erlang_loader_must_be_one_literal_zero_arity_directive(
    tmp_path: Path, directive: str
) -> None:
    (tmp_path / "app.erl").write_text(f"-module(app).\n{directive}\nboot() -> ok.\nboot(X) -> X.\n")
    assert not _engine(tmp_path, "erlang").entrypoint_evidence()


def test_mixed_graph_keeps_distinct_initializer_owners(tmp_path: Path) -> None:
    (tmp_path / "app.go").write_text("package worker\nfunc init() {}\n")
    (tmp_path / "app.erl").write_text("-module(app).\n-on_load(init/0).\ninit() -> ok.\n")
    engine = _engine(tmp_path, "auto")
    assert {
        (site["rule"], site["source_id"], site["node_id"])
        for site in engine.entrypoint_candidates()
    } == {
        ("go.init", r"app\.go", r"app\.go:init"),
        ("erlang.on_load", "app", "app:init/0"),
    }


@pytest.mark.parametrize(
    "source",
    [
        "-on_load(boot/0).\n-module(app).\nboot() -> ok.\n",
        "-module(app).\nboot() -> ok.\n-on_load(boot/0).\n",
        "-module(app).\n-module(other).\n-on_load(boot/0).\nboot() -> ok.\n",
    ],
)
def test_erlang_loader_belongs_in_one_module_header(tmp_path: Path, source: str) -> None:
    (tmp_path / "app.erl").write_text(source)
    assert not _engine(tmp_path, "erlang").entrypoint_evidence()
