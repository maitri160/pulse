"""Score the clustering against the labelled pairs in pairs.csv; write evals/results.md.

Usage: uv run python -m evals.clustering.run_eval

Two questions, answered from the CSV alone (no DB, no model):
1. How good is the LIVE system? `system_same` = were the two articles in the same event in
   the dev DB when the pairs were sampled. The live system compares each new article with
   an event's centroid (average), not with single articles, so this is the real thing.
2. Was 0.75 a good threshold? A sweep of "group if pairwise cosine >= t". Pairwise
   similarity is only a stand-in for the centroid comparison, so this shows the trade-off's
   shape, not the system's exact numbers at each t.
"""

import csv
from pathlib import Path

from evals.clustering.sample_pairs import BANDS
from evals.metrics import pairwise_scores, threshold_sweep
from evals.report import write_section

PAIRS = Path(__file__).parent / "pairs.csv"
THRESHOLDS = [0.60, 0.65, 0.70, 0.75, 0.80, 0.85, 0.90]


def load(path: Path = PAIRS) -> list[dict]:
    rows = list(csv.DictReader(path.open()))
    unlabelled = [r["pair_id"] for r in rows if r["label"] not in ("same", "different")]
    if unlabelled:
        raise SystemExit(f"pairs without a same/different label: {unlabelled}")
    return rows


def pct(x: float) -> str:
    return f"{x:.0%}"


def build_report(rows: list[dict]) -> str:
    actual = [r["label"] == "same" for r in rows]
    system = [r["system_same"] == "1" for r in rows]
    sims = [float(r["similarity"]) for r in rows]
    live = pairwise_scores(system, actual)
    by_user = sum(r["labelled_by"] != "claude" for r in rows)

    lines = [
        "## Clustering (pairwise)",
        "",
        f"{len(rows)} article pairs from the dev DB, {sum(actual)} labelled same event. "
        f"Pairs were drawn evenly from cosine-similarity bands {BANDS[0][0]:.2f}-1.0, so "
        "recall means *recall among pairs at least 0.60 similar*. Labels drafted by Claude, "
        f"spot-checked by hand ({by_user} changed), then re-applied with the stricter rule. "
        "Rule: see `evals/clustering/LABELLING.md`.",
        "",
        "### Live system (incremental, centroid threshold 0.75)",
        "",
        "| precision | recall | F1 | right merges | wrong merges | wrong splits |",
        "|---|---|---|---|---|---|",
        f"| {pct(live.precision)} | {pct(live.recall)} | {pct(live.f1)} "
        f"| {live.tp} | {live.fp} | {live.fn} |",
        "",
        "### By similarity band",
        "",
        "| band | pairs | labelled same | system grouped |",
        "|---|---|---|---|",
    ]
    for low, high in BANDS:
        band = [r for r in rows if low <= float(r["similarity"]) < high]
        same = sum(r["label"] == "same" for r in band)
        grouped = sum(r["system_same"] == "1" for r in band)
        lines.append(f"| {low:.2f}-{min(high, 1):.2f} | {len(band)} | {same} | {grouped} |")

    lines += [
        "",
        "### Threshold sweep (pairwise cosine, a stand-in for the centroid rule)",
        "",
        "| threshold | precision | recall | F1 |",
        "|---|---|---|---|",
    ]
    for t, s in threshold_sweep(sims, actual, THRESHOLDS):
        lines.append(f"| {t:.2f} | {pct(s.precision)} | {pct(s.recall)} | {pct(s.f1)} |")

    def listing(title: str, picked: list[dict]) -> list[str]:
        out = ["", f"### {title} ({len(picked)})", ""]
        out += [f"- #{r['pair_id']} ({r['similarity']}): {r['a_title']} / {r['b_title']}"
                for r in picked]  # fmt: skip
        return out

    lines += listing(
        "Wrong merges", [r for r, p, a in zip(rows, system, actual, strict=True) if p and not a]
    )
    lines += listing(
        "Wrong splits", [r for r, p, a in zip(rows, system, actual, strict=True) if a and not p]
    )
    return "\n".join(lines)


def main() -> None:
    report = build_report(load())
    write_section("clustering", report)
    print(report)


if __name__ == "__main__":
    main()
