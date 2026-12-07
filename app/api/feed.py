"""GET /feed: the ranked front page (see app/feed/ranking.py for the formula).

No cursor pagination here, unlike /events: scores change every minute as stories age, so
"page 2" of a moving ranking would repeat or skip items. A feed shows the top N; /events
is there for browsing everything.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from app.api.events import EVENT_COLUMNS, EventOut, SessionDep
from app.feed.ranking import ranked_events

router = APIRouter(prefix="/feed", tags=["feed"])


def get_now() -> datetime:
    """The current time. A dependency so tests can freeze the clock."""
    return datetime.now(UTC)


class FeedItem(EventOut):
    score: float
    recent_sources: int  # feeds that published on it in the last 6 h: is it moving now?


class Feed(BaseModel):
    items: list[FeedItem]


@router.get("")
def feed(
    session: SessionDep,
    now: Annotated[datetime, Depends(get_now)],
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    min_sources: Annotated[int, Query(ge=1, le=1000)] = 1,
) -> Feed:
    """The top `limit` events right now, best first."""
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
