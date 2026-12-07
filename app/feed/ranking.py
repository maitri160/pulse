"""Rank events for the front page: big stories first, fading as they get old.

    score = importance x freshness
    importance = ln(1 + sources) + 0.5 x ln(1 + sources active in the last 6 h)
    freshness  = 0.5 ** (hours since the newest article / 12)

- Sources (distinct feeds) is the main signal: many independent newsrooms covering
  something means it matters.
- Velocity (distinct feeds that published on it in the last 6 h) lifts stories that are
  breaking NOW. Feeds, not articles: counting articles let one feed posting 20 live updates
  outrank a story covered by 6 newsrooms (a test caught it). Recent feeds can never exceed
  all feeds, so velocity stays a boost.
- ln() gives diminishing returns: going from 1 to 5 sources matters far more than from
  20 to 24, so one giant story can't hold the top spot forever.
- Freshness halves every 12 h, so a 10-source story from yesterday ranks below a 3-source
  story from this hour (same idea as Hacker News' "gravity").
Read later: https://medium.com/hacking-and-gonzo/how-hacker-news-ranking-algorithm-works-1d9b0cf2c08d
"""

import math
from datetime import datetime, timedelta

from sqlalchemy import Row, func, select
from sqlalchemy.orm import Session

from app.models import Article, Event, Source

HALF_LIFE_HOURS = 12.0
VELOCITY_WEIGHT = 0.5  # velocity is a boost, not the main signal
VELOCITY_WINDOW = timedelta(hours=6)
# Only events active in the last 48 h can be on the feed. After 48 h freshness is 1/16, so
# older events could never reach the top anyway, and the window keeps the work small.
CANDIDATE_WINDOW = timedelta(hours=48)


def score(source_count: int, recent_sources: int, age_hours: float) -> float:
    """The ranking formula above, kept pure (no DB) so it's easy to test and tune."""
    importance = math.log1p(source_count) + VELOCITY_WEIGHT * math.log1p(recent_sources)
    freshness = 0.5 ** (max(age_hours, 0.0) / HALF_LIFE_HOURS)  # clamp: clock skew
    return importance * freshness


def ranked_events(
    session: Session,
    columns: list,
    now: datetime,
    limit: int,
    min_sources: int = 1,
    category: str | None = None,
) -> list[tuple[Row, float]]:
    """Top `limit` recent events as (row, score), best first. Besides `columns`, each row
    has recent_sources, category and source_names.

    Scored in Python, not SQL: ~500 candidates is a few milliseconds, and the formula then
    lives in exactly one place. At much larger scale, a Beat task would store the score in
    a column and the feed would read it with an index.
    """
    since = now - VELOCITY_WINDOW
    candidate_ids = select(Event.id).where(Event.last_article_at >= now - CANDIDATE_WINDOW)
    # Distinct feeds per event with an article in the last 6 h. An article's time is its
    # publish date, but never later than when we fetched it (as in cluster.article_time;
    # least() skips NULLs).
    recent = (
        select(Article.event_id, func.count(Article.source_id.distinct()).label("n"))
        .where(
            # Implied by the next line (published time <= fetched_at), but lets Postgres
            # use the index on fetched_at instead of scanning every article.
            Article.fetched_at >= since,
            func.least(Article.published_at, Article.fetched_at) >= since,
            Article.event_id.is_not(None),
        )
        .group_by(Article.event_id)
        .subquery()
    )
    # Per candidate event: its category and the names of the feeds covering it.
    # An event has no category of its own; it takes the most common category among its
    # articles' feeds (Postgres mode(); 436 of 467 recent events had only one anyway).
    info = (
        select(
            Article.event_id,
            func.mode().within_group(Source.category).label("category"),
            func.array_agg(Source.name.distinct()).label("source_names"),
        )
        .join(Source, Source.id == Article.source_id)
        .where(Article.event_id.in_(candidate_ids))
        .group_by(Article.event_id)
        .subquery()
    )
    query = (
        select(
            *columns,
            func.coalesce(recent.c.n, 0).label("recent_sources"),
            info.c.category,
            info.c.source_names,
        )
        .outerjoin(recent, recent.c.event_id == Event.id)
        .outerjoin(info, info.c.event_id == Event.id)
        .where(Event.id.in_(candidate_ids), Event.source_count >= min_sources)
    )
    if category is not None:
        query = query.where(info.c.category == category)
    scored = [
        (
            row,
            score(
                row.source_count,
                row.recent_sources,
                (now - row.last_article_at).total_seconds() / 3600,
            ),
        )
        for row in session.execute(query).all()
    ]
    # Highest score first; newer id breaks ties so the order is always the same.
    scored.sort(key=lambda item: (item[1], item[0].id), reverse=True)
    return scored[:limit]
