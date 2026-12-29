"""Direct inheritance and conformance from source declaration headers."""

from pathlib import Path

import pytest

from trailmark.models import CodeGraph, EdgeConfidence, EdgeKind, SourceLocation
from trailmark.parse import parse_directory, parse_file
from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast
_INHERITS = EdgeKind.INHERITS
_IMPLEMENTS = EdgeKind.IMPLEMENTS


def _bases(graph: CodeGraph) -> dict[tuple[str, EdgeKind, str], SourceLocation]:
    result = {}
    assert not graph.parse_diagnostics
    for edge in graph.edges:
        if edge.kind not in {_INHERITS, _IMPLEMENTS}:
            continue
        assert edge.confidence == EdgeConfidence.INFERRED
        assert edge.location is not None
        key = edge.source_id, edge.kind, edge.target_id
        assert key not in result
        result[key] = edge.location
    return result


@pytest.mark.parametrize(
    ("suffix", "declarations", "header", "port"),
    [
        (
            "kt",
            "open class Alpha<T>\nopen class Bravo<T>\n"
            "interface Port<T>\ninterface Flag\nclass Item",
            "class {owner} : /* π */ {base}<Item>(), Port<Item>, Flag",
            "Port<Item>",
        ),
        (
            "swift",
            "class Alpha<T> {}\nclass Bravo<T> {}\n"
            "protocol Port {}\nprotocol Flag {}\nstruct Item {}",
            "class {owner}: /* π */ {base}<Item>, Port, Flag {{}}",
            "Port",
        ),
        (
            "dart",
            "class Alpha<T> {}\nclass Bravo<T> {}\nabstract class Port<T> {}\n"
            "class Flag {}\nclass Item {}",
            "class {owner} extends /* π */ {base}<Item> implements Port<Item>, Flag {{}}",
            "Port<Item>",
        ),
    ],
    ids=["Kotlin", "Swift", "Dart"],
)
def test_retarget_generic_superclass_keeps_conformances_and_sibling(
    tmp_path: Path, suffix: str, declarations: str, header: str, port: str
) -> None:
    path = tmp_path / f"app.{suffix}"
    engines = []
    for base in ("Alpha", "Bravo"):
        lines = declarations.splitlines()
        expected = {}
        for owner, target in (("Route", base), ("Steady", "Alpha")):
            line = header.format(owner=owner, base=target)
            lines.append(line)
            for kind, spelling in (
                (_INHERITS, f"{target}<Item>"),
                (_IMPLEMENTS, port),
                (_IMPLEMENTS, "Flag"),
            ):
                start = line.encode().index(spelling.encode())
                key = f"app:{owner}", kind, "app:" + spelling.split("<")[0]
                expected[key] = SourceLocation(
                    str(path), len(lines), len(lines), start, start + len(spelling)
                )
        path.write_text("\n".join(lines) + "\n")
        assert _bases(parse_file(str(path))) == expected
        graph = parse_directory(str(tmp_path), language="auto")
        assert _bases(graph) == expected
        assert not any(edge.kind == EdgeKind.CALLS for edge in graph.edges)
        engines.append(QueryEngine.from_snapshot(QueryEngine.from_graph(graph).to_snapshot()))

    before, after = engines
    for old, new, deleted, added in (
        (before, after, "Alpha", "Bravo"),
        (after, before, "Bravo", "Alpha"),
    ):
        diff = new.diff_against(old)["edges"]
        for operation, name in (("added", added), ("removed", deleted)):
            assert [(e["source"], e["kind"], e["target"]) for e in diff[operation]] == [
                ("app:Route", "inherits", f"app:{name}")
            ]


@pytest.mark.parametrize(
    ("suffix", "declaration", "owner", "prefix", "decoy"),
    [
        ("kt", "open class Base", "class Route: Base()", "", "package other\n"),
        ("swift", "class Base {}", "class Route: Base {}", "", ""),
        ("dart", "class Base {}", "class Route extends Base {}", "import 'peer.dart';\n", ""),
    ],
)
def test_move_base_to_a_visible_file_preserves_owner(
    tmp_path: Path, suffix: str, declaration: str, owner: str, prefix: str, decoy: str
) -> None:
    app = tmp_path / f"app.{suffix}"
    peer = tmp_path / f"peer.{suffix}"
    other = tmp_path / "other"
    other.mkdir()
    (other / peer.name).write_text(decoy + declaration + "\n")
    (other / "foreign.py").write_text("class Base: pass\n")
    app.write_text(f"{owner}\n{declaration}\n")
    start = owner.index("Base")
    assert _bases(parse_directory(str(tmp_path), language="auto")) == {
        ("app:Route", _INHERITS, "app:Base"): SourceLocation(str(app), 1, 1, start, start + 4)
    }

    peer.write_text(declaration + "\n")
    app.write_text(prefix + owner + "\n")
    line = 2 if prefix else 1
    assert not _bases(parse_file(str(app)))
    assert _bases(parse_directory(str(tmp_path), language="auto")) == {
        ("app:Route", _INHERITS, "peer:Base"): SourceLocation(
            str(app), line, line, start, start + 4
        )
    }


@pytest.mark.parametrize(
    ("suffix", "app", "peer", "other"),
    [
        ("kt", "class C: Base()", "open class Base", "open class Base"),
        ("swift", "class C: Base {}", "class Base {}", "class Base {}"),
        (
            "dart",
            "import 'peer.dart';\nimport 'other.dart';\nclass C extends Base {}",
            "class Base {}",
            "class Base {}",
        ),
        ("kt", "class C: Base()", "private open class Base", ""),
        ("swift", "class C: Base {}", "fileprivate class Base {}", ""),
        ("dart", "import 'peer.dart';\nclass C extends _Base {}", "class _Base {}", ""),
        ("kt", "import external.Base\nclass C: Base()", "open class Base", ""),
        ("kt", "class C: external.Base()", "open class Base", ""),
        ("swift", "import External\nclass C: Base {}", "class Base {}", ""),
        ("swift", "class C: External.Base {}", "class Base {}", ""),
        ("dart", "class C extends Base {}", "class Base {}", ""),
        ("dart", "import 'peer.dart' hide Base;\nclass C extends Base {}", "class Base {}", ""),
        ("dart", "import 'peer.dart' as lib;\nclass C extends Base {}", "class Base {}", ""),
        (
            "dart",
            "import 'peer.dart';\nimport 'absent.dart';\nclass C extends Base {}",
            "class Base {}",
            "",
        ),
    ],
)
def test_ambiguous_private_and_unavailable_bases_never_bind_by_last_name(
    tmp_path: Path, suffix: str, app: str, peer: str, other: str
) -> None:
    for name, text in (("app", app), ("peer", peer), ("other", other)):
        if text:
            (tmp_path / f"{name}.{suffix}").write_text(text + "\n")
    graph = parse_directory(str(tmp_path), language="auto")
    assert "app:C" in graph.nodes
    assert _bases(graph) == {}


def test_kotlin_import_alias_interface_delegation_and_secondary_constructor(tmp_path: Path) -> None:
    (tmp_path / "library.kt").write_text("package api\ninterface Service\nopen class Base\n")
    (tmp_path / "decoy.kt").write_text("package app\ninterface Service\nopen class Base\n")
    path = tmp_path / "app.kt"
    path.write_text(
        "package app\nimport api.Service as Port\nimport api.Base\n"
        "interface Derived: Port\n"
        "object Singleton : Derived\n"
        "class Route(p: Port) : Port by p\n"
        "class Late : Base { constructor() : super() }\n"
    )
    assert _bases(parse_directory(str(tmp_path), language="kotlin")) == {
        ("app:Derived", _INHERITS, "library:Service"): SourceLocation(str(path), 4, 4, 19, 23),
        ("app:Singleton", _IMPLEMENTS, "app:Derived"): SourceLocation(str(path), 5, 5, 19, 26),
        ("app:Route", _IMPLEMENTS, "library:Service"): SourceLocation(str(path), 6, 6, 23, 27),
        ("app:Late", _INHERITS, "library:Base"): SourceLocation(str(path), 7, 7, 13, 17),
    }


def test_swift_protocol_refinement_struct_and_enum_conformance(tmp_path: Path) -> None:
    path = tmp_path / "app.swift"
    path.write_text(
        "protocol Shape {}\nprotocol Refined: Shape {}\n"
        "struct Value: Refined {}\n"
        "enum Kind: String, Shape { case first }\n"
        "class Object: Shape {}\n"
        "typealias Alias = Shape\n"
        "struct Other: Alias {}\n"
    )
    assert _bases(parse_file(str(path))) == {
        ("app:Refined", _INHERITS, "app:Shape"): SourceLocation(str(path), 2, 2, 18, 23),
        ("app:Value", _IMPLEMENTS, "app:Refined"): SourceLocation(str(path), 3, 3, 14, 21),
        ("app:Kind", _IMPLEMENTS, "app:Shape"): SourceLocation(str(path), 4, 4, 19, 24),
        ("app:Object", _IMPLEMENTS, "app:Shape"): SourceLocation(str(path), 5, 5, 14, 19),
    }


def test_dart_clause_controls_the_relationship_even_for_the_same_class(tmp_path: Path) -> None:
    (tmp_path / "library.dart").write_text("class Base<T> {}\n")
    path = tmp_path / "app.dart"
    for keyword, kind in (("extends", _INHERITS), ("implements", _IMPLEMENTS)):
        path.write_text(
            "import 'library.dart' as api;\n"
            "class Base {}\n"
            "mixin Helper {}\n"
            "class WithHelper extends Base with Helper {}\n"
            f"class Route {keyword} api.Base<\n  Base> {{}}\n"
        )
        start = len("class Route " + keyword + " ")
        assert _bases(parse_directory(str(tmp_path), language="dart")) == {
            ("app:WithHelper", _INHERITS, "app:Base"): SourceLocation(str(path), 4, 4, 25, 29),
            ("app:Route", kind, "library:Base"): SourceLocation(str(path), 5, 6, start, 7),
        }


@pytest.mark.parametrize("before", [True, False])
def test_swift_extension_belongs_to_the_original_declaration(
    tmp_path: Path, *, before: bool
) -> None:
    path = tmp_path / "app.swift"
    declaration = "struct Value {}"
    extension = "extension Value: Shape {}"
    lines = [
        "protocol Shape {}",
        extension if before else declaration,
        declaration if before else extension,
        "struct Wrapper<T> {}",
        "extension Wrapper: Shape where T: Hashable {}",
        "extension Unavailable: Shape {}",
    ]
    path.write_text("\n".join(lines) + "\n")
    graph = parse_directory(str(tmp_path), language="swift")
    line = lines.index(declaration) + 1
    assert graph.nodes["app:Value"].location == SourceLocation(str(path), line, line, 0, 15)
    assert "app:Wrapper" in graph.nodes
    ext = lines.index(extension) + 1
    assert _bases(graph) == {
        ("app:Value", _IMPLEMENTS, "app:Shape"): SourceLocation(str(path), ext, ext, 17, 22)
    }


@pytest.mark.parametrize(
    ("suffix", "port", "owner"),
    [
        ("kt", "interface {}", "class {}: {}"),
        ("swift", "protocol {} {{}}", "struct {}: {} {{}}"),
        ("dart", "abstract class {} {{}}", "class {} implements {} {{}}"),
    ],
)
def test_retarget_only_the_first_owners_interface(
    tmp_path: Path, suffix: str, port: str, owner: str
) -> None:
    path = tmp_path / f"app.{suffix}"
    for target in ("Alpha", "Bravo"):
        path.write_text(
            "\n".join(
                (
                    port.format("Alpha"),
                    port.format("Bravo"),
                    owner.format("Route", target),
                    owner.format("Steady", "Alpha"),
                )
            )
            + "\n"
        )
        assert _bases(parse_file(str(path))).keys() == {
            ("app:Route", _IMPLEMENTS, f"app:{target}"),
            ("app:Steady", _IMPLEMENTS, "app:Alpha"),
        }


@pytest.mark.parametrize(
    ("suffix", "source"),
    [
        ("kt", "open class T\nclass Hidden<T>: T()"),
        ("swift", "class T {}\nclass Hidden<T>: T {}"),
        ("dart", "class T {}\nclass Hidden<T> extends T {}"),
        ("kt", "open class T\nopen class T\nclass Hidden: T()"),
        ("swift", "class T {}\nclass T {}\nclass Hidden: T {}"),
        ("dart", "class T {}\nclass T {}\nclass Hidden extends T {}"),
        ("kt", "object T\nclass Hidden: T()"),
        ("swift", "class T {}\nstruct Hidden {}\nextension Hidden: T {}"),
    ],
)
def test_duplicate_shadowed_and_incompatible_bases_are_unresolved(
    tmp_path: Path, suffix: str, source: str
) -> None:
    path = tmp_path / f"app.{suffix}"
    path.write_text(source + "\n")
    graph = parse_file(str(path))
    assert {"app:T", "app:Hidden"} <= graph.nodes.keys()
    assert _bases(graph) == {}
