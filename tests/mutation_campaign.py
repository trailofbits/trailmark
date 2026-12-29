"""Score the union of validated mutation shards, independent of how work was split."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterable
from fractions import Fraction
from math import ceil, floor
from pathlib import Path
from typing import Any

# Confirmed kills / all mutations in the last green runs for each source scope.
REFERENCE = {
    "reviewed": Fraction(4105, 4314),  # PR #388, run 52501052250
    "repository": Fraction(17406, 21086),  # main at 2286e7a, run 52397588728
}
MAX_DROP = Fraction(1, 100)
MAX_TIMEOUT_RATE = Fraction(1, 1000)


def combine(reports: Iterable[dict[str, Any]], *, shards: int, scope: str) -> Counter[str]:
    """Require each partition and mutation exactly once, from the same run inputs."""
    remaining = set(range(1, shards + 1))
    seen: set[str] = set()
    counts: Counter[str] = Counter()
    context = None
    for report in reports:
        index, total = report["shard"]
        if (
            type(index) is not int
            or type(total) is not int
            or total != shards
            or index not in remaining
        ):
            raise ValueError("Duplicate or unexpected mutation shard")
        remaining.remove(index)
        if (
            report["scope"] != scope
            or not isinstance(report["context"], str)
            or not report["context"]
        ):
            raise ValueError("Wrong mutation scope or missing campaign context")
        if context is None:
            context = report["context"]
        if context != report["context"]:
            raise ValueError("Mismatched mutation campaign inputs")
        outcomes = report["outcomes"]
        if (
            not isinstance(outcomes, dict)
            or type(report["total"]) is not int
            or len(outcomes) != report["total"]
        ):
            raise ValueError("Incomplete mutation shard")
        if not seen.isdisjoint(outcomes):
            raise ValueError("Duplicate mutation across shards")
        seen.update(outcomes)
        counts.update(outcomes.values())
    if remaining or not counts:
        raise ValueError("Missing mutation shards or empty campaign")
    if counts.keys() - {"zapped", "survived", "timeout"}:
        raise ValueError("Invalid mutation outcome")
    return counts


def evaluate(counts: Counter[str], scope: str) -> tuple[str, bool]:
    """Timeouts consume their own budget and never earn credit as kills."""
    total = counts.total()
    rate = Fraction(counts["zapped"], total)
    timeouts = Fraction(counts["timeout"], total)
    minimum = REFERENCE[scope] - MAX_DROP
    minimum_kills = ceil(total * minimum)
    maximum_timeouts = floor(total * MAX_TIMEOUT_RATE)
    passed = counts["zapped"] >= minimum_kills and counts["timeout"] <= maximum_timeouts
    summary = (
        f"## Mutation testing ({scope})\n\n"
        f"**{'Passed' if passed else 'Failed'}** · {total:,} mutations evaluated\n\n"
        "| Outcome | Count | Rate | Required |\n"
        "| --- | ---: | ---: | ---: |\n"
        f"| Confirmed kills | {counts['zapped']:,} | {float(rate):.3%} "
        f"| ≥ {minimum_kills:,} ({float(minimum):.3%}) |\n"
        f"| Survivors | {counts['survived']:,} | {counts['survived'] / total:.3%} | — |\n"
        f"| Timeouts | {counts['timeout']:,} | {float(timeouts):.3%} "
        f"| ≤ {maximum_timeouts:,} ({float(MAX_TIMEOUT_RATE):.3%}) |\n\n"
        "Each shard's report artifact lists individual mutations and their outcomes.\n"
    )
    return summary, passed


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--scope", choices=REFERENCE, required=True)
    args = parser.parse_args()
    try:
        reports = (json.loads(p.read_text()) for p in args.directory.rglob("campaign.json"))
        counts = combine(reports, shards=args.shards, scope=args.scope)
        summary, passed = evaluate(counts, args.scope)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Mutation campaign validation failed: {exc}", file=sys.stderr)
        return 1
    print(summary)
    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
