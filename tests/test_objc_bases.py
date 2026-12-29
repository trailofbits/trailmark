"""Resolve written Objective-C bases without confusing protocols and classes."""

from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.graph import CodeGraph
from trailmark.models.nodes import NodeKind, NodeOrigin
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_ROOT = "__attribute__((objc_root_class)) @interface Root\n@end\n"
_CHILD = "@interface Child : Root\n@end\n"
_PROTOCOL = "@protocol Marker\n@end\n"


def _parse(
    directory: Path,
    source: str,
    *,
    single: bool = False,
    suffix: str = "m",
    headers: dict[str, str] | None = None,
) -> CodeGraph:
    main = directory / f"Main.{suffix}"
    main.write_text(source)
    for file, body in (headers or {}).items():
        path = directory / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    graph = (
        parse_file(str(main), "objc", strict=True)
        if single
        else parse_directory(str(directory), "objc", strict=True)
    )
    assert not graph.parse_diagnostics
    return graph


def _bases(graph: CodeGraph) -> list[tuple[str, str, str]]:
    result = []
    for edge in graph.edges:
        if edge.kind not in {EdgeKind.INHERITS, EdgeKind.IMPLEMENTS}:
            continue
        assert edge.confidence == EdgeConfidence.INFERRED
        target = graph.nodes[edge.target_id]
        assert target.origin == NodeOrigin.SOURCE and edge.location is not None
        loc = edge.location
        assert loc.file_path == graph.nodes[edge.source_id].location.file_path
        line = Path(loc.file_path).read_bytes().splitlines()[loc.start_line - 1]
        assert line[loc.start_col : loc.end_col] == target.name.encode()
        result.append((edge.source_id, edge.kind.value, edge.target_id))
    return sorted(result)


@pytest.mark.parametrize("suffix", ["m", "mm"])
def test_editing_one_class_header_changes_only_its_superclass(tmp_path: Path, suffix: str) -> None:
    source = _ROOT + _ROOT.replace("Root", "Other") + _CHILD.replace("Child", "Peer")
    before = _parse(tmp_path, source + _CHILD, suffix=suffix, single=True)
    peer = ("Main:Peer", "inherits", "Main:Root")
    assert _bases(before) == [("Main:Child", "inherits", "Main:Root"), peer]
    after = _parse(tmp_path, source + _CHILD.replace("Root", "Other"), suffix=suffix, single=True)
    assert _bases(after) == [("Main:Child", "inherits", "Main:Other"), peer]
    saved = QueryEngine.from_snapshot(QueryEngine.from_graph(after).to_snapshot())
    diff = saved.diff_against(QueryEngine.from_graph(before))
    for change, target in (("removed", "Main:Root"), ("added", "Main:Other")):
        (edge,) = diff["edges"][change]
        assert (edge["source"], edge["kind"], edge["target"]) == ("Main:Child", "inherits", target)


@pytest.mark.parametrize("suffix", ["m", "mm"])
@pytest.mark.parametrize("directive", ["import", "include"])
def test_moved_header_uses_the_earlier_selected_path(
    tmp_path: Path, suffix: str, directive: str
) -> None:
    source = f'#{directive} "Real/Root.h"\n' + _CHILD + "@implementation Child\n@end\n"
    graph = _parse(
        tmp_path,
        source,
        suffix=suffix,
        headers={
            "Real/Root.h": "#ifndef ROOT_H\n#define ROOT_H\n" + _ROOT + "#endif\n",
            "Other/Root.h": _ROOT,
            "Root.m": '#import "Real/Root.h"\n@implementation Root\n@end\n',
        },
    )
    assert _bases(graph) == [(rf"Main\.{suffix}:Child", "inherits", r"Real.Root\.h:Root")]


def test_umbrella_import_retains_the_explicit_header_owner(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        '#import "Umbrella.h"\n@implementation Child\n@end\n',
        headers={
            "Umbrella.h": '#import "Child.h"\n',
            "Child.h": '#import "Types.h"\n' + _CHILD,
            "Types.h": '#import "Root.h"\n',
            "Root.h": _ROOT,
        },
    )
    assert _bases(graph) == [(r"Child\.h:Child", "inherits", r"Root\.h:Root")]


@pytest.mark.parametrize(
    "source",
    [
        _CHILD,
        "@class Root;\n" + _CHILD,
        _CHILD + _ROOT,
        _CHILD + '#import "Root.h"\n',
        '#import "Root.h"\n#import "Duplicate.h"\n' + _CHILD,
        '#if USE_ROOT\n#import "Root.h"\n#endif\n' + _CHILD,
        "#if USE_ROOT\n" + _ROOT + "#endif\n" + _CHILD,
        _ROOT + "#define Root Other\n" + _CHILD,
        "@interface Root (Extra)\n@end\n" + _CHILD,
        _ROOT + _ROOT + _CHILD,
        "@interface Child : Child\n@end\n",
    ],
)
def test_missing_late_or_conflicting_interfaces_do_not_supply_a_base(
    tmp_path: Path, source: str
) -> None:
    graph = _parse(tmp_path, source, headers={"Root.h": _ROOT, "Duplicate.h": _ROOT})
    assert _bases(graph) == []


@pytest.mark.parametrize("declaration", ["", _CHILD])
def test_explicit_implementation_base_does_not_duplicate_the_interface(
    tmp_path: Path, declaration: str
) -> None:
    graph = _parse(tmp_path, _ROOT + declaration + "@implementation Child : Root\n@end\n")
    assert _bases(graph) == [(r"Main\.m:Child", "inherits", r"Main\.m:Root")]


def test_conflicting_implementation_base_cannot_override_the_interface(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        _ROOT + _ROOT.replace("Root", "Other") + _CHILD + "@implementation Child : Other\n@end\n",
    )
    assert _bases(graph) == []


def test_conflicting_implementation_does_not_add_a_second_base_to_a_header(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        '#import "Child.h"\n'
        + _ROOT.replace("Root", "Other")
        + "@implementation Child : Other\n@end\n",
        headers={"Child.h": _ROOT + _CHILD},
    )
    assert _bases(graph) == [(r"Child\.h:Child", "inherits", r"Child\.h:Root")]


@pytest.mark.parametrize("include", [False, True])
def test_earlier_implementation_supplies_an_implicit_interface_only_as_a_fallback(
    tmp_path: Path, include: bool
) -> None:
    prefix = '#import "Root.h"\n' if include else ""
    graph = _parse(
        tmp_path, prefix + "@implementation Root\n@end\n" + _CHILD, headers={"Root.h": _ROOT}
    )
    target = r"Root\.h:Root" if include else r"Main\.m:Root"
    assert _bases(graph) == [(r"Main\.m:Child", "inherits", target)]


def test_late_macro_does_not_rewrite_an_earlier_base(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        _ROOT
        + _ROOT.replace("Root", "Other")
        + _CHILD
        + "#define Root Other\n"
        + _CHILD.replace("Child", "Peer"),
    )
    assert _bases(graph) == [(r"Main\.m:Child", "inherits", r"Main\.m:Root")]


def test_category_cannot_adopt_a_protocol_for_an_unavailable_owner(tmp_path: Path) -> None:
    graph = _parse(tmp_path, _PROTOCOL + "@interface Root (Extras) <Marker>\n@end\n" + _ROOT)
    assert _bases(graph) == []


def test_duplicate_source_declarations_cannot_supply_a_unique_base(tmp_path: Path) -> None:
    graph = _parse(tmp_path, _ROOT + _CHILD + _CHILD)
    assert _bases(graph) == []


def test_class_and_protocol_of_the_same_name_keep_separate_identities(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        "@protocol Root\n- (void)run;\n@optional\n+ (void)clear;\n@required\n- (void)read;\n@end\n"
        + _ROOT
        + "@interface Child : Root <Root>\n- (void)read;\n@end\n"
        "@implementation Child\n- (void)read {}\n- (void)run { [self read]; }\n@end\n"
        "Root *identity(Root *x) { return x; }\n",
        single=True,
    )
    assert _bases(graph) == [
        ("Main:Child", "implements", "Main:@protocol(Root)"),
        ("Main:Child", "inherits", "Main:Root"),
    ]
    assert graph.nodes["Main:Root"].kind == NodeKind.CLASS
    assert graph.nodes["Main:@protocol(Root)"].kind == NodeKind.INTERFACE
    assert graph.nodes["Main:@protocol(Root)"].name == "Root"
    required = {"objc_method_definition": False, "executable": False}
    assert {
        edge.target_id: dict(graph.nodes[edge.target_id].attributes)
        for edge in graph.edges
        if edge.kind == EdgeKind.CONTAINS and edge.source_id == "Main:@protocol(Root)"
    } == {
        "Main:@protocol(Root).run": required,
        "Main:@protocol(Root).+clear": {**required, "objc_optional": True},
        "Main:@protocol(Root).read": required,
    }
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert (call.source_id, call.target_id) == ("Main:Child.run", "Main:Child.read")
    assert call.confidence == EdgeConfidence.INFERRED


@pytest.mark.parametrize("with_class", [True, False])
def test_protocol_cannot_steal_a_class_pointer_type_reference(
    tmp_path: Path, with_class: bool
) -> None:
    graph = _parse(
        tmp_path,
        '#import "Types.h"\nMarker *identity(Marker *x) { return x; }\n',
        headers={"Types.h": _PROTOCOL + (_ROOT.replace("Root", "Marker") if with_class else "")},
    )
    assert graph.nodes[r"Types\.h:@protocol(Marker)"].kind == NodeKind.INTERFACE
    uses = [e.target_id for e in graph.edges if e.kind == EdgeKind.TYPE_USES]
    assert uses == ([r"Types\.h:Marker"] if with_class else [])


@pytest.mark.parametrize("suffix", ["h", "m", "mm"])
def test_only_the_class_implementation_can_supply_a_delegate_entrypoint(
    tmp_path: Path, suffix: str
) -> None:
    selector = "applicationDidFinishLaunching:"
    signature = f"- (void){selector}(id)n"
    source = (
        f"@protocol AppEvents\n{signature};\n@optional\n- (void)main;\n@end\n"
        "__attribute__((objc_root_class)) @interface App <AppEvents>\n@end\n"
        f"@implementation App\n{signature} {{}}\n@end\n"
    )
    graph = _parse(tmp_path, source, suffix=suffix)
    module = rf"Main\.{suffix}"
    method = f"{module}:@protocol(AppEvents).{selector}"
    assert graph.nodes[method].kind == NodeKind.METHOD
    engine = QueryEngine.from_directory(str(tmp_path), language="objc", strict=True)
    assert [entry["node_id"] for entry in engine.attack_surface()] == [f"{module}:App.{selector}"]
    assert engine.entrypoint_evidence(method) == []
    assert engine.entrypoint_evidence(f"{module}:@protocol(AppEvents).main") == []


def test_protocol_adoption_uses_its_own_namespace_across_headers(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        '#import "Types.h"\n@protocol Both <Root, Marker>\n@end\n'
        "@interface Child : Root <Both, Marker>\n@end\n",
        headers={"Types.h": _ROOT + "@protocol Root\n@end\n" + _PROTOCOL},
    )
    assert _bases(graph) == [
        (r"Main\.m:@protocol(Both)", "inherits", r"Types\.h:@protocol(Marker)"),
        (r"Main\.m:@protocol(Both)", "inherits", r"Types\.h:@protocol(Root)"),
        (r"Main\.m:Child", "implements", r"Main\.m:@protocol(Both)"),
        (r"Main\.m:Child", "implements", r"Types\.h:@protocol(Marker)"),
        (r"Main\.m:Child", "inherits", r"Types\.h:Root"),
    ]


@pytest.mark.parametrize("category", ["(Extras)", "()"])
def test_category_and_extension_can_add_protocols_without_creating_a_class_base(
    tmp_path: Path, category: str
) -> None:
    graph = _parse(
        tmp_path,
        _ROOT + _PROTOCOL + f"@interface Root {category} <Marker>\n@end\n",
        single=True,
    )
    assert _bases(graph) == [("Main:Root", "implements", "Main:@protocol(Marker)")]


def test_generic_parameter_and_type_argument_are_not_protocol_adoptions(tmp_path: Path) -> None:
    graph = _parse(
        tmp_path,
        _ROOT + _PROTOCOL + "@protocol Root\n@end\n"
        "@interface Box<Marker> : Root\n@end\n"
        "@interface Item : Box<Root *> <Marker>\n@end\n",
        single=True,
    )
    assert _bases(graph) == [
        ("Main:Box", "inherits", "Main:Root"),
        ("Main:Item", "implements", "Main:@protocol(Marker)"),
        ("Main:Item", "inherits", "Main:Box"),
    ]


@pytest.mark.parametrize("forward", ["", "@protocol Marker;\n"])
def test_protocol_requires_a_visible_name_and_an_inspected_definition(
    tmp_path: Path, forward: str
) -> None:
    before = _ROOT + forward + "@interface Child : Root <Marker>\n@end\n"
    uninspected = _parse(tmp_path, before, single=True)
    inspected = _parse(tmp_path, before + _PROTOCOL, single=True)
    base = ("Main:Child", "inherits", "Main:Root")
    assert _bases(uninspected) == [base]
    expected = [("Main:Child", "implements", "Main:@protocol(Marker)")] if forward else []
    assert _bases(inspected) == [*expected, base]
