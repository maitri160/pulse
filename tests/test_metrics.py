import math
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.api import events as api
from app.main import app
from app.metrics import Metric, collect, render
from app.models import EMBEDDING_DIM, Article, Event, LLMCall, Source

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def values(metrics: list[Metric]) -> dict[tuple, float]:
    """{(name, label values...): value}, for easy asserts."""
    return {(m.name, *labels.values()): v for m in metrics for labels, v in m.samples}


def test_render_prometheus_text_format():
    text = render([
        Metric("pulse_x", "An example.", [({"feed": 'say "hi"\\'}, 2), ({}, math.nan)]),
    ])  # fmt: skip
    assert text == (
        "# HELP pulse_x An example.\n# TYPE pulse_x gauge\n"
        'pulse_x{feed="say \\"hi\\"\\\\"} 2.0\npulse_x NaN\n'
    )


def test_empty_db_gives_zeros_and_nan_ages(db_session):
    v = values(collect(db_session, NOW))
    assert v[("pulse_articles", "original")] == 0
    assert math.isnan(v[("pulse_seconds_since", "summary_ok")])
    assert v[("pulse_llm_cost_usd_24h",)] == 0


def test_counts_pipeline_state(db_session):
    ok = Source(name="BBC", feed_url="https://a/rss", consecutive_failures=0)
    bad = Source(name="X", feed_url="https://b/rss", consecutive_failures=3)
    db_session.add_all([ok, bad])
    db_session.flush()
    event = Event(title="e", centroid=[1.0] * EMBEDDING_DIM, last_article_at=NOW,
                  summary_status="ok")  # fmt: skip
    db_session.add(event)
    db_session.flush()

    def article(n, **fields):
        return Article(source_id=ok.id, url=f"https://a/{n}", canonical_url=f"https://a/{n}",
                       title="t", content_hash=f"h{n}", fetched_at=NOW - timedelta(minutes=5),
                       **fields)  # fmt: skip

    clustered = article(1, embedding=[1.0] * EMBEDDING_DIM, event_id=event.id)
    db_session.add(clustered)
    db_session.flush()
    db_session.add_all([
        article(2),  # waiting for an embedding
        article(3, embedding=[1.0] * EMBEDDING_DIM),  # embedded, not clustered yet
        article(4, duplicate_of_id=clustered.id),
    ])  # fmt: skip
    db_session.add_all([
        LLMCall(purpose="summarise", model="m", latency_ms=900, input_tokens=100,
                output_tokens=20, estimated_cost_usd=0.01, created_at=NOW - timedelta(hours=2)),
        LLMCall(purpose="summarise", model="m", latency_ms=50, error="RateLimitError",
                created_at=NOW - timedelta(hours=1)),
        LLMCall(purpose="summarise", model="m", latency_ms=50, created_at=NOW - timedelta(days=3)),
    ])  # fmt: skip
    db_session.flush()

    v = values(collect(db_session, NOW))
    assert (v[("pulse_articles", "original")], v[("pulse_articles", "duplicate")]) == (3, 1)
    assert v[("pulse_articles_waiting", "embed")] == 1
    assert v[("pulse_articles_waiting", "cluster")] == 1
    assert v[("pulse_articles_fetched_last_hour",)] == 4
    assert v[("pulse_events", "ok")] == 1
    assert (v[("pulse_sources", "healthy")], v[("pulse_sources", "failing")]) == (1, 1)
    assert v[("pulse_seconds_since", "article_fetched")] == 300
    # the newest SUCCESSFUL summarise call, 2 h ago; the newer one failed
    assert v[("pulse_seconds_since", "summary_ok")] == 7200
    # the 3-day-old call is outside the 24 h window
    assert (v[("pulse_llm_calls_24h", "m", "ok")], v[("pulse_llm_calls_24h", "m", "error")]) == (
        1,
        1,
    )
    assert v[("pulse_llm_tokens_24h", "in")] == 100
    assert v[("pulse_llm_cost_usd_24h",)] == pytest.approx(0.01)


def test_endpoint_serves_prometheus_text(db_session):
    app.dependency_overrides[api.get_session] = lambda: db_session
    try:
        response = TestClient(app).get("/metrics")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "# TYPE pulse_articles gauge" in response.text
