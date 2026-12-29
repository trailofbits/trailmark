"""Symfony route attributes use PHP class imports at the owning method."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_ROUTING = r"Symfony\Component\Routing"
_ATTRIBUTE = _ROUTING + r"\Attribute\Route"
_ANNOTATION = _ROUTING + r"\Annotation\Route"
_SENSIO = r"Sensio\Bundle\FrameworkExtraBundle\Configuration\Route"


def _engine(root: Path, source: str) -> QueryEngine:
    (root / "routes.php").write_text("<?php\n" + source)
    engine = QueryEngine.from_directory(str(root), language="php")
    assert engine.parse_diagnostics() == []
    return engine


@pytest.mark.parametrize("handler", ["show", "edit"])
@pytest.mark.parametrize(
    ("imports", "marker"),
    [
        (f"use {_ATTRIBUTE} as Endpoint;", "#[Endpoint('/ok')]"),
        (f"use {_ATTRIBUTE} as Endpoint;", "#[eNDpoint]"),
        (f"use {_ATTRIBUTE} as Endpoint;", "#[Endpoint /* note */ ('/ok')]"),
        (
            rf"use {_ROUTING}\Attribute\{{Other, Route as Endpoint}};",
            "#[Other, Endpoint('/ok')]",
        ),
        (
            rf"use {_ROUTING}\Attribute\{{function Route, const Route, Route as Endpoint}};",
            "#[Endpoint('/ok')]",
        ),
        (f"use {_ROUTING} as Links;", r"#[Links\Attribute\Route('/ok')]"),
        (r"use Local\Route;", rf"#[\{_ATTRIBUTE}('/ok')]"),
        (f"use {_ANNOTATION} as Legacy;", "#[Legacy('/ok')]"),
        (f"use {_ANNOTATION} as Legacy;", '/** @Legacy("/ok") */'),
        ("", rf'/** @\{_ANNOTATION}("/ok") */'),
        (f"use {_SENSIO};", '/** @Route("/ok") */'),
        (f"use {_SENSIO} as Legacy;", '/** @Legacy("/ok") */'),
        ("", rf'/** @\{_SENSIO}("/ok") */'),
    ],
)
def test_symfony_marker_tracks_the_import_and_owning_method(
    tmp_path: Path, imports: str, marker: str, handler: str
) -> None:
    source = f"namespace App;\n{imports}\nclass Users {{\n"
    for name in ("show", "edit"):
        if name == handler:
            source += f"    {marker}\n"
        source += f"    public function {name}() {{}}\n"
    engine = _engine(tmp_path, source + "}\n")
    owner = "routes:App.Users." + handler
    for name in ("show", "edit"):
        node_id = "routes:App.Users." + name
        assert engine._store.find_node_id(node_id) == node_id
    [entry] = engine.attack_surface()
    assert entry["node_id"] == owner
    assert entry["description"] == "Symfony Route attribute"
    assert (entry["kind"], entry["trust_level"], entry["asset_value"]) == (
        "api",
        "untrusted_external",
        "high",
    )
    [fact] = engine.entrypoint_evidence(owner)
    assert (fact["rule"], fact["binding"], fact["reported"]) == ("source_pattern", "resolved", True)
    assert fact["unresolved"] == ["runtime_activation"]
    line = 6 if handler == "show" else 7
    assert fact["location"] == {
        "file_path": str(tmp_path / "routes.php"),
        "start_line": line if marker.startswith("/**") else line - 1,
        "start_col": 4,
        "end_line": line,
        "end_col": len(f"    public function {handler}() {{}}"),
    }


@pytest.mark.parametrize(
    ("imports", "marker"),
    [
        (r"use Local\Route;", "#[Route('/ok')]"),
        ("use Route;", "#[Route('/ok')]"),
        (f"use {_ATTRIBUTE};", "#[Route★('/ok')]"),
        (r"use Local\Route;", '/** @Route("/ok") */'),
        (f"use {_SENSIO};", "#[Route('/ok')]"),
        (r"use Local\Route as Legacy;", '/** @Legacy("/ok") */'),
        (r"use Local\Route as Endpoint;", "#[Endpoint('/ok')]"),
        (r"use Local\{Audit, Route};", "#[Audit, Route('/ok')]"),
        (r"use Local as Symfony;", rf"#[{_ATTRIBUTE}('/ok')]"),
        (f"use function {_ATTRIBUTE};", "#[Route('/ok')]"),
        (f"use const {_ATTRIBUTE};", "#[Route('/ok')]"),
        (f"use {_ATTRIBUTE};", r"#[namespace\Route('/ok')]"),
        ("", rf"#[{_ATTRIBUTE}('/ok')]"),
        ("", "#[Route('/ok')]"),
        ("", '/** @Route("/ok") */'),
    ],
)
def test_symfony_rejects_unrelated_namespaced_markers(
    tmp_path: Path, imports: str, marker: str
) -> None:
    engine = _engine(
        tmp_path, f"namespace App;\n{imports}\nclass Users {{ {marker} function show() {{}} }}"
    )
    assert engine._store.find_node_id("routes:App.Users.show") == "routes:App.Users.show"
    assert engine.attack_surface() == []
    assert engine.entrypoint_evidence("routes:App.Users.show") == []


@pytest.mark.parametrize("braced", [True, False])
def test_symfony_imports_are_ordered_and_local_to_each_namespace_block(
    tmp_path: Path, braced: bool
) -> None:
    def block(content: str) -> str:
        if braced:
            return "namespace App {\n" + content + "\n}\n"
        return "namespace App;\n" + content + "\n"

    source = block(
        f"""
class Early {{ #[Endpoint('/early')] public function show() {{}} }}
use {_ATTRIBUTE} as Endpoint;
class Visible {{ #[Endpoint('/ok')] public function show() {{}} }}
"""
    )
    source += block(r"""
use Local\Route as Endpoint;
class Other { #[Endpoint('/other')] public function show() {} }
""")
    source += block("class Unbound { #[Endpoint('/absent')] public function show() {} }")
    engine = _engine(tmp_path, source)
    for name in ("Early", "Visible", "Other", "Unbound"):
        node_id = f"routes:App.{name}.show"
        assert engine._store.find_node_id(node_id) == node_id
    assert [entry["node_id"] for entry in engine.attack_surface()] == ["routes:App.Visible.show"]
    replay = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert replay.attack_surface() == engine.attack_surface()
    owner = "routes:App.Visible.show"
    assert replay.entrypoint_evidence(owner) == engine.entrypoint_evidence(owner)


def test_symfony_bare_global_route_is_only_a_fallback(tmp_path: Path) -> None:
    source = "class Users { #[Route('/ok')] public function show() {} }"
    engine = _engine(tmp_path, source)
    assert [entry["node_id"] for entry in engine.attack_surface()] == ["routes:Users.show"]
    engine = _engine(tmp_path, source + "\nclass Route {}")
    assert engine.attack_surface() == []


def test_symfony_class_and_free_function_attributes_do_not_mark_methods(tmp_path: Path) -> None:
    source = (
        f"use {_ATTRIBUTE};\n"
        + """
#[Route('/prefix')]
class Users { public function show() {} }
#[Route('/free')]
function helper() {}
"""
    )
    assert _engine(tmp_path, source).attack_surface() == []
