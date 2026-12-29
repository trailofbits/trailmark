"""Source-level Python directory and package startup, distinct from script guards."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_directory
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _parse(root: Path, **sources: str) -> QueryEngine:
    for name, source in sources.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(source)
    return QueryEngine.from_directory(str(root), language="auto")


@pytest.mark.parametrize("package", [True, False], ids=["package", "namespace"])
def test_moving_a_direct_launch_changes_just_its_entrypoint(tmp_path: Path, package: bool) -> None:
    sources = {"pkg/__init__.py": ""} if package else {}
    code = "def run(): print('ok')\ndef other(): pass\nrun()\n"
    sources.update({"pkg/__main__.py": code, "pkg/extra.py": "def other(): pass\n"})
    engine = _parse(tmp_path, **sources)
    [tag] = engine.attack_surface()
    assert tag["node_id"] == "pkg.__main__:run"
    assert (tag["kind"], tag["trust_level"], tag["asset_value"]) == (
        "user_input",
        "trusted_internal",
        "low",
    )
    [fact] = [e for e in engine.entrypoint_evidence() if e["rule"] == "python.main_module"]
    assert fact["source_id"] == "pkg.__main__"
    assert fact["node_id"] == tag["node_id"]
    assert fact["symbol"] == "run"
    assert fact["binding"] == "resolved"
    assert fact["location"]["start_line"] == 3
    assert Path(fact["location"]["file_path"]) == tmp_path / "pkg/__main__.py"
    assert set(fact["unresolved"]) == {"runtime_activation", "module_selection"}
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert restored.entrypoint_evidence() == engine.entrypoint_evidence()
    (tmp_path / "pkg/__main__.py").rename(tmp_path / "pkg/helpers.py")
    changed = QueryEngine.from_directory(str(tmp_path), language="python")
    assert not changed.attack_surface()
    assert not any(e["rule"] == "python.main_module" for e in changed.entrypoint_evidence())


@pytest.mark.parametrize(
    ("imports", "invoke"),
    [
        ("", "launch()"),
        ("import sys\n", "sys.exit(launch())"),
        ("from sys import exit as leave\n", "leave(launch())"),
        ("", "raise SystemExit(launch())"),
        ("from builtins import SystemExit as Exit\n", "raise Exit(launch())"),
        ("import asyncio\n", "asyncio.run(launch())"),
    ],
)
def test_package_import_alias_and_wrapper(tmp_path: Path, imports: str, invoke: str) -> None:
    declaration = "async def run(): return 17" if "asyncio" in invoke else "def run(): return 17"
    engine = _parse(
        tmp_path,
        **{
            "pkg/__init__.py": "",
            "pkg/start.py": declaration + "\n",
            "other/start.py": "def run(): return 30\n",
            "pkg/__main__.py": imports + f"from .start import run as launch\n{invoke}\n",
        },
    )
    assert [e["node_id"] for e in engine.attack_surface()] == ["pkg.start:run"]
    [fact] = [e for e in engine.entrypoint_evidence() if e["rule"] == "python.main_module"]
    assert fact["node_id"] == "pkg.start:run"
    assert fact["source_id"] == "pkg.__main__"
    assert fact["symbol"] == "launch"
    assert fact["location"]["start_line"] == 2 + imports.count("\n")


@pytest.mark.parametrize(
    "statement",
    [
        "if False: run()",
        "def later(): run()",
        "worker = run",
        "value = run()",
        "print(run())",
        "if __name__ != '__main__': run()",
        "run = None\nrun()",
        "from absent import run\nrun()",
        "if flag: run = other\nrun()",
    ],
)
def test_no_indirect_or_ambiguous_launch(tmp_path: Path, statement: str) -> None:
    engine = _parse(
        tmp_path,
        **{
            "__main__.py": "def run(): pass\ndef other(): pass\n" + statement + "\n",
            "extra.py": "def run(): pass\nrun()\n",
        },
    )
    assert not engine.attack_surface()
    assert not any(e["rule"] == "python.main_module" for e in engine.entrypoint_evidence())


def test_module_and_guard_evidence_do_not_duplicate_one_another(tmp_path: Path) -> None:
    code = "def run(): pass\nrun()\nif __name__ == '__main__': run()\nrun()\n"
    (tmp_path / "__main__.py").write_text(code)
    graph = parse_directory(str(tmp_path), "python")
    for _ in range(2):
        graph.entrypoints.update(detect_entrypoints(graph, str(tmp_path)))
    engine = QueryEngine.from_graph(graph)
    facts = sorted(
        (e["location"]["start_line"], e["rule"])
        for e in engine.entrypoint_evidence("run")
        if e["rule"].startswith("python.main_")
    )
    assert facts == [(2, "python.main_module"), (3, "python.main_guard"), (4, "python.main_module")]
    assert len(engine.attack_surface()) == 1


def test_module_does_not_displace_stronger_tags(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        **{
            "__main__.py": (
                "from starlette.routing import Route\n"
                "def main(): pass\n"
                "def handler(): pass\n"
                "Route('/', handler)\n"
                "main()\n"
                "handler()\n"
            )
        },
    )
    tags = {t["node_id"]: t for t in engine.attack_surface()}
    assert tags["__main__:main"]["description"] == "CLI main() entrypoint"
    assert tags["__main__:handler"]["kind"] == "api"
    assert {
        e["node_id"] for e in engine.entrypoint_evidence() if e["rule"] == "python.main_module"
    } == set(tags)


def test_retarget_alias_preserves_an_independent_call_and_source(tmp_path: Path) -> None:
    engines = []
    for selected in ("first", "second"):
        engine = _parse(
            tmp_path,
            **{
                "pkg/__init__.py": "",
                "pkg/start.py": (
                    "def first(): return 11\ndef second(): return 17\ndef steady(): return 23\n"
                ),
                "pkg/__main__.py": (
                    f"from .start import {selected} as launch, steady\nlaunch()\nsteady()\n"
                ),
            },
        )
        facts = [
            (e["location"]["start_line"], e["node_id"])
            for e in engine.entrypoint_evidence()
            if e["rule"] == "python.main_module"
        ]
        assert sorted(facts) == [(2, f"pkg.start:{selected}"), (3, "pkg.start:steady")]
        engines.append(engine)
    diff = engines[1].diff_against(engines[0])
    assert [e["id"] for e in diff["entrypoints"]["added"]] == ["pkg.start:second"]
    assert [e["id"] for e in diff["entrypoints"]["removed"]] == ["pkg.start:first"]


def test_directory_launch_is_independent_of_name_guard_shadowing(tmp_path: Path) -> None:
    engine = _parse(
        tmp_path,
        **{
            "__main__.py": (
                "def run(): pass\ndef other(): pass\n__name__ = 'custom'\n"
                "if __name__ == '__main__': other()\nrun()\n"
            )
        },
    )
    assert [row["node_id"] for row in engine.attack_surface()] == ["__main__:run"]
    assert not any(e["rule"] == "python.main_guard" for e in engine.entrypoint_evidence())
