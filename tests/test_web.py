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
    assert "No events in this view in the last 48 hours" in client.get("/").text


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


# ------------------------------------------------------------- categories + load more
@pytest.fixture
def feeds(db_session) -> dict[str, Source]:
    feeds = {
        name: Source(
            name=f"{name.title()} Desk", feed_url=f"https://{name}.example/rss", category=name
        )
        for name in ("world", "tech", "business")
    }
    db_session.add_all(feeds.values())
    db_session.flush()
    return feeds


def event_with_articles(db_session, title, sources, start, **fields) -> Event:
    """An event with one article per source in `sources` (each a Source row)."""
    event = add_event(db_session, title, source_count=len(sources), **fields)
    for n, source in enumerate(sources, start=start):
        add_article(db_session, source, event, n)
    return event


def test_event_category_is_its_most_common_feed_category(client, db_session, feeds):
    w, t = feeds["world"], feeds["tech"]
    extra_tech = Source(name="Gadget Desk", feed_url="https://g.example/rss", category="tech")
    db_session.add(extra_tech)
    db_session.flush()
    event_with_articles(db_session, "Chip export rules", [t, extra_tech, w], start=1)

    [item] = client.get("/feed").json()["items"]

    assert item["category"] == "tech"  # 2 tech feeds vs 1 world
    assert item["source_names"] == ["Gadget Desk", "Tech Desk", "World Desk"]


def test_category_filter_in_api_and_page(client, db_session, feeds):
    event_with_articles(db_session, "Election result", [feeds["world"]], start=1)
    event_with_articles(db_session, "New phone launch", [feeds["tech"]], start=10)

    tech = [e["title"] for e in client.get("/feed?category=tech").json()["items"]]
    assert tech == ["New phone launch"]

    html = client.get("/?category=world").text
    assert "Election result" in html and "New phone launch" not in html
    assert '<a href="/?category=world" aria-current="page">World</a>' in html
    assert 'hx-get="/ui/feed?category=world"' in html  # refresh keeps the filter


def test_unknown_or_unsafe_category_is_rejected(client):
    assert client.get("/feed?category=science").json() == {"items": [], "next_offset": None}
    assert client.get("/feed?category=Tech%20OR%201=1").status_code == 422
    assert client.get("/?category=<b>").status_code == 422


def test_each_category_has_its_own_cache_entry(client, db_session, cache):
    add_event(db_session, "E")
    client.get("/feed")
    client.get("/feed?category=tech")
    assert sorted(cache.data) == [
        "feed:v2:category=all:min_sources=1",
        "feed:v2:category=tech:min_sources=1",
    ]


def test_load_more_pages_through_one_snapshot(client, db_session):
    for n in range(45):
        add_event(
            db_session, f"Story {n:02d}", source_count=2, last_article_at=NOW - timedelta(minutes=n)
        )

    first = client.get("/feed?limit=30").json()
    second = client.get(f"/feed?limit=30&offset={first['next_offset']}").json()

    assert first["next_offset"] == 30 and second["next_offset"] is None
    titles = [e["title"] for e in first["items"] + second["items"]]
    assert titles == [f"Story {n:02d}" for n in range(45)]  # no repeats, none skipped


def test_load_more_button_and_ranks_continue(client, db_session):
    for n in range(35):
        add_event(
            db_session, f"Story {n:02d}", source_count=2, last_article_at=NOW - timedelta(minutes=n)
        )

    page = client.get("/").text
    assert 'hx-get="/ui/feed?offset=30"' in page
    assert page.count('class="event') == 30

    more = client.get("/ui/feed?offset=30").text
    assert more.count('class="event') == 5
    assert '<div class="rank">31</div>' in more  # numbering carries on from page 1
    assert "Load more" not in more  # nothing left
    assert "lead" not in more  # only the very first story is the lead
