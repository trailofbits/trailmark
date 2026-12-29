"""Source registrations are candidates even when the runtime context is unknown."""

from pathlib import Path

import pytest

from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine

pytestmark = pytest.mark.mutation_fast

_SHUTDOWN = "php.register_shutdown_function"
_RULES = {_SHUTDOWN, "ruby.at_exit", "bash.trap_exit", "perl.BEGIN", "r.onLoad"}


def _engine(root: Path, ext: str, code: str) -> QueryEngine:
    (root / f"app.{ext}").write_text(code + "\n")
    return QueryEngine.from_directory(str(root), language="auto", strict=True)


def _hooks(engine: QueryEngine) -> list[dict]:
    return [fact for fact in engine.entrypoint_candidates() if fact["rule"] in _RULES]


@pytest.mark.parametrize(
    ("ext", "declaration", "registration", "rule", "target", "unknowns"),
    [
        (
            "php",
            "<?php\nfunction finish() {}",
            "register_shutdown_function('finish');",
            _SHUTDOWN,
            "finish",
            ["invocation_context", "callback_execution"],
        ),
        (
            "sh",
            "finish() { echo done; }",
            "trap finish EXIT",
            "bash.trap_exit",
            "finish",
            ["invocation_context", "trap_replacement"],
        ),
        (
            "rb",
            "def finish; end",
            "at_exit { finish }",
            "ruby.at_exit",
            "finish",
            ["invocation_context", "receiver_dispatch", "block_execution"],
        ),
        (
            "pl",
            "sub launch {}",
            "BEGIN { launch() }",
            "perl.BEGIN",
            "launch",
            ["invocation_context"],
        ),
        (
            "R",
            "",
            ".onLoad <- function(libname, pkgname) print('loaded')",
            "r.onLoad",
            ".onLoad",
            ["package_context", "namespace_loading"],
        ),
    ],
)
def test_hooks_retain_sites_and_uncertainty_without_tags(
    tmp_path: Path,
    ext: str,
    declaration: str,
    registration: str,
    rule: str,
    target: str,
    unknowns: list[str],
) -> None:
    engine = _engine(tmp_path, ext, declaration + "\n  " + registration)
    assert not engine.attack_surface()
    (fact,) = _hooks(engine)
    assert fact["rule"] == rule
    assert fact["node_id"] == f"app:{target}"
    assert fact["source_id"] == ("app" if ext == "rb" else "app:<script>")
    assert fact["basis"] == ("declaration" if ext == "R" else "reference")
    assert fact["binding"] == "resolved"
    assert not fact["reported"]
    assert fact["unresolved"] == unknowns
    line = declaration.count("\n") + 2
    assert fact["location"] == {
        "file_path": str(tmp_path / f"app.{ext}"),
        "start_line": line,
        "end_line": line,
        "start_col": 2,
        "end_col": 2 + len(registration.rstrip(";")),
    }
    assert fact in engine.entrypoint_evidence(f"app:{target}")
    restored = QueryEngine.from_snapshot(engine.to_snapshot(), verify_sources=True)
    assert _hooks(restored) == [fact]

    graph = parse_directory(str(tmp_path), language="auto")
    edges = list(graph.edges)
    assert not detect_entrypoints(graph, str(tmp_path))
    assert not detect_entrypoints(graph, str(tmp_path))
    assert graph.edges == edges
    assert _hooks(QueryEngine.from_graph(graph)) == [fact]

    plain = declaration or registration.replace(".onLoad", ".helper")
    assert not _hooks(_engine(tmp_path, ext, plain))


def test_shutdown_call_binding_uses_namespace_and_actual_owner(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "php",
        r"""<?php
namespace App;
use function register_shutdown_function as later;
function register_shutdown_function($callback) {}
function finish() {}
register_shutdown_function('App\\finish');
\register_shutdown_function('App\\finish');
function install() {
    later(callback: finish(...));
}
later('finish');
later($callback);
$reference = later(...);
$partial = later('App\\finish', ...);
$partial = later(?, 'App\\finish');
later(...$args);
$obj->register_shutdown_function('App\\finish');
""",
    )
    assert [
        (f["location"]["start_line"], f["node_id"], f["source_id"], f["binding"])
        for f in _hooks(engine)
    ] == [
        (7, "app:App.finish", "app:<script>", "resolved"),
        (9, "app:App.finish", "app:App.install", "resolved"),
        (11, None, "app:<script>", "unresolved"),
        (12, None, "app:<script>", "unresolved"),
    ]
    assert _hooks(engine)[1]["symbol"] == "finish(...)"
    assert _hooks(engine)[1]["location"]["start_col"] == 4
    assert _hooks(engine)[2]["unresolved"][0] == "callback_binding"
    assert not engine.attack_surface()


def test_shutdown_binds_the_callback_instead_of_its_body_or_arguments(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        "phtml",
        """<?php
function finish() {}
class Cleanup {
    public static function run() {}
    private static function hidden() {}
    public function instance() {}
}
register_shutdown_function(fn() => finish());
register_shutdown_function(function () { finish(); });
REGISTER_SHUTDOWN_FUNCTION([Cleanup::class, 'run'], 'finish');
register_shutdown_function('Cleanup::hidden');
register_shutdown_function('Cleanup::instance');
""",
    )
    assert [f["node_id"] for f in _hooks(engine)] == [
        "app:$lambda@8_27",
        "app:$lambda@9_27",
        "app:Cleanup.run",
        None,
        None,
    ]
    assert {f["source_id"] for f in _hooks(engine)} == {"app:<template>"}
    assert not engine.attack_surface()


def test_shutdown_rechecks_literal_target_after_file_move_and_collision(tmp_path: Path) -> None:
    call = "<?php register_shutdown_function('finish');"
    (tmp_path / "first.php").write_text("<?php function finish() {}")
    (only,) = _hooks(_engine(tmp_path, "php", call))
    assert (only["node_id"], only["binding"]) == ("first:finish", "resolved")
    (tmp_path / "second.php").write_text("<?php function finish() {}")
    facts = _hooks(_engine(tmp_path, "php", call))
    assert {(f["node_id"], f["binding"]) for f in facts} == {
        ("first:finish", "ambiguous"),
        ("second:finish", "ambiguous"),
    }


def test_exit_trap_replacement_reset_and_inquiry(tmp_path: Path) -> None:
    body = "finish() { :; }\nother() { :; }\ntrap finish EXIT\n"
    (fact,) = _hooks(_engine(tmp_path, "bash", body + "trap -- 'other' 0\ntrap -p EXIT"))
    assert (fact["node_id"], fact["symbol"], fact["location"]["start_line"]) == (
        "app:other",
        "other",
        4,
    )
    (fact,) = _hooks(_engine(tmp_path, "bash", body + "trap other INT"))
    assert (fact["node_id"], fact["location"]["start_line"]) == ("app:finish", 3)
    for reset in ("trap - EXIT", "trap '' EXIT", "trap 0", 'trap "$action" EXIT'):
        assert not _hooks(_engine(tmp_path, "bash", body + reset))


def test_exit_trap_requires_the_active_builtin_and_a_literal_action(tmp_path: Path) -> None:
    body = "finish() { :; }\n"
    for other in (
        "trap finish INT",
        "trap 'finish; other' EXIT",
        "trap finish EXIT &",
        "trap() { :; }\ntrap finish EXIT",
        "alias trap=':'\ntrap finish EXIT",
        "trap finish EXIT\nunset -f finish",
        "command -v trap finish EXIT",
        "install() { trap finish EXIT; }",
        "# trap finish EXIT",
    ):
        assert not _hooks(_engine(tmp_path, "sh", body + other))
    (direct,) = _hooks(
        _engine(tmp_path, "sh", body + 'trap() { :; }\nbuiltin trap "finish" EXIT INT')
    )
    assert direct["node_id"] == "app:finish"
    (earlier,) = _hooks(_engine(tmp_path, "sh", "trap finish EXIT\n" + body + "trap() { :; }"))
    assert earlier["node_id"] == "app:finish"
    (duplicate,) = _hooks(_engine(tmp_path, "sh", body + "trap finish EXIT\n" + body))
    assert duplicate["node_id"] is None and duplicate["binding"] == "unresolved"


def test_ruby_exit_scope_distinguishes_kernel_and_local_methods(tmp_path: Path) -> None:
    source = """def finish; end
class Other
    def finish; end
    def self.at_exit; end
end
at_exit { finish }
Kernel.at_exit { finish() }
"""
    assert [f["node_id"] for f in _hooks(_engine(tmp_path, "rb", source))] == ["app:finish"] * 2
    shadowed = "def at_exit; end\n" + source
    (explicit,) = _hooks(_engine(tmp_path, "rb", shadowed))
    assert (explicit["node_id"], explicit["location"]["start_line"]) == ("app:finish", 8)


def test_ruby_exit_preserves_direct_local_calls_only(tmp_path: Path) -> None:
    source = """def finish; end
def second; end
Kernel.at_exit do
    finish()
    second
end
::Kernel.at_exit { finish }
"""
    facts = _hooks(_engine(tmp_path, "rb", source))
    assert {
        (f["location"]["start_line"], f["location"]["end_line"], f["node_id"]) for f in facts
    } == {
        (3, 6, "app:finish"),
        (3, 6, "app:second"),
        (7, 7, "app:finish"),
    }
    for other in (
        "at_exit { |finish| finish }",
        "finish = 1\nat_exit { finish }",
        "at_exit { finish = 1; finish }",
        "at_exit { -> { finish } }",
        "at_exit { other.finish }",
        "at_exit { next; finish }",
        "def finish; end\nat_exit { finish }",
    ):
        (unbound,) = _hooks(_engine(tmp_path, "rb", "def finish; end\n" + other))
        assert (unbound["node_id"], unbound["binding"]) == (None, "unresolved")


@pytest.mark.parametrize(
    "other",
    [
        "other.at_exit { finish }",
        "at_exit(finish) {}",
        "def at_exit; end\nat_exit { finish }",
        "def self.at_exit; end\nat_exit { finish }",
        "Kernel = Other\nKernel.at_exit { finish }",
        "alias at_exit puts\nat_exit { finish }",
        "def register; at_exit { finish }; end",
    ],
)
def test_ruby_exit_rejects_shadowed_and_nested_registrars(tmp_path: Path, other: str) -> None:
    assert not _hooks(_engine(tmp_path, "rb", "def finish; end\n" + other))


def test_begin_requires_a_compiled_direct_target_in_the_owning_package(tmp_path: Path) -> None:
    source = """package App;
sub launch {}
BEGIN { launch() }
END { launch() }
package Other;
BEGIN { launch() }
BEGIN { my $later = sub { launch() }; }
sub launch {}
sub BEGIN { launch() }
"""
    facts = _hooks(_engine(tmp_path, "pm", source))
    assert [(f["location"]["start_line"], f["node_id"]) for f in facts] == [
        (3, "app:App.launch"),
        (6, None),
        (7, None),
        (9, "app:Other.BEGIN"),
    ]
    assert not _hooks(_engine(tmp_path, "pm", "sub BEGIN;\nEND { print 1 }"))


def test_r_hook_requires_one_direct_binding_and_two_parameters(tmp_path: Path) -> None:
    hook = ".onLoad = function(lib, pkg) print(pkg)"
    (fact,) = _hooks(_engine(tmp_path, "R", hook))
    assert (fact["node_id"], fact["symbol"], fact["binding"]) == (
        "app:.onLoad",
        ".onLoad",
        "resolved",
    )
    assert fact["unresolved"] == ["package_context", "namespace_loading"]
    for other in (
        hook.replace("lib, pkg", "pkg"),
        hook.replace("lib, pkg", "lib, ..."),
        "wrapper <- function() { " + hook + " }",
        hook + "\n.onLoad <- NULL",
        hook + "\nNULL -> .onLoad",
        hook + "\nrm(.onLoad)",
        hook + "\n" + hook,
    ):
        assert not _hooks(_engine(tmp_path, "R", other))


def test_r_hook_identifies_each_source_declaration_without_selecting_a_package_hook(
    tmp_path: Path,
) -> None:
    sources = tmp_path / "R"
    sources.mkdir()
    for name in ("early", "late"):
        (sources / f"{name}.R").write_text(f".onLoad <- function(lib, pkg) print('{name}')\n")
    engine = QueryEngine.from_directory(str(tmp_path), language="r", strict=True)
    assert not engine.attack_surface()
    facts = _hooks(engine)
    assert {(f["node_id"], f["source_id"], f["binding"]) for f in facts} == {
        ("R.early:.onLoad", "R.early:<script>", "resolved"),
        ("R.late:.onLoad", "R.late:<script>", "resolved"),
    }
    assert all(f["unresolved"] == ["package_context", "namespace_loading"] for f in facts)
