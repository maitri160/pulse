"""Summarise the N biggest recent events in the dev DB with the real LLM providers.

A manual tool until M14 adds the Celery task. Uses the free tier, so keep N small.
Usage: uv run python -m scripts.summarise_top [N]
"""

import sys

from sqlalchemy import select

from app.db import SessionLocal
from app.llm.factory import default_providers
from app.llm.summarise import summarise_event
from app.models import Event


def main(limit: int) -> None:
    providers = default_providers()
    if not providers:
        sys.exit("No LLM API key set in .env (GEMINI_API_KEY / GROQ_API_KEY).")
    with SessionLocal() as session:
        events = session.scalars(
            select(Event)
            .where(Event.summary_status.is_(None))
            .order_by(Event.source_count.desc(), Event.last_article_at.desc())
            .limit(limit)
        ).all()
        for event in events:
            result = summarise_event(session, event, providers)
            session.commit()  # one event at a time: a later failure can't undo earlier ones
            if result is None:
                print(f"#{event.id} FAILED: {event.summary_error}\n")
                continue
            print(f"#{event.id} [{event.summary_model}] {result.title}")
            print(f"  {result.summary}")
            for point in result.key_points:
                print(f"   - {point}")
            print(f"  cited: {result.cited_article_ids}\n")


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 5)
