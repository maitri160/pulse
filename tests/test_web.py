"""M16: the Redis feed cache and the HTMX web page."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import events as events_api
from app.api import feed as feed_api
from app.feed.cache import FEED_TTL_SECONDS, cached
from app.main import app
from app.models import EMBEDDING_DIM, Article, Event, Source
from app.web.routes import ago, safe_url
from tests.fakes import FakeCache

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------------- cache-aside
def test_miss_computes_and_stores_with_ttl():
    cache = FakeCache()
    assert cached(cache, "k", 60, lambda: "fresh") == "fresh"
    assert cache.data["k"] == b"fresh" and cache.ttls["k"] == 60


def test_hit_skips_compute():
    cache = FakeCache()
    cache.data["k"] = b"stored"
    assert cached(cache, "k", 60, lambda: pytest.fail("should not compute")) == "stored"


def test_redis_down_still_returns_the_value():
    assert cached(FakeCache(fail=True), "k", 60, lambda: "fresh") == "fresh"


# ------------------------------------------------------------------------------ helpers
@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://bbc.example/a", "https://bbc.example/a"),
        ("http://x.example/b", "http://x.example/b"),
        ("javascript:alert(1)", "#"),
        ("JavaScript:alert(1)", "#"),  # urlsplit lowercases the scheme
        ("data:text/html,<script>", "#"),
        ("/relative", "#"),
    ],
)
def test_safe_url_allows_only_http(url, expected):
    assert safe_url(url) == expected


@pytest.mark.parametrize(
    "delta, text",
    [
        (timedelta(minutes=5), "5 min ago"),
        (timedelta(hours=3, minutes=59), "3 h ago"),
        (timedelta(days=2, hours=1), "2 d ago"),
        (timedelta(minutes=-5), "0 min ago"),  # future date: no "-5 min"
    ],
)
def test_ago(delta, text):
    assert ago(NOW - delta, NOW) == text


# --------------------------------------------------------------------------- the page
@pytest.fixture
def cache():
    return FakeCache()


@pytest.fixture
def client(db_session, cache):
    app.dependency_overrides[events_api.get_session] = lambda: db_session
    app.dependency_overrides[feed_api.get_now] = lambda: NOW
    app.dependency_overrides[feed_api.get_cache] = lambda: cache  # shared across requests
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def source(db_session) -> Source:
    source = Source(name="BBC", feed_url="https://bbc.example/rss")
    db_session.add(source)
    db_session.flush()
    return source


def add_event(db_session, title, **fields) -> Event:
    fields = {"source_count": 3, "article_count": 4, "last_article_at": NOW} | fields
    event = Event(title=title, centroid=[1.0] * EMBEDDING_DIM, **fields)
    db_session.add(event)
    db_session.flush()
    return event


def add_article(db_session, source, event, n, url=None, **fields) -> Article:
    url = url or f"https://x.example/{n}"
    article = Article(
        source_id=source.id,
        url=url,
        canonical_url=f"https://x.example/{n}",
        title=f"Report {n}",
        content_hash=f"{n:064d}",
        event_id=event.id,
        published_at=NOW,
        fetched_at=NOW,
        **fields,
    )
    db_session.add(article)
    db_session.flush()
    return article


def test_home_shows_ranked_events_with_summaries(client, db_session):
    add_event(
        db_session,
        "Central bank raises rates",
        summary="Rates rose by 0.25 points.",
        key_points=["First rise in a year"],
    )
    add_event(db_session, "Small story", source_count=2, article_count=2)

    html = client.get("/").text

    assert html.index("Central bank raises rates") < html.index("Small story")
    assert "Rates rose by 0.25 points." in html
    assert "<li>First rise in a year</li>" in html
    assert "Summary on its way" in html  # the unsummarised 2-source event
    assert 'hx-get="/ui/events/' in html
    assert "htmx.org@2.0.4" in html


def test_headlines_from_feeds_are_escaped_not_run(client, db_session):
    add_event(db_session, "<script>alert('x')</script> Breaking")
    html = client.get("/").text
    assert "<script>alert(" not in html
    assert "&lt;script&gt;alert(" in html


def test_feed_fragment_is_just_the_list(client, db_session):
    add_event(db_session, "Only event")
    html = client.get("/ui/feed").text
    assert "Only event" in html
    assert "<html" not in html  # a fragment for HTMX to swap in, not a whole page


def test_empty_feed_message(client):
    assert "No events in the last 48 hours" in client.get("/").text


def test_articles_fragment_marks_cited_and_blocks_bad_links(client, db_session, source):
    event = add_event(db_session, "E")
    good = add_article(db_session, source, event, 1)
    add_article(db_session, source, event, 2, url="javascript:alert(1)")
    event.cited_article_ids = [good.id]
    db_session.flush()

    html = client.get(f"/ui/events/{event.id}/articles").text

    assert 'href="https://x.example/1"' in html
    assert "javascript:" not in html
    assert html.count("cited in summary") == 1
    assert 'rel="noopener noreferrer"' in html
    assert client.get("/ui/events/999999/articles").status_code == 404


def test_page_and_api_share_one_cached_feed(client, db_session, cache):
    add_event(db_session, "First")
    assert "First" in client.get("/").text
    [key] = cache.data
    assert cache.ttls[key] == FEED_TTL_SECONDS

    # A new event within the minute isn't shown yet: the page reads the cached copy.
    add_event(db_session, "Arrived later", source_count=9)
    assert "Arrived later" not in client.get("/").text
    # The JSON API with the same parameters uses the same key, so it agrees with the page.
    titles = [e["title"] for e in client.get("/feed?limit=30").json()["items"]]
    assert titles == ["First"]

    cache.data.clear()  # what the 60 s expiry does
    assert "Arrived later" in client.get("/").text


def test_page_works_with_redis_down(db_session):
    app.dependency_overrides[events_api.get_session] = lambda: db_session
    app.dependency_overrides[feed_api.get_now] = lambda: NOW
    app.dependency_overrides[feed_api.get_cache] = lambda: FakeCache(fail=True)
    try:
        add_event(db_session, "Still here")
        response = TestClient(app).get("/")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200 and "Still here" in response.text
