"""Parallel C++ parsing (TRAILMARK_JOBS) yields the same graph as a serial parse."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from contextvars import copy_context
from pathlib import Path
from typing import Self

import pytest

from trailmark._progress import _REPORTER
from trailmark.analysis.entrypoints import detect_entrypoints
from trailmark.models.graph import CodeGraph
from trailmark.parse import parse_directory
from trailmark.parsers import _common
from trailmark.parsers._common import parse_jobs
from trailmark.parsers.cpp.parser import CppParser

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


def _parse(root: Path) -> CodeGraph:
    def operation() -> CodeGraph:
        graph = parse_directory(str(root), language="cpp")
        graph.entrypoints.update(detect_entrypoints(graph, str(root)))
        return graph

    return copy_context().run(operation)


class _FakePool:
    def __init__(
        self,
        *,
        max_workers: int,
        mp_context: object,
        initializer: Callable[..., None],
        initargs: tuple[object, ...],
    ) -> None:
        self.max_workers = max_workers
        self.mp_context = mp_context
        self.submitted: list[str] = []
        initializer(*initargs)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_arguments: object) -> None:
        pass

    def submit(self, operation: Callable[[str], CodeGraph], path: str) -> Future[CodeGraph]:
        self.submitted.append(path)
        future: Future[CodeGraph] = Future()
        future.set_result(operation(path))
        return future


@pytest.fixture
def fake_pool(monkeypatch: pytest.MonkeyPatch) -> list[_FakePool]:
    import concurrent.futures

    pools: list[_FakePool] = []

    class RecordingPool(_FakePool):
        def __enter__(self) -> Self:
            pools.append(self)
            return self

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", RecordingPool)
    monkeypatch.setattr(_common, "_WORKER_PARSER", None)
    return pools


def _small_project(root: Path, count: int = 3) -> list[Path]:
    paths = []
    for name, padding in list(zip("abc", (0, 100, 40), strict=True))[:count]:
        path = root / f"{name}.cpp"
        path.write_text(f"void {name}() {{ /*{'x' * padding}*/ }}\n")
        paths.append(path)
    return paths


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("jobs", "count", "workers"),
    [(None, 3, None), ("1", 3, None), ("2", 3, 2), ("8", 3, 3), ("4", 1, None)],
)
def test_pool_size_and_serial_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_pool: list[_FakePool],
    *,
    jobs: str | None,
    count: int,
    workers: int | None,
) -> None:
    _small_project(tmp_path, count)
    monkeypatch.delenv("TRAILMARK_JOBS", raising=False)
    if jobs is not None:
        monkeypatch.setenv("TRAILMARK_JOBS", jobs)
    graph = _parse(tmp_path)
    assert graph.source_file_counts == {"cpp": count}
    assert [pool.max_workers for pool in fake_pool] == ([] if workers is None else [workers])


@pytest.mark.mutation_fast
def test_pool_schedules_largest_first_and_preserves_graph(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pool: list[_FakePool]
) -> None:
    paths = _small_project(tmp_path)
    monkeypatch.delenv("TRAILMARK_JOBS", raising=False)
    serial = _parse(tmp_path)
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    parallel = _parse(tmp_path)
    assert parallel == serial
    assert fake_pool[0].submitted == [str(paths[index]) for index in (1, 2, 0)]


@pytest.mark.mutation_fast
def test_pool_reports_exact_progress_in_merge_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_pool: list[_FakePool]
) -> None:
    paths = _small_project(tmp_path)
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    messages: list[str] = []
    context = copy_context()
    context.run(_REPORTER.set, messages.append)
    context.run(_parse, tmp_path)
    assert fake_pool
    relevant = [
        message
        for message in messages
        if message.startswith(("Parsing cpp [", "Linking cpp graph ["))
    ]
    assert relevant == [
        *(f"Parsing cpp [{index}/3 files]: {path.name}" for index, path in enumerate(paths)),
        f"Linking cpp graph [3/3 files parsed]: {tmp_path}",
    ]


@pytest.mark.mutation_fast
def test_worker_parser_matches_serial(tmp_path: Path, fake_pool: list[_FakePool]) -> None:
    path = _small_project(tmp_path, 1)[0]

    def operation() -> None:
        with _common.directory_sources(str(tmp_path), {str(path): "cpp"}):
            sources = _common._DIRECTORY_SOURCES.get()
            assert sources is not None
            serial = CppParser().parse_file(str(path))
            _common._start_worker(CppParser, "cpp", sources)
            assert _common._parse_in_worker(str(path)) == serial

    copy_context().run(operation)
    assert fake_pool == []


@pytest.mark.mutation_fast
def test_uninitialized_worker_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_common, "_WORKER_PARSER", None)
    with pytest.raises(RuntimeError, match="not initialized"):
        copy_context().run(_common._parse_in_worker, "unused.cpp")


@pytest.mark.mutation_fast
def test_missing_file_has_zero_scheduling_size(tmp_path: Path) -> None:
    assert _common._file_size(str(tmp_path / "missing.cpp")) == 0


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("value", "expected"), [("", 1), ("1", 1), ("3", 3), ("0", 1), ("-2", 1), ("many", 1)]
)
def test_parse_jobs_values(monkeypatch: pytest.MonkeyPatch, value: str, expected: int) -> None:
    monkeypatch.setenv("TRAILMARK_JOBS", value)
    assert parse_jobs() == expected


@pytest.mark.mutation_fast
@pytest.mark.parametrize("value", ["auto", " AUTO "])
@pytest.mark.parametrize(("cpus", "expected"), [(7, 7), (0, 1)])
def test_parse_jobs_auto_uses_available_cpus(
    monkeypatch: pytest.MonkeyPatch, value: str, cpus: int, expected: int
) -> None:
    monkeypatch.setenv("TRAILMARK_JOBS", value)
    monkeypatch.setattr(
        _common.os, "sched_getaffinity", lambda _pid: set(range(cpus)), raising=False
    )
    assert parse_jobs() == expected


@pytest.mark.mutation_fast
@pytest.mark.parametrize(("cpus", "expected"), [(None, 1), (4, 4)])
def test_parse_jobs_auto_without_affinity(
    monkeypatch: pytest.MonkeyPatch, cpus: int | None, expected: int
) -> None:
    monkeypatch.setenv("TRAILMARK_JOBS", "auto")
    monkeypatch.delattr(_common.os, "sched_getaffinity", raising=False)
    monkeypatch.setattr(_common.os, "cpu_count", lambda: cpus)
    assert parse_jobs() == expected


@pytest.mark.mutation_fast
@pytest.mark.parametrize(
    ("platform", "methods", "threads", "expected"),
    [
        ("linux", ["fork", "forkserver", "spawn"], 1, "fork"),
        ("linux", ["fork", "forkserver", "spawn"], 2, "spawn"),
        ("darwin", ["fork", "forkserver", "spawn"], 1, "spawn"),
        ("win32", ["spawn"], 1, "spawn"),
        ("linux", ["spawn"], 1, "spawn"),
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


def test_parallel_parse_matches_serial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _project(tmp_path)
    monkeypatch.delenv("TRAILMARK_JOBS", raising=False)
    serial = _parse(root)
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    parallel = _parse(root)
    assert parallel == serial
    assert serial.source_file_counts == {"cpp": len(_FILES)}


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
