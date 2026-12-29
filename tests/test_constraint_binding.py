"""Source profiles gate positional transfer, arity, receivers, and value conversions."""

from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark.models import CodeUnit
from trailmark.models.constraints import (
    ArgumentRef,
    CallSite,
    ConstraintEvidence,
    ConstraintLiteral,
    ConstraintPredicate,
)
from trailmark.parse import parse_directory, parse_file
from trailmark.parsers._signatures import BindingRules, binding_profile, supports_binding
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


_FREE_FUNCTIONS = [
    ("c", "c", "void target(int value) {}\nvoid caller(void) { target(9); }"),
    ("go", "go", "package app\nfunc target(value int) {}\nfunc caller() { target(9) }"),
    ("rust", "rs", "fn target(value: i32) {}\nfn caller() { target(9); }"),
    (
        "java",
        "java",
        'class App { static void target(String value) {} static void caller() { target("ok"); } }',
    ),
    (
        "solidity",
        "sol",
        "contract App { function target(uint value) internal {} function caller() "
        "public { target(9); } }",
    ),
    ("javascript", "js", "function target(value) {} function caller() { target(9); }"),
    ("typescript", "ts", "function target(value: number) {} function caller() { target(9); }"),
    ("php", "php", "<?php function target($value) {} function caller() { target(9); }"),
]

_METHODS = [
    (
        "go",
        "go",
        "package app\ntype App struct{}\nfunc (obj App) target(value int) {}\nfunc "
        "caller(obj App) { obj.target(9) }",
    ),
    (
        "rust",
        "rs",
        "struct App; impl App { fn target(&self, value: i32) {} } fn caller(obj: App) "
        "{ obj.target(9); }",
    ),
    (
        "java",
        "java",
        'class App { void target(String value) {} void caller() { this.target("ok"); } }',
    ),
    (
        "solidity",
        "sol",
        "contract App { function target(uint value) public {} function caller(App other) "
        "public { other.target(9); } }",
    ),
    ("javascript", "js", "class App { target(value) {} caller() { this.target(9); } }"),
    ("typescript", "ts", "class App { target(value: number) {} caller() { this.target(9); } }"),
    (
        "php",
        "php",
        "<?php class App { public function target($value) {} public function caller() "
        "{ $this->target(9); } }",
    ),
]

_REJECTED = [
    ("c", "c", "void target(int kept, int) {} void caller(void) { target(9, 11); }"),
    (
        "go",
        "go",
        "package app\nfunc target(kept int, rest ...int) {}\nfunc caller() { target(9, 11) }",
    ),
    (
        "rust",
        "rs",
        "fn target(kept: i32, (left,right): (i32,i32)) {} fn caller() { target(9, (1,2)); }",
    ),
    (
        "java",
        "java",
        'class App { void target(String kept, String... rest) {} void caller() { target("ok"); } }',
    ),
    (
        "solidity",
        "sol",
        "contract App { function target(uint kept, uint) internal {} function "
        "caller() public { target(9,11); } }",
    ),
    (
        "javascript",
        "js",
        "function target(kept, {other}) {} function caller() { target(9,{other:11}); }",
    ),
    (
        "typescript",
        "ts",
        "function target(kept: number, {other}: any) {} function caller() { "
        "target(9,{other:11}); }",
    ),
    ("php", "php", "<?php function target($kept, ...$rest) {} function caller() { target(9,11); }"),
]

_CONVERSIONS = [
    ("c", "c", "void target(char value) {} void caller(void) { target(9); }"),
    ("go", "go", "package app\nfunc target(value float64) {}\nfunc caller() { target(9) }"),
    ("rust", "rs", "fn target(value: f64) {} fn caller() { target(9.0); }"),
    ("java", "java", "class App { void target(double value) {} void caller() { target(9); } }"),
    (
        "solidity",
        "sol",
        "contract App { function target(bytes2 value) internal {} function caller() "
        "public { target(0x1234); } }",
    ),
    ("javascript", "js", "function target(value = 9) {} function caller() { target(9); }"),
    ("typescript", "ts", "function target(value: number = 9) {} function caller() { target(9); }"),
    ("php", "php", "<?php function target(int $value) {} function caller() { target(9); }"),
]


def _claimed(
    tmp_path: Path, language: str, extension: str, source: str, *, reviewed_target: bool = False
) -> tuple[QueryEngine, CodeUnit, CallSite]:
    path = tmp_path / f"app.{extension}"
    path.write_text(source)
    graph = parse_directory(str(tmp_path), language=language, strict=True)
    (target,) = [unit for unit in graph.nodes.values() if unit.name == "target"]
    (site,) = [
        site for site in graph.call_sites.values() if site.arguments and "target" in site.syntax
    ]
    if reviewed_target:
        # Model a dispatch target established independently of the unresolved parser edge.
        graph.edges = [
            replace(edge, target_id=target.id)
            if edge.source_id == site.caller_id and edge.location == site.location
            else edge
            for edge in graph.edges
        ]
    engine = QueryEngine.from_graph(graph)
    value = (
        ConstraintLiteral("text", "ok") if language == "java" else ConstraintLiteral("integer", 9)
    )
    engine.annotate_constraint(
        site.caller_id,
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (value,)),
        semantics=f"{language}:reviewed-values",
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
        reviewed=True,
    )
    return engine, target, site


def _assumptions(target: CodeUnit) -> tuple[str, ...]:
    return "complete_callers", f"exclude_external_entrypoint:{target.id}"


@pytest.mark.parametrize(("language", "extension", "source"), _FREE_FUNCTIONS)
def test_reviewed_function_profiles_project_without_argument_mapping(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    engine, target, site = _claimed(tmp_path, language, extension, source)
    (slot,) = engine._store._graph.parameter_bindings[target.id]
    assert slot.name == target.parameters[0].name
    assumptions = _assumptions(target)
    if language == "c":
        assumptions += (f"identity_parameter_value:{site.id}:0",)
    summary = engine.constraint_summary(target.id, 0, assumptions=assumptions)
    assert summary["status"] == "conditional"
    assert summary["gaps"] == ()
    assert not any(value.startswith("argument_mapping:") for value in summary["assumptions"])
    assert summary["predicate"]["subject"]["parameter"] == 0


@pytest.mark.parametrize(("language", "extension", "source"), _FREE_FUNCTIONS)
def test_extra_actual_argument_does_not_reuse_an_incomplete_slot_match(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    # The AST may accept a call that a language checker rejects. Its arity still gates transfer.
    extra = '"extra"' if language == "java" else "11"
    argument = '"ok"' if language == "java" else "9"
    source = source.replace(f"target({argument});", f"target({argument},{extra});")
    source = source.replace(f"target({argument}) }}", f"target({argument},{extra}) }}")
    engine, target, site = _claimed(tmp_path, language, extension, source)
    assert len(site.arguments) == 2
    summary = engine.constraint_summary(
        target.id,
        0,
        assumptions=(*_assumptions(target), f"identity_parameter_value:{site.id}:0"),
    )
    assert summary["status"] == "unknown"
    assert "parameter_binding_unknown" in summary["gaps"]


@pytest.mark.parametrize(("language", "extension", "source"), _REJECTED)
def test_dropped_or_unmodeled_formals_revoke_the_entire_profile(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    engine, target, _ = _claimed(tmp_path, language, extension, source)
    assert target.parameters
    assert target.id not in engine._store._graph.parameter_bindings
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "unknown"
    assert "parameter_binding_unknown" in summary["gaps"]


@pytest.mark.parametrize(("language", "extension", "source"), _CONVERSIONS)
def test_potential_value_changes_need_a_separate_identity_attestation(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    engine, target, site = _claimed(tmp_path, language, extension, source)
    (slot,) = engine._store._graph.parameter_bindings[target.id]
    assert not slot.value_preserving
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "unknown"
    assert "parameter_value_conversion_unknown" in summary["gaps"]
    accepted = engine.constraint_summary(
        target.id,
        0,
        assumptions=(*_assumptions(target), f"identity_parameter_value:{site.id}:0"),
    )
    assert accepted["status"] == "conditional"
    if language in {"javascript", "typescript"}:
        assert target.parameters[0].default == "9"


@pytest.mark.parametrize(("language", "extension", "source"), _METHODS)
def test_method_receivers_keep_formals_and_unresolved_dispatch_gaps(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    engine, target, site = _claimed(tmp_path, language, extension, source)
    assert site.receiver is not None
    assert [slot.name for slot in target.parameters] == ["value"]
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    if language in {"go", "rust", "java", "solidity"}:
        assert summary["status"] == "unknown"
        assert summary["gaps"] == ("no_observed_incoming_calls",)
    else:
        assert summary["status"] == "conditional"
        assert summary["predicate"]["subject"]["parameter"] == 0


def test_solidity_self_receiver_is_not_a_formal_argument(tmp_path: Path) -> None:
    source = (
        "contract App { function target(uint value) public {} function caller() "
        "public { this.target(9); } }"
    )
    engine, target, site = _claimed(tmp_path, "solidity", "sol", source)
    assert site.receiver is not None
    assert [slot.name for slot in target.parameters] == ["value"]
    assert engine.constraint_summary(target.id, 0)["status"] == "unknown"
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "conditional"
    assert not summary["gaps"]
    assert summary["predicate"]["subject"]["parameter"] == 0
    assert summary["predicate"]["values"] == ({"sort": "integer", "value": 9},)


@pytest.mark.parametrize(("language", "extension", "source"), _METHODS[:4])
def test_independently_bound_methods_keep_the_receiver_out_of_formal_slots(
    tmp_path: Path, language: str, extension: str, source: str
) -> None:
    engine, target, site = _claimed(tmp_path, language, extension, source, reviewed_target=True)
    assert site.receiver is not None
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    if language == "rust":
        assert target.id not in engine._store._graph.parameter_bindings
        assert summary["status"] == "unknown"
        assert "parameter_binding_unknown" in summary["gaps"]
    else:
        assert summary["status"] == "conditional"
        assert summary["predicate"]["subject"]["parameter"] == 0


def test_binding_rules_are_immutable_and_unsupported_languages_stay_explicit(
    tmp_path: Path,
) -> None:
    rules = BindingRules(frozenset({"parameter"}))
    with pytest.raises(FrozenInstanceError):
        rules.name_field = "receiver"  # ty: ignore[invalid-assignment]

    path = tmp_path / "app.c"
    source = b"void target(int value) {}"
    path.write_bytes(source)
    graph = parse_file(str(path), "c")
    node = Parser(get_language("c")).parse(source).root_node.named_children[0]
    assert not supports_binding("cpp")
    assert binding_profile(node, graph.nodes["app:target"], source, "cpp") is None


@pytest.mark.parametrize("visibility", ["private", "protected", "PRIVATE", "PROTECTED"])
@pytest.mark.parametrize("static", [False, True])
def test_php_nonpublic_methods_with_inherited_magic_keep_binding_gaps(
    tmp_path: Path, visibility: str, static: bool
) -> None:
    modifier, call = ("static ", "self::target(9)") if static else ("", "$this->target(9)")
    source = (
        "<?php class Base { public function __call($name,$args) {} "
        "public static function __callStatic($name,$args) {} } class App extends Base { "
        f"{visibility} {modifier}function target($value) {{}} "
        f"public {modifier}function caller() {{ {call}; }} }}"
    )
    engine, target, _ = _claimed(tmp_path, "php", "php", source)
    assert dict(target.attributes)["php_visibility"] == visibility.casefold()
    assert target.id not in engine._store._graph.parameter_bindings
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "unknown"
    assert "parameter_binding_unknown" in summary["gaps"]


@pytest.mark.parametrize("call", ["$obj->missing(9)", "App::missing(9)"])
def test_inherited_magic_handlers_do_not_supply_an_ordinary_method_profile(
    tmp_path: Path, call: str
) -> None:
    path = tmp_path / "app.php"
    path.write_text(
        "<?php class Base { public function __call($name,$args) {} "
        "public static function __callStatic($name,$args) {} } class App extends Base {} "
        f"function caller(App $obj) {{ {call}; }}"
    )
    graph = parse_directory(str(tmp_path), language="php", strict=True)
    assert "app:Base.__call" not in graph.parameter_bindings
    assert "app:Base.__callStatic" not in graph.parameter_bindings
    (site,) = graph.call_sites.values()
    engine = QueryEngine.from_graph(graph)
    engine.annotate_constraint(
        site.caller_id,
        site.id,
        ConstraintPredicate(ArgumentRef(0), "equals", (ConstraintLiteral("integer", 9),)),
        semantics="php:reviewed-values",
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
        reviewed=True,
    )
    assert engine.constraints_of("caller")[0]["active"]
    for name in ("app:Base.__call", "app:Base.__callStatic"):
        summary = engine.constraint_summary(name, 0, assumptions=("complete_callers",))
        assert summary["status"] == "unknown"
        assert summary["call_site_ids"] == ()


@pytest.mark.parametrize("visibility", ["public", "PUBLIC", "PuBlIc"])
def test_php_public_visibility_is_canonical_for_binding(tmp_path: Path, visibility: str) -> None:
    source = (
        f"<?php class App {{ {visibility} function target($value) {{}} "
        "public function caller() { $this->target(9); } }"
    )
    engine, target, _ = _claimed(tmp_path, "php", "php", source)
    assert dict(target.attributes)["php_visibility"] == "public"
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "conditional"


@pytest.mark.parametrize("arguments", ["9", "9, extra=11", "9, other=11, other=12", "9, 11, 12"])
def test_whole_call_arity_gates_python_binding(tmp_path: Path, arguments: str) -> None:
    source = f"def target(kept, other): pass\ndef caller(): target({arguments})\n"
    engine, target, _ = _claimed(tmp_path, "python", "py", source)
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "unknown"
    assert "parameter_binding_unknown" in summary["gaps"]


@pytest.mark.parametrize("separator", ["", ", /"])
@pytest.mark.parametrize("decorated", [False, True])
def test_decorator_requires_mapping_even_for_positional_only_parameters(
    tmp_path: Path, separator: str, decorated: bool
) -> None:
    decorator = "@swap\n" if decorated else ""
    source = (
        "def swap(f): return lambda a, b: f(b, a)\n"
        f"{decorator}def target(left, right{separator}): return left\n"
        "def caller(): return target(9, 11)\n"
    )
    engine, target, site = _claimed(tmp_path, "python", "py", source)
    assert site.caller_id == "app:caller"
    assert [arg.expression for arg in site.arguments] == ["9", "11"]
    engine.annotate_constraint(
        site.caller_id,
        site.id,
        ConstraintPredicate(ArgumentRef(1), "equals", (ConstraintLiteral("integer", 11),)),
        semantics="python:reviewed-values",
        evidence=(ConstraintEvidence(site.arguments[1].location, site.source_sha256),),
        reviewed=True,
    )
    for parameter, direct, swapped in ((0, 9, 11), (1, 11, 9)):
        assumptions = _assumptions(target)
        if decorated:
            identity = f"identity_parameter_value:{site.id}:{parameter}"
            unmapped = engine.constraint_summary(
                target.id, parameter, assumptions=(*assumptions, identity)
            )
            assert unmapped["status"] == "unknown"
            assert "parameter_binding_unknown" in unmapped["gaps"]
            assumptions += (f"argument_mapping:{site.id}:{parameter}={1 - parameter}",)
        summary = engine.constraint_summary(target.id, parameter, assumptions=assumptions)
        assert summary["status"] == "conditional"
        assert summary["gaps"] == ()
        assert summary["predicate"]["subject"]["parameter"] == parameter
        assert summary["predicate"]["values"][0]["value"] == (swapped if decorated else direct)
    profile = engine._store._graph.parameter_bindings[target.id]
    mode = "positional_only" if separator else "positional_or_keyword"
    assert [slot.kind for slot in profile] == ["unknown" if decorated else mode] * 2


def test_decorated_positional_separator_preserves_variadic_gaps(tmp_path: Path) -> None:
    source = (
        "def wrap(f): return f\n"
        "@wrap\ndef target(first, /, *others, **labels): pass\n"
        "def caller(): target(9, 11, x=13)\n"
    )
    engine, target, site = _claimed(tmp_path, "python", "py", source)
    for parameter in (1, 2):
        mapping = f"argument_mapping:{site.id}:{parameter}=0"
        summary = engine.constraint_summary(
            target.id, parameter, assumptions=("complete_callers", mapping)
        )
        assert summary["status"] == "unknown"
        assert "parameter_binding_unknown" in summary["gaps"]
    slots = engine._store._graph.parameter_bindings[target.id]
    assert [s.kind for s in slots] == ["unknown", "var_positional", "var_keyword"]
    assert not any(s.value_preserving for s in slots)


def test_supplied_slot_can_bind_when_a_later_typescript_parameter_defaults(tmp_path: Path) -> None:
    source = "function target(kept: number, other: number = 11) {} function caller() { target(9); }"
    engine, target, _ = _claimed(tmp_path, "typescript", "ts", source)
    assert [slot.default for slot in target.parameters] == [None, "11"]
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "conditional"


@pytest.mark.parametrize(
    ("type_name", "preserving"),
    [
        ("uint8", True),
        ("int256", True),
        ("uint256", True),
        ("address payable", True),
        ("bool", True),
        ("uint0", False),
        ("uint7", False),
        ("int264", False),
        ("bytes1", False),
        ("string", False),
    ],
)
def test_solidity_value_profiles_distinguish_exact_scalar_types(
    tmp_path: Path, type_name: str, preserving: bool
) -> None:
    path = tmp_path / "app.sol"
    path.write_text(f"contract App {{ function target({type_name} value) internal {{}} }}")
    graph = parse_file(str(path), "solidity", strict=True)
    (slot,) = graph.parameter_bindings["app:App.target"]
    assert slot.value_preserving is preserving


def test_grouped_go_formals_and_profiles_survive_snapshot_roundtrip(tmp_path: Path) -> None:
    source = "package app\nfunc target(kept, other int) {}\nfunc caller() { target(9,11) }"
    engine, target, _ = _claimed(tmp_path, "go", "go", source)
    assert [slot.name for slot in engine._store._graph.parameter_bindings[target.id]] == [
        "kept",
        "other",
    ]
    expected = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    restored = QueryEngine.from_snapshot(engine.to_snapshot())
    assert restored.constraint_summary(target.id, 0, assumptions=_assumptions(target)) == expected
    assert expected["status"] == "conditional"


def test_c_void_and_pointer_declarators_have_complete_profiles(tmp_path: Path) -> None:
    path = tmp_path / "app.c"
    path.write_text("void zero(void) {}\nvoid target(const char *value) {}\n")
    graph = parse_file(str(path), "c", strict=True)
    assert graph.parameter_bindings["app:zero"] == ()
    (slot,) = graph.parameter_bindings["app:target"]
    assert slot.name == "value" and slot.kind == "positional_only"
    assert not slot.value_preserving
    restored = QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot())
    assert restored._store._graph.parameter_bindings == graph.parameter_bindings


def test_go_unnamed_formals_revoke_profiles_despite_synthesized_unit_names(tmp_path: Path) -> None:
    source = "package app\nfunc target(int, string) {}\nfunc caller() { target(9,11) }"
    engine, target, _ = _claimed(tmp_path, "go", "go", source)
    assert target.parameters[0].name == "$arg0"
    assert target.id not in engine._store._graph.parameter_bindings


def test_erroneous_function_bodies_do_not_publish_a_signature_profile(tmp_path: Path) -> None:
    path = tmp_path / "app.c"
    path.write_text("void target(int value) { int broken = ; }\n")
    graph = parse_file(str(path), "c")
    assert graph.nodes["app:target"].parameters
    assert graph.parse_diagnostics
    assert "app:target" not in graph.parameter_bindings


def test_python_methods_require_a_mapping_at_the_parse_boundary(tmp_path: Path) -> None:
    path = tmp_path / "app.py"
    path.write_text("class App:\n    @staticmethod\n    def target(value): return value\n")
    graph = parse_file(str(path), "python", strict=True)
    assert [slot.name for slot in graph.nodes["app:App.target"].parameters] == ["value"]
    assert "app:App.target" not in graph.parameter_bindings


@pytest.mark.parametrize(
    "signature, arguments",
    [
        ("kept, **extras", "9, extra=11"),
        ("kept, /, **extras", "9, kept=11"),
    ],
)
def test_extra_keyword_records_do_not_hide_a_separate_positional_binding(
    tmp_path: Path, signature: str, arguments: str
) -> None:
    source = f"def target({signature}): pass\ndef caller(): target({arguments})\n"
    engine, target, _ = _claimed(tmp_path, "python", "py", source)
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "conditional"
    assert summary["predicate"]["subject"]["parameter"] == 0


def test_named_then_positional_arguments_cannot_prove_a_php_parameter(tmp_path: Path) -> None:
    path = tmp_path / "app.php"
    path.write_text(
        "<?php function target($kept, $other) {} function caller() { target(other: 11, 9); }"
    )
    engine = QueryEngine.from_directory(str(tmp_path), language="php")
    (site,) = engine._store.call_sites("app:caller")
    engine.annotate_constraint(
        site.caller_id,
        site.id,
        ConstraintPredicate(ArgumentRef(1), "equals", (ConstraintLiteral("integer", 9),)),
        semantics="php:reviewed-values",
        evidence=(ConstraintEvidence(site.location, site.source_sha256),),
        reviewed=True,
    )
    summary = engine.constraint_summary("target", 0, assumptions=("complete_callers",))
    assert summary["status"] == "unknown"
    assert "parameter_binding_unknown" in summary["gaps"]


def test_unknown_keyword_rejects_transfer_even_when_the_requested_slot_is_supplied(
    tmp_path: Path,
) -> None:
    source = "def target(kept): pass\ndef caller(): target(9, extra=11)\n"
    engine, target, _ = _claimed(tmp_path, "python", "py", source)
    summary = engine.constraint_summary(target.id, 0, assumptions=_assumptions(target))
    assert summary["status"] == "unknown"
    assert "parameter_binding_unknown" in summary["gaps"]


def test_typescript_identifier_default_does_not_replace_the_parameter_name(tmp_path: Path) -> None:
    source = (
        "const fallback = 7; function target(kept: number = fallback) {} "
        "function caller() { target(9); }"
    )
    _, target, _ = _claimed(tmp_path, "typescript", "ts", source)
    assert [
        (parameter.name, parameter.type_ref.name if parameter.type_ref else None, parameter.default)
        for parameter in target.parameters
    ] == [("kept", "number", "fallback")]
