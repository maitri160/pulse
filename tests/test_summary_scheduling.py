"""M14: cost logging, the input-hash cache, the "meaningful change" rule and the task."""

import json
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text

from app.db import engine
from app.llm import summarise as s
from app.llm.metering import CallRecord, MeteredProvider, estimate_cost
from app.llm.provider import FakeProvider, LLMResponse, ProviderUnavailable
from app.models import EMBEDDING_DIM, Article, Event, LLMCall, Source
from app.worker import tasks

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def no_sleep(_seconds):
    pass


def answer(ids, model="gemini-3.5-flash-lite") -> LLMResponse:
    body = {"title": "T", "summary": "S.", "key_points": ["k"], "cited_article_ids": list(ids)}
    return LLMResponse(json.dumps(body), model, input_tokens=1000, output_tokens=200)


@pytest.fixture
def source(db_session) -> Source:
    source = Source(name="BBC", feed_url="https://bbc.example/rss")
    db_session.add(source)
    db_session.flush()
    return source


def add_event(db_session, **fields) -> Event:
    fields = {"source_count": 2, "article_count": 2, "last_article_at": NOW} | fields
    event = Event(title="headline", centroid=[1.0] * EMBEDDING_DIM, **fields)
    db_session.add(event)
    db_session.flush()
    return event


def add_article(db_session, source, event, n, **fields) -> Article:
    article = Article(
        source_id=source.id,
        url=f"https://x.example/{n}",
        canonical_url=f"https://x.example/{n}",
        title=f"Headline {n}",
        content=f"Body {n}.",
        content_hash=f"{n:064d}",
        event_id=event.id,
        published_at=NOW,
        **fields,
    )
    db_session.add(article)
    db_session.flush()
    return article


# ------------------------------------------------------------------------------ metering
def test_cost_uses_price_table_and_versioned_names():
    # 1000 in * $0.30/M + 200 out * $2.50/M = $0.0003 + $0.0005
    assert estimate_cost("gemini-3.5-flash-lite", 1000, 200) == pytest.approx(0.0008)
    assert estimate_cost("gemini-3.5-flash-lite-001", 1000, 200) == pytest.approx(0.0008)
    assert estimate_cost("some-new-model", 1000, 200) is None  # unknown: no guess


def test_metered_provider_records_success_and_failure():
    records: list[CallRecord] = []
    ticks = iter([10.0, 10.25, 20.0, 20.5])  # fake clock: 250 ms, then 500 ms
    inner = FakeProvider([answer([1]), ProviderUnavailable("HTTP 503")])
    metered = MeteredProvider(inner, records.append, clock=lambda: next(ticks))

    assert metered.complete("s", "u", 5.0).text  # the answer passes through unchanged
    with pytest.raises(ProviderUnavailable):  # and errors are re-raised unchanged
        metered.complete("s", "u", 5.0)

    ok, failed = records
    assert (ok.model, ok.input_tokens, ok.output_tokens, ok.latency_ms) == (
        "gemini-3.5-flash-lite",
        1000,
        200,
        250,
    )
    assert ok.estimated_cost_usd == pytest.approx(0.0008) and ok.error is None
    assert failed.latency_ms == 500 and failed.input_tokens == 0
    assert failed.error == "ProviderUnavailable: HTTP 503"


def test_every_attempt_is_logged_to_llm_calls(db_session, source):
    event = add_event(db_session)
    a1 = add_article(db_session, source, event, 1)
    fake = FakeProvider([ProviderUnavailable("HTTP 503"), answer([a1.id])])

    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "ok"
    db_session.flush()

    calls = db_session.scalars(select(LLMCall).order_by(LLMCall.id)).all()
    assert [c.error for c in calls] == ["ProviderUnavailable: HTTP 503", None]
    assert all(c.event_id == event.id and c.purpose == "summarise" for c in calls)
    assert calls[1].input_tokens == 1000 and float(calls[1].estimated_cost_usd) == 0.0008
    assert calls[1].prompt_version == event.summary_prompt_version


# --------------------------------------------------------------------------------- cache
def test_same_inputs_skip_the_llm_call(db_session, source):
    event = add_event(db_session)
    a1 = add_article(db_session, source, event, 1)
    fake = FakeProvider([answer([a1.id])])
    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "ok"

    # Only a wire copy arrives: the originals we'd send are unchanged.
    add_article(db_session, source, event, 2, duplicate_of_id=a1.id)
    event.article_count = 3
    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "cached"
    assert len(fake.calls) == 1  # no second call
    assert event.summarised_article_count == 3  # so it isn't "due" again for this


def test_new_original_or_new_model_misses_the_cache(db_session, source):
    event = add_event(db_session)
    a1 = add_article(db_session, source, event, 1)
    s.summarise_event(db_session, event, [FakeProvider([answer([a1.id])])], sleep=no_sleep)

    a2 = add_article(db_session, source, event, 2)
    fake = FakeProvider([answer([a1.id, a2.id])])
    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "ok"

    class OtherModel(FakeProvider):
        model = "another-model"

    other = OtherModel([answer([a1.id])])
    assert s.summarise_event(db_session, event, [other], sleep=no_sleep) == "ok"
    assert len(other.calls) == 1


def test_hash_ignores_id_order_but_not_prompt_version():
    assert s.input_hash("v1", ["m"], [2, 1]) == s.input_hash("v1", ["m"], [1, 2])
    assert s.input_hash("v1", ["m"], [1, 2]) != s.input_hash("v2", ["m"], [1, 2])


# ------------------------------------------------------------------ meaningful-change rule
SUMMARISED = {
    "summary_status": "ok",
    "summarised_source_count": 2,
    "summarised_article_count": 4,
    "article_count": 4,
    "summary_attempted_at": NOW - timedelta(hours=1),
}


@pytest.mark.parametrize(
    "fields, due",
    [
        ({}, True),  # never summarised, 2 sources, active
        ({"source_count": 1, "article_count": 1}, False),  # one outlet only
        ({"last_article_at": NOW - timedelta(days=3)}, False),  # gone quiet
        ({"summary_attempted_at": NOW - timedelta(minutes=10)}, False),  # tried recently
        (SUMMARISED, False),  # nothing changed since the summary
        (SUMMARISED | {"source_count": 3}, True),  # a new outlet joined
        (SUMMARISED | {"article_count": 6}, True),  # 4 -> 6 articles: +50%
        (SUMMARISED | {"article_count": 5}, False),  # 4 -> 5: +25%, not enough
        (SUMMARISED | {"summary_status": "failed"}, True),  # retry a failure after the gap
    ],
)
def test_due_events_rule(db_session, fields, due):
    event = add_event(db_session, **fields)
    assert (event in s.due_events(db_session, NOW)) is due


def test_due_events_biggest_first_and_limited(db_session):
    small = add_event(db_session, source_count=2)
    big = add_event(db_session, source_count=9)
    add_event(db_session, source_count=5)
    assert s.due_events(db_session, NOW, limit=2)[0] == big
    assert small not in s.due_events(db_session, NOW, limit=2)


def test_summarise_due_counts_outcomes(db_session, source):
    event = add_event(db_session)
    a1 = add_article(db_session, source, event, 1)
    add_event(db_session)  # due, but no originals: fails without an LLM call
    fake = FakeProvider([answer([a1.id])])

    outcomes = s.summarise_due(db_session, [fake], now=NOW, sleep=no_sleep)

    assert outcomes == Counter({"ok": 1, "failed": 1})
    assert s.due_events(db_session, NOW + timedelta(minutes=1)) == []  # both just tried


# ---------------------------------------------------------------------- run_once + task
def test_run_once_skips_while_another_run_holds_the_lock():
    fake = FakeProvider([])
    with engine.connect() as other_run:
        other_run.execute(text("SELECT pg_advisory_lock(:id)"), {"id": s.SUMMARISE_LOCK_ID})
        try:
            assert s.run_once([fake]) is None
        finally:
            other_run.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": s.SUMMARISE_LOCK_ID})
    assert fake.calls == []
    assert s.run_once([fake]) == Counter()  # lock free again, and released after the run


def test_task_without_api_keys_does_nothing(monkeypatch):
    monkeypatch.setattr(tasks, "default_providers", lambda: [])
    monkeypatch.setattr(tasks, "run_once", lambda providers: pytest.fail("should not run"))
    assert tasks.summarise_due_events() == {}


def test_task_reports_outcomes(monkeypatch):
    monkeypatch.setattr(tasks, "default_providers", lambda: [FakeProvider([])])
    monkeypatch.setattr(tasks, "run_once", lambda providers: Counter({"ok": 2, "cached": 1}))
    assert tasks.summarise_due_events() == {"ok": 2, "cached": 1}
