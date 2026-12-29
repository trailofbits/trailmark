"""A Solidity base import determines the owner of both methods and modifiers."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_BASE = """contract Base {
    modifier guard(uint n) { require(n > 0); _; }
    function alpha(uint n) internal pure returns (uint) { return n; }
}
"""
_ALIAS = 'import {Base as Parent} from "./Base.sol";'
_NAMESPACE = 'import * as Types from "./Base.sol";'
_OWNER = "Pair:Pair.route"


def _project(
    root: Path,
    imports: str,
    base: str = "Parent",
    qualifier: str = "",
    *,
    language: str = "solidity",
) -> CodeGraph:
    (root / "Pair.sol").write_text(
        imports + "\n"
        f"contract Pair is {base} {{\n"
        f"    function route() external pure {qualifier}guard(7) returns (uint) {{\n"
        "        return alpha(8) + super.alpha(9);\n"
        "    }\n"
        "    function steady() external pure returns (uint) { return local(10); }\n"
        "    function local(uint n) internal pure returns (uint) { return n; }\n"
        "}\n"
    )
    graph = parse_directory(str(root), language, strict=True)
    assert not graph.parse_diagnostics
    return graph


def _check_calls(graph: CodeGraph, *, resolved: bool, qualifier: str = "") -> QueryEngine:
    query = QueryEngine.from_graph(graph)
    sites = query.call_sites(_OWNER)
    assert [s["syntax"] for s in sites] == [qualifier + "guard(7)", "alpha(8)", "super.alpha(9)"]
    assert [s["arguments"][0]["expression"] for s in sites] == ["7", "8", "9"]
    assert [s["location"]["start_line"] for s in sites] == [3, 4, 4]
    calls = [
        edge for edge in graph.edges if edge.kind == EdgeKind.CALLS and edge.source_id == _OWNER
    ]
    assert len(calls) == 3
    for site, member in zip(sites, ["guard", "alpha", "alpha"], strict=True):
        (binding,) = site["bindings"]
        target = f"Base:Base.{member}"
        if resolved:
            assert binding == {"target_id": target, "confidence": "inferred"}
            assert query.paths_between(_OWNER, target) == [[_OWNER, target]]
        else:
            assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY
            assert binding["confidence"] == (
                "certain" if site["syntax"] == "alpha(8)" else "uncertain"
            )
            assert not query.paths_between(_OWNER, target)
        assert not query.paths_between(_OWNER, f"Other:Parent.{member}")
    (control,) = query.call_sites("Pair:Pair.steady")
    assert control["bindings"] == [
        {"target_id": "Pair:Pair.local", "confidence": "certain" if resolved else "inferred"}
    ]
    return query


@pytest.mark.parametrize("language", ["solidity", "auto"])
def test_moving_an_imported_base_out_of_scope_retracts_only_its_calls(
    tmp_path: Path, language: str
) -> None:
    provider = tmp_path / "Base.sol"
    provider.write_text(_BASE)
    (tmp_path / "Other.sol").write_text(_BASE.replace("Base", "Parent"))
    valid = _project(tmp_path, _ALIAS, language=language)
    (base,) = [edge for edge in valid.edges if edge.kind == EdgeKind.INHERITS]
    assert (base.source_id, base.target_id, base.confidence) == (
        "Pair:Pair",
        "Base:Base",
        EdgeConfidence.INFERRED,
    )
    before = _check_calls(valid, resolved=True)
    assert not before.unresolved_relationships()

    (tmp_path / "vendor").mkdir()
    provider.rename(tmp_path / "vendor/Base.sol")
    excluded = _project(tmp_path, _ALIAS.replace("./Base", "./vendor/Base"), language=language)
    assert excluded.source_file_counts == {"solidity": 2}
    after = _check_calls(excluded, resolved=False)
    (relationship,) = after.unresolved_relationships()
    assert relationship["kind"] == "inherits"
    assert relationship["missing_target"] and not relationship["missing_source"]
    restored = QueryEngine.from_snapshot(after.to_snapshot())
    assert restored.call_sites(_OWNER) == after.call_sites(_OWNER)
    assert restored.unresolved_relationships() == [relationship]
    removed = restored.diff_against(before)["edges"]["removed"]
    assert {edge["target"] for edge in removed if edge["source"] == _OWNER} == {
        "Base:Base.alpha",
        "Base:Base.guard",
    }


@pytest.mark.parametrize(
    ("imports", "base"),
    [
        ('import {Base as Parent} from "./missing.sol";', "Parent"),
        ('import {Parent} from "./missing.sol";', "Parent"),
        ('import {Base as Parent} from "@pkg/source.sol";', "Parent"),
        ('import "./missing.sol";', "Parent"),
        (_ALIAS + ' import {Parent} from "./Other.sol";', "Parent"),
        ('import {Parent} from "./Other.sol"; ' + _ALIAS, "Parent"),
        (_ALIAS + ' import {Base as Parent} from "./missing.sol";', "Parent"),
        (_ALIAS + ' import * as Parent from "./Other.sol";', "Parent"),
        ('import * as Types from "./missing.sol";', "Types.Base"),
        (_NAMESPACE + ' import * as Types from "./Types.sol";', "Types.Base"),
    ],
)
def test_missing_and_conflicting_imports_never_select_an_unrelated_base(
    tmp_path: Path, imports: str, base: str
) -> None:
    (tmp_path / "Base.sol").write_text(_BASE)
    (tmp_path / "Other.sol").write_text(_BASE.replace("Base", "Parent"))
    (tmp_path / "Types.sol").write_text(_BASE)
    graph = _project(tmp_path, imports, base)
    (edge,) = [e for e in graph.edges if e.kind == EdgeKind.INHERITS]
    assert edge.target_id == f"Pair:{base}"
    assert edge.target_id not in graph.nodes
    _check_calls(graph, resolved=False)


@pytest.mark.parametrize(
    ("imports", "base", "qualifier"),
    [
        (_ALIAS + " " + _ALIAS, "Parent", ""),
        ('import "./Base.sol"; import "./Base.sol";', "Base", "Base."),
        (_ALIAS, "Parent", "Parent."),
        (_NAMESPACE, "Types.Base", "Types.Base."),
        ('import "./Base.sol" as Types;', "Types.Base", "Types.Base."),
        ('import {Base as Safety, Base as Parent} from "./Base.sol";', "Parent", "Safety."),
        (_ALIAS + ' import "./Extra.sol";', "Parent", "Parent."),
    ],
)
def test_import_spelling_selects_the_same_owner_for_qualified_modifiers(
    tmp_path: Path, imports: str, base: str, qualifier: str
) -> None:
    (tmp_path / "Base.sol").write_text(_BASE)
    (tmp_path / "Other.sol").write_text(_BASE.replace("Base", "Parent"))
    (tmp_path / "Extra.sol").write_text("contract Extra {}")
    graph = _project(tmp_path, imports, base, qualifier)
    _check_calls(graph, resolved=True, qualifier=qualifier)


@pytest.mark.parametrize(
    ("extra", "qualifier"),
    [
        ("", "Base."),
        ('import {Foreign as Base} from "./Foreign.sol";', "Base."),
        ('import {Foreign as Safety} from "./Foreign.sol";', "Safety."),
    ],
)
def test_qualified_modifier_must_name_a_visible_ancestor(
    tmp_path: Path, extra: str, qualifier: str
) -> None:
    (tmp_path / "Base.sol").write_text(_BASE)
    (tmp_path / "Foreign.sol").write_text(_BASE.replace("Base", "Foreign"))
    graph = _project(tmp_path, _ALIAS + extra, qualifier=qualifier)
    (modifier,) = [edge for edge in graph.edges if dict(edge.attributes).get("modifier_name")]
    assert dict(modifier.attributes)["modifier_name"] == f"{qualifier}guard"
    assert graph.nodes[modifier.target_id].kind == NodeKind.PROXY
    assert modifier.confidence == EdgeConfidence.UNCERTAIN
    assert not QueryEngine.from_graph(graph).paths_between(_OWNER, "Base:Base.guard")


def test_plain_import_cannot_displace_a_local_qualified_modifier(tmp_path: Path) -> None:
    (tmp_path / "Extra.sol").write_text("contract Extra {}")
    graph = _project(tmp_path, 'import "./Extra.sol"; ' + _BASE, "Base", "Base.")
    (modifier,) = [e for e in graph.edges if dict(e.attributes).get("modifier_name")]
    assert modifier.target_id == "Pair:Base.guard"
    assert modifier.confidence == EdgeConfidence.INFERRED


def test_modifier_alias_can_name_an_inspected_indirect_ancestor(tmp_path: Path) -> None:
    (tmp_path / "Base.sol").write_text(_BASE)
    (tmp_path / "Extra.sol").write_text(
        'import {Base} from "./Base.sol"; contract Middle is Base {}'
    )
    graph = _project(
        tmp_path,
        'import {Middle as Parent} from "./Extra.sol"; import {Base as Safety} from "./Base.sol";',
        qualifier="Safety.",
    )
    _check_calls(graph, resolved=True, qualifier="Safety.")


def test_renaming_a_base_hides_its_original_spelling(tmp_path: Path) -> None:
    (tmp_path / "Base.sol").write_text(_BASE)
    graph = _project(tmp_path, _ALIAS, "Base")
    _check_calls(graph, resolved=False)
