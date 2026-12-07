"""GET /feed: the ranked front page (see app/feed/ranking.py for the formula).

No cursor pagination here, unlike /events: scores change every minute as stories age, so
"page 2" of a moving ranking would repeat or skip items. A feed shows the top N; /events
is there for browsing everything.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.events import EVENT_COLUMNS, EventOut, SessionDep
from app.feed.cache import FEED_TTL_SECONDS, Cache, cached, redis_cache
from app.feed.ranking import ranked_events
from app.models import Source

router = APIRouter(prefix="/feed", tags=["feed"])


def get_now() -> datetime:
    """The current time. A dependency so tests can freeze the clock."""
    return datetime.now(UTC)


def get_cache() -> Cache:
    """Redis. A dependency so tests can use an in-memory fake."""
    return redis_cache


# The ranking snapshot holds the top 150; "load more" pages through it. Nobody scrolls past
# 150 stories, and scoring all ~500 candidates costs the same whatever the limit.
SNAPSHOT_SIZE = 150


class FeedItem(EventOut):
    score: float
    recent_sources: int  # feeds that published on it in the last 6 h: is it moving now?
    category: str | None  # most common category of its feeds (world, business, tech...)
    source_names: list[str]  # the feeds covering it, A-Z


class Feed(BaseModel):
    items: list[FeedItem]
    # Pass back as ?offset= for the next items; None = no more. An offset, not a cursor:
    # it indexes one cached 60 s snapshot, so pages don't shift while you read. (After the
    # snapshot expires the ranking may have moved; a refresh starts from the top again.)
    next_offset: int | None = None


def build_snapshot(session: Session, now: datetime, category: str | None, min_sources: int) -> Feed:
    ranked = ranked_events(session, EVENT_COLUMNS, now, SNAPSHOT_SIZE, min_sources, category)
    return Feed(
        items=[
            FeedItem(
                **EventOut.model_validate(row).model_dump(),
                score=round(value, 4),
                recent_sources=row.recent_sources,
                category=row.category,
                source_names=sorted(row.source_names or []),
            )
            for row, value in ranked
        ]
    )


def load_feed(
    session: Session,
    cache: Cache,
    now: datetime,
    *,
    category: str | None = None,
    min_sources: int = 1,
    offset: int = 0,
    limit: int = 30,
) -> Feed:
    """One page of the feed, cut from a ranking snapshot that Redis keeps for 60 s.

    Used by both the JSON API and the web page. The key holds every input that changes the
    snapshot ("v2": bumped when the Feed shape changed, so old JSON is never misread).
    """
    key = f"feed:v2:category={category or 'all'}:min_sources={min_sources}"
    text = cached(
        cache,
        key,
        FEED_TTL_SECONDS,
        lambda: build_snapshot(session, now, category, min_sources).model_dump_json(),
    )
    snapshot = Feed.model_validate_json(text)
    end = offset + limit
    return Feed(
        items=snapshot.items[offset:end],
        next_offset=end if end < len(snapshot.items) else None,
    )


def categories(session: Session) -> list[str]:
    """Categories of the active feeds, for the filter tabs."""
    return list(
        session.scalars(
            select(Source.category).where(Source.is_active).distinct().order_by(Source.category)
        )
    )


# Lowercase letters only: it ends up in a Redis key and a URL.
CategoryParam = Annotated[str | None, Query(pattern=r"^[a-z]{1,30}$")]


@router.get("")
def feed(
    session: SessionDep,
    now: Annotated[datetime, Depends(get_now)],
    cache: Annotated[Cache, Depends(get_cache)],
    category: CategoryParam = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0, le=SNAPSHOT_SIZE)] = 0,
    min_sources: Annotated[int, Query(ge=1, le=1000)] = 1,
) -> Feed:
    """Top events right now, best first (cached for up to 60 s). Filter with ?category=,
    get more with ?offset=<next_offset>."""
    return load_feed(
        session,
        cache,
        now,
        category=category,
        min_sources=min_sources,
        offset=offset,
        limit=limit,
    )
