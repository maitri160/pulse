"""Sample article pairs from the dev DB into a CSV for hand-labelling.

Usage: uv run python -m evals.clustering.sample_pairs [--per-band 30] [--seed 7]

Why bands: almost every random pair of articles is obviously unrelated, which would make
the eval look great and teach nothing. So pairs are drawn evenly from similarity bands
around the clustering threshold (0.75), where the hard cases are. Pairs below 0.60 are
not sampled (the M8 survey found them to be the same topic at most), so the recall
measured here is "recall among pairs at least 0.60 similar"; the README says so.

Each pair keeps a snapshot (titles, snippets, cosine, the system's decision), so the
eval can be re-run from the CSV alone, without this DB.
"""

import argparse
import csv
import random
from pathlib import Path

from sqlalchemy import text

from app.db import SessionLocal

OUT = Path(__file__).parent / "pairs.csv"
BANDS = [(0.60, 0.70), (0.70, 0.75), (0.75, 0.80), (0.80, 0.85), (0.85, 1.01)]
ANCHORS = 1500  # random articles to look for neighbours of
NEIGHBOURS = 8  # nearest originals kept per anchor
SNIPPET_CHARS = 300

# For each random anchor, its nearest originals published within 3 days (the clustering
# window). LATERAL = "run this subquery once per anchor row". `<=>` is pgvector's cosine
# distance, so similarity = 1 - distance. b.id > a.id stops (a, b) and (b, a) both appearing.
PAIRS_SQL = text("""
    WITH anchors AS (
        SELECT id, embedding, coalesce(published_at, fetched_at) AS t
        FROM articles
        WHERE duplicate_of_id IS NULL AND embedding IS NOT NULL AND event_id IS NOT NULL
        ORDER BY md5(id::text || :seed)  -- a repeatable shuffle for a given seed
        LIMIT :anchors
    )
    SELECT a.id AS a_id, n.id AS b_id, n.similarity
    FROM anchors a
    CROSS JOIN LATERAL (
        SELECT b.id, 1 - (b.embedding <=> a.embedding) AS similarity
        FROM articles b
        WHERE b.duplicate_of_id IS NULL AND b.embedding IS NOT NULL
          AND b.event_id IS NOT NULL AND b.id > a.id
          AND coalesce(b.published_at, b.fetched_at) BETWEEN a.t - interval '3 days'
                                                          AND a.t + interval '3 days'
        ORDER BY b.embedding <=> a.embedding
        LIMIT :neighbours
    ) n
    WHERE n.similarity >= :min_sim
""")

DETAILS_SQL = text("""
    SELECT a.id, a.title, a.event_id, s.name AS source,
           left(coalesce(a.content, a.rss_summary, ''), :chars) AS snippet
    FROM articles a JOIN sources s ON s.id = a.source_id
    WHERE a.id = ANY(:ids)
""")

COLUMNS = [
    "pair_id", "a_id", "b_id", "similarity", "system_same",
    "a_source", "a_title", "a_snippet", "b_source", "b_title", "b_snippet",
    "label", "labelled_by", "needs_review", "note",
]  # fmt: skip


def one_line(text: str) -> str:
    """Collapse newlines and runs of spaces, so each CSV cell reads as one line."""
    return " ".join(text.split())


def pick_by_band(pairs: list[tuple[int, int, float]], per_band: int, rng: random.Random):
    """Up to per_band random pairs from each similarity band, each article used once."""
    picked, used = [], set()
    for low, high in BANDS:
        band = [p for p in pairs if low <= p[2] < high]
        rng.shuffle(band)
        taken = 0
        for a, b, sim in band:
            if taken == per_band:
                break
            if a in used or b in used:  # keeps the set varied: no article in many pairs
                continue
            used.update((a, b))
            picked.append((a, b, sim))
            taken += 1
    return picked


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--per-band", type=int, default=30)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if OUT.exists():
        raise SystemExit(f"{OUT} exists; it may hold labels. Move it away first.")

    with SessionLocal() as session:
        rows = session.execute(
            PAIRS_SQL,
            {"seed": str(args.seed), "anchors": ANCHORS, "neighbours": NEIGHBOURS,
             "min_sim": BANDS[0][0]},
        ).all()  # fmt: skip
        pairs = pick_by_band([tuple(r) for r in rows], args.per_band, random.Random(args.seed))
        ids = [i for a, b, _ in pairs for i in (a, b)]
        details = {
            r.id: r for r in session.execute(DETAILS_SQL, {"ids": ids, "chars": SNIPPET_CHARS})
        }

    with OUT.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        for n, (a, b, sim) in enumerate(pairs, start=1):
            da, db = details[a], details[b]
            writer.writerow({
                "pair_id": n, "a_id": a, "b_id": b, "similarity": f"{sim:.3f}",
                "system_same": int(da.event_id == db.event_id),
                "a_source": da.source, "a_title": da.title, "a_snippet": one_line(da.snippet),
                "b_source": db.source, "b_title": db.title, "b_snippet": one_line(db.snippet),
                "label": "", "labelled_by": "", "needs_review": "", "note": "",
            })  # fmt: skip
    print(f"wrote {len(pairs)} pairs to {OUT}")


if __name__ == "__main__":
    main()
