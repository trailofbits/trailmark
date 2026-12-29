"""Native evidence invariants, atomic storage, and bounded host tools."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from trailmark.analysis.native_binary import _restore_functions, tools
from trailmark.analysis.native_binary.decoder import _tail_calls
from trailmark.analysis.native_binary.formats import Function, Image, Span, Target
from trailmark.analysis.native_binary.mapping import (
    ExplicitMapping,
    SourceResolver,
    explicit_mappings,
)
from trailmark.analysis.native_binary.tools import (
    branch_target,
    call_target,
    instruction_rows,
    run_tool,
)
from trailmark.models import (
    BinaryArtifact,
    BinaryDiagnostic,
    BinaryDisassembly,
    BinaryImportOptions,
    BinaryInstruction,
    BinaryLimits,
    BinaryRange,
    BinarySelection,
    BinarySourceMapping,
    CodeGraph,
    CodeUnit,
    NodeKind,
    NodeOrigin,
    SourceLocation,
)
from trailmark.query.api import QueryEngine
from trailmark.storage.binary_index import IntervalIndex
from trailmark.storage.graph_store import GraphStore


@pytest.mark.mutation_fast
@pytest.mark.parametrize("field", ["objdump", "symbolizer", "debug_file", "mapping_file"])
@pytest.mark.parametrize("value", ["", 0, False, Path("tool")])
def test_import_options_reject_invalid_tool_paths(field: str, value: object) -> None:
    with pytest.raises(ValueError, match=field):
        BinaryImportOptions(**{field: value})  # ty: ignore[invalid-argument-type]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("index", [None, 0, 1])
def test_import_options_accept_explicit_slice_indices(index: int | None) -> None:
    assert BinaryImportOptions(slice_index=index).slice_index == index


@pytest.mark.mutation_fast
@pytest.mark.parametrize("index", [-1, -2, True, False, 0.0, "0"])
def test_import_options_reject_invalid_slice_indices(index: object) -> None:
    with pytest.raises(ValueError, match="slice_index"):
        BinaryImportOptions(slice_index=index)  # ty: ignore[invalid-argument-type]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "mappings",
    [
        (("old",),),
        (("old", "new", "extra"),),
        (["old", "new"],),
        (("", "new"),),
        (("old", ""),),
        ((1, "new"),),
        (("old", None),),
    ],
)
def test_import_options_reject_malformed_path_mapping_pairs(mappings: object) -> None:
    with pytest.raises(ValueError, match="path_mappings"):
        BinaryImportOptions(path_mappings=mappings)  # ty: ignore[invalid-argument-type]


@pytest.mark.mutation_fast
def test_import_options_preserve_valid_paths_mappings_and_ranges() -> None:
    selected = BinarySelection(0, 1)
    options = BinaryImportOptions(
        objdump="custom-objdump",
        symbolizer="custom-symbolizer",
        debug_file="debug",
        mapping_file="mapping",
        path_mappings=(("old", "new"),),
        ranges=(selected,),
    )
    assert (options.objdump, options.symbolizer, options.debug_file, options.mapping_file) == (
        "custom-objdump",
        "custom-symbolizer",
        "debug",
        "mapping",
    )
    assert options.path_mappings == (("old", "new"),)
    assert options.ranges == (selected,)


@pytest.mark.mutation_fast
@pytest.mark.parametrize("ranges", [[], [BinarySelection(0, 1)], (None,), ((0, 1),)])
def test_import_options_reject_invalid_range_collections(ranges: object) -> None:
    with pytest.raises(ValueError, match="ranges"):
        BinaryImportOptions(ranges=ranges)  # ty: ignore[invalid-argument-type]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "model",
    [
        "limits",
        "selection",
        "options",
        "diagnostic",
        "artifact",
        "mapping",
        "instruction",
        "disassembly",
    ],
)
def test_native_value_records_reject_reassignment(model: str) -> None:
    graph = evidence()
    values = {
        "limits": (BinaryLimits(), "tool_timeout"),
        "selection": (BinarySelection(0, 1), "start"),
        "options": (BinaryImportOptions(), "backend"),
        "diagnostic": (BinaryDiagnostic("partial", "missing evidence"), "message"),
        "artifact": (graph.binary_artifacts["image"], "path"),
        "mapping": (graph.binary_source_mappings["first"], "line"),
        "instruction": (BinaryInstruction(0, 1, "90", "nop", "", 0, 0), "mnemonic"),
        "disassembly": (BinaryDisassembly("image", 0, 1), "start"),
    }
    value, field = values[model]
    with pytest.raises(FrozenInstanceError):
        setattr(value, field, getattr(value, field))


@pytest.mark.mutation_fast
@pytest.mark.parametrize("partial", [False, True])
def test_binary_artifact_api_preserves_coverage_state(partial: bool) -> None:
    graph = evidence()
    if partial:
        graph.binary_artifacts["image"] = replace(
            graph.binary_artifacts["image"],
            complete=False,
            diagnostics=(BinaryDiagnostic("partial", "unmapped bytes"),),
        )
    engine = QueryEngine.from_graph(graph)
    (artifact,) = engine.binary_artifacts()
    artifact = json.loads(json.dumps(artifact))
    assert artifact["id"] == "image"
    assert artifact["complete"] is (not partial)
    assert artifact["diagnostics"] == (
        [{"code": "partial", "message": "unmapped bytes", "start": None, "end": None}]
        if partial
        else []
    )


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "truncated,has_diagnostic,complete",
    [
        (None, False, True),
        (None, True, False),
        (False, False, True),
        (False, True, False),
        (True, False, False),
        (True, True, False),
    ],
)
def test_binary_disassembly_is_complete_only_without_truncation_or_diagnostics(
    truncated: bool | None, has_diagnostic: bool, complete: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    diagnostics = (BinaryDiagnostic("partial", "unknown bytes"),) if has_diagnostic else ()
    result = (
        BinaryDisassembly("image", 0, 1, diagnostics=diagnostics)
        if truncated is None
        else BinaryDisassembly("image", 0, 1, truncated=truncated, diagnostics=diagnostics)
    )
    monkeypatch.setattr("trailmark.query.api.disassemble_binary", lambda *args, **kwargs: result)
    response = json.loads(
        json.dumps(QueryEngine.from_graph(evidence()).disassemble_binary("image", 0, 1))
    )
    assert response["complete"] is complete
    assert response["truncated"] is bool(truncated)
    assert response["diagnostics"] == (
        [{"code": "partial", "message": "unknown bytes", "start": None, "end": None}]
        if has_diagnostic
        else []
    )


@pytest.mark.mutation_fast
@pytest.mark.parametrize("line", [0, -1, True, False, "1", 1.5])
def test_binary_source_range_line_filter_requires_a_positive_integer(line: object) -> None:
    engine = QueryEngine.from_graph(evidence())
    with pytest.raises(ValueError, match="line must be a positive integer"):
        engine.binary_ranges("a:helper", line=line)  # ty: ignore[invalid-argument-type]


@pytest.mark.mutation_fast
def test_binary_source_range_line_one_and_missing_nodes_are_valid_queries() -> None:
    engine = QueryEngine.from_graph(evidence())
    assert engine.binary_ranges("a:helper", line=1) == []
    assert engine.binary_ranges("missing") == []


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "architecture,mnemonic,operands,expected",
    [
        ("x86_64", "jmp", "200 <callee>", 0x200),
        ("i386", "jmp", "*%eax", None),
        ("x86_64", "je", "200", None),
        ("arm", "b.w", "0x200", 0x200),
        ("arm", "bx", "lr", None),
        ("aarch64", "b", "0x200", 0x200),
        ("aarch64", "b.eq", "0x200", None),
        ("aarch64", "br", "x16", None),
        ("riscv32", "c.j", "200", 0x200),
        ("riscv64", "jal", "zero, 200", 0x200),
        ("riscv64", "jal", "ra, 200", None),
        ("ppc64", "b", "200", 0x200),
        ("ppc64le", "ba", "200", 0x200),
        ("s390x", "brcl", "15, 200", 0x200),
        ("s390x", "brcl", "8, 200", None),
        ("mips", "j", "200", 0x200),
        ("mips64el", "b", "200", 0x200),
        ("loongarch64", "b", "0x200", 0x200),
    ],
)
def test_tail_branch_recognition_is_conservative(
    architecture: str, mnemonic: str, operands: str, expected: int | None
) -> None:
    target, symbol = branch_target(architecture, mnemonic, operands)
    assert target == expected
    assert symbol == ("callee" if "<callee>" in operands else None)


@pytest.mark.mutation_fast
def test_tail_inference_requires_another_entry_and_an_established_owner(tmp_path: Path) -> None:
    image = Image(
        None,
        "ELF",
        Target("aarch64", 64, "little", "aarch64"),
        tmp_path / "image",
        "a" * 64,
        0,
        0x500,
        0,
        0,
        [Span(0x100, 0x500, 0)],
        [Span(0x100, 0x500, 0)],
        [
            Function(0x100, 0x20, ("caller",)),
            Function(0x200, 0x20, ("callee",)),
            Function(0x220, 0x20, ("caller.cold",)),
            Function(0x240, 0x20, ("caller",)),  # A distinct same-named function.
            Function(0x300, 0x20, ("stub",), "import_stub", "external"),
            Function(0x400, 0x20, ("resolver",), "linker_resolver"),
        ],
        [],
        False,
    )

    def instruction(address: int, mnemonic: str, operands: str) -> BinaryInstruction:
        return BinaryInstruction(
            address, 4, "00000000", mnemonic, operands, address, address - 0x100
        )

    rows = [
        instruction(0x100, "b", "0x110"),  # Local branch, not an entry.
        instruction(0x104, "b", "0x100"),  # Same entry.
        instruction(0x108, "b", "0x200"),
        instruction(0x10C, "b.ne", "0x200"),
        instruction(0x110, "br", "x16"),
        instruction(0x114, "b", "0x220"),  # GCC-style cold fragment.
        instruction(0x118, "b", "0x240"),
        instruction(0x220, "b", "0x100"),  # Rejoin its hot fragment.
        instruction(0x150, "b", "0x200"),  # Outside the caller's extent.
        instruction(0x300, "b", "0x200"),
        instruction(0x400, "b", "0x200"),
    ]
    result = _tail_calls(image, rows)
    assert [(r.address, r.target) for r in result if r.call_kind] == [
        (0x108, 0x200),
        (0x118, 0x240),
    ]


@pytest.mark.mutation_fast
def test_restored_debug_function_spans_all_ranges() -> None:
    graph = evidence()
    node = graph.nodes["bin.image:sub_1000"]
    graph.nodes[node.id] = replace(node, attributes=(("address", 0x1000), ("import_symbol", None)))
    graph.binary_ranges["last"] = BinaryRange("last", "image", node.id, 0x1030, 0x1040, 0x30, 0x30)
    image = Image(
        None,
        "ELF",
        Target("aarch64", 64, "little", "aarch64"),
        Path("unused"),
        "a" * 64,
        0,
        64,
        0,
        0x1000,
        [Span(0x1000, 0x1040, 0)],
        [Span(0x1000, 0x1040, 0)],
        [],
        [],
        False,
    )
    _restore_functions(image, list(graph.binary_ranges.values()), GraphStore(graph))
    assert [(f.address, f.size, f.import_symbol) for f in image.functions] == [(0x1000, 0x40, "")]


def evidence() -> CodeGraph:
    source = CodeUnit("a:helper", "helper", NodeKind.FUNCTION, SourceLocation("a.c", 1, 10))
    binary = CodeUnit(
        "bin.image:sub_1000",
        "helper",
        NodeKind.FUNCTION,
        SourceLocation("image", 0, 0),
        origin=NodeOrigin.BINARY,
    )
    artifact = BinaryArtifact(
        "image", "image", "a" * 64, "ELF", "x86_64", 64, "little", 0x1000, 0, 64
    )
    row = BinaryRange("range", "image", binary.id, 0x1000, 0x1010, 0, 16)
    first = BinarySourceMapping("first", row.id, source.id, 0x1001, 0x1003, "debug", "a.c", 2)
    second = BinarySourceMapping("second", row.id, source.id, 0x1008, 0x100A, "debug", "a.c", 5)
    return CodeGraph(
        nodes={source.id: source, binary.id: binary},
        binary_artifacts={artifact.id: artifact},
        binary_ranges={row.id: row},
        binary_source_mappings={first.id: first, second.id: second},
    )


def _mapping_file(tmp_path: Path, index: object) -> str:
    mapping = tmp_path / "mapping.json"
    row = {"source_node_id": "a:helper", "start": "0x1000", "end": "0x1004", "slice_index": index}
    mapping.write_text(json.dumps({"sha256": "a" * 64, "mappings": [row]}))
    return str(mapping)


@pytest.mark.mutation_fast
@pytest.mark.parametrize("index", [None, 0, 1])
def test_explicit_mapping_preserves_slice_index(tmp_path: Path, index: int | None) -> None:
    assert explicit_mappings(_mapping_file(tmp_path, index), "a" * 64, evidence()) == [
        ExplicitMapping("a:helper", BinarySelection(0x1000, 0x1004, "va"), index)
    ]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("index", [-1, False, True, "0", 0.5])
def test_explicit_mapping_rejects_invalid_slice_indices(tmp_path: Path, index: object) -> None:
    with pytest.raises(ValueError, match="slice_index must be a nonnegative integer"):
        explicit_mappings(_mapping_file(tmp_path, index), "a" * 64, evidence())


@pytest.mark.mutation_fast
def test_binary_evidence_is_frozen_and_discontiguous_source_spans_stay_separate() -> None:
    graph = evidence()
    row = graph.binary_ranges["range"]
    with pytest.raises(FrozenInstanceError):
        row.start = 1  # ty: ignore[invalid-assignment]
    engine = QueryEngine.from_graph(graph)
    assert [(row["start"], row["end"]) for row in engine.binary_ranges("a:helper")] == [
        (0x1001, 0x1003),
        (0x1008, 0x100A),
    ]
    assert [(row["start"], row["end"]) for row in engine.binary_ranges("a:helper", line=5)] == [
        (0x1008, 0x100A)
    ]
    assert engine.binary_ranges("bin.image:sub_1000")[0]["start"] == 0x1000
    assert engine.source_at_address("image", 0x1003) == []
    assert engine.source_at_address("image", 0x1009)[0]["line"] == 5


@pytest.mark.mutation_fast
@pytest.mark.parametrize("broken", ["range", "mapping", "artifact", "node"])
def test_invalid_native_commit_preserves_all_existing_state(broken: str) -> None:
    engine = QueryEngine.from_graph(evidence())
    before = engine.to_json()
    incoming = evidence()
    if broken == "range":
        incoming.binary_ranges["range"] = replace(incoming.binary_ranges["range"], file_offset=100)
    elif broken == "mapping":
        incoming.binary_source_mappings["first"] = replace(
            incoming.binary_source_mappings["first"], source_node_id="missing"
        )
    elif broken == "artifact":
        incoming.binary_artifacts["image"] = replace(
            incoming.binary_artifacts["image"], sha256="b" * 64
        )
    else:
        incoming.nodes["bin.image:sub_1000"] = replace(
            incoming.nodes["bin.image:sub_1000"], origin=NodeOrigin.SOURCE
        )
    with pytest.raises(ValueError):
        engine._store.add_binary_graph(incoming)  # noqa: SLF001
    assert engine.to_json() == before
    assert engine.source_at_address("image", 0x1001)[0]["source_node_id"] == "a:helper"


def test_codegraph_merge_checks_binary_identity_before_mutating_source_nodes() -> None:
    graph, incoming = evidence(), evidence()
    incoming.nodes["new:node"] = CodeUnit(
        "new:node", "node", NodeKind.MODULE, SourceLocation("new.c", 1, 2)
    )
    incoming.binary_artifacts["image"] = replace(
        incoming.binary_artifacts["image"], sha256="b" * 64
    )
    with pytest.raises(ValueError, match="identity"):
        graph.merge(incoming)
    assert "new:node" not in graph.nodes


@pytest.mark.mutation_fast
def test_overlapping_interval_index_retains_nested_frames_and_exclusive_ends() -> None:
    rows = [
        BinarySelection(0, 100),
        BinarySelection(10, 20),
        BinarySelection(11, 12),
        BinarySelection(100, 110),
    ]
    index = IntervalIndex(rows)
    assert index.containing(11, 12) == rows[:3]
    assert index.containing(20, 21) == rows[:1]
    assert index.containing(100, 101) == rows[3:]
    assert index.overlapping(20, 21) == rows[:1]
    assert index.containing(9, 11) == rows[:1]
    assert index.containing(19, 21) == rows[:1]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf"), True, "10"])
def test_binary_limits_reject_invalid_budgets(value: object) -> None:
    with pytest.raises(ValueError):
        BinaryLimits(tool_timeout=value)  # ty: ignore[invalid-argument-type]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "start,end,kind",
    [(True, 2, "va"), (-1, 2, "va"), (2, 2, "va"), (3, 2, "va"), (0, 1, "runtime")],
)
def test_binary_selection_rejects_ambiguous_or_invalid_addresses(
    start: int, end: int, kind: str
) -> None:
    with pytest.raises(ValueError):
        BinarySelection(start, end, kind)


@pytest.mark.mutation_fast
def test_import_options_reject_mutable_or_unsupported_configuration() -> None:
    with pytest.raises(ValueError):
        BinaryImportOptions(backend="other")  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError):
        BinaryImportOptions(path_mappings=[("a", "b")])  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError):
        BinaryImportOptions(slice_index=True)
    with pytest.raises(ValueError):
        BinaryImportOptions(limits=None)  # ty: ignore[invalid-argument-type]


def _host_process(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, MagicMock]:
    """Model ready pipes and process cleanup without waiting for a real child."""
    process = Mock(stdout=Mock(), stderr=Mock(), returncode=None)
    process.poll.side_effect = lambda: process.returncode

    def wait(timeout: float | None = None) -> int:
        process.returncode = -9
        return -9

    process.wait.side_effect = wait
    selector = MagicMock()
    selector.__enter__.return_value = selector
    selector.get_map.return_value = True
    monkeypatch.setattr(tools.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(tools.selectors, "DefaultSelector", lambda: selector)
    monkeypatch.setattr(tools, "time", SimpleNamespace(monotonic=lambda: 0.0))
    return process, selector


@pytest.mark.mutation_fast
def test_host_tool_output_budget_counts_both_pipes(monkeypatch: pytest.MonkeyPatch) -> None:
    process, selector = _host_process(monkeypatch)
    keys = [
        SimpleNamespace(fd=1, fileobj=process.stdout, data="stdout"),
        SimpleNamespace(fd=2, fileobj=process.stderr, data="stderr"),
    ]
    selector.select.side_effect = [[(key, 1) for key in keys]]
    output = {1: b"a" * 100, 2: b"b" * 100}

    def read(fd: int, size: int) -> bytes:
        chunk, output[fd] = output[fd][:size], output[fd][size:]
        return chunk

    monkeypatch.setattr(tools.os, "read", read)
    limits = BinaryLimits(max_output_bytes=128)
    result = run_tool(["tool"], limits, 5.0)
    assert result.diagnostic is not None
    assert result.diagnostic.code == "output_limit"
    assert (result.stdout, result.stderr) == (b"a" * 100, b"b" * 28)
    process.kill.assert_called_once()


@pytest.mark.mutation_fast
@pytest.mark.parametrize("stage", ["pipes", "wait"])
def test_host_tool_timeout_terminates_the_process(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    process, selector = _host_process(monkeypatch)
    if stage == "pipes":
        clock = iter((0.0, 0.0, 1.0, 1.0))
        monkeypatch.setattr(tools, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    else:
        selector.get_map.side_effect = [True, False]
        selector.select.return_value = [
            (SimpleNamespace(fd=1, fileobj=process.stdout, data="stdout"), 1),
            (SimpleNamespace(fd=2, fileobj=process.stderr, data="stderr"), 1),
        ]
        monkeypatch.setattr(tools.os, "read", lambda *_: b"")

        def timed_wait(timeout: float | None = None) -> int:
            if timeout is not None:
                raise tools.subprocess.TimeoutExpired("tool", timeout)
            process.returncode = -9
            return -9

        process.wait.side_effect = timed_wait
    result = run_tool(["tool"], BinaryLimits(tool_timeout=0.05), 5.0)
    assert result.diagnostic is not None
    assert result.diagnostic.code == "timeout"
    assert result.returncode == -9
    process.kill.assert_called_once()
    assert process.wait.call_count == (1 if stage == "pipes" else 2)
    process.stdout.close.assert_called_once()
    process.stderr.close.assert_called_once()
    assert selector.select.call_count == (0 if stage == "pipes" else 1)


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "architecture,mnemonic,operands,target",
    [
        ("x86_64", "callq", "0x1234 <helper>", 0x1234),
        ("arm", "blx", "0x1234 <helper>", 0x1234),
        ("aarch64", "bl", "0x1234 <helper>", 0x1234),
        ("riscv64", "jal", "ra,0x1234 <helper>", 0x1234),
        ("ppc64", "bl", "0x1234 <helper>", 0x1234),
        ("s390x", "brasl", "%r14,1234 <helper>", 0x1234),
        ("mips64el", "jal", "0x1234 <helper>", 0x1234),
        ("loongarch64", "bl", "0x1234 <helper>", 0x1234),
    ],
)
def test_call_targets_use_addresses_and_do_not_depend_on_symbol_comments(
    architecture: str,
    mnemonic: str,
    operands: str,
    target: int,
) -> None:
    assert call_target(architecture, mnemonic, operands)[1] == target
    assert call_target(architecture, mnemonic, operands.split(" <")[0])[1] == target


@pytest.mark.mutation_fast
def test_register_calls_and_return_jumps_are_distinct() -> None:
    assert call_target("arm", "blx", "r3")[:2] == ("indirect", None)
    assert call_target("x86_64", "callq", "*%rax")[:2] == ("indirect", None)
    assert call_target("riscv64", "jalr", "zero, 0(ra)")[0] is None
    assert call_target("loongarch64", "jirl", "$zero, $ra, 0")[0] is None
    assert call_target("s390x", "brasl", "%r0,1234")[0] is None
    assert call_target("arm", "blne", "0x1000")[1] == 0x1000
    assert call_target("arm", "bls", "0x1000")[0] is None
    assert call_target("arm", "blxne", "r3")[:2] == ("indirect", None)


@pytest.mark.mutation_fast
def test_decoder_rows_support_word_encodings_and_tabbed_operands() -> None:
    output = (
        b"  1000: 4903        \tldr\tr1, [pc, #12]\n  1002:\tea80 00e0 \teor.w\tr0, r0\n"
        b" 1006: 4fffd821 \tjirl \t$ra, $ra, -40\n 100a: R_ARM_CALL helper\n"
    )
    assert instruction_rows(output) == [
        (0x1000, 2, "ldr", "r1, [pc, #12]"),
        (0x1002, 4, "eor.w", "r0, r0"),
        (0x1006, 4, "jirl", "$ra, $ra, -40"),
    ]


@pytest.mark.mutation_fast
def test_source_resolution_preserves_duplicate_symbol_ambiguity() -> None:
    graph = CodeGraph(
        nodes={
            f"{prefix}:same": CodeUnit(
                f"{prefix}:same", "same", NodeKind.FUNCTION, SourceLocation(f"{prefix}.c", 1, 10)
            )
            for prefix in ("a", "b")
        },
        root_path="/checkout",
    )
    resolver = SourceResolver(graph, (("/build", "/checkout"),))
    assert resolver.symbol(("same",)) is None
    assert resolver.location("/build/a.c", 3) == "a:same"
    assert resolver.location("/other/a.c", 3) is None
    assert resolver.location("/build/a.c", 0) is None


@pytest.mark.mutation_fast
def test_empty_store_queries_need_no_native_dependency() -> None:
    store = GraphStore(CodeGraph())
    assert store.binary_artifacts() == []
    assert store.binary_ranges_for_node("missing") == []
    assert store.source_at_address("missing", 0) == []


@pytest.mark.mutation_fast
def test_automatic_tools_prefer_compatible_llvm_even_named_objdump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools_by_name = {
        "llvm-objdump": tools.Tool("/llvm", "llvm", "LLVM", "    x86 - 32-bit X86\n"),
        "objdump": tools.Tool("/apple", "llvm", "Apple LLVM", "    systemz - SystemZ\n"),
        "gobjdump": tools.Tool("/gnu", "gnu", "GNU"),
    }
    monkeypatch.setattr(tools.shutil, "which", lambda name: name if name in tools_by_name else None)
    monkeypatch.setattr(tools, "identify_tool", lambda name, *_: tools_by_name[name])
    monkeypatch.setattr(
        tools, "run_tool", lambda *_: tools.ToolResult(b"elf64-s390\n  s390:64-bit\n", b"", 0)
    )
    deadline = 100.0
    assert tools.select_objdump(BinaryImportOptions(), deadline, "s390x", "ELF").path == "/apple"
    assert (
        tools.select_objdump(BinaryImportOptions(backend="gnu"), deadline, "s390x", "ELF").path
        == "/gnu"
    )
    assert (
        tools.select_objdump(
            BinaryImportOptions(objdump="llvm-objdump"), deadline, "s390x", "ELF"
        ).path
        == "/llvm"
    )
    with pytest.raises(ValueError, match="backend"):
        tools.select_objdump(
            BinaryImportOptions(objdump="objdump", backend="gnu"), deadline, "s390x", "ELF"
        )


@pytest.mark.mutation_fast
def test_optional_lief_dependency_has_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from trailmark.analysis.native_binary import formats

    def missing(_: str) -> None:
        raise ImportError("missing optional dependency")

    monkeypatch.setattr(formats.importlib, "import_module", missing)
    with pytest.raises(ValueError, match=r"trailmark\[binary\]"):
        formats.lief_module()


@pytest.mark.mutation_fast
def test_fifo_input_is_rejected_without_waiting(tmp_path: Path) -> None:
    import os

    from trailmark.analysis.native_binary.formats import snapshot

    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    with pytest.raises(ValueError, match="regular file"):
        snapshot(fifo, tmp_path / "copy", float("inf"))
