"""Opaque declaration macros must not steal following Objective-C method bodies."""

import json
from pathlib import Path

import pytest

from trailmark.models.edges import EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import parse_file

_CATEGORY = """#define METHOD(ret, name, args, sel, ...) - (ret)name args {}
@implementation Box (Dynamic)
METHOD(void, hidden, , @selector(hidden:), OTHER, int)
METHOD(void, other, , @selector(other:), OTHER, int)
@end
"""
_BODY = """@implementation Box
- (BOOL)first:(Class)arg error:(id)error {
    return [self second:arg error:error];
}
- (BOOL)second:(Class)arg error:(id)error {
    return [self hidden];
}
@end
"""
_AVAILABLE = """@interface Box
#if ENABLED
@property (nonatomic, strong) Item *item BOX_API_AVAILABLE(ios(10), macosx(10.12), tvos(10));
#endif
@end
@implementation Box
#if ENABLED
- (void)put:(Item *)item
       into:(Group *)group BOX_API_AVAILABLE(ios(10), macosx(10.12), tvos(10)) {
  [self update];
}
#endif
- (void)update {}
@end
"""


@pytest.mark.mutation_fast
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_category_prefix_keeps_literal_methods_separate(tmp_path: Path, newline: str) -> None:
    path = tmp_path / "Owner.m"
    source = ("// λ\n" + _CATEGORY + _BODY).replace("\n", newline).encode()
    path.write_bytes(source)
    graph = parse_file(str(path), "objc")
    assert "Owner:error" not in graph.nodes
    first, second = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert (first.source_id, first.target_id) == (
        "Owner:Box.first:error:",
        "Owner:Box.second:error:",
    )
    assert first.location and first.location.start_line == 9
    assert second.source_id == first.target_id
    assert second.location and second.location.start_line == 12
    assert graph.nodes[second.target_id].kind == NodeKind.PROXY
    assert "Owner:Box.hidden" not in graph.nodes
    raw = dict(graph.nodes["Owner"].attributes)["objc_declaration_markers"]
    assert isinstance(raw, str)
    markers = json.loads(raw)
    assert [m["name"] for m in markers] == ["METHOD", "METHOD"]
    assert all(source[m["start_byte"] : m["end_byte"]].startswith(b"METHOD(") for m in markers)
    assert graph.parse_diagnostics
    assert source == path.read_bytes()


@pytest.mark.mutation_fast
def test_availability_annotations_retain_conditional_methods(tmp_path: Path) -> None:
    path = tmp_path / "Owner.m"
    path.write_text(_AVAILABLE)
    graph = parse_file(str(path), "objc")
    (call,) = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert (call.source_id, call.target_id) == ("Owner:Box.put:into:", "Owner:Box.update")
    assert call.location and call.location.start_line == 10
    assert graph.parse_diagnostics


@pytest.mark.parametrize(
    "source",
    [
        _CATEGORY.replace("@implementation", "#undef METHOD\n@implementation") + _BODY,
        _CATEGORY.split("\n", 1)[1] + _BODY,
        _CATEGORY.replace("OTHER,", "OTHER;") + _BODY,
        "/*\n" + _CATEGORY + "*/\n" + _BODY,
        "#define BOX_API_AVAILABLE(x) other\n" + _AVAILABLE,
        _AVAILABLE.replace("ios(10)", "ios(x)"),
    ],
)
def test_unverified_markers_are_left_alone(tmp_path: Path, source: str) -> None:
    path = tmp_path / "Owner.m"
    path.write_text(source)
    graph = parse_file(str(path), "objc")
    assert "objc_declaration_markers" not in dict(graph.nodes["Owner"].attributes)


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "body", ["@end @implementation CLASS", "@end @interface CLASS", "@protocol CLASS"]
)
def test_macro_that_changes_method_owner_cannot_be_skipped(tmp_path: Path, body: str) -> None:
    source = f"#define NEXT_IMPL(CLASS, ...) {body}\n" + _BODY.replace(
        "@implementation Box\n",
        "@implementation Box\nNEXT_IMPL(Other, @selector(thing:), OTHER, int)\n",
    )
    path = tmp_path / "Owner.m"
    path.write_text(source)
    graph = parse_file(str(path), "objc")
    assert "objc_declaration_markers" not in dict(graph.nodes["Owner"].attributes)
    assert not any(
        e.source_id == "Owner:Box.first:error:" and e.target_id == "Owner:Box.second:error:"
        for e in graph.edges
    )
