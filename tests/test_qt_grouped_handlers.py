"""Qt grouping preserves the registrar, context and callback, including lambda sites."""

from pathlib import Path

import pytest

from trailmark.query import QueryEngine

pytestmark = pytest.mark.mutation_fast

_SETUP = r"app\.cpp:Window.setup"
_SUBMIT = r"app\.cpp:Window.submit"


def _scan(root: Path, call: str, definitions: str = "void submit() {}") -> QueryEngine:
    (root / "app.cpp").write_text(f"""struct Window : public QObject {{
    {definitions}
    void spare() {{}}
    void setup() {{
        {call};
    }}
}};
""")
    q = QueryEngine.from_directory(str(root), language="cpp")
    assert not q.parse_diagnostics()
    return q


def _verify(q: QueryEngine, call: str, target: str, registrar: str, symbol: str) -> None:
    for engine in (q, QueryEngine.from_snapshot(q.to_snapshot(), verify_sources=True)):
        assert [(r["node_id"], r["kind"]) for r in engine.attack_surface()] == [
            (target, "user_input")
        ]
        (mark,) = [r for r in engine.entrypoint_evidence() if r["rule"] == "qt.connect"]
        assert (mark["source_id"], mark["node_id"], mark["symbol"]) == (_SETUP, target, symbol)
        assert mark["details"] == {"registrar": registrar}
        assert mark["reported"] and mark["binding"] == "resolved"
        assert mark["unresolved"] == ["runtime_activation"]
        pos = mark["location"]
        assert Path(pos["file_path"]).name == "app.cpp"
        assert (pos["start_line"], pos["start_col"], pos["end_line"], pos["end_col"]) == (
            5,
            8,
            5,
            8 + len(call),
        )


@pytest.mark.parametrize(
    "call",
    [
        "connect(button, &QPushButton::clicked, this, &Window::submit)",
        "(( /* direct */ connect ))(button, &QPushButton::clicked, this, &Window::submit)",
        "connect(button, (&QPushButton::clicked), this, &Window::submit)",
        "connect(button, &QPushButton::clicked, ((this)), &Window::submit)",
        "connect(button, &QPushButton::clicked, this, (( /* target */ &Window::submit)))",
        "(QObject::connect)(button, (&QPushButton::clicked), (this), "
        "(&Window::submit), Qt::DirectConnection)",
    ],
)
def test_grouping_does_not_change_the_slot_or_its_registration(tmp_path: Path, call: str) -> None:
    q = _scan(tmp_path, call)
    registrar = "QObject::connect" if "QObject::" in call else "connect"
    _verify(q, call, _SUBMIT, registrar, "Window::submit")
    assert not q.paths_between(_SETUP, _SUBMIT)
    changed = call.replace("&Window::submit", "&Window::spare")
    _verify(_scan(tmp_path, changed), changed, r"app\.cpp:Window.spare", registrar, "Window::spare")


def test_grouped_member_keeps_the_target_file_after_a_move(tmp_path: Path) -> None:
    call = "(QObject::connect)(button, &QAbstractButton::clicked, this, (&Window::submit))"
    (tmp_path / "actions.cpp").write_text("void Window::submit() {}\n")
    q = _scan(tmp_path, call, "void submit();")
    _verify(q, call, r"actions\.cpp:Window.submit", "QObject::connect", "Window::submit")


@pytest.mark.parametrize("group", ["{}", "({})", "((/* here */ {}))"])
def test_grouped_lambda_keeps_its_own_position_and_body(tmp_path: Path, group: str) -> None:
    body = "[this] { submit(); }"
    call = "QObject::connect(action, &QAction::triggered, this, " + group.format(body) + ")"
    q = _scan(tmp_path, call)
    symbol = f"$lambda@5_{8 + call.index(body)}"
    target = _SETUP + "." + symbol
    _verify(q, call, target, "QObject::connect", symbol)
    assert q.entrypoint_paths_to(_SUBMIT) == [[target, _SUBMIT]]
    (declaration,) = [r for r in q.entrypoint_evidence() if r["rule"] == "source_pattern"]
    loc = declaration["location"]
    start = 8 + call.index(body)
    assert (loc["start_col"], loc["end_col"]) == (start, start + len(body))


@pytest.mark.parametrize(
    "call",
    [
        "connect(button, &(QPushButton::clicked), this, (&Window::submit))",
        "connect(button, (&QPushButton::clicked), this, &(Window::submit))",
        "connect(button, (&QPushButton::clicked), (other), (&Window::submit))",
        "connect(timer, (&QTimer::timeout), (this), (&Window::submit))",
        "connect(button, (&QPushButton::clicked), this, (flag ? &Window::submit : &Window::spare))",
        "connect(button, (&QPushButton::clicked), this, (&Window::submit, &Window::spare))",
        "(client.connect)(button, (&QPushButton::clicked), this, (&Window::submit))",
        "(Other::connect)(button, (&QPushButton::clicked), this, (&Window::submit))",
    ],
)
def test_grouping_excludes_other_signals_contexts_and_invalid_addresses(
    tmp_path: Path, call: str
) -> None:
    q = _scan(tmp_path, call)
    assert not q.attack_surface()
    assert not [r for r in q.entrypoint_evidence() if r["rule"] == "qt.connect"]


def test_grouped_arguments_preserve_overload_ambiguity(tmp_path: Path) -> None:
    call = "connect(button, (&QPushButton::clicked), (this), (&Window::submit))"
    q = _scan(tmp_path, call, "void submit() {} void submit(bool) {}")
    assert not q.attack_surface()
    candidates = [r for r in q.entrypoint_candidates() if r["rule"] == "qt.connect"]
    assert {(r["node_id"], r["source_id"], r["binding"]) for r in candidates} == {
        (_SUBMIT + "@2_4", _SETUP, "ambiguous"),
        (_SUBMIT + "@2_21", _SETUP, "ambiguous"),
    }


def test_shadowing_connect_keeps_its_own_target(tmp_path: Path) -> None:
    q = _scan(
        tmp_path,
        "(connect)(button, (&QPushButton::clicked), this, (&Window::submit))",
        "void submit() {} void connect(QPushButton*, auto, Window*, auto) {}",
    )
    assert not q.attack_surface()
    assert not [r for r in q.entrypoint_evidence() if r["rule"] == "qt.connect"]
    assert q.paths_between(_SETUP, r"app\.cpp:Window.connect") == [
        [_SETUP, r"app\.cpp:Window.connect"]
    ]
