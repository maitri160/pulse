"""Ranking: properties of the formula, then GET /feed against the test DB."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import events as events_api
from app.api import feed as feed_api
from app.feed.ranking import CANDIDATE_WINDOW, HALF_LIFE_HOURS, score
from app.main import app
from app.models import EMBEDDING_DIM, Article, Event, Source
from tests.fakes import FakeCache

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


# ------------------------------------------------------------------------ the formula
def test_more_sources_rank_higher():
    assert score(5, 0, 1) > score(2, 0, 1)


def test_newer_ranks_higher_and_halves_every_half_life():
    assert score(3, 0, 1) > score(3, 0, 5)
    assert score(3, 0, HALF_LIFE_HOURS) == pytest.approx(score(3, 0, 0) / 2)


def test_velocity_breaks_a_tie_between_equal_coverage():
    assert score(3, 10, 2) > score(3, 0, 2)


def test_velocity_is_a_boost_not_the_main_signal():
    # A story only 1 feed covers, even breaking now, shouldn't beat 6 newsrooms.
    assert score(6, 0, 1) > score(1, 1, 1)
    # Velocity can at most add half the sources term, since recent feeds <= all feeds.
    assert score(4, 4, 0) <= 1.5 * score(4, 0, 0)


def test_diminishing_returns_so_a_fresh_story_can_overtake_a_giant_old_one():
    # 20 sources a day ago vs 4 sources this hour.
    assert score(4, 2, 1) > score(20, 0, 24)


def test_future_dates_are_treated_as_now():
    assert score(3, 0, -5) == score(3, 0, 0)


# ------------------------------------------------------------------------ GET /feed
@pytest.fixture
def client(db_session):
    app.dependency_overrides[events_api.get_session] = lambda: db_session
    app.dependency_overrides[feed_api.get_now] = lambda: NOW
    app.dependency_overrides[feed_api.get_cache] = FakeCache  # fresh, empty cache per request
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def feeds(db_session) -> list[Source]:
    feeds = [Source(name=f"feed{n}", feed_url=f"https://f{n}.example/rss") for n in range(5)]
    db_session.add_all(feeds)
    db_session.flush()
    return feeds


def add_event(db_session, title, sources, hours_ago, **fields) -> Event:
    event = Event(
        title=title,
        centroid=[1.0] * EMBEDDING_DIM,
        source_count=sources,
        article_count=sources,
        last_article_at=NOW - timedelta(hours=hours_ago),
        **fields,
    )
    db_session.add(event)
    db_session.flush()
    return event


def add_articles(db_session, sources, event, hours_ago, start) -> None:
    """One article per given source, all at the same time."""
    when = NOW - timedelta(hours=hours_ago)
    for n, source in enumerate(sources, start=start):
        db_session.add(
            Article(
                source_id=source.id,
                url=f"https://x.example/{n}",
                canonical_url=f"https://x.example/{n}",
                title=f"a{n}",
                content_hash=f"{n:064d}",
                event_id=event.id,
                published_at=when,
                fetched_at=when,
            )
        )
    db_session.flush()


def titles(response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["title"] for item in response.json()["items"]]


def test_feed_orders_by_score(client, db_session):
    add_event(db_session, "small fresh", sources=2, hours_ago=1)
    add_event(db_session, "big fresh", sources=8, hours_ago=1)
    add_event(db_session, "big but old", sources=8, hours_ago=30)
    assert titles(client.get("/feed")) == ["big fresh", "small fresh", "big but old"]


def test_velocity_counts_feeds_active_in_the_last_six_hours(client, db_session, feeds):
    quiet = add_event(db_session, "quiet", sources=5, hours_ago=1)
    busy = add_event(db_session, "busy", sources=5, hours_ago=1)
    add_articles(db_session, feeds, quiet, hours_ago=10, start=1)  # too old to count
    add_articles(db_session, feeds[:3], busy, hours_ago=2, start=100)  # 3 feeds, recent
    add_articles(db_session, feeds[:3], busy, hours_ago=1, start=200)  # same 3 again

    items = {item["title"]: item for item in client.get("/feed").json()["items"]}

    assert items["busy"]["recent_sources"] == 3  # distinct feeds, not 6 articles
    assert items["quiet"]["recent_sources"] == 0
    assert items["busy"]["score"] > items["quiet"]["score"]


def test_untrusted_future_publish_date_counts_from_fetch_time(client, db_session, feeds):
    event = add_event(db_session, "e", sources=2, hours_ago=1)
    add_articles(db_session, feeds[:1], event, hours_ago=20, start=1)
    # Fetched 20 h ago but claims to be published "now": velocity must not count it.
    db_session.query(Article).update({Article.published_at: NOW})
    assert client.get("/feed").json()["items"][0]["recent_sources"] == 0


def test_events_older_than_the_window_are_left_out(client, db_session):
    add_event(db_session, "in", sources=2, hours_ago=1)
    hours = CANDIDATE_WINDOW.total_seconds() / 3600 + 1
    add_event(db_session, "out", sources=50, hours_ago=hours)
    assert titles(client.get("/feed")) == ["in"]


def test_limit_and_min_sources(client, db_session):
    for n in range(1, 6):
        add_event(db_session, f"e{n}", sources=n, hours_ago=1)
    assert titles(client.get("/feed?limit=2")) == ["e5", "e4"]
    assert titles(client.get("/feed?min_sources=4")) == ["e5", "e4"]
    assert client.get("/feed?limit=0").status_code == 422


def test_feed_item_has_summary_fields_and_no_internals(client, db_session):
    add_event(db_session, "e", sources=2, hours_ago=0, summary="S.", key_points=["k"])
    item = client.get("/feed").json()["items"][0]
    assert item["summary"] == "S." and item["key_points"] == ["k"]
    assert {"score", "recent_sources"} <= item.keys()
    assert "centroid" not in item and "summary_error" not in item


def test_empty_feed(client):
    assert client.get("/feed").json() == {"items": [], "next_offset": None}
