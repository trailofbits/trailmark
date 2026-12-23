"""Registration discovery for libuv streams and Qt input signals."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine


@pytest.mark.mutation_fast
def test_uv_registration_uses_typed_callback_and_retains_each_site(tmp_path: Path) -> None:
    (tmp_path / "stream.c").write_text("""
static void alloc(uv_handle_t *h, size_t size, uv_buf_t *buf) {}
static void read_data(uv_stream_t *s, ssize_t n, const uv_buf_t *buf) {}
static void accepted(uv_stream_t *s, int status) {}
static void other(uv_stream_t *s, int status) {}
void register_callbacks(uv_stream_t *stream) {
    uv_read_start(stream, alloc, &read_data);
    uv_listen(stream, 2, accepted);
    uv_listen(stream, 4, /* a second registration */ accepted);
    uv_read_start(stream, alloc, other);
    // uv_listen(stream, 2, other);
}
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="c")
    assert {e["node_id"].split(":")[-1] for e in engine.attack_surface()} == {
        "read_data",
        "accepted",
    }
    evidence = [e for e in engine.entrypoint_evidence("accepted") if e["rule"] == "libuv.stream"]
    assert {e["location"]["start_line"] for e in evidence} == {8, 9}
    assert not engine.paths_between("register_callbacks", "accepted")


@pytest.mark.mutation_fast
def test_uv_blocked_and_nonlocal_callbacks_stay_unresolved(tmp_path: Path) -> None:
    (tmp_path / "stream.c").write_text("""
static void a(uv_stream_t *s, int status) {}
static void b(uv_stream_t *s, int status) {}
void install(void (*a)(uv_stream_t *, int)) {
    uv_listen(s, 1, a);
    uv_connection_cb b = external;
    uv_listen(s, 2, b);
    uv_listen(s, 3, c);
}
""")
    (tmp_path / "other.c").write_text("static void c(uv_stream_t *s, int status) {}")
    engine = QueryEngine.from_directory(str(tmp_path), language="c")
    assert not engine.attack_surface()
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "libuv.stream"} == {
        "a",
        "b",
        "c",
    }


@pytest.mark.mutation_fast
def test_qt_action_lambda_and_member_slot(tmp_path: Path) -> None:
    (tmp_path / "screen.cpp").write_text("""
void Window::setup() {
    connect(button, &QPushButton::clicked, this, &Window::submit);
    QObject::connect(action, &QAction::triggered, this, [this] { draw(); });
    connect(timer, &QTimer::timeout, this, &Window::tick);
    connect(button, &QPushButton::clicked, this, &Other::submit);
    client.connect(button, &QPushButton::clicked, this, &Window::tick);
}
void Window::tick() {}
void Other::submit() {}
""")
    (tmp_path / "actions.cpp").write_text("void Window::submit() {}")
    engine = QueryEngine.from_directory(str(tmp_path), language="auto")
    surface = engine.attack_surface()
    assert {e["kind"] for e in surface} == {"user_input"}
    assert len(surface) == 2
    assert any(e["node_id"].endswith(":Window.submit") for e in surface)
    assert any(".$lambda@4_" in e["node_id"] for e in surface)
    assert {e["symbol"] for e in engine.entrypoint_candidates() if e["rule"] == "qt.connect"} == {
        "Other::submit"
    }


@pytest.mark.mutation_fast
def test_qt_ambiguous_overloads_remain_candidates(tmp_path: Path) -> None:
    (tmp_path / "screen.cpp").write_text("""
struct Window {
    void submit() {}
    void submit(bool checked) {}
    void setup() { connect(button, &QPushButton::clicked, this, &Window::submit); }
};
""")
    engine = QueryEngine.from_directory(str(tmp_path), language="cpp")
    assert not engine.attack_surface()
    candidates = [e for e in engine.entrypoint_candidates() if e["rule"] == "qt.connect"]
    assert len(candidates) == 2
    assert all(e["binding"] == "ambiguous" for e in candidates)
