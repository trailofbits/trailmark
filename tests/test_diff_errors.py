"""Error comparisons preserve occurrence and handler ownership across checkouts."""

from __future__ import annotations

import json
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from tests.parse_work import count_work
from trailmark.analysis.diff import format_diff
from trailmark.models.edges import EdgeConfidence
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _snapshot(root: Path, source: str, language: str = "python") -> QueryEngine:
    root.mkdir()
    suffix = {"python": "py", "javascript": "js", "c_sharp": "cs"}.get(language, language)
    (root / f"app.{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(root), language=language, strict=True)
    return QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)


def _change(
    before: QueryEngine, after: QueryEngine, owner: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    diff = after.diff_against(before)
    (record,) = diff["nodes"]["modified"]
    assert record["id"] == owner
    assert list(record["changes"]) == ["error_evidence"]
    observed = record["changes"]["error_evidence"]
    earlier, later = observed["before"], observed["after"]
    assert earlier != later
    assert "file_path" not in json.dumps(observed)
    assert before.diff_against(after)["nodes"]["modified"] == [
        {"id": owner, "changes": {"error_evidence": {"before": later, "after": earlier}}}
    ]
    assert f"  ~ {owner}  (error_evidence)" in format_diff(diff)
    assert diff["call_sites"] == diff["edges"] == {"added": [], "removed": []}
    return earlier, later


def _outcomes(engine: QueryEngine, owner: str = "app:target") -> list[str]:
    return [path["outcome"] for path in engine.error_trace(owner)["paths"]]


@pytest.mark.parametrize("original", ["pass", "assert x > 0"])
def test_only_changed_owner_reports_failure_signal(tmp_path: Path, original: str) -> None:
    def source(statement: str) -> str:
        return f"def target(x): {statement}\ndef steady(x): assert x > 0\n"

    before = _snapshot(tmp_path / "before", source(original))
    after = _snapshot(tmp_path / "after", source("assert x < 0"))
    old, new = _change(before, after, "app:target")
    expected = {
        "action": "assert",
        "expression": "assert x < 0",
        "outcome": None,
        "confidence": "inferred",
        "error_type": "AssertionError",
    }
    assert new["signals"] == [expected]
    assert old["signals"] == ([] if original == "pass" else [{**expected, "expression": original}])
    assert _outcomes(after) == ["graph_boundary"]


def test_missing_empty_and_weaker_evidence_remain_distinct(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("def target(x): assert x\ndef steady(): pass\n")
    graph = parse_directory(str(tmp_path), "python", strict=True)
    engine = QueryEngine.from_graph(graph)

    def snapshot() -> QueryEngine:
        return QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)

    facts = graph.error_evidence["app:target"]
    (signal,) = facts.signals
    before = snapshot()
    graph.error_evidence["app:target"] = replace(
        facts, signals=(replace(signal, confidence=EdgeConfidence.UNCERTAIN),)
    )
    old, new = _change(before, snapshot(), "app:target")
    assert new["signals"] == [{**old["signals"][0], "confidence": "uncertain"}]

    known = snapshot()
    del graph.error_evidence["app:steady"]
    missing = snapshot()
    (record,) = missing.diff_against(known)["nodes"]["modified"]
    assert record["id"] == "app:steady"
    delta = record["changes"]["error_evidence"]
    empty = delta["before"]
    assert empty["language"] == "python" and empty["signals"] == []
    assert delta["after"] is None
    (reverse,) = known.diff_against(missing)["nodes"]["modified"]
    assert reverse["changes"]["error_evidence"] == {"before": None, "after": empty}


@pytest.mark.parametrize("statement", ["assert x", "target()"])
def test_protected_membership_changes_without_changing_source_operations(
    tmp_path: Path, statement: str
) -> None:
    wrapped = statement == "target()"
    owner = "app:caller" if wrapped else "app:target"

    def source(inside: str, outside: str) -> str:
        header = (
            "def target(): raise AssertionError()\ndef caller():" if wrapped else "def target(x):"
        )
        return (
            f"{header}\n    try:\n        {inside}\n"
            f"    except AssertionError:\n        return 1\n    {outside}\n"
            "def steady(x): assert x\n"
        )

    before = _snapshot(tmp_path / "left", source(statement, "pass"))
    after = _snapshot(tmp_path / "right", source("pass", statement))
    assert _outcomes(before) == ["returned"]
    assert _outcomes(after) == ["graph_boundary"]
    old, new = _change(before, after, owner)
    assert old["signals"] == new["signals"]
    assert old["exits"] == new["exits"]
    assert old["regions"][0]["protected_by"] == new["regions"][0]["protected_by"] == [1]
    if wrapped:
        (call,) = old["regions"][0]["calls"]
        assert call["syntax"] == "target()" and call["occurrence"] == 1
        assert "calls" not in new["regions"][0]
    else:
        assert old["regions"][0]["signals"] == [1]
        assert "signals" not in new["regions"][0]


@pytest.mark.parametrize(
    ("language", "source", "owner", "spelling", "first", "second", "outcomes"),
    [
        (
            "c_sharp",
            "using Failure = System.InvalidOperationException; using Extra = System.String;\n"
            "class NotFound : System.InvalidOperationException {} "
            "class App { void run() { try { throw new NotFound(); } catch (Failure) {} } }",
            "app:App.run",
            "Failure",
            "System.InvalidOperationException",
            "System.ArgumentException",
            ["caught", "graph_boundary"],
        ),
        (
            "java",
            "import java.lang.IllegalStateException; import java.util.List;\n"
            "class App { void run() { try { throw new java.lang.IllegalStateException(); } "
            "catch (IllegalStateException ex) {} } }",
            "app:App.run",
            "IllegalStateException",
            "java.lang.IllegalStateException",
            "custom.IllegalStateException",
            ["graph_boundary"],
        ),
        (
            "php",
            "<?php use RuntimeException as Failure; use DateTime as Extra;\n"
            "function run() { try { throw new RuntimeException(); } catch (Failure $e) {} }",
            "app:run",
            "Failure",
            "RuntimeException",
            "LogicException",
            ["graph_boundary"],
        ),
    ],
)
def test_catch_rebinding_only_changes_the_affected_owner(
    tmp_path: Path,
    language: str,
    source: str,
    owner: str,
    spelling: str,
    first: str,
    second: str,
    outcomes: list[str],
) -> None:
    before = _snapshot(tmp_path / "before", source, language)
    after = _snapshot(tmp_path / "after", source.replace(first, second, 1), language)
    assert _outcomes(before, owner) == ["caught"]
    assert _outcomes(after, owner) == outcomes
    old, new = _change(before, after, owner)
    assert old["type_bindings"] == {spelling: first}
    assert new["type_bindings"] == {spelling: second}
    assert old | {"type_bindings": new["type_bindings"]} == new


def test_exception_bindings_do_not_depend_on_unrelated_classes_or_aliases(tmp_path: Path) -> None:
    source = (
        "using Failure = System.InvalidOperationException; using Extra = System.String;\n"
        "class App { void run() { try { throw new Failure(); } catch (System.Exception) {} } }"
    )
    before = _snapshot(tmp_path / "before", source, "c_sharp")
    after = _snapshot(
        tmp_path / "after",
        source.replace("System.String", "System.Int32") + " class Other : System.Exception {}",
        "c_sharp",
    )
    for engine in (before, after):
        (path,) = engine.error_trace("app:App.run")["paths"]
        assert path["outcome"] == "caught"
        assert path["steps"][0]["error_type"] == "System.InvalidOperationException"
    assert before.diff_against(after)["nodes"]["modified"] == []


def test_java_resource_header_owns_acquisition_and_close_across_snapshots(tmp_path: Path) -> None:
    def source(acquire: str) -> str:
        return (
            "class R implements AutoCloseable { public void close() {} }\n"
            "class App {\n"
            "    static R open() { throw new IllegalStateException(); }\n"
            f"    static void run() {{ {acquire} {{}} catch (IllegalStateException e) {{}} }}\n"
            "}\n"
        )

    protected = source("try (R r = open())")
    before = _snapshot(tmp_path / "before", protected, "java")
    moved = _snapshot(tmp_path / "moved", "\n\n" + protected, "java")
    after = _snapshot(tmp_path / "after", source("R r = open(); try (r)"), "java")
    assert format_diff(moved.diff_against(before)) == "No structural changes."
    assert _outcomes(before, "app:App.open") == ["caught"]
    assert _outcomes(after, "app:App.open") == ["graph_boundary"]
    old, new = _change(before, after, "app:App.run")
    assert old["signals"] == new["signals"]
    header, resource, body, handler = old["regions"]
    (call,) = resource["calls"]
    assert (call["syntax"], call["occurrence"]) == ("open()", 1)
    assert header == {"resource_headers": [1]}
    assert body == {"protected_by": [1, 2]}
    assert handler == {"handler_bodies": [2]}
    assert new["regions"] == [header, {"parent": 1, "signals": [1]}, body, handler]
    assert resource == {**new["regions"][1], "calls": [call]}


def test_java_failure_during_acquisition_only_closes_earlier_resources(tmp_path: Path) -> None:
    def snapshot(name: str, a: str, b: str) -> QueryEngine:
        return _snapshot(
            tmp_path / name,
            "class R implements AutoCloseable { public void close() {} }\n"
            "class App {\n"
            "    static R open() { throw new IllegalStateException(); }\n"
            f"    static void run(R old) {{ try (R a = {a}; R b = {b}) {{}} "
            "catch (IllegalStateException e) {} }\n"
            "}\n",
            "java",
        )

    first = snapshot("first", "open()", "old")
    second = snapshot("second", "old", "open()")
    before, after = _change(first, second, "app:App.run")
    assert before["signals"] == after["signals"]
    for engine, facts, earlier, pos in ((first, before, [], 0), (second, after, ["a"], 1)):
        (path,) = engine.error_trace("app:App.open")["paths"]
        assert path["outcome"] == "caught"
        assert [
            s["expression"] for s in path["steps"] if s["action"] == "possible_suppressed_close"
        ] == earlier
        resources = facts["regions"][1:3]
        assert [r["parent"] for r in resources] == [1, 1]
        assert [facts["signals"][r["signals"][0] - 1]["expression"] for r in resources] == [
            "a",
            "b",
        ]
        assert resources[pos]["calls"][0]["syntax"] == "open()"
        assert "calls" not in resources[1 - pos]


def test_changed_callable_execution_and_missing_await(tmp_path: Path) -> None:
    body = "def target(): raise ValueError()\n"
    caller = "async def caller(): await target()\n"
    before = _snapshot(tmp_path / "plain", body + caller)
    after = _snapshot(tmp_path / "async", "async " + body + caller)
    old, new = _change(before, after, "app:target")
    assert [old["execution"], new["execution"]] == ["call", "async"]
    dropped = _snapshot(tmp_path / "dropped", "async " + body + caller.replace("await ", ""))
    assert _outcomes(after) == ["graph_boundary"]
    assert _outcomes(dropped) == ["async_boundary"]
    old, new = _change(after, dropped, "app:caller")
    assert old["awaited"][0]["syntax"] == "target()"
    assert new["awaited"] == []


def test_returning_a_rejection_changes_the_signal_boundary(tmp_path: Path) -> None:
    src = "function target(){ return Promise.reject(1) }\n"
    before = _snapshot(tmp_path / "left", src, "javascript")
    after = _snapshot(tmp_path / "right", src.replace("return ", ""), "javascript")
    assert _outcomes(before) == ["graph_boundary"]
    assert _outcomes(after) == ["async_boundary"]
    old, new = _change(before, after, "app:target")
    (signal,) = old["signals"]
    assert signal["action"] == "reject" and signal["outcome"] is None
    assert new["signals"] == [{**signal, "outcome": "async_boundary"}]


def test_go_return_and_result_use_are_independent(tmp_path: Path) -> None:
    target = "package sample\nfunc target(failure error) error { return failure }\n"
    caller = "func caller(failure error) error { return target(failure) }\n"
    before = _snapshot(tmp_path / "before", target + caller, "go")
    cleared = _snapshot(
        tmp_path / "cleared", target.replace("return failure", "return nil") + caller, "go"
    )
    assert _outcomes(before) == ["graph_boundary"]
    assert _outcomes(cleared) == []
    old, new = _change(before, cleared, "app:target")
    assert old["returns"] == [{"index": 0, "expression": "failure"}]
    assert new["returns"] == []
    discarded = _snapshot(
        tmp_path / "discarded",
        target + caller.replace("return target(failure)", "target(failure); return nil"),
        "go",
    )
    assert _outcomes(discarded) == ["discarded"]
    old, new = _change(before, discarded, "app:caller")
    assert [old["uses"][0]["action"], new["uses"][0]["action"]] == ["forward", "discard"]
    assert old["uses"][0]["call"] == new["uses"][0]["call"]
    assert old["uses"][0]["call"]["syntax"] == "target(failure)"


def test_same_calls_swap_which_occurrence_two_handlers_cover(tmp_path: Path) -> None:
    def source(first: str, last: str) -> str:
        return (
            "def target(): raise ValueError()\ndef caller():\n"
            f"    {first}\n"
            "    try:\n        try:\n            target()\n"
            "        except TypeError:\n            return 1\n"
            "        except ValueError:\n            return 2\n"
            "    finally:\n        cleanup()\n"
            f"    {last}\n"
        )

    before = _snapshot(tmp_path / "left", source("pass", "target()"))
    after = _snapshot(tmp_path / "right", source("target()", "pass"))
    assert _outcomes(before) == ["returned", "graph_boundary"]
    assert _outcomes(after) == ["graph_boundary", "returned"]
    old, new = _change(before, after, "app:caller")
    for i, facts in enumerate((old, new), 1):
        outer, inner, *bodies = facts["regions"]
        assert outer == {"protected_by": [3]}
        assert inner["parent"] == 1 and inner["protected_by"] == [1, 2]
        assert [b["handler_bodies"] for b in bodies] == [[1], [2]]
        (call,) = inner["calls"]
        assert (call["caller"]["name"], call["syntax"], call["occurrence"]) == (
            "caller",
            "target()",
            i,
        )


def test_relocated_or_renamed_wrappers_do_not_change_sibling_evidence(tmp_path: Path) -> None:
    target = "async def target(): raise ValueError()\n"
    wrapper = (
        "async def first():\n    try:\n        await target()\n"
        "    except ValueError:\n        return 1\n"
    )
    sibling = "def sibling(x): assert x\n"
    before = _snapshot(tmp_path / "a", target + wrapper + sibling)
    moved = _snapshot(tmp_path / "b", "\n\n" + sibling + wrapper + target)
    assert format_diff(moved.diff_against(before)) == "No structural changes."
    renamed = _snapshot(tmp_path / "c", sibling + wrapper.replace("first", "second") + target)
    nodes = renamed.diff_against(before)["nodes"]
    assert [v["id"] for v in nodes["removed"]] == ["app:first"]
    assert [v["id"] for v in nodes["added"]] == ["app:second"]
    assert nodes["modified"] == []


def test_lua_protected_callback_uses_a_portable_target(tmp_path: Path) -> None:
    source = (
        "local function target() error('x') end\nlocal function run() return pcall(target) end\n"
    )
    before = _snapshot(tmp_path / "left", source, "lua")
    moved = _snapshot(tmp_path / "moved", "\n" + source, "lua")
    after = _snapshot(tmp_path / "right", source.replace("run()", "run(pcall)"), "lua")
    assert before.diff_against(moved)["nodes"]["modified"] == []
    (change,) = [r for r in after.diff_against(before)["nodes"]["modified"] if r["id"] == "app:run"]
    delta = change["changes"]["error_evidence"]
    (link,) = delta["before"]["protected_calls"]
    assert link["call"]["syntax"] == "pcall(target)"
    assert link["target"] == {
        "name": "target",
        "source": {"root": "root", "relative": "app.lua"},
        "occurrence": 1,
    }
    assert delta["after"]["protected_calls"] == []


def test_php_diagnostic_attachment_follows_the_registration(tmp_path: Path) -> None:
    registration = "set_error_handler(function($s,$m){return true;});"
    trigger = "trigger_error('oops');"

    def source(first: str, second: str) -> str:
        return f"<?php function handle() {{ {first} {second} }}\n"

    before = _snapshot(tmp_path / "left", source(registration, trigger), "php")
    after = _snapshot(tmp_path / "right", source(trigger, registration), "php")
    (record,) = after.diff_against(before)["nodes"]["modified"]
    assert record["id"] == "app:handle"
    delta = record["changes"]["error_evidence"]
    (prior,) = delta["before"]["diagnostics"]
    (current,) = delta["after"]["diagnostics"]
    assert prior["call"] == current["call"]
    assert prior["severity"] == current["severity"] == "E_USER_NOTICE"
    assert prior["state"] == "local" and current["state"] == "ambient"
    assert prior["registration"]["syntax"] == registration[:-1]
    assert prior["callback"]["name"] == "handle.$lambda"
    assert current["registration"] is current["callback"] is None


def test_handler_membership_does_not_rescan_every_site_per_region(tmp_path: Path) -> None:
    work = []
    for size in (24, 96):
        source = (
            "def check(x):\n"
            + "    try:\n        assert x\n    except ValueError:\n        pass\n" * size
        )
        before = _snapshot(tmp_path / f"before-{size}", source)
        after = _snapshot(tmp_path / f"after-{size}", "\n" + source)
        diff, steps = count_work(partial(after.diff_against, before), max_work=1_000_000)
        assert diff["nodes"]["modified"] == []
        assert steps > 0
        work.append(steps)
    assert work[1] <= 6 * work[0]
