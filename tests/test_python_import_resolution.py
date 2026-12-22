from pathlib import Path

import pytest

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.parse import parse_directory, parse_roots
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot


@pytest.mark.mutation_fast
def test_selected_package_root_uses_its_qualified_imports(tmp_path: Path) -> None:
    package = tmp_path / "widgets"
    nested = package / "nested"
    nested.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "from .service import start as boot\ndef initialize(): boot()\n"
    )
    (package / "service.py").write_text("class Base: pass\ndef start(): pass\n")
    (package / "decoy.py").write_text("class Base: pass\ndef start(): pass\n")
    (package / "app.py").write_text(
        "from . import service\n"
        "from .service import Base as Parent\n"
        "class Child(Parent): pass\n"
        "def run(): service.start()\n"
        "def shadow(service): service.start()\n"
    )
    (nested / "__init__.py").write_text("from ..service import start as launch\nlaunch()\n")
    (nested / "worker.py").write_text(
        "from widgets.service import start as begin\n"
        "def run():\n"
        "    from .. import service\n"
        "    service.start()\n"
        "    begin()\n"
    )
    graph = parse_directory(str(package), "python")
    imports = {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.IMPORTS}
    assert {
        ("app", "widgets"),
        ("app", "service"),
        ("widgets", "service"),
        ("nested", "service"),
        ("nested.worker:run", "service"),
    } <= imports
    assert [(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.INHERITS] == [
        ("app:Child", "service:Base")
    ]
    engine = QueryEngine.from_graph(graph)
    for owner, count in (
        ("widgets:initialize", 1),
        ("app:run", 1),
        ("nested", 1),
        ("nested.worker:run", 2),
    ):
        sites = engine.call_sites(owner)
        assert [site["bindings"] for site in sites] == [
            [{"target_id": "service:start", "confidence": "inferred"}]
        ] * count
    assert [e.source_id for e in graph.unresolved_calls()] == ["app:shadow"]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "replacement",
    [
        "start = other",
        "from .alt import start",
        "del start",
        "if enabled: start = other",
        "from .alt import *",
    ],
)
def test_imported_call_does_not_select_a_replaced_definition(
    tmp_path: Path, replacement: str
) -> None:
    (tmp_path / "__init__.py").write_text("")
    (tmp_path / "alt.py").write_text("def start(): pass\n")
    (tmp_path / "service.py").write_text(f"def start(): pass\n{replacement}\ndef stop(): pass\n")
    (tmp_path / "app.py").write_text(
        "from .service import start, stop\ndef run(): start(); stop()\n"
    )
    graph = parse_directory(str(tmp_path), "python", strict=True)
    (unresolved,) = graph.unresolved_calls()
    assert unresolved.source_id == "app:run"
    assert dict(unresolved.attributes)["raw_target"] == f"{tmp_path.name}.service.start"
    sites = QueryEngine.from_graph(graph).call_sites("app:run")
    assert sites[1]["bindings"] == [{"target_id": "service:stop", "confidence": "inferred"}]


@pytest.mark.mutation_fast
@pytest.mark.parametrize("root_is_package", [True, False])
@pytest.mark.parametrize("replacement", ["from . import alt as service", "service = other"])
def test_package_attribute_does_not_select_a_shadowed_sibling_module(
    tmp_path: Path, root_is_package: bool, replacement: str
) -> None:
    package = tmp_path / "widgets"
    package.mkdir()
    (package / "__init__.py").write_text(f"{replacement}\n")
    (package / "alt.py").write_text("def start(): pass\n")
    (package / "service.py").write_text("def start(): pass\n")
    (package / "app.py").write_text(
        "from . import service\n"
        "from .service import start as direct\n"
        "def run(): service.start(); direct()\n"
    )
    graph = parse_directory(str(package if root_is_package else tmp_path), "python", strict=True)
    prefix = "" if root_is_package else "widgets."
    (unresolved,) = graph.unresolved_calls()
    assert dict(unresolved.attributes)["raw_target"] == "widgets.service.start"
    sites = QueryEngine.from_graph(graph).call_sites(f"{prefix}app:run")
    assert [site["bindings"][0]["target_id"] for site in sites] == [
        unresolved.target_id,
        f"{prefix}service:start",
    ]


@pytest.mark.mutation_fast
def test_import_uses_final_definition_and_matching_package_alias(tmp_path: Path) -> None:
    (tmp_path / "__init__.py").write_text("from . import service\n")
    (tmp_path / "service.py").write_text("start = None\ndef start(): pass\nstart: object\n")
    (tmp_path / "app.py").write_text("from . import service\ndef run(): service.start()\n")
    graph = parse_directory(str(tmp_path), "python", strict=True)
    (site,) = QueryEngine.from_graph(graph).call_sites("app:run")
    assert site["bindings"] == [{"target_id": "service:start", "confidence": "inferred"}]


@pytest.mark.mutation_fast
def test_package_attribute_does_not_mask_an_explicit_module_import(tmp_path: Path) -> None:
    package = tmp_path / "widgets"
    package.mkdir()
    (package / "__init__.py").write_text("from .version import version\n")
    (package / "version.py").write_text("version = '1'\n")
    (package / "app.py").write_text(
        "from . import version as text\nimport widgets.version as metadata\n"
    )
    graph = parse_directory(str(package), "python", strict=True)
    assert [
        edge.location.start_line
        for edge in graph.edges
        if edge.kind == EdgeKind.IMPORTS
        and edge.location
        and edge.source_id == "app"
        and edge.target_id == "version"
    ] == [2]


@pytest.mark.mutation_fast
def test_package_root_distinguishes_absolute_and_relative_imports(tmp_path: Path) -> None:
    package = tmp_path / "widgets"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "json.py").write_text("def dumps(value): pass\n")
    (package / "app.py").write_text(
        "import json\n"
        "from . import json as local\n"
        "from ..outside import dumps\n"
        "def encode(x): return json.dumps(x), local.dumps(x), dumps(x)\n"
    )
    graph = parse_directory(str(package), "python")
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert calls[1].target_id == "json:dumps"
    assert graph.unresolved_calls() == [calls[0], calls[2]]
    assert {dict(e.attributes)["raw_target"] for e in graph.unresolved_calls()} == {
        "json.dumps",
        "..outside.dumps",
    }
    assert {
        e.location.start_line
        for e in graph.edges
        if e.kind == EdgeKind.IMPORTS and e.location is not None
    } == {2}


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    "filename,target",
    [("widgets.py", r"widgets\.py:sub"), ("widgets/__init__.py", r"widgets.__init__\.py:sub")],
)
def test_package_root_and_same_named_child_keep_distinct_imports(
    tmp_path: Path, filename: str, target: str
) -> None:
    package = tmp_path / "widgets"
    (package / filename).parent.mkdir(parents=True)
    (package / "__init__.py").write_text("def setup(): pass\n")
    (package / filename).write_text("def sub(): pass\n")
    (package / "service.py").write_text("def start(): pass\n")
    (package / "app.py").write_text(
        "from widgets.service import start as absolute\n"
        "from .service import start as relative\n"
        "from .widgets import sub\n"
        "from . import setup\n"
        "def entry(): absolute(); relative(); sub(); setup()\n"
    )
    graph = parse_directory(str(package), "python")
    assert [e.target_id for e in graph.edges if e.kind == EdgeKind.CALLS] == [
        "service:start",
        "service:start",
        target,
        r"__init__\.py:setup",
    ]


@pytest.mark.mutation_fast
def test_ambiguous_package_and_module_do_not_select_a_body(tmp_path: Path) -> None:
    (tmp_path / "service").mkdir()
    (tmp_path / "__init__.py").write_text("")
    (tmp_path / "service/__init__.py").write_text("def start(): pass\n")
    (tmp_path / "service.py").write_text("def start(): pass\n")
    (tmp_path / "app.py").write_text("from .service import start\ndef run(): start()\n")
    graph = parse_directory(str(tmp_path), "python")
    assert [e.source_id for e in graph.unresolved_calls()] == ["app:run"]


@pytest.mark.mutation_fast
def test_unselected_initializer_does_not_establish_a_package_root(tmp_path: Path) -> None:
    (tmp_path / "__init__.py").write_text("")
    (tmp_path / "service.py").write_text("def start(): pass\n")
    (tmp_path / "app.py").write_text("from .service import start\ndef run(): start()\n")
    policy = SourcePolicy((SourceRoot(str(tmp_path), "app"),), exclude=("__init__.py",))
    graph = parse_roots(policy, "python")
    (call,) = graph.unresolved_calls()
    assert dict(call.attributes)["raw_target"] == ".service.start"
    assert all(e.kind != EdgeKind.IMPORTS for e in graph.edges)


@pytest.mark.mutation_fast
def test_package_import_edges_and_lexical_aliases(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("loaded = True\n")
    (tmp_path / "pkg" / "service.py").write_text("def start(): pass\ndef stop(): pass\n")
    (tmp_path / "pkg" / "app.py").write_text(
        "from .service import start as boot\n"
        "from pkg import service\n"
        "def run():\n"
        "    boot()\n"
        "    service.stop()\n"
        "def shadow(boot): boot()\n"
    )

    graph = parse_directory(str(tmp_path))
    edges = {(edge.kind, edge.source_id, edge.target_id) for edge in graph.edges}
    assert (EdgeKind.CALLS, "pkg.app:run", "pkg.service:start") in edges
    assert (EdgeKind.CALLS, "pkg.app:run", "pkg.service:stop") in edges
    assert (EdgeKind.IMPORTS, "pkg.app", "pkg") in edges
    assert (EdgeKind.IMPORTS, "pkg.app", "pkg.service") in edges
    assert (EdgeKind.CALLS, "pkg.app:shadow", "pkg.service:start") not in edges


@pytest.mark.mutation_fast
def test_cross_file_fallback_only_matches_module_level_callables(tmp_path: Path) -> None:
    (tmp_path / "library.py").write_text(
        "def public(): pass\n"
        "def factory():\n"
        "    def hidden(): pass\n"
        "class Handler:\n"
        "    def method(self): pass\n"
    )
    (tmp_path / "app.py").write_text("def run():\n    public()\n    hidden()\n    method()\n")

    graph = parse_directory(str(tmp_path))
    targets = {
        edge.target_id
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and edge.source_id == "app:run"
    }
    assert targets == {
        "library:public",
        "proxy.unresolved:app:hidden",
        "proxy.unresolved:app:method",
    }


def test_bases_obey_import_aliases_and_package_bindings(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    (tmp_path / "pkg" / "base.py").write_text("class Base: pass\n")
    (tmp_path / "pkg" / "child.py").write_text(
        "from .base import Base as Parent\n"
        "from . import base\n"
        "class Child(Parent): pass\n"
        "class Other(base.Base): pass\n"
    )
    (tmp_path / "unrelated.py").write_text("class Parent: pass\nclass Base: pass\n")
    graph = parse_directory(str(tmp_path))
    assert {(e.source_id, e.target_id) for e in graph.edges if e.kind == EdgeKind.INHERITS} == {
        ("pkg.child:Child", "pkg.base:Base"),
        ("pkg.child:Other", "pkg.base:Base"),
    }


def test_unavailable_conditional_and_shadowed_bases_never_use_name_fallback(tmp_path: Path) -> None:
    (tmp_path / "base.py").write_text("class Base: pass\n")
    (tmp_path / "child.py").write_text(
        "from unavailable import Base\n"
        "class External(Base): pass\n"
        "if condition:\n    from base import Base as Maybe\n"
        "class Conditional(Maybe): pass\n"
        "def factory(Base):\n    class Shadowed(Base): pass\n"
    )
    graph = parse_directory(str(tmp_path))
    bases = [e for e in graph.edges if e.kind == EdgeKind.INHERITS]
    assert len(bases) == 3
    assert all(e.target_id not in graph.nodes for e in bases)
    assert next(e.target_id for e in bases if e.source_id == "child:External") == "unavailable.Base"
    assert QueryEngine.from_graph(graph).callees_of("child:factory") == []


@pytest.mark.mutation_fast
def test_explicit_roots_link_python_import_and_call_aliases(tmp_path: Path) -> None:
    app, dependency = tmp_path / "app", tmp_path / "dependency"
    app.mkdir()
    package = dependency / "extpkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "api.py").write_text("def start(): pass\ndef stop(): pass\n")
    source = app / "app.py"
    source.write_text(
        "from extpkg.api import start as boot\n"
        "import extpkg.api as api\n"
        "def run():\n"
        "    boot()\n"
        "    api.stop()\n"
    )
    policy = SourcePolicy(
        (SourceRoot(str(app), "app"), SourceRoot(str(dependency), "dep", "dependency"))
    )

    graph = parse_roots(policy, "python")
    imports = [edge for edge in graph.edges if edge.kind == EdgeKind.IMPORTS]
    assert {(edge.source_id, edge.target_id) for edge in imports} == {
        ("app::app", "dep::extpkg"),
        ("app::app", "dep::extpkg.api"),
    }
    assert {edge.location.start_line for edge in imports if edge.location} == {1, 2}
    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert [(edge.source_id, edge.target_id) for edge in calls] == [
        ("app::app:run", "dep::extpkg.api:start"),
        ("app::app:run", "dep::extpkg.api:stop"),
    ]
    assert all(edge.confidence == EdgeConfidence.INFERRED for edge in calls)
    assert [edge.location.start_line for edge in calls if edge.location] == [4, 5]
    assert graph.unresolved_calls() == []
    assert all(unit.kind.value != "proxy" for unit in graph.nodes.values())
    engine = QueryEngine.from_graph(graph)
    assert engine.paths_between("app::app:run", "dep::extpkg.api:start") == [
        ["app::app:run", "dep::extpkg.api:start"]
    ]


@pytest.mark.mutation_fast
def test_python_imports_with_ambiguous_cross_root_modules_stay_unresolved(tmp_path: Path) -> None:
    app, first, second = (tmp_path / name for name in ("app", "first", "second"))
    for root in (app, first, second):
        root.mkdir()
    (app / "app.py").write_text("from vendor import start as boot\ndef run(): boot()\n")
    (first / "vendor.py").write_text("def start(): pass\n")
    (second / "vendor.py").write_text("def other(): pass\n")
    roots = tuple(SourceRoot(str(root), root.name) for root in (app, first, second))

    for policy in (SourcePolicy(roots), SourcePolicy(roots[::-1])):
        graph = parse_roots(policy, "python")
        assert all(edge.kind != EdgeKind.IMPORTS for edge in graph.edges)
        (call,) = graph.unresolved_calls()
        assert call.source_id == "app::app:run"
        assert dict(call.attributes)["raw_target"] == "vendor.start"


def test_cross_root_linking_preserves_local_shadowing_and_relative_imports(tmp_path: Path) -> None:
    app, dependency = tmp_path / "app", tmp_path / "dep"
    (app / "pkg").mkdir(parents=True)
    (dependency / "pkg").mkdir(parents=True)
    (dependency / "pkg" / "api.py").write_text("def start(): pass\n")
    (app / "pkg" / "app.py").write_text(
        "from pkg.api import start as boot\n"
        "from .api import start as relative_boot\n"
        "def bound(): boot()\n"
        "def shadow(boot): boot()\n"
        "def bare(): start()\n"
        "def relative(): relative_boot()\n"
    )
    graph = parse_roots(
        SourcePolicy((SourceRoot(str(app), "app"), SourceRoot(str(dependency), "dep"))),
        "python",
    )

    linked = [
        edge
        for edge in graph.edges
        if edge.kind == EdgeKind.CALLS and edge.target_id == "dep::pkg.api:start"
    ]
    assert [edge.source_id for edge in linked] == ["app::pkg.app:bound"]
    assert {edge.source_id for edge in graph.unresolved_calls()} == {
        "app::pkg.app:bare",
        "app::pkg.app:relative",
        "app::pkg.app:shadow",
    }
    assert [
        edge.location.start_line
        for edge in graph.edges
        if edge.kind == EdgeKind.IMPORTS and edge.location is not None
    ] == [1]


@pytest.mark.mutation_fast
def test_local_python_package_keeps_its_imports_within_the_root(tmp_path: Path) -> None:
    app, dependency = tmp_path / "app", tmp_path / "dep"
    for root in (app, dependency):
        (root / "widgets").mkdir(parents=True)
    (app / "widgets/__init__.py").write_text("def start(): pass\n")
    (dependency / "widgets/api.py").write_text("def stop(): pass\n")
    (app / "main.py").write_text(
        "from widgets import start\n"
        "from widgets.api import stop\n"
        "def run():\n"
        "    start()\n"
        "    stop()\n"
    )
    graph = parse_roots(
        SourcePolicy((SourceRoot(str(app), "app"), SourceRoot(str(dependency), "dep"))),
        "python",
    )

    calls = [edge for edge in graph.edges if edge.kind == EdgeKind.CALLS]
    assert calls[0].target_id == "app::widgets:start"
    assert graph.unresolved_calls() == calls[1:]
    assert dict(calls[1].attributes)["raw_target"] == "widgets.api.stop"
    assert {edge.target_id for edge in graph.edges if edge.kind == EdgeKind.IMPORTS} == {
        "app::widgets"
    }
