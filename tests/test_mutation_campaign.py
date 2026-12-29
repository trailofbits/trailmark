"""Mutation policy applies once to all validated outcomes, regardless of shard size."""

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tests.mutation_campaign import combine, evaluate, main, performance_summary

pytestmark = pytest.mark.mutation_infrastructure


def _shard(index: int, total: int, outcomes: dict[str, str]) -> dict[str, Any]:
    return {
        "shard": [index, total],
        "scope": "reviewed",
        "context": "same inputs",
        "total": len(outcomes),
        "outcomes": outcomes,
    }


def test_campaign_score_is_independent_of_shard_boundaries() -> None:
    good = {str(i): "zapped" for i in range(998)}
    gaps = {"slow": "timeout", "weak": "survived"}
    whole = combine([_shard(1, 1, good | gaps)], shards=1, scope="reviewed")
    split = combine(
        [_shard(2, 3, gaps), _shard(1, 3, good), _shard(3, 3, {})], shards=3, scope="reviewed"
    )
    assert whole == split == Counter(zapped=998, timeout=1, survived=1)
    summary, passed = evaluate(split, "reviewed")
    assert passed and "99.800%" in summary and "0.100%" in summary


def test_profile_weights_startup_by_process_time_and_leaves_score_unchanged() -> None:
    reports = [_shard(1, 2, {"a": "zapped"}), _shard(2, 2, {"b": "zapped"})]
    score = combine(reports, shards=2, scope="reviewed")
    assert performance_summary(reports) == ""
    for report, cost, startup in zip(reports, [60, 180], [30, 150], strict=True):
        report["performance"] = {
            "shard_seconds": cost,
            "prefix_process_seconds": cost,
            "prefix_before_first_test_seconds": startup,
            "full_pool_mutants": 0,
            "actual_mutant_test_executions": 3,
            "distinct_prefix_controls": 1,
            "executed_neutral_tests": 3,
        }
    profile = performance_summary(reports)
    assert "4.0 runner minutes" in profile and "slowest 3.0 min" in profile
    assert "2 neutral prefix checks" in profile and "6 mutant test executions" in profile
    assert "75.0% of 4.0 process minutes" in profile
    assert combine(reports, shards=2, scope="reviewed") == score


@pytest.mark.parametrize(("scope", "first_passing"), [("reviewed", 942), ("repository", 816)])
def test_material_drop_uses_the_matching_reference(scope: str, first_passing: int) -> None:
    for kills in (first_passing - 1, first_passing):
        _, passed = evaluate(Counter(zapped=kills, survived=1000 - kills), scope)
        assert passed is (kills == first_passing)


def test_timeout_allowance_counts_every_affected_mutant_and_never_credits_kills() -> None:
    # One timeout in 1,000 is allowed. Neither a high kill rate nor rounding
    # the display to 0.100% can excuse an excess.
    assert evaluate(Counter(zapped=999, timeout=1), "repository")[1]
    summary, passed = evaluate(Counter(zapped=998, timeout=1), "repository")
    assert not passed and "≤ 0 " in summary
    assert not evaluate(Counter(zapped=998, timeout=2), "repository")[1]
    assert not evaluate(Counter(zapped=941, timeout=1, survived=58), "reviewed")[1]


@pytest.mark.parametrize(
    "change",
    [
        {"shard": [1, 2]},
        {"shard": [2, 3]},
        {"shard": [2.0, 2]},
        {"context": "other tests"},
        {"context": ""},
        {"scope": "repository"},
        {"total": 2},
        {"total": True},
        {"outcomes": {"first": "survived"}},
        {"outcomes": {"second": "error"}},
        {"outcomes": {"second": "pardoned"}},
        {"outcomes": {"second": "unknown"}},
    ],
)
def test_inconsistent_receipts_cannot_produce_a_score(change: dict[str, Any]) -> None:
    first = _shard(1, 2, {"first": "zapped"})
    second = _shard(2, 2, {"second": "zapped"})
    with pytest.raises(ValueError):
        combine([first, second | change], shards=2, scope="reviewed")


def test_campaign_requires_all_partitions_and_some_results() -> None:
    with pytest.raises(ValueError, match="Missing"):
        combine([_shard(1, 2, {"test": "zapped"})], shards=2, scope="reviewed")
    with pytest.raises(ValueError, match="empty"):
        combine([_shard(1, 1, {})], shards=1, scope="reviewed")


def test_final_job_shows_scores_even_on_regression(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["campaign", str(tmp_path), "--scope=reviewed", "--shards=2"])
    for i in (1, 2):
        directory = tmp_path / f"artifact-{i}"
        directory.mkdir()
        (directory / "campaign.json").write_text(json.dumps(_shard(i, 2, {str(i): "zapped"})))
    assert main() == 0
    assert "100.000%" in capsys.readouterr().out
    last = tmp_path / "artifact-2/campaign.json"
    last.write_text(json.dumps(_shard(2, 2, {"2": "survived"})))
    assert main() == 1
    assert "50.000%" in capsys.readouterr().out
    last.unlink()
    assert main() == 1
    assert "Missing mutation shards" in capsys.readouterr().err
