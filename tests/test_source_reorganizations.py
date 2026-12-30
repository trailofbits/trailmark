"""Compare fresh parses of equivalent source, including decoys and shadowing."""

from pathlib import Path

import pytest

from trailmark.models import NodeKind
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast


def _check_import(folder: Path, language: str, name: str, extension: str) -> QueryEngine:
    graph = parse_directory(str(folder), language, strict=True)
    assert not graph.parse_diagnostics
    for module in ("service", "decoy"):
        unit = graph.nodes[f"{module}:work"]
        assert unit.kind == NodeKind.FUNCTION
        assert unit.location.file_path == str(folder / f"{module}.{extension}")
    engine = QueryEngine.from_graph(graph)
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    (site,) = restored.call_sites("app:run")
    assert site == engine.call_sites("app:run")[0]
    assert site["syntax"] == f"{name}(1)"
    assert site["location"]["file_path"] == str(folder / f"app.{extension}")
    assert site["location"]["start_line"] == 2
    assert site["bindings"] == [{"target_id": "service:work", "confidence": "inferred"}]
    (shadow,) = restored.call_sites("app:shadow")
    assert shadow["syntax"] == f"{name}(2)" and shadow["location"]["start_line"] == 3
    (binding,) = shadow["bindings"]
    assert graph.nodes[binding["target_id"]].kind == NodeKind.PROXY
    assert binding["confidence"] == "uncertain"
    (control,) = restored.call_sites("app:control")
    assert control["location"]["start_line"] == 4
    assert control["bindings"] == [{"target_id": "app:steady", "confidence": "certain"}]
    assert not restored.paths_between("app:run", "decoy:work")
    return restored


def test_python_import_and_decorator_aliases_preserve_source_contract(tmp_path: Path) -> None:
    (tmp_path / "__init__.py").write_text("")
    (tmp_path / "decoy.py").write_text("def work(x): return -x\n")
    for name, decorator in (("work", "contract3"), ("step", "spec")):
        alias = " as step" if name == "step" else ""
        rename = " as spec" if decorator == "spec" else ""
        (tmp_path / "service.py").write_text(
            f"from speclib import contract3{rename}\n"
            f"@{decorator}(positive, valid)\ndef work(x): return x\n"
        )
        (tmp_path / "app.py").write_text(
            f"from .service import work{alias}\ndef run(): {name}(1)\n"
            f"def shadow({name}): {name}(2)\ndef control(): steady()\ndef steady(): pass\n"
        )
        engine = _check_import(tmp_path, "python", name, "py")
        service = str(tmp_path / "service.py")
        assert [
            (
                a["kind"],
                a["description"],
                a["source"],
                a["location"]["file_path"],
                a["location"]["start_line"],
            )
            for a in engine.annotations_of("service:work")
        ] == [
            ("precondition", "positive", "parser:hacspec_python", service, 2),
            ("postcondition", "valid", "parser:hacspec_python", service, 2),
        ]
        assert not engine.annotations_of("decoy:work")


@pytest.mark.parametrize(("language", "extension"), [("javascript", "js"), ("typescript", "ts")])
def test_named_aliased_and_default_imports_bind_the_same_export(
    tmp_path: Path, language: str, extension: str
) -> None:
    (tmp_path / f"decoy.{extension}").write_text("export function work(x) { return -x; }\n")
    (tmp_path / f"service.{extension}").write_text(
        "export function work(x) { return x; }\nexport default work;\n"
    )
    for specifier, name in (("{ work }", "work"), ("{ work as step }", "step"), ("step", "step")):
        (tmp_path / f"app.{extension}").write_text(
            f"import {specifier} from './service';\nfunction run() {{ {name}(1); }}\n"
            f"function shadow({name}) {{ {name}(2); }}\n"
            "function control() { steady(); }\nfunction steady() {}\n"
        )
        _check_import(tmp_path, language, name, extension)
