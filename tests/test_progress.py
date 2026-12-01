"""Terminal progress remains separate from machine-readable analysis output."""

from __future__ import annotations

import json
import os
import sys
from io import StringIO
from pathlib import Path
from threading import enumerate as enumerate_threads
from unittest.mock import Mock

import pytest

from trailmark._progress import _REPORTER, _ProgressDisplay, analysis_progress, report_progress
from trailmark.cli import main
from trailmark.parse import parse_directory
from trailmark.query.api import QueryEngine
from trailmark.source_policy import SourcePolicy, SourceRoot

pytestmark = pytest.mark.mutation_fast


# Reject a broken stop condition before an integration test joins a real worker.
@pytest.mark.parametrize(
    ("wait_results", "expected_frames"),
    [
        pytest.param([False, False, True], 2, id="idle-refreshes"),
        pytest.param([True], 0, id="already-stopped"),
    ],
)
def test_spinner_refreshes_while_work_is_silent(
    wait_results: list[bool], expected_frames: int
) -> None:
    display = _ProgressDisplay(StringIO())
    display.stopped = Mock()
    display.stopped.wait.side_effect = wait_results
    display.render = Mock()

    display.run()

    assert display.render.call_count == expected_frames


@pytest.mark.parametrize(
    "terminal,disabled,term,visible",
    [
        (True, False, "xterm", True),
        (True, True, "xterm", False),
        (False, False, "xterm", False),
        (True, False, "dumb", False),
    ],
)
def test_analyze_progress_preserves_json_and_respects_terminal_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    terminal: bool,
    disabled: bool,
    term: str,
    visible: bool,
) -> None:
    (tmp_path / "app.py").write_text("def main(): pass\n")
    stderr = StringIO()
    monkeypatch.setattr(stderr, "isatty", lambda: terminal)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.setenv("TERM", term)
    argv = ["trailmark", "analyze", str(tmp_path)]
    if disabled:
        argv.append("--no-progress")
    monkeypatch.setattr(sys, "argv", argv)

    main()

    assert "app:main" in json.loads(capsys.readouterr().out)["nodes"]
    feedback = stderr.getvalue()
    if visible:
        assert "Discovering source files" in feedback
        assert feedback.endswith("\r" + " " * (len(feedback.split("\r")[-2])) + "\r")
    else:
        assert feedback == ""
    assert _REPORTER.get() is None
    assert not any(thread.name == "trailmark-progress" for thread in enumerate_threads())


@pytest.mark.parametrize("failure", [ValueError("bad source"), KeyboardInterrupt()])
def test_progress_cleans_up_when_analysis_fails(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    stderr = StringIO()
    monkeypatch.setattr(stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.delenv("TERM", raising=False)
    with pytest.raises(type(failure)), analysis_progress():
        report_progress("Parsing a file")
        raise failure

    feedback = stderr.getvalue()
    assert feedback.startswith("\r|")
    assert "Discovering source files" in feedback
    assert feedback.endswith("\r" + " " * len(feedback.split("\r")[-2]) + "\r")
    assert _REPORTER.get() is None
    assert not any(thread.name == "trailmark-progress" for thread in enumerate_threads())


def test_active_progress_updates_the_display_and_restores_the_previous_reporter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stderr = StringIO()
    monkeypatch.setattr(stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys, "stderr", stderr)
    monkeypatch.delenv("TERM", raising=False)
    original_update = _ProgressDisplay.update

    def update(display: _ProgressDisplay, message: str) -> None:
        original_update(display, message)
        # Render synchronously so this assertion does not depend on scheduling.
        display.render()

    monkeypatch.setattr(_ProgressDisplay, "update", update)
    previous: list[str] = []
    token = _REPORTER.set(previous.append)
    try:
        with analysis_progress():
            report_progress("Parsing python [1/2 files]: current.py")
            worker = next(t for t in enumerate_threads() if t.name == "trailmark-progress")
            assert worker.is_alive()
        report_progress("restored")
    finally:
        _REPORTER.reset(token)

    assert "Parsing python [1/2 files]: current.py" in stderr.getvalue()
    assert previous == ["restored"]


def test_spinner_animates_and_fits_terminal_without_control_characters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("trailmark._progress.monotonic", lambda: 10.0)
    monkeypatch.setattr(
        "trailmark._progress.os.get_terminal_size", lambda _: os.terminal_size((70, 24))
    )
    stderr = StringIO()
    monkeypatch.setattr(stderr, "fileno", lambda: 2)
    display = _ProgressDisplay(stderr)
    display.update("Parsing python [0/1 files]: a\n\x1b.py")
    display.render()
    monkeypatch.setattr("trailmark._progress.monotonic", lambda: 12.5)
    display.render()
    assert stderr.getvalue().split("\r")[1:] == [
        "| 0.0s Parsing python [0/1 files]: a??.py",
        "/ 2.5s Parsing python [0/1 files]: a??.py",
    ]

    monkeypatch.setattr(
        "trailmark._progress.os.get_terminal_size", lambda _: os.terminal_size((15, 24))
    )
    display.render()
    assert len(stderr.getvalue().split("\r")[-1]) == 14
    display.clear()
    assert stderr.getvalue().endswith("\r" + " " * 14 + "\r")


def test_analysis_reports_selected_files_and_post_parse_phases(tmp_path: Path) -> None:
    (tmp_path / "first.py").write_text("def first(): pass\n")
    (tmp_path / "second.py").write_text("")
    (tmp_path / "other.rs").write_text("fn other() {}")
    vendor = tmp_path / "vendor"
    vendor.mkdir()
    (vendor / "ignored.py").write_text("")
    messages: list[str] = []
    token = _REPORTER.set(messages.append)
    try:
        engine = QueryEngine.from_directory(str(tmp_path), "auto")
    finally:
        _REPORTER.reset(token)

    assert engine.summary()["source_files"] == 3
    assert [message for message in messages if message.startswith("Parsing ")] == [
        "Parsing python [0/2 files]: first.py",
        "Parsing python [1/2 files]: second.py",
        "Parsing rust [0/1 files]: other.rs",
    ]
    assert f"Linking python graph [2/2 files parsed]: {tmp_path}" in messages
    assert f"Linking rust graph [1/1 files parsed]: {tmp_path}" in messages
    assert messages[-3:] == [
        "Detecting entrypoints",
        "Discovering entrypoint candidates",
        "Indexing graph",
    ]


def test_progress_counts_owned_headers_once(tmp_path: Path) -> None:
    (tmp_path / "shared.h").write_text("void helper(void);")
    (tmp_path / "empty.cs").write_text("")
    messages: list[str] = []
    token = _REPORTER.set(messages.append)
    try:
        parse_directory(str(tmp_path), "c,cpp,c_sharp")
    finally:
        _REPORTER.reset(token)

    assert [message for message in messages if message.startswith("Parsing ")] == [
        "Parsing cpp [0/1 files]: shared.h",
        "Parsing csharp [0/1 files]: empty.cs",
    ]


def test_progress_counts_each_source_root_separately(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("")
    dependency = tmp_path / "vendor" / "plugin"
    dependency.mkdir(parents=True)
    (dependency / "plugin.py").write_text("")
    policy = SourcePolicy(
        (SourceRoot(str(tmp_path), "root"), SourceRoot(str(dependency), "plugin"))
    )
    messages: list[str] = []
    token = _REPORTER.set(messages.append)
    try:
        QueryEngine.from_directory(str(tmp_path), source_policy=policy)
    finally:
        _REPORTER.reset(token)

    assert [message for message in messages if message.startswith("Parsing ")] == [
        "Parsing python [0/1 files]: app.py",
        "Parsing python [0/1 files]: plugin.py",
    ]
    assert f"Linking python graph [1/1 files parsed]: {dependency}" in messages
    assert "Linking source roots" in messages
