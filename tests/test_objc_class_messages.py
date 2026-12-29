"""Direct Objective-C class sends use the receiver and the complete plus selector."""

from pathlib import Path

import pytest

from trailmark.models import CodeEdge, CodeGraph, EdgeConfidence, EdgeKind, NodeKind
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_BOX = """__attribute__((objc_root_class))
@interface Box
@end
@implementation Box
+ (int)read { return 1; }
- (int)read { return 2; }
- (int)via { return [Box read] + [self read]; }
@end
"""


def _sends(graph: CodeGraph, source: str) -> list[CodeEdge]:
    return [
        edge
        for edge in graph.edges
        if edge.source_id == source and "objc_selector" in dict(edge.attributes)
    ]


def _unresolved(graph: CodeGraph, edge: CodeEdge) -> None:
    assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
    assert edge.confidence == EdgeConfidence.UNCERTAIN
    assert dict(edge.attributes)["binding_blocked"] is True


@pytest.mark.parametrize("extension", ["m", "mm"])
def test_explicit_class_and_instance_sends_keep_different_targets(
    tmp_path: Path, extension: str
) -> None:
    path = tmp_path / f"Case.{extension}"
    path.write_text(_BOX)
    graph = parse_file(str(path), "objc", strict=True)
    assert not graph.parse_diagnostics
    sends = _sends(graph, "Case:Box.via")
    assert [e.target_id for e in sends] == ["Case:Box.+read", "Case:Box.read"]
    assert [e.confidence for e in sends] == [EdgeConfidence.INFERRED] * 2
    assert [(e.location.start_line, e.location.start_col) for e in sends if e.location] == [
        (7, 20),
        (7, 33),
    ]
    assert all(dict(e.attributes)["binding_blocked"] is False for e in sends)
    assert not any(n.kind == NodeKind.PROXY for n in graph.nodes.values())
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites("Case:Box.via")
    assert [site["syntax"] for site in sites] == ["[Box read]", "[self read]"]
    for site, edge in zip(sites, sends, strict=True):
        assert site["bindings"] == [{"target_id": edge.target_id, "confidence": "inferred"}]
        assert [n["id"] for n in engine.callers_of(edge.target_id)] == ["Case:Box.via"]
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.call_sites("Case:Box.via") == sites

    path.write_text(_BOX.replace("[Box read]", "[self read]"))
    after = QueryEngine.from_graph(parse_file(str(path), "objc", strict=True))
    assert not after.paths_between("Case:Box.via", "Case:Box.+read")
    assert after.paths_between("Case:Box.via", "Case:Box.read")
    assert len(after.call_sites("Case:Box.via")) == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_receiver_full_selector_and_c_calls_survive_reordering(
    tmp_path: Path, reverse: bool
) -> None:
    path = tmp_path / "Methods.mm"
    declaration = """__attribute__((objc_root_class))
@interface Box
@end
@implementation Box
+ (int)send:(int)x { return x; }
+ (int)send:(int)x :(int)y { return y; }
+ (int)send:(int)x next:(int)y { return x+y; }
+ (int)send:(int)x last:(int)y { return x-y; }
@end
"""
    classes = [declaration, declaration.replace("Box", "Other")]
    if reverse:
        classes.reverse()
    path.write_text(
        "".join(classes)
        + """static int helper(void) { return 1; }
__attribute__((objc_root_class))
@interface Caller
@end
@implementation Caller
+ (int)run { return [Box send:helper() next:2] + [Other send:1 last:2]; }
@end
int plain(void) { return [Other send:1 next:2] + [Box send:1 :2] + [Box send:3]; }
"""
    )
    graph = parse_file(str(path), "objc", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert [(e.source_id, e.target_id, e.confidence.value) for e in calls] == [
        ("Methods:Caller.+run", "Methods:Box.+send:next:", "inferred"),
        ("Methods:Caller.+run", "Methods:helper", "certain"),
        ("Methods:Caller.+run", "Methods:Other.+send:last:", "inferred"),
        ("Methods:plain", "Methods:Other.+send:next:", "inferred"),
        ("Methods:plain", "Methods:Box.+send::", "inferred"),
        ("Methods:plain", "Methods:Box.+send:", "inferred"),
    ]
    assert not graph.entrypoints


@pytest.mark.parametrize(
    "body",
    [
        "{ id Box = 0; [Box read]; }",
        "for (id Box in items) { [Box read]; }",
        "for (id Box = 0; Box; ) { [Box read]; }",
        "@try {} @catch (id Box) { [Box read]; }",
        "@try {} @catch (Error *Box) { [Box read]; }",
    ],
)
def test_value_shadow_ends_with_its_scope(tmp_path: Path, body: str) -> None:
    path = tmp_path / "Scope.m"
    path.write_text(
        _BOX.replace(
            "- (int)via { return [Box read] + [self read]; }",
            f"- (int)via:(id)items {{ [Box read]; {body} return [Box read]; }}",
        )
    )
    graph = parse_file(str(path), "objc", strict=True)
    before, shadowed, after = _sends(graph, "Scope:Box.via:")
    assert before.target_id == after.target_id == "Scope:Box.+read"
    _unresolved(graph, shadowed)


@pytest.mark.parametrize(
    "declaration",
    [
        "- (int)via:(id)Box { return [Box read]; }",
        "+ (int)via:(id)Box { return [Box read]; }",
        "- (int)via:(id)Box { int (^b)(void) = ^{ return [Box read]; }; return 0; }",
        "- (int)via { int (^b)(id) = ^(id Box){ return [Box read]; }; return 0; }",
        "- (int)via { id Box; return [Box read]; }",
    ],
)
def test_value_receivers_block_class_lookup_in_methods_and_blocks(
    tmp_path: Path, declaration: str
) -> None:
    path = tmp_path / "Scope.m"
    path.write_text(_BOX.replace("- (int)via { return [Box read] + [self read]; }", declaration))
    graph = parse_file(str(path), "objc", strict=True)
    (send,) = [e for e in graph.edges if "objc_selector" in dict(e.attributes)]
    _unresolved(graph, send)


@pytest.mark.parametrize("return_type", ["int", "int *"])
def test_function_parameters_shadow_the_class_inside_captured_blocks(
    tmp_path: Path, return_type: str
) -> None:
    path = tmp_path / "Capture.m"
    path.write_text(
        _BOX
        + return_type
        + """ local(id Box) { int (^b)(void) = ^{ return [Box read]; }; [Box read]; return 0; }
int global(void) { int (^b)(void) = ^{ return [Box read]; }; return [Box read]; }
"""
    )
    graph = parse_file(str(path), "objc", strict=True)
    for function in ("local", "global"):
        sends = [
            e
            for e in graph.edges
            if e.source_id.startswith(f"Capture:{function}")
            and "objc_selector" in dict(e.attributes)
        ]
        assert len(sends) == 2
        assert sum(".$block@" in e.source_id for e in sends) == 1
        for send in sends:
            if function == "local":
                _unresolved(graph, send)
            else:
                assert send.target_id == "Capture:Box.+read"


@pytest.mark.parametrize(
    ("extension", "declaration", "destination"),
    [
        ("m", "Box *Box", "Ivars:Box.+read"),
        ("m", "id Box", "Ivars:Box.+read"),
        ("mm", "Box *Box", "Ivars:Box.read"),
        ("mm", "id Box", None),
    ],
)
def test_class_and_ivar_name_lookup_depends_on_the_source_dialect(
    tmp_path: Path, extension: str, declaration: str, destination: str | None
) -> None:
    path = tmp_path / f"Ivars.{extension}"
    path.write_text(
        _BOX
        + f"__attribute__((objc_root_class))\n@interface Owner {{ Box *other; {declaration}; }}\n"
        + """@end
@implementation Owner
- (int)run { return [Box read] + [other read]; }
+ (int)run { return [Box read]; }
@end
@interface Child : Owner
@end
@implementation Child
- (int)run { return [Box read]; }
@end
"""
    )
    graph = parse_file(str(path), "objc", strict=True)
    value, ordinary = _sends(graph, "Ivars:Owner.run")
    if destination is None:
        _unresolved(graph, value)
    else:
        assert value.target_id == destination
    assert ordinary.target_id == "Ivars:Box.read"
    (explicit,) = _sends(graph, "Ivars:Owner.+run")
    assert explicit.target_id == "Ivars:Box.+read"
    (inherited,) = _sends(graph, "Ivars:Child.run")
    if extension == "mm":
        _unresolved(graph, inherited)
    else:
        assert inherited.target_id == "Ivars:Box.+read"


def test_forward_declaration_introduces_the_name_at_its_source_position(tmp_path: Path) -> None:
    path = tmp_path / "Prior.m"
    path.write_text(
        "int before(void) { return [Box read]; }\n"
        "@class Other, Box;\n"
        "int after(void) { return [Box read]; }\n" + _BOX
    )
    graph = parse_file(str(path), "objc", strict=True)
    (before,) = _sends(graph, "Prior:before")
    (after,) = _sends(graph, "Prior:after")
    _unresolved(graph, before)
    assert after.target_id == "Prior:Box.+read"


def test_object_macro_replacing_the_receiver_blocks_direct_dispatch(tmp_path: Path) -> None:
    path = tmp_path / "Macro.m"
    path.write_text(_BOX + "#define Box obj\nint run(id obj) {return [Box read];}\n")
    graph = parse_file(str(path), "objc", strict=True)
    (send,) = _sends(graph, "Macro:run")
    _unresolved(graph, send)


@pytest.mark.parametrize("directive", ["#import", "#include"])
def test_only_prior_direct_imports_supply_class_visibility_and_link_to_one_body(
    tmp_path: Path, directive: str
) -> None:
    header = tmp_path / "Definitions.h"
    header.write_text("__attribute__((objc_root_class))\n@interface Box\n+ (int)read;\n@end\n")
    call = "int run(void) { return [Box read]; }\n"
    include = f'{directive} "Definitions.h"\n'
    (tmp_path / "Call.m").write_text(include + call)
    (tmp_path / "Late.m").write_text(call + include)
    (tmp_path / "Unrelated.m").write_text(call)
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    (signature,) = _sends(graph, r"Call\.m:run")
    assert signature.target_id == r"Definitions\.h:Box.+read"
    (tmp_path / "Box.m").write_text(
        include + "@implementation Box\n+ (int)read {return 3;}\n@end\n"
    )
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    (linked,) = _sends(graph, r"Call\.m:run")
    assert linked.target_id == r"Box\.m:Box.+read"
    assert linked.confidence == EdgeConfidence.INFERRED
    for file in ("Late", "Unrelated"):
        (unseen,) = _sends(graph, rf"{file}\.m:run")
        _unresolved(graph, unseen)

    (tmp_path / "Extra.m").write_text(
        include + "@implementation Box (Extra)\n+ (int)read {return 5;}\n@end\n"
    )
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    (conflict,) = _sends(graph, r"Call\.m:run")
    _unresolved(graph, conflict)


@pytest.mark.parametrize(
    "duplicate",
    [
        "@implementation Box\n+ (int)read { return 5; }\n@end",
        "@implementation Box (Extra)\n+ (int)read { return 5; }\n@end",
        "@interface Box : Other\n@end",
    ],
)
def test_directory_conflict_retracts_file_local_class_binding(
    tmp_path: Path, duplicate: str
) -> None:
    (tmp_path / "Case.m").write_text(_BOX.replace("@interface Box", "@interface Box : Base"))
    (tmp_path / "Conflict.m").write_text(duplicate + "\n")
    graph = parse_directory(str(tmp_path), "objc", strict=True)
    explicit, instance = _sends(graph, r"Case\.m:Box.via")
    _unresolved(graph, explicit)
    assert instance.target_id == r"Case\.m:Box.read"


def test_subclass_requires_its_own_plus_selector(tmp_path: Path) -> None:
    path = tmp_path / "Sub.m"
    source = (
        _BOX
        + """@interface Child : Box
@end
@implementation Child
- (int)read { return 3; }
@end
int run(void) { return [Child read] + [Box read]; }
"""
    )
    path.write_text(source)
    graph = parse_file(str(path), "objc", strict=True)
    child, parent = _sends(graph, "Sub:run")
    _unresolved(graph, child)
    assert parent.target_id == "Sub:Box.+read"

    path.write_text(source.replace("- (int)read { return 3; }", "+ (int)read { return 3; }"))
    graph = parse_file(str(path), "objc", strict=True)
    assert [e.target_id for e in _sends(graph, "Sub:run")] == ["Sub:Child.+read", "Sub:Box.+read"]


@pytest.mark.parametrize(
    "member",
    [
        "@interface Child : Mid\n+ (int)read;\n@end",
        "@interface Child : Mid\n@end\n"
        "@implementation Child (Extra)\n+ (int)read {return 3;}\n@end",
    ],
)
def test_signature_or_category_cannot_disambiguate_inherited_method(
    tmp_path: Path, member: str
) -> None:
    path = tmp_path / "Members.m"
    source = (
        _BOX + "@interface Mid : Box\n@end\n" + member + "\nint run(void) {return [Child read];}\n"
    )
    path.write_text(source)
    graph = parse_file(str(path), "objc", strict=True)
    (ambiguous,) = _sends(graph, "Members:run")
    _unresolved(graph, ambiguous)

    path.write_text(source.replace("Mid : Box", "Mid"))
    graph = parse_file(str(path), "objc", strict=True)
    (unique,) = _sends(graph, "Members:run")
    assert unique.target_id == "Members:Child.+read"


@pytest.mark.parametrize("extension", ["m", "mm"])
@pytest.mark.parametrize(
    "declaration",
    [
        "#define ARGS id PARAM\nint local(ARGS)",
        "#define MAKE(n) int n(id PARAM)\nMAKE(local)",
        "#define ENTRY int local(id PARAM)\nENTRY",
    ],
    ids=["parameters", "wrapper", "signature"],
)
def test_expanded_parameters_shadow_class_receivers_in_captured_blocks(
    tmp_path: Path, extension: str, declaration: str
) -> None:
    path = tmp_path / f"Case.{extension}"
    body = """ {
    int (^read)(void) = ^{ return [Box read]; };
    return [Box read];
}
int global(id value) { return [Box read]; }
"""
    for name in ("Box", "other"):
        path.write_text(_BOX + declaration.replace("PARAM", name) + body)
        graph = parse_file(str(path), "objc")
        expected = ["missing_syntax"] if "ENTRY" in declaration else []
        assert [d.kind for d in graph.parse_diagnostics] == expected
        local = graph.nodes["Case:local"]
        assert [p.name for p in local.parameters] == [name]
        (sibling,) = _sends(graph, "Case:global")
        assert sibling.target_id == "Case:Box.+read"
        engine = QueryEngine.from_graph(graph)
        for owner, line in (("Case:local", 12), ("Case:local.$block@11_24", 11)):
            (send,) = _sends(graph, owner)
            (site,) = [s for s in engine.call_sites(owner) if s["syntax"] == "[Box read]"]
            assert site["caller_id"] == owner
            assert site["location"]["start_line"] == line
            if name == "Box":
                _unresolved(graph, send)
                assert not engine.paths_between(owner, "Case:Box.+read")
            else:
                assert send.target_id == "Case:Box.+read"
                assert send.confidence == EdgeConfidence.INFERRED


@pytest.mark.parametrize("extension", ["m", "mm"])
@pytest.mark.parametrize(
    "spelling,expanded", [("before_##n", "before_local"), ("actual", "actual")]
)
def test_renamed_wrapper_owns_the_send_and_its_captured_block(
    tmp_path: Path, extension: str, spelling: str, expanded: str
) -> None:
    path = tmp_path / f"Case.{extension}"
    owner = f"Case:{expanded}"
    for parameter, storage in (("Box", "static "), ("other", "")):
        path.write_text(
            _BOX
            + f"#define MAKE(n) {storage}int {spelling}(id {parameter})\n"
            + """MAKE(local) {
    int (^read)(void) = ^{ return [Box read]; };
    return [Box read];
}
"""
            + f"int caller(id value) {{ return {expanded}(value); }}\n"
        )
        graph = parse_file(str(path), "objc", strict=True)
        assert "Case:local" not in graph.nodes
        function = graph.nodes[owner]
        assert [p.name for p in function.parameters] == [parameter]
        assert function.return_type is not None and function.return_type.name == "int"
        attributes = dict(function.attributes)
        assert attributes["macro_wrapper"] == "MAKE"
        assert attributes["source_alias"] == "local"
        assert attributes["expansion_alias"] == expanded
        assert attributes.get("internal_linkage", False) is bool(storage)
        (call,) = [
            e for e in graph.edges if e.kind == EdgeKind.CALLS and e.source_id == "Case:caller"
        ]
        assert call.target_id == owner
        for source in (owner, f"{owner}.$block@11_24"):
            (send,) = _sends(graph, source)
            if parameter == "Box":
                _unresolved(graph, send)
            else:
                assert send.target_id == "Case:Box.+read"


def test_parameter_macro_only_shadows_after_its_definition(tmp_path: Path) -> None:
    path = tmp_path / "Order.m"
    path.write_text(
        _BOX
        + """typedef id ARGS;
int before(ARGS) { return [Box read]; }
#define ARGS id Box
int after(ARGS) {
    int (^read)(void) = ^{
        int (^inner)(void) = ^{ return [Box read]; };
        return inner();
    };
    return read();
}
"""
    )
    graph = parse_file(str(path), "objc", strict=True)
    (early,) = _sends(graph, "Order:before")
    assert early.target_id == "Order:Box.+read"
    assert not graph.nodes["Order:before"].parameters
    assert [p.name for p in graph.nodes["Order:after"].parameters] == ["Box"]
    (captured,) = _sends(graph, "Order:after.$block@13_24.$block@14_29")
    _unresolved(graph, captured)
