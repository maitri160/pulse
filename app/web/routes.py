"""The web page: server-rendered HTML (Jinja2) made interactive with HTMX.

HTMX lets an HTML attribute say "fetch this URL and put the returned HTML here", e.g.
hx-get="/ui/events/7/articles". So the server sends finished HTML fragments, and there
is no JavaScript app, no JSON-to-DOM code and no build step.
Read later: https://htmx.org/docs/#introduction

Routes:
  /                          the full page (top 30 events)
  /ui/feed                   just the list, re-fetched by HTMX every 60 s
  /ui/events/{id}/articles   one event's articles, loaded when you click "Sources"
"""

from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Request
from fastapi import Path as PathParam
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.api.events import MAX_INT, SessionDep, get_event
from app.api.feed import get_cache, get_now, load_feed
from app.feed.cache import Cache

FEED_SIZE = 30

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")


def safe_url(url: str) -> str:
    """Only http(s) links reach an href. Jinja escapes HTML, but it can't know that a
    feed's "link" of javascript:alert(1) runs code when clicked."""
    return url if urlsplit(url).scheme in ("http", "https") else "#"


def ago(when: datetime, now: datetime) -> str:
    """'5 min ago', '3 h ago', '2 d ago'."""
    minutes = max(int((now - when).total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes} min ago"
    if minutes < 24 * 60:
        return f"{minutes // 60} h ago"
    return f"{minutes // (24 * 60)} d ago"


templates.env.filters["safe_url"] = safe_url
templates.env.globals["ago"] = ago

router = APIRouter(include_in_schema=False)  # HTML pages, not part of the JSON API docs
NowDep = Annotated[datetime, Depends(get_now)]
CacheDep = Annotated[Cache, Depends(get_cache)]


@router.get("/", response_class=HTMLResponse)
def home(request: Request, session: SessionDep, now: NowDep, cache: CacheDep):
    feed = load_feed(session, cache, now, FEED_SIZE, 1)
    return templates.TemplateResponse(request, "feed.html", {"items": feed.items, "now": now})


@router.get("/ui/feed", response_class=HTMLResponse)
def feed_fragment(request: Request, session: SessionDep, now: NowDep, cache: CacheDep):
    feed = load_feed(session, cache, now, FEED_SIZE, 1)
    return templates.TemplateResponse(
        request, "_feed_items.html", {"items": feed.items, "now": now}
    )


@router.get("/ui/events/{event_id}/articles", response_class=HTMLResponse)
def articles_fragment(
    request: Request,
    session: SessionDep,
    event_id: Annotated[int, PathParam(ge=1, le=MAX_INT)],
):
    event = get_event(session, event_id)  # reuses the API's query; 404s the same way
    cited = set(event.cited_article_ids or [])
    return templates.TemplateResponse(
        request, "_articles.html", {"articles": event.articles, "cited": cited}
    )
