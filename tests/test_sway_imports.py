"""Bind only the selected Sway module behind an import or qualified use."""

from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_PUBLIC = "library;\npub fn alpha(n: u64) -> u64 { n }\n"
_OTHER = "library;\npub fn picked(n: bool) -> bool { n }\npub fn alpha(n: bool) -> bool { n }\n"


@pytest.mark.parametrize(
    ("declaration", "callee"),
    [
        ("use lib::alpha;", "alpha"),
        ("use lib::alpha as picked;", "picked"),
        ("use lib::{alpha as picked};", "picked"),
        ("pub use lib::{alpha};", "alpha"),
        ("use ::lib::alpha as picked;", "picked"),
        ("use lib::*;", "alpha"),
        ("", "::lib::alpha"),
        ("", "lib::alpha"),
    ],
)
def test_import_survives_a_namesake_in_an_unrelated_module(
    tmp_path: Path, declaration: str, callee: str
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "pair.sw").write_text(
        "library;\nmod lib;\n"
        f"{declaration}\npub fn route() -> u64 {{ {callee}(7) }}\n"
        "fn steady() -> u64 { local(8) }\nfn local(n: u64) -> u64 { n }\n"
    )
    (src / "lib.sw").write_text(_PUBLIC)
    for decoy in (False, True):
        if decoy:
            (src / "other.sw").write_text(_OTHER)
        graph = parse_directory(str(tmp_path), "auto", strict=True)
        calls = {e.source_id: e for e in graph.edges if e.kind == EdgeKind.CALLS}
        route = calls["src.pair:route"]
        assert route.target_id == "src.lib:alpha"
        assert route.confidence == EdgeConfidence.INFERRED
        assert route.location is not None
        assert route.location.start_line == 4
        assert calls["src.pair:steady"].target_id == "src.pair:local"
        engine = QueryEngine.from_graph(graph)
        (site,) = engine.call_sites(route.source_id)
        assert site["syntax"] == f"{callee}(7)"
        assert site["arguments"][0]["expression"] == "7"
        assert [b["target_id"] for b in site["bindings"]] == [route.target_id]
        assert site["location"]["start_line"] == 4
        assert [e.target_id for e in graph.edges if e.kind == EdgeKind.IMPORTS] == (
            [declaration.split("use ")[1].rstrip(";")] if declaration else []
        )


@pytest.mark.parametrize(
    ("module", "declaration", "body", "provider"),
    [
        ("", "", "picked(7)", _PUBLIC),
        ("", "use lib::alpha as picked;", "picked(7)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked;", "picked(7)", ""),
        ("mod lib;", "use lib::alpha as picked;", "picked(7)", _PUBLIC.replace("pub ", "")),
        (
            "mod lib;",
            "use lib::alpha as picked;",
            "picked(7)",
            _PUBLIC.replace("library", "script"),
        ),
        ("mod lib;", "use lib::alpha as picked;", "picked(7, 8)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked;", "self.picked(7)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked;", "obj.picked(7)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked;", "use other::picked; picked(7)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked; use other::picked;", "picked(7)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked;", "picked(7)", _PUBLIC + _PUBLIC.split("\n")[1]),
        ("mod lib;", "use lib::alpha as picked;", "let picked = 0; picked(7)", _PUBLIC),
        ("mod lib;", "use lib::alpha as picked;", "let (a, picked) = (3, 4); picked(7)", _PUBLIC),
        ("mod lib;", "", "let ret = picked(7); use lib::alpha as picked; ret", _PUBLIC),
        ("mod lib;", "", "{ use lib::alpha as picked; }; picked(7)", _PUBLIC),
        ("mod lib; mod other;", "use lib::*; use other::*;", "alpha(7)", _PUBLIC),
    ],
)
def test_missing_ambiguous_or_out_of_scope_bindings_leave_a_proxy(
    tmp_path: Path, module: str, declaration: str, body: str, provider: str
) -> None:
    (tmp_path / "pair.sw").write_text(
        f"library; {module} {declaration}\npub fn route() -> u64 {{ {body} }}\n"
    )
    (tmp_path / "other.sw").write_text(_OTHER)
    if provider:
        (tmp_path / "lib.sw").write_text(provider)
    graph = parse_directory(str(tmp_path), "sway", strict=True)
    (call,) = (e for e in graph.edges if e.kind == EdgeKind.CALLS)
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.parametrize(
    ("declaration", "callee"),
    [
        ("use lib::alpha as picked;", "picked"),
        ("use lib::*;", "alpha"),
        ("use lib::alpha; use other::*;", "alpha"),
    ],
)
def test_import_scope_does_not_leak_between_functions(
    tmp_path: Path, declaration: str, callee: str
) -> None:
    (tmp_path / "pair.sw").write_text(
        "library; mod lib; mod other;\n"
        f"pub fn route() -> u64 {{ {declaration} {callee}(7) }}\n"
        f"fn outside() -> u64 {{ {callee}(8) }}\n"
    )
    (tmp_path / "lib.sw").write_text(_PUBLIC)
    (tmp_path / "other.sw").write_text(_OTHER)
    graph = parse_directory(str(tmp_path), "sway", strict=True)
    calls = {e.source_id: e for e in graph.edges if e.kind == EdgeKind.CALLS}
    assert calls["pair:route"].target_id == "lib:alpha"
    assert graph.nodes[calls["pair:outside"].target_id].kind == NodeKind.PROXY


def test_children_of_a_library_use_its_own_directory(tmp_path: Path) -> None:
    (tmp_path / "pair.sw").write_text("library; mod lib;\n")
    (tmp_path / "lib.sw").write_text(
        "library; mod leaf; use leaf::alpha as picked;\npub fn route() -> u64 { picked(7) }\n"
    )
    (tmp_path / "leaf.sw").write_text(_OTHER)
    (tmp_path / "lib").mkdir()
    for present in (False, True):
        if present:
            (tmp_path / "lib/leaf.sw").write_text(_PUBLIC)
        graph = parse_directory(str(tmp_path), "sway", strict=True)
        (call,) = (e for e in graph.edges if e.kind == EdgeKind.CALLS)
        assert call.source_id == "lib:route"
        if present:
            assert call.target_id == "lib.leaf:alpha"
        else:
            assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.parametrize(
    ("declaration", "callee"),
    [("", "lib::leaf::alpha"), ("use lib::{leaf::alpha as picked};", "picked")],
)
def test_nested_path_requires_a_public_intermediate_module(
    tmp_path: Path, declaration: str, callee: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    Path("pair.sw").write_text(
        f"library; mod lib; {declaration}\npub fn route() -> u64 {{ {callee}(7) }}\n"
    )
    Path("lib").mkdir()
    Path("lib/leaf.sw").write_text(_PUBLIC)
    Path("leaf.sw").write_text(_OTHER)
    for public in (True, False):
        Path("lib.sw").write_text("library; " + ("pub " if public else "") + "mod leaf;\n")
        graph = parse_directory(".", "sway", strict=True)
        (call,) = (e for e in graph.edges if e.kind == EdgeKind.CALLS)
        assert call.source_id == "pair:route"
        if public:
            assert call.target_id == "lib.leaf:alpha"
        else:
            assert graph.nodes[call.target_id].kind == NodeKind.PROXY


def test_parameter_masks_an_import_only_in_its_own_function(tmp_path: Path) -> None:
    (tmp_path / "pair.sw").write_text(
        "library; mod lib; use lib::alpha as picked;\n"
        "fn masked(picked: u64) -> u64 { picked(7) }\n"
        "fn unmasked() -> u64 { picked(8) }\n"
        "fn initializer() -> u64 { let picked = picked(9); picked }\n"
    )
    (tmp_path / "lib.sw").write_text(_PUBLIC)
    graph = parse_directory(str(tmp_path), "sway", strict=True)
    calls = {e.source_id: e for e in graph.edges if e.kind == EdgeKind.CALLS}
    assert graph.nodes[calls["pair:masked"].target_id].kind == NodeKind.PROXY
    assert calls["pair:unmasked"].target_id == "lib:alpha"
    assert calls["pair:initializer"].target_id == "lib:alpha"


@pytest.mark.parametrize(
    ("declaration", "name"),
    [("use service::External as Api;", "Api"), ("", "service::External")],
)
def test_imported_contract_interface_uses_the_selected_declaration(
    tmp_path: Path, declaration: str, name: str
) -> None:
    (tmp_path / "pair.sw").write_text(
        "contract;\nmod service;\n"
        f"{declaration}\nimpl {name} for Contract {{ fn read() -> u64 {{ 1 }} }}\n"
        "abi Public { fn run() -> u64; }\nimpl Public for Contract { fn run() -> u64 { 2 } }\n"
    )
    for kind in ("abi", "pub trait", "abi"):
        (tmp_path / "service.sw").write_text(f"library; {kind} External {{ fn read() -> u64; }}\n")
        engine = QueryEngine.from_directory(str(tmp_path), language="sway")
        assert not engine.parse_diagnostics()
        selected = {
            e["node_id"] for e in engine.attack_surface() if e["node_id"].startswith("pair:")
        }
        expected = {"pair:Public.run"}
        if kind == "abi":
            expected.add(f"pair:{name}.read")
        assert selected == expected
