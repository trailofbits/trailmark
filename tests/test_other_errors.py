"""Runtime errors, declared failure modes, and proof obligations stay distinct."""

from pathlib import Path

import pytest

from tests.parse_work import count_work
from trailmark.models import CodeGraph, EdgeConfidence, ErrorTrace
from trailmark.parse import parse_directory, parse_file

pytestmark = pytest.mark.mutation_fast


def _graph(tmp_path: Path, language: str, source: str) -> CodeGraph:
    path = tmp_path / "sample.txt"
    path.write_text(source)
    return parse_file(str(path), language=language)


def _trace(graph: CodeGraph, owner: str) -> ErrorTrace:
    trace = graph.error_trace(owner)
    assert trace is not None
    return trace


def test_sql_dollar_body_uses_statement_boundaries_and_byte_columns(tmp_path: Path) -> None:
    source = """  CREATE FUNCTION run() RETURNS void AS $fn$
BEGIN
  -- RAISE NOTICE 'comment';
  /* /* RAISE EXCEPTION 'nested'; */ */
  EXECUTE $$BEGIN RAISE EXCEPTION 'dynamic'; END$$;
  RAISE NOTICE 'é'; raise warning 'warn';
  RAISE EXCEPTION
    'failure';
END;
$fn$ LANGUAGE plpgsql;
CREATE FUNCTION other() RETURNS void LANGUAGE sql AS $$SELECT 'RAISE'$$;
"""
    graph, _ = count_work(lambda: _graph(tmp_path, "sql", source), max_work=50_000)
    trace = _trace(graph, "sample:run")
    assert [s.action for s in trace.origins] == ["diagnostic", "diagnostic", "throw"]
    assert [p.outcome for p in trace.paths] == ["continued", "continued", "graph_boundary"]
    first, second, last = trace.origins
    assert first.location.start_line == 6
    assert second.location.start_col == len("  RAISE NOTICE 'é'; ".encode())
    assert last.expression == "RAISE EXCEPTION\n    'failure';"
    assert last.location.end_line == 8
    assert last.location.end_col == len("    'failure';")
    assert not _trace(graph, "sample:other").origins


def test_sql_rethrow_and_handler_uncertainty(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "sql",
        """CREATE PROCEDURE run() LANGUAGE plpgsql AS $$
BEGIN RAISE 'bad'; EXCEPTION WHEN OTHERS THEN RAISE; END;
$$;""",
    )
    trace = _trace(graph, "sample:run")
    assert [s.action for s in trace.origins] == ["throw", "rethrow"]
    # The handler protects the initial raise. It cannot catch its own rethrow.
    assert [p.outcome for p in trace.paths] == ["unknown_handler", "graph_boundary"]
    assert [s.action for s in trace.paths[0].steps] == ["throw", "possible_catch"]
    assert "handler_matching_unmodeled" in trace.gaps
    assert "sql_call_sites_unmodeled" in trace.gaps


@pytest.mark.parametrize("language", ["whyml", "fstar"])
def test_caller_try_body_excludes_its_own_handler(tmp_path: Path, language: str) -> None:
    end = " end" if language == "whyml" else ""
    graph = _graph(
        tmp_path,
        language,
        f"""module X
exception E
let stop () = raise E
let guard () = try stop () with E -> stop (){end}
let plain () = stop ()
{end}""",
    )
    trace = _trace(graph, "sample:X.stop")
    assert [
        (p.steps[1].node_id, p.steps[1].location.start_col, p.outcome) for p in trace.paths
    ] == [
        ("sample:X.guard", 19, "unknown_handler"),
        ("sample:X.guard", 37, "graph_boundary"),
        ("sample:X.plain", 15, "graph_boundary"),
    ]
    assert [s.action for s in trace.paths[0].steps] == ["throw", "caller", "possible_catch"]
    assert trace.paths[0].steps[-1].confidence == EdgeConfidence.UNCERTAIN
    assert "handler_matching_unmodeled" in trace.gaps


def test_rego_physical_clauses_keep_failure_locations_across_files(tmp_path: Path) -> None:
    (tmp_path / "a.rego").write_text("package app\nf if { false }\nf if { 3 / 0 == 0 }\n")
    (tmp_path / "b.rego").write_text("package app\nf if { 1 % 0 == 0 }\ng if { 2 / 1 == 1 }\n")
    graph = parse_directory(str(tmp_path), language="rego", strict=True)
    trace = _trace(graph, "app:f")
    assert {Path(s.location.file_path).name: s.expression for s in trace.origins} == {
        "a.rego": "3 / 0",
        "b.rego": "1 % 0",
    }
    assert [p.outcome for p in trace.paths] == ["undefined_or_error"] * 2
    assert "strict_builtin_errors_unknown" in trace.gaps
    assert all(_trace(graph, s.node_id).origins == (s,) for s in trace.origins)
    assert not _trace(graph, "app:g").origins

    # Parse diagnostics belong to physical files, even for a shared package and rule.
    (tmp_path / "b.rego").write_text("package app\nf if { 1 % 0 == 0 }\ninvalid..head := 1\n")
    graph = parse_directory(str(tmp_path), language="rego")
    assert "source_parse_errors" in _trace(graph, "app:f").gaps
    assert "source_parse_errors" not in _trace(graph, "app:f.$clause@a_3_0").gaps


def test_lean_call_syntax_excludes_local_bindings(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "lean",
        """def fail (msg : String) : IO Unit := throw (IO.userError msg)
def crash (msg : String) : Nat := panic! msg
def shadow (throw : Nat → Nat) : Nat := throw 2
def localShadow : Nat := let throw := id; throw 2
""",
    )
    (throw,) = _trace(graph, "sample:fail").origins
    assert (throw.action, throw.expression) == ("throw", "throw (IO.userError msg)")
    assert throw.confidence == EdgeConfidence.UNCERTAIN
    assert _trace(graph, "sample:crash").paths[0].outcome == "possible_panic"
    assert not _trace(graph, "sample:shadow").origins
    assert not _trace(graph, "sample:localShadow").origins


def test_dafny_proof_check_and_runtime_expect(tmp_path: Path) -> None:
    graph = _graph(tmp_path, "dafny", "method stop() { assert false; expect false; }")
    trace = _trace(graph, "sample:stop")
    assert [s.action for s in trace.origins] == ["assert", "expect"]
    assert [p.outcome for p in trace.paths] == ["proof_obligation", "possible_halt"]


def test_fstar_excludes_bound_applications_and_distinguishes_local_try(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "fstar",
        """module X
exception E
let stop () = raise E
let local x = let raise = x in raise E
let shadow raise = raise E
let guard () = try raise E with E -> ()
""",
    )
    trace = _trace(graph, "sample:X.stop")
    assert trace.origins[0].error_type == "E"
    assert trace.origins[0].confidence == EdgeConfidence.UNCERTAIN
    assert trace.paths[0].outcome == "graph_boundary"
    assert not _trace(graph, "sample:X.local").origins
    assert not _trace(graph, "sample:X.shadow").origins
    assert _trace(graph, "sample:X.guard").paths[0].outcome == "unknown_handler"


def test_whyml_separates_raises_contract_from_execution(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "whyml",
        """module X
exception E
let stop () : unit raises {E} = raise E
let guard () : unit = try raise E with E -> () end
let ghost erased () = raise E
let erased_body () = ghost (raise E)
let erased_value () = let ghost x = raise E in ()
exception Payload int
let payload () = raise (Payload 42)
end""",
    )
    trace = _trace(graph, "sample:X.stop")
    assert [s.action for s in trace.origins] == ["raises", "throw"]
    assert [p.outcome for p in trace.paths] == ["declared_exception", "graph_boundary"]
    assert trace.origins[1].error_type == "E"
    assert _trace(graph, "sample:X.guard").paths[0].outcome == "unknown_handler"
    assert not _trace(graph, "sample:X.erased").origins
    assert not _trace(graph, "sample:X.erased_body").origins
    assert not _trace(graph, "sample:X.erased_value").origins
    assert _trace(graph, "sample:X.payload").origins[0].error_type == "Payload"


@pytest.mark.parametrize(
    ("language", "source", "owner", "action"),
    [
        (
            "tlaplus",
            "---- MODULE X ----\nBad == FALSE\nTHEOREM T == TRUE\n====",
            "sample:X.T",
            "theorem",
        ),
        ("tamarin", 'theory X begin\nlemma Truth: "T"\nend', "sample:X.lemma.Truth", "lemma"),
        ("proverif", "free c:channel.\nquery attacker(c).\nprocess 0", "sample:query@2", "query"),
        ("rocq", "Lemma example : True. Proof. exact I. Qed.", "sample:sample.example", "theorem"),
    ],
)
def test_formal_claims_are_not_runtime_failures(
    tmp_path: Path, language: str, source: str, owner: str, action: str
) -> None:
    graph = _graph(tmp_path, language, source)
    trace = _trace(graph, owner)
    assert [s.action for s in trace.origins] == [action]
    assert [p.outcome for p in trace.paths] == ["proof_obligation"]
    assert "proof_only" in trace.gaps
    assert not any(facts.signals for key, facts in graph.error_evidence.items() if key != owner)


def test_rocq_fail_is_an_expected_command_failure(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path, "rocq", "Fail Definition wrong : nat := true.\nAxiom impossible : False."
    )
    trace = _trace(graph, "sample")
    assert trace.origins[0].expression == "Fail Definition wrong : nat := true."
    assert trace.paths[0].outcome == "expected_failure"
    assert not _trace(graph, "sample:sample.impossible").origins


def test_thrift_retains_each_declared_exception(tmp_path: Path) -> None:
    graph = _graph(
        tmp_path,
        "thrift",
        "exception A {} exception B {} service RPC {void call() throws (1:A a,2:B b)}",
    )
    trace = _trace(graph, "sample:RPC.call")
    assert [o.error_type for o in trace.origins] == ["A", "B"]
    assert [p.outcome for p in trace.paths] == ["declared_exception"] * 2
    assert all(len(p.steps) == 1 for p in trace.paths)


@pytest.mark.parametrize(
    ("language", "source", "owner", "action", "expression"),
    [
        (
            "graphql",
            "type Query { f: [String!]!, g(x: Int!): String }",
            "Query",
            "non_null",
            "[String!]!",
        ),
        (
            "proto",
            'syntax = "proto3"; message R {} service API { '
            "rpc f(R) returns (.google.rpc.Status); rpc g(R) returns (R); }",
            "API",
            "status_result",
            ".google.rpc.Status",
        ),
    ],
)
def test_schema_evidence_requires_an_explicit_result_contract(
    tmp_path: Path,
    language: str,
    source: str,
    owner: str,
    action: str,
    expression: str,
) -> None:
    graph = _graph(tmp_path, language, source)
    trace = _trace(graph, f"sample:{owner}.f")
    assert [(o.action, o.expression) for o in trace.origins] == [(action, expression)]
    assert [p.outcome for p in trace.paths] == ["schema_contract"]
    assert "schema_only" in trace.gaps
    assert not _trace(graph, f"sample:{owner}.g").origins
