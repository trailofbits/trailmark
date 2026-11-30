"""Parallel C++ parsing (TRAILMARK_JOBS) yields the same graph as a serial parse."""

from __future__ import annotations

from pathlib import Path

import pytest

from trailmark._progress import _REPORTER
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.parse import parse_directory
from trailmark.parsers import _common
from trailmark.parsers._common import parse_jobs

_FILES = {
    "include/api.h": (
        "#pragma once\n"
        '#include "detail/util.h"\n'
        '#define API_EXPORT __attribute__((visibility("default")))\n'
        "namespace net {\n"
        "class API_EXPORT Socket {\n"
        " public:\n"
        "  int send(const char *data, int size);\n"
        "  static Socket *create();\n"
        "};\n"
        "}\n"
        'extern "C" int net_init(void);\n'
    ),
    "include/detail/util.h": (
        "#pragma once\nstatic inline int clamp(int v) { return v < 0 ? 0 : v; }\n"
        "int checksum(const char *data, int size);\n"
    ),
    "src/socket.cpp": (
        '#include "api.h"\n'
        "namespace net {\n"
        "int Socket::send(const char *data, int size) {\n"
        "  if (size < 0) { throw size; }\n"
        "  auto fn = [&](int n) { return checksum(data, n); };\n"
        "  return clamp(fn(size));\n"
        "}\n"
        "Socket *Socket::create() { return new Socket(); }\n"
        "}\n"
    ),
    "src/util.cpp": (
        '#include "detail/util.h"\n'
        "int checksum(const char *data, int size) {\n"
        "  int total = 0;\n"
        "  for (int i = 0; i < size; ++i) { total += data[i]; }\n"
        "  return total;\n"
        "}\n"
        'extern "C" int net_init(void) { return checksum("", 0); }\n'
    ),
    "src/broken.cpp": "int broken( { return 1; \n",
    "src/main.cpp": (
        '#include "api.h"\n'
        "int main() {\n"
        "  net::Socket *s = net::Socket::create();\n"
        '  return s->send("x", 1) + net_init();\n'
        "}\n"
    ),
}


def _project(root: Path) -> Path:
    for relative, text in _FILES.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def _parse(root: Path) -> tuple[object, ...]:
    graph = parse_directory(str(root), language="cpp")
    entrypoints = detect_entrypoints(graph, str(root))
    return (
        graph.nodes,
        graph.edges,
        graph.annotations,
        graph.parse_diagnostics,
        graph.dependencies,
        graph.source_file_counts,
        graph.source_digests,
        entrypoints,
        graph.entrypoint_evidence,
    )


def test_parallel_parse_matches_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path)
    monkeypatch.delenv("TRAILMARK_JOBS", raising=False)
    serial = _parse(root)
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    parallel = _parse(root)
    assert parallel == serial
    assert serial[5] == {"cpp": len(_FILES)}


def test_parallel_parse_reports_file_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _project(tmp_path)
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    messages: list[str] = []
    token = _REPORTER.set(messages.append)
    try:
        parse_directory(str(root), language="cpp")
    finally:
        _REPORTER.reset(token)
    parsing = [message for message in messages if message.startswith("Parsing cpp [")]
    assert len(parsing) == len(_FILES)
    assert all(f"[{index}/{len(_FILES)} files]" in message for index, message in enumerate(parsing))
    assert f"Linking cpp graph [{len(_FILES)}/{len(_FILES)} files parsed]: {root}" in messages


@pytest.mark.parametrize(
    ("value", "expected"), [("", 1), ("1", 1), ("3", 3), ("0", 1), ("-2", 1), ("many", 1)]
)
def test_parse_jobs_values(monkeypatch: pytest.MonkeyPatch, value: str, expected: int) -> None:
    monkeypatch.setenv("TRAILMARK_JOBS", value)
    assert parse_jobs() == expected


def test_parse_jobs_auto_uses_available_cpus(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAILMARK_JOBS", "auto")
    assert parse_jobs() >= 1


def test_parse_jobs_auto_without_affinity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRAILMARK_JOBS", "auto")
    monkeypatch.delattr(_common.os, "sched_getaffinity", raising=False)
    monkeypatch.setattr(_common.os, "cpu_count", lambda: 4)
    assert parse_jobs() == 4


@pytest.mark.parametrize(
    ("platform", "methods", "threads", "expected"),
    [
        ("linux", ["fork", "forkserver", "spawn"], 1, "fork"),
        ("linux", ["fork", "forkserver", "spawn"], 2, "spawn"),
        ("darwin", ["fork", "forkserver", "spawn"], 1, "spawn"),
        ("win32", ["spawn"], 1, "spawn"),
    ],
)
def test_worker_start_method(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    methods: list[str],
    threads: int,
    expected: str,
) -> None:
    import multiprocessing
    import threading

    monkeypatch.setattr(_common.sys, "platform", platform)
    monkeypatch.setattr(multiprocessing, "get_all_start_methods", lambda: methods)
    monkeypatch.setattr(threading, "active_count", lambda: threads)
    assert _common._worker_start_method() == expected
