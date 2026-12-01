"""Recovered declaration metadata survives the real process-parser boundary."""

from pathlib import Path

import pytest

from trailmark.query.api import QueryEngine


def test_trailing_annotations_produce_identical_serial_and_parallel_snapshots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(2):
        (tmp_path / f"part{index}.cpp").write_text(
            f"void helper{index}() {{}}\n"
            f"class Box{index} {{ public: void run(int value) REQUIRES(mu) "
            f"{{ helper{index}(); }} }};\n"
        )
    monkeypatch.setenv("TRAILMARK_JOBS", "1")
    serial = QueryEngine.from_directory(str(tmp_path), language="cpp").to_snapshot()
    monkeypatch.setenv("TRAILMARK_JOBS", "2")
    parallel = QueryEngine.from_directory(str(tmp_path), language="cpp").to_snapshot()
    assert parallel == serial
