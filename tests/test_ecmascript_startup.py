"""A module launch guard identifies the invoked function, not every nested callback."""

from pathlib import Path
from typing import Any

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _engine(tmp_path: Path, source: str, suffix: str = ".js") -> QueryEngine:
    (tmp_path / f"app{suffix}").write_text(source)
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    assert engine.parse_diagnostics() == []
    return engine


def _guards(engine: QueryEngine) -> list[dict[str, Any]]:
    return [e for e in engine.entrypoint_evidence() if e["rule"] == "ecmascript.main_guard"]


@pytest.mark.parametrize("suffix", [".js", ".mjs", ".jsx", ".ts", ".tsx"])
def test_launch_guard_retains_direct_call_and_declaration(tmp_path: Path, suffix: str) -> None:
    source = """function work() {}
if (import.meta.main) run();
function run() { work(); }
"""
    engine = _engine(tmp_path, source, suffix)
    assert engine.attack_surface() == [
        {
            "node_id": "app:run",
            "kind": "user_input",
            "trust_level": "trusted_internal",
            "asset_value": "low",
            "description": "ECMAScript module guard",
        }
    ]
    [site] = _guards(engine)
    assert site["node_id"] == "app:run" and site["source_id"] == "app"
    assert site["basis"] == "heuristic" and site["symbol"] == "run"
    assert site["reported"] and site["binding"] == "resolved"
    assert site["unresolved"] == ["runtime_activation", "module_loader", "launcher_version"]
    assert site["location"] == {
        "file_path": str(tmp_path / f"app{suffix}"),
        "start_line": 2,
        "end_line": 2,
        "start_col": 22,
        "end_col": 27,
    }
    assert len(engine.entrypoint_paths_to("work")) == 1
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert _guards(restored) == [site]

    negative = _engine(tmp_path, source.replace("if (", "if (!"), suffix)
    assert negative.paths_between("run", "work")
    assert negative.attack_surface() == _guards(negative) == []


def test_immediate_calls_keep_lexical_targets_and_separate_sites(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """function run() {}
if ((import.meta /* guard */ .main)) {
    const run = async () => {};
    await run();
    (run)();
    if (nested) skip();
    [0].forEach(() => skip());
} else { skip(); }
if (import.meta.main) run();
function skip() {}
""",
        ".ts",
    )
    assert sorted((e["location"]["start_line"], e["node_id"]) for e in _guards(engine)) == [
        (4, "app:run@3_16"),
        (5, "app:run@3_16"),
        (9, "app:run@1_0"),
    ]
    assert {e["node_id"] for e in engine.attack_surface()} == {"app:run@3_16", "app:run@1_0"}


@pytest.mark.parametrize("suffix", [".js", ".ts", ".tsx"])
def test_other_reads_do_not_disable_a_direct_launch(tmp_path: Path, suffix: str) -> None:
    engine = _engine(
        tmp_path,
        """function run() {}
if (!import.meta.main) run();
if (import.meta.main) run?.();
if (import.meta.main) run();
""",
        suffix,
    )
    [site] = _guards(engine)
    assert (site["location"]["start_line"], site["node_id"]) == (4, "app:run")


def test_move_guard_target_to_direct_relative_export(tmp_path: Path) -> None:
    declaration = "export const run = () => {};"
    guard = "if (import.meta.main) run();"
    local = _engine(tmp_path, f"{declaration}\n{guard}", ".ts")
    [here] = _guards(local)
    assert here["node_id"] == "app:run"

    (tmp_path / "service.ts").write_text(declaration)
    (tmp_path / "unrelated.ts").write_text(declaration)
    imported = 'import {run as start} from "./service.js";\nif (import.meta.main) start();'
    moved = _engine(tmp_path, imported, ".ts")
    [there] = _guards(moved)
    assert there["node_id"] == "service:run"
    assert there["source_id"] == here["source_id"] == "app"
    assert there["symbol"] == "start"
    assert there["location"]["file_path"] == here["location"]["file_path"]
    assert there["location"]["start_line"] == here["location"]["start_line"] == 2
    assert [e["node_id"] for e in moved.attack_surface()] == ["service:run"]
    for change in (
        imported.replace("import {", "import type {"),
        imported.replace("service", "absent"),
        imported.replace("start();", "{ const start = unavailable; start(); }"),
    ):
        missing = _engine(tmp_path, change, ".ts")
        assert missing.attack_surface() == _guards(missing) == []


def test_negating_guard_preserves_failure_ownership(tmp_path: Path) -> None:
    source = """function run() { throw new Error("deliberate"); }
if (import.meta.main) run();
"""
    direct = _engine(tmp_path, source, ".mjs")
    [site] = _guards(direct)
    assert site["node_id"] == "app:run"
    [event] = direct.exception_events("app:run")
    assert event["kind"] == "raise" and event["location"]["start_line"] == 1
    negative = _engine(tmp_path, source.replace("if (", "if (!"), ".mjs")
    assert _guards(negative) == negative.attack_surface() == []
    assert negative.exception_events("app:run") == [event]


def test_more_specific_tags_survive_module_guard(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        """export function handler() {}
function main() {}
function serve() {}
Deno.serve(serve);
if (import.meta.main) { handler(); main(); serve(); }
""",
    )
    entries = {e["node_id"]: e["description"] for e in engine.attack_surface()}
    assert entries == {
        "app:handler": "AWS Lambda handler",
        "app:main": "CLI main() entrypoint",
        "app:serve": "Deno HTTP route handler",
    }
    assert {e["node_id"] for e in _guards(engine)} == set(entries)


@pytest.mark.parametrize(
    "guard",
    [
        "if (!import.meta.main) run();",
        "if (enabled && import.meta.main) run();",
        "if (import.meta.other) run();",
        "if (import.meta?.main) run();",
        "if (config.main) run();",
        "if (import.meta.main) {} else run();",
        "if (import.meta.main) { if (enabled) run(); }",
        "function setup() { if (import.meta.main) run(); }",
        "if (import.meta.main) wrap(run());",
        "if (import.meta.main) obj.run();",
        "if (import.meta.main) schedule(() => run());",
        "if (import.meta.main) run?.();",
        "if (import.meta.main) { const run = unknown; run(); }",
        "run = replacement; if (import.meta.main) run();",
        "if (import.meta.main) run(); run = replacement;",
        "import.meta.main = true; if (import.meta.main) run();",
        "delete import.meta.main; if (import.meta.main) run();",
        'import.meta["main"] = true; if (import.meta.main) run();',
        "const meta = import.meta; meta.main = true; if (import.meta.main) run();",
    ],
)
def test_unrelated_or_mutated_guards_retain_only_the_body(tmp_path: Path, guard: str) -> None:
    source = "function work() {}\nfunction run() { work(); }\n" + guard
    engine = _engine(tmp_path, source)
    assert engine.paths_between("run", "work")
    assert engine.attack_surface() == _guards(engine) == []


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        (".js", "if (import.meta.main) run(); const run = () => {};"),
        (".js", "let run = () => {}; if (import.meta.main) run();"),
        (".js", "function* run() {} if (import.meta.main) run();"),
        (".js", "function run() {} function run() {} if (import.meta.main) run();"),
        (".cjs", "function run() {} if (import.meta.main) run();"),
    ],
)
def test_unsupported_launcher_bindings(tmp_path: Path, source: str, suffix: str) -> None:
    engine = _engine(tmp_path, source, suffix)
    assert engine.attack_surface() == _guards(engine) == []


def test_generators_and_reassigned_exports_do_not_launch(tmp_path: Path) -> None:
    (tmp_path / "tasks.mjs").write_text(
        """export function* produce() {}
export function run() {}
run = replacement;
"""
    )
    source = """import { produce, run } from "./tasks.mjs";
if (import.meta.main) { produce(); run(); }
"""
    engine = _engine(tmp_path, source, ".mjs")
    assert engine.attack_surface() == _guards(engine) == []
