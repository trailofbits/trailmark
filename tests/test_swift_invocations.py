"""Swift ownership, initializer resolution and call syntax in library-style code."""

from hashlib import sha256
from pathlib import Path

import pytest

from trailmark.models import EdgeConfidence, EdgeKind, NodeKind, NodeOrigin, TypeRef
from trailmark.parse import parse_directory, parse_file
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


@pytest.mark.parametrize("include_top_level", [True, False])
def test_swift_extensions_use_the_entire_nominal_path(
    tmp_path: Path, include_top_level: bool
) -> None:
    (tmp_path / "Outer.swift").write_text("struct Outer { enum Result {} }\n")
    if include_top_level:
        (tmp_path / "Types.swift").write_text("struct Result {}\n")
    (tmp_path / "Uses.swift").write_text(
        "extension Result { func plain() { ping() } }\n"
        "extension Outer.Result { func nested() { pong() } }\n"
    )
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    owner = "Types:Result" if include_top_level else "Uses:Result"
    assert graph.nodes[owner].kind == (NodeKind.STRUCT if include_top_level else NodeKind.NAMESPACE)
    assert {s.caller_id for s in graph.call_sites.values()} == {
        owner + ".plain",
        "Outer:Outer.Result.nested",
    }
    assert "Outer:Outer.Result.plain" not in graph.nodes


def test_swift_operator_actor_and_initializer_bodies(tmp_path: Path) -> None:
    (tmp_path / "Types.swift").write_text(
        "actor Worker { func start() { ping() } }\n"
        "struct Box<T> {\n"
        "    init(label value: T) { ping() }\n"
        "    static func == (a: Self, b: Self) -> Bool { same(a, b) }\n"
        "}\n"
        "class Log { deinit { ping() } }\n"
        "func ping() {}\nfunc same(_ a: Int, _ b: Int) -> Bool { true }\n"
    )
    (tmp_path / "Uses.swift").write_text(
        "extension Worker { func run() { self.start() } }\n"
        "func build() {\n"
        "    let x = Box<Int>(label: 1)\n"
        "    let y = Box(label: 2)\n"
        "    let z = Box<Int>(value: 3)\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "auto", strict=True)
    assert graph.nodes["Types:Worker"].kind == NodeKind.CLASS
    query = QueryEngine.from_graph(graph)
    for caller, callee in [
        ("Box.init", "ping"),
        ("Box.==", "same"),
        ("Log.deinit", "ping"),
        ("Worker.run", "Worker.start"),
    ]:
        (site,) = query.call_sites(f"Types:{caller}")
        assert site["bindings"][0]["target_id"] == f"Types:{callee}"
    first, second, third = query.call_sites("Uses:build")
    assert (
        first["bindings"]
        == second["bindings"]
        == [{"target_id": "Types:Box.init", "confidence": "inferred"}]
    )
    assert first["syntax"] == "Box<Int>(label: 1)"
    assert first["arguments"][0]["name"] == "label"
    assert first["arguments"][0]["expression"] == "1"
    assert third["bindings"][0]["target_id"].startswith("proxy.")
    restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
    assert restored.call_sites("Uses:build") == [first, second, third]


@pytest.mark.parametrize("overloaded", [False, True])
def test_swift_callable_self_is_distinct_from_construction_and_subscripts(
    tmp_path: Path, overloaded: bool
) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box {\n"
        "    init(_ x: Int) {}\n"
        "    func callAsFunction(_ value: Int) {}\n"
        "    subscript(i: Int) -> Int { i }\n"
        "    func run() { self(1); _ = Self(2); _ = self[3] }\n"
        "}\n"
    )
    if overloaded:
        (tmp_path / "More.swift").write_text(
            "extension Box { func callAsFunction(_ value: String) {} }\n"
        )
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    invocation, construction = QueryEngine.from_graph(graph).call_sites("Box:Box.run")
    assert invocation["syntax"] == "self(1)"
    assert construction["syntax"] == "Self(2)"
    assert construction["bindings"] == [{"target_id": "Box:Box.init", "confidence": "inferred"}]
    if overloaded:
        assert invocation["bindings"][0]["target_id"].startswith("proxy.")
    else:
        assert invocation["bindings"] == [
            {"target_id": "Box:Box.callAsFunction", "confidence": "inferred"}
        ]


def test_swift_delegation_uses_external_labels_across_extensions(tmp_path: Path) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box {\n"
        "    let value: Int\n"
        "    init(value number: Int) { self.value = number }\n"
        "    init() { self.init(value: 42) }\n"
        "}\n"
    )
    (tmp_path / "Copy.swift").write_text(
        "extension Box {\n    init(copy: Box) { self.init(value: copy.value) }\n}\n"
    )
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    (target,) = [
        n for n in graph.nodes.values() if dict(n.attributes).get("swift_init_labels") == "value"
    ]
    assert {s.syntax for s in graph.call_sites.values()} == {
        "self.init(value: 42)",
        "self.init(value: copy.value)",
    }
    for site in graph.call_sites.values():
        (call,) = restored.call_sites(site.caller_id)
        assert call["bindings"] == [{"target_id": target.id, "confidence": "inferred"}]
        assert call["location"]["file_path"] == site.location.file_path


@pytest.mark.parametrize(
    "overload",
    [
        "init(value number: Int) {}",
        "init(other: Bool = false, value number: Int) {}",
        "init(_ parts: String..., value number: Int) {}",
    ],
)
def test_swift_delegation_does_not_guess_after_merging_overloads(
    tmp_path: Path, overload: str
) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box {\n    init(value text: String) {}\n    init() { self.init(value: 42) }\n}\n"
    )
    (tmp_path / "More.swift").write_text(f"extension Box {{ {overload} }}\n")
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
    assert call.target_id == "proxy.unresolved:Box:Box.init@overload"
    assert call.confidence == EdgeConfidence.UNCERTAIN


def test_swift_memberwise_delegation_is_not_a_recursive_call(tmp_path: Path) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box { let value: Int }\n"
        "extension Box { init(_ number: Int) { self.init(value: number) } }\n"
    )
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert call.source_id == "Box:Box.init"
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY
    assert call.confidence == EdgeConfidence.UNCERTAIN


def test_swift_protocol_delegation_keeps_the_protocol_on_the_proxy(tmp_path: Path) -> None:
    (tmp_path / "Shape.swift").write_text("protocol Shape { init(value: Int) }\n")
    (tmp_path / "More.swift").write_text("extension Shape { init() { self.init(value: 0) } }\n")
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    (call,) = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert call.target_id == "proxy.unresolved:Shape:Shape.init@overload"
    assert call.confidence == EdgeConfidence.UNCERTAIN


@pytest.mark.parametrize("conformance", ["primary", "before", "after", "separate"])
def test_swift_protocol_can_supply_a_label_matching_initializer(
    tmp_path: Path, conformance: str
) -> None:
    (tmp_path / "Zero.swift").write_text(
        "protocol Zero { init() }\nextension Zero { init(value: Bool) { self.init() } }\n"
    )
    source = (
        "struct Box {\n"
        "    init() {}\n"
        "    init(value: Int) {}\n"
        "    init(flag: Bool) { self.init(value: flag) }\n"
        "}\n"
    )
    extension = "extension Box: Zero {}\n"
    if conformance == "primary":
        source = source.replace("struct Box", "struct Box: Zero")
    elif conformance == "before":
        source = extension + source
    elif conformance == "after":
        source += extension
    else:
        (tmp_path / "More.swift").write_text(extension)
    (tmp_path / "Box.swift").write_text(source)
    graph = parse_directory(str(tmp_path), "auto", strict=True)
    (site,) = [s for s in graph.call_sites.values() if s.syntax == "self.init(value: flag)"]
    (call,) = QueryEngine.from_graph(graph).call_sites(site.caller_id)
    assert call["bindings"] == [
        {"target_id": "proxy.unresolved:Box:Box.init@overload", "confidence": "uncertain"}
    ]


@pytest.mark.parametrize(
    "source",
    [
        "struct Point { var x: Double; var y: Double }\n"
        "extension Point {\n"
        "    init(x: Int, y: Int) { self.init(x: Double(x), y: Double(y)) }\n"
        "    init() { self.init(x: 0.5, y: 0.5) }\n"
        "}\n",
        "enum Level: Int {\n"
        "    case first = 1\n"
        "    init?(rawValue s: String) { self.init(rawValue: Int(s) ?? 0) }\n"
        "    init?(number: Int) { self.init(rawValue: number) }\n"
        "}\n",
        "class Base { init(value: Int) {} }\n"
        "class Child: Base {\n"
        "    convenience init(value: String) { self.init(value: 42) }\n"
        "    convenience init() { self.init(value: 2) }\n"
        "}\n",
    ],
    ids=["memberwise", "raw-value", "inherited"],
)
def test_swift_delegation_cannot_exclude_implicit_initializers(tmp_path: Path, source: str) -> None:
    (tmp_path / "Types.swift").write_text(source)
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    delegations = [
        e for e in graph.edges if dict(e.attributes).get("swift_type_call") == "self.init"
    ]
    assert len(delegations) == 2
    for edge in delegations:
        assert graph.nodes[edge.target_id].kind == NodeKind.PROXY
        assert edge.confidence == EdgeConfidence.UNCERTAIN


def test_swift_method_and_initializer_revisited_after_merging(tmp_path: Path) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box {\n"
        "    init(_ x: Int) {}\n"
        "    func f(_ x: Int) {}\n"
        "    func run() { self.f(1) }\n"
        "}\n"
        "func make() { let a = Box(1) }\n"
    )
    (tmp_path / "More.swift").write_text(
        "extension Box {\n    init(_ x: String) {}\n    func f(_ x: String) {}\n}\n"
    )
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 2
    assert all(graph.nodes[e.target_id].origin == NodeOrigin.PROXY for e in calls)
    assert all(e.confidence == EdgeConfidence.UNCERTAIN for e in calls)


def test_swift_implicit_members_are_not_free_functions_or_patterns(tmp_path: Path) -> None:
    path = tmp_path / "Main.swift"
    path.write_text(
        "func success(_ x: Int) {}\nfunc next() -> Int { 1 }\n"
        "func test() {\n"
        "    let value = .success(next())\n"
        "    let member = .init(value)\n"
        "    if case .success(let item) = value { print(item) }\n"
        "    let ref = success(_:)\n"
        "    let sub = array[next()]\n"
        "    let result = unsafe (sub, next())\n"
        "    unsafe(1)\n"
        "}\n"
    )
    engine = QueryEngine.from_graph(parse_file(str(path), strict=True))
    sites = engine.call_sites("Main:test")
    assert [s["syntax"] for s in sites] == [
        ".success(next())",
        "next()",
        ".init(value)",
        "print(item)",
        "next()",
        "next()",
        "unsafe(1)",
    ]
    assert sites[0]["bindings"][0]["target_id"].startswith("proxy.")
    assert sites[0]["bindings"][0]["confidence"] == "uncertain"
    assert sites[1]["bindings"][0]["target_id"] == "Main:next"


def test_swift_unsafe_recovery_keeps_original_offsets_and_errors(tmp_path: Path) -> None:
    path = tmp_path / "Use.swift"
    source = (
        "extension Status {\n"
        "    func inspect() { if unsafe !result.ok { unsafe helper() } }\n"
        '    func later() { emit("unsafe text") }\n'
        "}\n"
    )
    path.write_text(source)
    graph = parse_file(str(path))
    assert graph.source_digests[str(path)] == sha256(source.encode()).hexdigest()
    assert graph.parse_diagnostics
    query = QueryEngine.from_graph(graph)
    (site,) = query.call_sites("Use:Status.inspect")
    assert site["syntax"] == "helper()"
    assert "source_parse_errors" in site["gaps"]
    assert site["location"]["start_col"] == source.splitlines()[1].index("helper()")
    (later,) = query.call_sites("Use:Status.later")
    assert later["syntax"] == 'emit("unsafe text")'
    assert "source_parse_errors" in later["gaps"]
    restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
    assert restored.call_sites("Use:Status.inspect") == [site]
    with pytest.raises(ValueError):
        parse_file(str(path), strict=True)


@pytest.mark.parametrize(
    "body",
    [
        "func run<Box: Buildable>() -> Box { Box(1) }",
        "struct Outer { typealias Box = Other\n func run() { _ = Box(1) } }",
        "enum E { case Box(Int)\n static func run() -> E { Box(1) } }",
        "func run() { let f = { [Box = make()] in Box(1) } }",
        "func run() { guard let Box = value else { return }; _ = Box(1) }",
        "func run() { switch x { case .some(let Box): _ = Box(1); default: break } }",
        "func run() { if let Box = value { _ = Box(1) } }",
        "func run() { for Box in makers { _ = Box(1) } }",
    ],
)
def test_swift_hidden_type_does_not_supply_an_initializer(tmp_path: Path, body: str) -> None:
    (tmp_path / "Models.swift").write_text("struct Box { init(_ x: Int) {} }\n")
    (tmp_path / "Use.swift").write_text(body + "\nfunc visible() { _ = Box(2) }\n")
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    bound = [
        e.source_id
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.target_id == "Models:Box.init"
    ]
    assert bound == ["Use:visible"]
    assert any(s.syntax == "Box(1)" for s in graph.call_sites.values())


def test_swift_recovery_preserves_unsafe_parameter_label(tmp_path: Path) -> None:
    path = tmp_path / "App.swift"
    path.write_text(
        "struct Box { init(unsafe number: Int) {} }\n"
        "func run() { _ = Box(unsafe: 1); _ = Box(number: 2) }\n"
        "func later() { if unsafe !result.ok { unsafe helper() } }\n"
    )
    query = QueryEngine.from_graph(parse_file(str(path)))
    correct, wrong = query.call_sites("App:run")
    assert "source_parse_errors" in correct["gaps"]
    assert correct["bindings"][0]["target_id"] == "App:Box.init"
    assert wrong["bindings"][0]["target_id"].startswith("proxy.")


@pytest.mark.parametrize("ownership", ["__owned", "__shared"])
def test_swift_recovery_preserves_runtime_calls_after_ownership_modifiers(
    tmp_path: Path, ownership: str
) -> None:
    (tmp_path / "Types.swift").write_text("struct Box {}\nstruct Element {}\n")
    source = (
        "extension Box {\n"
        "    @_lifetime(self: copy self)\n"
        f"    func load(_ item: {ownership} Element) {{\n"
        "        nonisolated(unsafe) let x = item\n"
        '        if unsafe !x.ready { emit("unsafe text, __owned Element") }\n'
        "    }\n"
        "}\n"
    )
    (tmp_path / "Load.swift").write_text(source)
    graph = parse_directory(str(tmp_path), "swift")
    query = QueryEngine.from_graph(graph)
    assert graph.parse_diagnostics
    assert graph.nodes["Types:Box.load"].parameters[0].type_ref == TypeRef("Element")
    (call,) = query.call_sites("Types:Box.load")
    assert call["syntax"] == 'emit("unsafe text, __owned Element")'
    assert call["location"]["start_line"] == 5
    assert call["location"]["start_col"] == source.splitlines()[4].index("emit")
    restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
    assert restored.call_sites("Types:Box.load") == [call]


def test_swift_extension_recovery_around_unsupported_subscript_accessors(tmp_path: Path) -> None:
    (tmp_path / "Model.swift").write_text("struct Buffer {}\n")
    (tmp_path / "View.swift").write_text(
        "extension Buffer {\n"
        "    public subscript(position: Int) -> Element {\n"
        "        @inline(__always)\n"
        "        @_unsafeSelfDependentResult\n"
        "        borrow { unsafe ptr(to: position).pointee }\n"
        "        @inline(__always)\n"
        "        @_unsafeSelfDependentResult\n"
        "        mutate { unsafe &mutablePtr(to: position).pointee }\n"
        "    }\n"
        "    @_lifetime(borrow self)\n"
        "    func next(_ item: __owned Element) { if unsafe !item.ok { helper(item) } }\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "swift")
    assert graph.parse_diagnostics
    (site,) = QueryEngine.from_graph(graph).call_sites("Model:Buffer.next")
    assert site["syntax"] == "helper(item)" and site["location"]["start_line"] == 11


def test_swift_legacy_consuming_declarations_preserve_extension_calls(tmp_path: Path) -> None:
    (tmp_path / "Types.swift").write_text("struct Items {}\n")
    (tmp_path / "Use.swift").write_text(
        "extension Items {\n"
        "    public __consuming func read() { consumeValue() }\n"
        "    public __consuming func copy() { copyValue() }\n"
        "    public func insert(_ items: __owned some Collection<Int>) {\n"
        "        if unsafe !items.isEmpty { append(items) }\n"
        "    }\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "swift")
    assert {(s.caller_id, s.syntax) for s in graph.call_sites.values()} == {
        ("Types:Items.read", "consumeValue()"),
        ("Types:Items.copy", "copyValue()"),
        ("Types:Items.insert", "append(items)"),
    }


def test_swift_operator_call_spans_and_trailing_closure_owners(tmp_path: Path) -> None:
    path = tmp_path / "Ops.swift"
    path.write_text(
        "func predicate(_ x: Int) -> Bool { true }\n"
        "func transform(_ x: Int) -> Int { x }\n"
        "func use(_ x: Int) {\n"
        "    let r = !predicate(x)\n"
        "    let a = transform(x) + transform(x)\n"
        "    let b = !values.contains { predicate($0) }\n"
        "    let c = x + values.map { transform($0) }.count\n"
        "    let d = try values.produce(x) { foo() }\n"
        "    start(1) { done() } completion: { finish() }\n"
        "}\n"
    )
    graph = parse_file(str(path), strict=True)
    query = QueryEngine.from_graph(graph)
    calls = [s for s in query.call_sites("Ops:use") if s["execution"] == "call"]
    assert [s["syntax"] for s in calls] == [
        "predicate(x)",
        "transform(x)",
        "transform(x)",
        "values.contains { predicate($0) }",
        "values.map { transform($0) }",
        "values.produce(x) { foo() }",
        "start(1) { done() } completion: { finish() }",
    ]
    assert [s["bindings"][0]["target_id"] for s in calls[:3]] == [
        "Ops:predicate",
        "Ops:transform",
        "Ops:transform",
    ]
    assert all(s["receiver"]["expression"] == "values" for s in calls[3:6])
    assert [arg["expression"] for arg in calls[5]["arguments"]] == ["x", "{ foo() }"]
    assert calls[-1]["arguments"][-1]["name"] == "completion"
    nested = [s for s in graph.call_sites.values() if s.syntax == "predicate($0)"]
    assert len(nested) == 1 and nested[0].caller_id.startswith("Ops:use.$lambda@")
    assert all(
        s["syntax"]
        == path.read_bytes()
        .splitlines()[s["location"]["start_line"] - 1][
            s["location"]["start_col"] : s["location"]["end_col"]
        ]
        .decode()
        for s in calls
    )


def test_swift_generic_trailing_call_and_contextual_receiver_spans(tmp_path: Path) -> None:
    path = tmp_path / "Render.swift"
    path.write_text(
        "func use() {\n"
        "    let a = Box<Item> { x in emit(x) }\n"
        "    let b = Type<Inner.T>.create(a: 1)\n"
        "    let c = copy.finalize()\n"
        "    let d = unsafe (p + 1).get()\n"
        "    let e = unsafe(x).get()\n"
        "    let f = [Int]()\n"
        "    let g = [String: Int]()\n"
        "    handler!(x)\n"
        "    let h = a < b && b > c\n"
        "}\n"
    )
    graph = parse_file(str(path), strict=True)
    query = QueryEngine.from_graph(graph)
    calls = [s for s in query.call_sites("Render:use") if s["execution"] == "call"]
    assert [s["syntax"] for s in calls] == [
        "Box<Item> { x in emit(x) }",
        "Type<Inner.T>.create(a: 1)",
        "copy.finalize()",
        "(p + 1).get()",
        "unsafe(x).get()",
        "unsafe(x)",
        "[Int]()",
        "[String: Int]()",
        "handler!(x)",
    ]
    assert calls[0]["arguments"][0]["expression"] == "{ x in emit(x) }"
    assert [s["receiver"]["expression"] for s in calls[1:5]] == [
        "Type<Inner.T>",
        "copy",
        "(p + 1)",
        "unsafe(x)",
    ]
    assert all(s["bindings"][0]["confidence"] == "uncertain" for s in calls[-3:])


def test_swift_type_methods_use_lexical_owner_and_explicit_labels(tmp_path: Path) -> None:
    (tmp_path / "Model.swift").write_text(
        "struct Builder {\n"
        "    init(value number: Int) {}\n"
        "    static func build(value number: Int, extra: Int = 0, finish: () -> Void) {}\n"
        "    func instance() {}\n"
        "}\n"
        "class Base { class func reset() {} }\n"
    )
    (tmp_path / "Use.swift").write_text(
        "extension Builder {\n"
        "    func run() {\n"
        "        Self.build(value: 1) { ping() }\n"
        "        Builder.build(value: 1, extra: 3, finish: {})\n"
        "        let action = { Self.build(value: 1) {} }\n"
        "        _ = Self(value: 2)\n"
        "    }\n"
        "}\n"
        "func other() {\n"
        "    Builder.build(wrong: 0) {}\n"
        "    Builder.instance()\n"
        "    Base.reset()\n"
        "    Builder.build(value: 3) {}\n"
        "    _ = Builder.init(value: 1)\n"
        "}\n"
    )
    graph = parse_directory(str(tmp_path), "auto", strict=True)
    query = QueryEngine.from_graph(graph)
    expected = [{"confidence": "inferred", "target_id": "Model:Builder.build"}]
    run = [s for s in query.call_sites("Model:Builder.run") if s["execution"] == "call"]
    assert run[0]["bindings"] == run[1]["bindings"] == expected
    assert run[2]["bindings"][0]["target_id"] == "Model:Builder.init"
    action = next(
        n.id
        for n in graph.nodes.values()
        if n.name.startswith("$lambda@") and n.location.start_line == 5
    )
    assert query.call_sites(action)[0]["bindings"] == expected
    wrong, instance, reset, good, init = [
        s for s in query.call_sites("Use:other") if s["execution"] == "call"
    ]
    for site in (wrong, instance):
        assert site["bindings"][0]["target_id"].startswith("proxy.")
    assert reset["bindings"][0]["target_id"] == "Model:Base.reset"
    assert good["bindings"] == expected
    assert init["bindings"][0]["target_id"] == "Model:Builder.init"
    restored = QueryEngine.from_snapshot(query.to_snapshot(), verify_sources=True)
    assert restored.call_sites("Model:Builder.run") == query.call_sites("Model:Builder.run")


@pytest.mark.parametrize(
    "body",
    [
        "func run(_ Box: Other) { Box.make() }",
        "func run() { let Box = other; Box.make() }",
        "func run<Box: Factory>() { Box.make() }",
        "struct Container { typealias Box = Other\n func run() { Box.make() } }",
        "func run() { if let Box = other { Box.make() } }",
        "func run() { let action = { [Box = other] in Box.make() } }",
    ],
)
def test_swift_type_method_receivers_respect_shadowing(tmp_path: Path, body: str) -> None:
    (tmp_path / "Model.swift").write_text("struct Box { static func make() {} }\n")
    (tmp_path / "Use.swift").write_text(body + "\nfunc plain() { Box.make() }\n")
    graph = parse_directory(str(tmp_path), "swift", strict=True)
    calls = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and not dict(e.attributes).get("deferred")
    ]
    assert len(calls) == 2
    for e in calls:
        if e.source_id == "Use:plain":
            assert e.target_id == "Model:Box.make"
        else:
            assert graph.nodes[e.target_id].origin == NodeOrigin.PROXY


def test_swift_type_method_ambiguity_and_visibility(tmp_path: Path) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box {\n"
        "    static func f(_ x: Int) {}\n"
        "    fileprivate static func local() {}\n"
        "    func run() { Self.f(1); Box.f(2); Self.local() }\n"
        "}\n"
    )
    (tmp_path / "More.swift").write_text(
        "extension Box { static func f(_ x: String) {} }\nfunc other() { Box.local() }\n"
    )
    query = QueryEngine.from_graph(parse_directory(str(tmp_path), "swift", strict=True))
    first, second, third = query.call_sites("Box:Box.run")
    for site in (first, second, query.call_sites("More:other")[0]):
        assert site["bindings"][0]["target_id"].startswith("proxy.")
    assert third["bindings"][0]["target_id"] == "Box:Box.local"


def test_borrowing_getter_and_subscript_preserve_later_method_ownership(tmp_path: Path) -> None:
    path = tmp_path / "Values.swift"
    source = (
        "struct Values { func lookup(_ n: Int) -> Int { n } }\n"
        "extension Values {\n"
        "    subscript(n: Int) -> Int {\n"
        "        borrow { unsafe lookup(n) }\n"
        "        mutate { unsafe &lookup(n) }\n"
        "    }\n"
        "    func read(_ n: Int) -> Int { unsafe lookup(n) }\n"
        "    var first: Int {\n"
        "        borrowing get { unsafe lookup(0) }\n"
        "    }\n"
        "}\n"
    )
    path.write_text(source)
    graph = parse_file(str(path))
    assert graph.parse_diagnostics
    assert "Values:read" not in graph.nodes
    engine = QueryEngine.from_graph(graph)
    (site,) = engine.call_sites("Values:Values.read")
    assert site["syntax"] == "lookup(n)"
    assert site["location"]["start_line"] == 7
    assert site["location"]["start_col"] == source.splitlines()[6].index("lookup")
    assert site["bindings"][0]["target_id"] == "Values:Values.lookup"


@pytest.mark.parametrize(
    ("damage", "isolated"),
    [
        ("func bad() { let x = ; Box.make() }", True),
        ("func bad() { let x = ; Box.make() }\nfunc more() { let y = ; }", True),
        ("func bad() { let x = ; Box.make()", False),
        ("func bad() { let x = ; }\nlet broken =", False),
    ],
)
def test_swift_type_calls_keep_the_file_gap_but_isolate_other_bodies(
    tmp_path: Path, damage: str, isolated: bool
) -> None:
    (tmp_path / "Box.swift").write_text(
        "struct Box { init(label: Int) {}\n static func make() {} }\n"
    )
    (tmp_path / "Input.swift").write_text(
        "func ok() { _ = Box(label: 1); Box.make() }\n" + damage + "\n"
    )
    graph = parse_directory(str(tmp_path), "swift")
    assert graph.parse_diagnostics
    engine = QueryEngine.from_graph(graph)
    sites = engine.call_sites("Input:ok")
    assert len(sites) == 2
    for site, target in zip(sites, ["Box:Box.init", "Box:Box.make"], strict=True):
        assert "source_parse_errors" in site["gaps"]
        (binding,) = site["bindings"]
        if isolated:
            assert binding["target_id"] == target
            assert binding["confidence"] == "inferred"
        else:
            assert binding["target_id"].startswith("proxy.")
    if isolated:
        (bad,) = engine.call_sites("Input:bad")
        assert bad["bindings"][0]["target_id"].startswith("proxy.")
