"""GET /feed: the ranked front page (see app/feed/ranking.py for the formula).

No cursor pagination here, unlike /events: scores change every minute as stories age, so
"page 2" of a moving ranking would repeat or skip items. A feed shows the top N; /events
is there for browsing everything.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.events import EVENT_COLUMNS, EventOut, SessionDep
from app.feed.cache import FEED_TTL_SECONDS, Cache, cached, redis_cache
from app.feed.ranking import ranked_events

router = APIRouter(prefix="/feed", tags=["feed"])


def get_now() -> datetime:
    """The current time. A dependency so tests can freeze the clock."""
    return datetime.now(UTC)


def get_cache() -> Cache:
    """Redis. A dependency so tests can use an in-memory fake."""
    return redis_cache


class FeedItem(EventOut):
    score: float
    recent_sources: int  # feeds that published on it in the last 6 h: is it moving now?


class Feed(BaseModel):
    items: list[FeedItem]


def build_feed(session: Session, now: datetime, limit: int, min_sources: int) -> Feed:
    ranked = ranked_events(session, EVENT_COLUMNS, now, limit, min_sources)
    return Feed(
        items=[
            FeedItem(
                **EventOut.model_validate(row).model_dump(),
                score=round(value, 4),
                recent_sources=recent,
            )
            for row, recent, value in ranked
        ]
    )


def load_feed(session: Session, cache: Cache, now: datetime, limit: int, min_sources: int) -> Feed:
    """The feed, from Redis if a copy younger than 60 s exists. Used by the API and the UI.

    The key holds every input that changes the answer. "v1" is bumped if the shape of
    Feed changes, so old cached JSON is never read with the new model.
    """
    key = f"feed:v1:limit={limit}:min_sources={min_sources}"
    text = cached(
        cache,
        key,
        FEED_TTL_SECONDS,
        lambda: build_feed(session, now, limit, min_sources).model_dump_json(),
    )
    return Feed.model_validate_json(text)


@router.get("")
def feed(
    session: SessionDep,
    now: Annotated[datetime, Depends(get_now)],
    cache: Annotated[Cache, Depends(get_cache)],
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    min_sources: Annotated[int, Query(ge=1, le=1000)] = 1,
) -> Feed:
    """The top `limit` events right now, best first (cached for up to 60 s)."""
    return load_feed(session, cache, now, limit, min_sources)
