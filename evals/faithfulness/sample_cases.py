"""Snapshot summarised events and the articles they cite into cases.jsonl.

Usage: uv run python -m evals.faithfulness.sample_cases [--n 25] [--seed 7]

The judge then runs from this file alone, so results can be re-checked later even after
the events in the DB have been re-summarised. Each article body is cut exactly as the
summariser cut it (MAX_CHARS), so the judge sees what the summariser saw, no more.
"""

import argparse
import json
from pathlib import Path

from sqlalchemy import text

from app.db import SessionLocal
from app.llm.summarise import MAX_CHARS

OUT = Path(__file__).parent / "cases.jsonl"

EVENTS_SQL = text("""
    SELECT id, title, summary, key_points, cited_article_ids, summary_model,
           summary_prompt_version
    FROM events
    WHERE summary_status = 'ok' AND summary IS NOT NULL
      AND cardinality(cited_article_ids) > 0
    ORDER BY md5(id::text || :seed)  -- a repeatable shuffle for a given seed
    LIMIT :n
""")

ARTICLES_SQL = text("""
    SELECT a.id, s.name AS source, a.title,
           left(coalesce(a.content, a.rss_summary, ''), :chars) AS body
    FROM articles a JOIN sources s ON s.id = a.source_id
    WHERE a.id = ANY(:ids)
    ORDER BY a.id
""")  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=25)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    if OUT.exists():
        raise SystemExit(f"{OUT} exists; move it away first (judgments refer to it).")

    with SessionLocal() as session, OUT.open("w") as f:
        events = session.execute(EVENTS_SQL, {"seed": str(args.seed), "n": args.n}).all()
        for e in events:
            articles = session.execute(
                ARTICLES_SQL, {"ids": e.cited_article_ids, "chars": MAX_CHARS}
            ).all()
            case = {
                "event_id": e.id,
                "title": e.title,
                "summary": e.summary,
                "key_points": e.key_points,
                "summary_model": e.summary_model,
                "prompt_version": e.summary_prompt_version,
                "articles": [dict(a._mapping) for a in articles],
            }
            f.write(json.dumps(case, ensure_ascii=False) + "\n")
    print(f"wrote {len(events)} cases to {OUT}")


if __name__ == "__main__":
    main()
