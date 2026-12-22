"""Perl package semantics, dynamic boundaries and generator data."""

from pathlib import Path

import pytest
from tree_sitter import Parser
from tree_sitter_language_pack import get_language

from trailmark.models.edges import EdgeConfidence, EdgeKind
from trailmark.models.nodes import NodeKind
from trailmark.parse import detect_languages, parse_directory, parse_file
from trailmark.query.api import QueryEngine


def _file(tmp_path: Path, text: str) -> Path:
    assert not Parser(get_language("perl")).parse(text.encode()).root_node.has_error
    path = tmp_path / "sample.pl"
    path.write_text(text)
    return path


@pytest.mark.mutation_fast
def test_packages_signatures_prototypes_and_qualified_calls(tmp_path: Path) -> None:
    path = _file(
        tmp_path,
        """package Example;
sub helper;
sub helper($x, $y = 1) { if ($x) { return $y; } }
sub legacy ($$) { return shift; }
sub caller { helper(1); Example::helper(2); }
package Other { sub helper { return 0; } }
sub after { helper(3); }
""",
    )
    graph = parse_file(str(path))
    helper = graph.nodes["sample:Example.helper"]
    assert [p.name for p in helper.parameters] == ["$x", "$y"]
    assert helper.parameters[1].default == "1" and helper.cyclomatic_complexity == 2
    legacy = graph.nodes["sample:Example.legacy"]
    assert legacy.parameters == () and dict(legacy.attributes)["perl_prototype"] == "($$)"
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS and e.target_id == helper.id]
    assert len(calls) == 3 and all(e.confidence == EdgeConfidence.INFERRED for e in calls)
    assert "sample:Other.helper" in graph.nodes and "sample:Example.after" in graph.nodes


@pytest.mark.mutation_fast
@pytest.mark.parametrize("mutation", ["*helper = \\&other;", "undef &helper;", "eval $code;"])
def test_symbol_mutation_disables_inference(tmp_path: Path, mutation: str) -> None:
    path = _file(tmp_path, f"sub helper {{}} sub main {{ helper(); }} {mutation}")
    graph = parse_file(str(path))
    assert all(
        e.confidence == EdgeConfidence.UNCERTAIN for e in graph.edges if e.kind == EdgeKind.CALLS
    )


@pytest.mark.mutation_fast
def test_coderefs_receivers_lexical_subs_and_namesakes_stay_proxies(tmp_path: Path) -> None:
    _file(
        tmp_path,
        """sub helper {}
sub main { my sub helper {}; helper(); $cb->(); $obj->helper(); Missing::helper(); }
""",
    )
    (tmp_path / "other.pm").write_text("package Missing; sub helper {}")
    graph = parse_directory(str(tmp_path), language="auto")
    calls = [
        e
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and not dict(e.attributes).get("deferred")
    ]
    assert len(calls) == 4 and all(graph.nodes[e.target_id].kind == NodeKind.PROXY for e in calls)
    assert detect_languages(str(tmp_path)) == ["perl"]
    assert graph.source_file_counts == {"perl": 2}


_PROVIDER = """package App::Util;
use Exporter 'import';
our @EXPORT_OK = (qw(run), qw(worker));
sub run {}
sub worker {}
sub internal {}
"""


@pytest.mark.mutation_fast
def test_explicit_exporter_import_and_qualified_package_call(tmp_path: Path) -> None:
    (tmp_path / "App").mkdir()
    (tmp_path / "App/Util.pm").write_text(_PROVIDER)
    _file(
        tmp_path,
        """package Example;
use App::Util qw(run);
sub caller { run 1; App::Util::internal(); worker(); internal(); }
sub shadow { my sub run {}; run(); }
package Another;
sub caller { run(); }
""",
    )
    graph = parse_directory(str(tmp_path), language="auto")
    imports = [e for e in graph.edges if e.kind == EdgeKind.IMPORTS and e.source_id == "sample"]
    assert [e.target_id for e in imports] == ["App.Util:App.Util"]
    assert "App::Util" in graph.dependencies
    calls = [
        (e.source_id, e.target_id)
        for e in graph.edges
        if e.kind == EdgeKind.CALLS and e.confidence == EdgeConfidence.INFERRED
    ]
    assert calls == [
        ("sample:Example.caller", "App.Util:App.Util.run"),
        ("sample:Example.caller", "App.Util:App.Util.internal"),
    ]


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("setup", "provider"),
    [
        ("use App::Util ();", _PROVIDER),
        ("use App::Util qw(run); no App::Util;", _PROVIDER),
        ("use App::Util qw(run); use Other qw(run);", _PROVIDER),
        ("use App::Util qw(run);", _PROVIDER.replace("qw(run)", "qw(other)")),
        ("use App::Util qw(run);", _PROVIDER.replace("use Exporter 'import';", "")),
        ("use App::Util qw(run);", _PROVIDER + "sub import {}"),
        ("use App::Util qw(run);", _PROVIDER + "sub run {}"),
        ("use App::Util qw(run);", _PROVIDER + "@EXPORT_OK = ();"),
        ("use App::Util qw(run);", _PROVIDER + "*run = \\&worker;"),
        ("use App::Util qw(run);", _PROVIDER + "eval $src;"),
        ("use App::Util qw(run); eval $src;", _PROVIDER),
    ],
)
def test_uncertain_perl_imports_remain_dynamic(tmp_path: Path, setup: str, provider: str) -> None:
    (tmp_path / "App").mkdir()
    (tmp_path / "App/Util.pm").write_text(provider)
    _file(tmp_path, setup + "\nsub caller { run(); }")
    graph = parse_directory(str(tmp_path), language="perl")
    call = next(
        e for e in graph.edges if e.source_id == "sample:caller" and e.kind == EdgeKind.CALLS
    )
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
@pytest.mark.parametrize("mismatch", ["path", "package", "duplicate", "replacement"])
def test_qualified_call_needs_unique_inspected_loaded_package(
    tmp_path: Path, mismatch: str
) -> None:
    (tmp_path / "App").mkdir()
    path = tmp_path / ("Util.pm" if mismatch == "path" else "App/Util.pm")
    path.write_text(_PROVIDER.replace("App::Util", "Other") if mismatch == "package" else _PROVIDER)
    if mismatch == "duplicate":
        (tmp_path / "second/App").mkdir(parents=True)
        (tmp_path / "second/App/Util.pm").write_text(_PROVIDER)
    if mismatch == "replacement":
        (tmp_path / "other.pm").write_text("sub App::Util::run {}")
    _file(tmp_path, "use App::Util (); sub caller { App::Util::run(); }")
    graph = parse_directory(str(tmp_path), language="perl")
    call = next(
        e for e in graph.edges if e.source_id == "sample:caller" and e.kind == EdgeKind.CALLS
    )
    assert graph.nodes[call.target_id].kind == NodeKind.PROXY


@pytest.mark.mutation_fast
def test_dependencies_and_anonymous_body_ownership(tmp_path: Path) -> None:
    path = _file(
        tmp_path,
        """use Helper qw(check);
require "one.pl";
require Other;
do 'two.pl';
require "$dynamic";
sub helper {}
my $cb = sub { if (1) { helper(); } };
""",
    )
    graph = parse_file(str(path))
    assert graph.dependencies == ["Helper", "one.pl", "Other", "two.pl"]
    anonymous = [u for u in graph.nodes.values() if u.name.startswith("<lambda>")]
    assert len(anonymous) == 1 and anonymous[0].cyclomatic_complexity == 2
    assert graph.nodes["sample:<script>"].cyclomatic_complexity == 1
    assert any(
        e.source_id == anonymous[0].id and e.target_id == "sample:helper" for e in graph.edges
    )


def test_generator_heredoc_is_data_and_scalar_undef_does_not_hide_calls(tmp_path: Path) -> None:
    path = _file(
        tmp_path,
        """sub emit { print "code"; }
my $code = <<'ASM';
sub fake { dangerous(); }
call emit
ASM
undef $code;
sub main { emit(); }
""",
    )
    graph = parse_file(str(path))
    assert not any(u.name == "fake" for u in graph.nodes.values())
    assert not any("dangerous" in e.target_id for e in graph.edges)
    assert QueryEngine.from_directory(str(tmp_path), language="perl").entrypoint_paths_to("emit")


def test_parse_errors_warn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "broken.pl"
    path.write_text("sub broken {")
    parse_file(str(path))
    assert "Perl syntax errors" in caplog.text


@pytest.mark.mutation_fast
def test_regex_escapes_and_character_classes_preserve_surrounding_control_flow(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "regex.pl"
    path.write_text(r"while ($line =~ m/\G[^@\/\{\"]*/g) { print $line; }")
    graph = parse_file(str(path))
    assert not graph.parse_diagnostics
    assert not caplog.text
    script = graph.nodes["regex:<script>"]
    assert script.cyclomatic_complexity == 2
    assert len(script.branches) == 1
    calls = [e for e in graph.edges if e.kind == EdgeKind.CALLS]
    assert len(calls) == 1 and calls[0].source_id == script.id
    assert "print" in calls[0].target_id
