"""Summariser tests: FakeProvider plays the LLM, so every bad answer is reproducible."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.llm import summarise as s
from app.llm.prompt_loader import SUMMARISE, load_prompt
from app.llm.provider import FakeProvider, LLMResponse, ProviderError, ProviderUnavailable
from app.models import EMBEDDING_DIM, Article, Event, Source

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


@pytest.fixture
def event(db_session) -> Event:
    event = Event(title="first headline", centroid=[1.0] * EMBEDDING_DIM, last_article_at=NOW)
    db_session.add(event)
    db_session.flush()
    return event


@pytest.fixture
def source(db_session) -> Source:
    source = Source(name="BBC", feed_url="https://bbc.example/rss")
    db_session.add(source)
    db_session.flush()
    return source


def add_article(db_session, source, event, n, **fields) -> Article:
    fields = {"content": f"Body of article {n}."} | fields  # a test can override the body
    article = Article(
        source_id=source.id,
        url=f"https://x.example/{n}",
        canonical_url=f"https://x.example/{n}",
        title=f"Headline {n}",
        content_hash=f"{n:064d}",
        event_id=event.id,
        published_at=NOW - timedelta(hours=n),
        **fields,
    )
    db_session.add(article)
    db_session.flush()
    return article


def answer(ids, model="fake-model", **overrides) -> LLMResponse:
    body = {
        "title": "Central bank raises rates",
        "summary": "The central bank raised rates by 0.25 points.",
        "key_points": ["First rise in a year", "Inflation above target", "Stocks dipped"],
        "cited_article_ids": ids,
    } | overrides
    return LLMResponse(text=json.dumps(body), model=model, input_tokens=100, output_tokens=50)


def bad(text: str) -> LLMResponse:
    return LLMResponse(text=text, model="fake-model", input_tokens=100, output_tokens=5)


def no_sleep(_seconds):
    pass


# ------------------------------------------------------------------ parsing / validation
def test_parse_accepts_valid_answer_and_drops_repeated_ids():
    summary = s.parse_summary(answer([2, 1, 2]).text, allowed_ids={1, 2})
    assert summary.title == "Central bank raises rates"
    assert summary.cited_article_ids == [1, 2]


def test_parse_ignores_extra_keys():
    assert s.parse_summary(answer([1], confidence=0.9).text, allowed_ids={1})


@pytest.mark.parametrize(
    "text",
    [
        "Sure! Here is the summary: ...",  # not JSON at all
        '```json\n{"title": "x"}\n```',  # markdown fence around JSON
        answer([1], key_points=[]).text,  # empty list
        answer([1], key_points=["a"] * 7).text,  # too many points
        answer([1], title="").text,  # empty title
        answer([]).text,  # cites nothing
        json.dumps({"title": "x", "summary": "y", "key_points": ["z"]}),  # missing field
    ],
)
def test_parse_rejects_bad_shapes(text):
    with pytest.raises(ValidationError):
        s.parse_summary(text, allowed_ids={1})


def test_parse_rejects_ids_not_given_to_the_model():
    with pytest.raises(ValidationError, match=r"ids \[99\] were not given"):
        s.parse_summary(answer([1, 99]).text, allowed_ids={1, 2})


# ---------------------------------------------------------------- what we send the model
def test_user_message_tags_each_original_with_id_and_source(db_session, source, event):
    a1 = add_article(db_session, source, event, 1)
    a2 = add_article(db_session, source, event, 2)
    add_article(db_session, source, event, 3, duplicate_of_id=a1.id)  # wire copy: skipped

    message = s.build_user_message(s.pick_articles(db_session, event))

    assert f'<article id="{a1.id}" source="BBC">' in message
    assert f'<article id="{a2.id}" source="BBC">' in message
    assert "Headline 3" not in message
    assert message.index("Headline 1") < message.index("Headline 2")  # newest first


def test_only_this_events_articles_and_at_most_max(db_session, source, event):
    other = Event(title="other", centroid=[1.0] * EMBEDDING_DIM, last_article_at=NOW)
    db_session.add(other)
    db_session.flush()
    for n in range(1, s.MAX_ARTICLES + 3):
        add_article(db_session, source, event, n)
    add_article(db_session, source, other, 100)

    picked = s.pick_articles(db_session, event)

    assert len(picked) == s.MAX_ARTICLES
    assert all(article.event_id == event.id for article, _ in picked)


def test_long_article_is_cut(db_session, source, event):
    add_article(db_session, source, event, 1, content="x" * 10_000)
    message = s.build_user_message(s.pick_articles(db_session, event))
    assert message.count("x") == s.MAX_CHARS


# ---------------------------------------------------------------------- summarise_event
def test_success_writes_summary_and_provenance(db_session, source, event):
    a1 = add_article(db_session, source, event, 1)
    fake = FakeProvider([answer([a1.id], model="gemini-x-001")])

    summary = s.summarise_event(db_session, event, [fake], sleep=no_sleep)

    assert summary == "ok"
    assert event.title == "Central bank raises rates"
    assert event.summary == "The central bank raised rates by 0.25 points."
    assert event.key_points == ["First rise in a year", "Inflation above target", "Stocks dipped"]
    assert event.cited_article_ids == [a1.id]
    assert event.summary_status == "ok"
    assert event.summary_model == "gemini-x-001"
    assert event.summary_prompt_version == load_prompt(SUMMARISE).version
    system, _user, _timeout = fake.calls[0]
    assert system == load_prompt(SUMMARISE).text


def test_invalid_answer_is_retried_once_with_the_error(db_session, source, event):
    a1 = add_article(db_session, source, event, 1)
    fake = FakeProvider([bad("not json"), answer([a1.id])])

    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "ok"

    assert len(fake.calls) == 2
    retry_user = fake.calls[1][1]
    assert fake.calls[0][1] in retry_user  # same articles again
    assert "Your previous answer was rejected" in retry_user
    assert "Invalid JSON" in retry_user  # the actual Pydantic complaint
    assert event.summary_status == "ok"


def test_invented_citation_triggers_the_retry(db_session, source, event):
    a1 = add_article(db_session, source, event, 1)
    fake = FakeProvider([answer([a1.id, 424242]), answer([a1.id])])

    s.summarise_event(db_session, event, [fake], sleep=no_sleep)

    assert "424242" in fake.calls[1][1]
    assert event.cited_article_ids == [a1.id]


def test_invalid_twice_marks_failed_and_does_not_raise(db_session, source, event):
    add_article(db_session, source, event, 1)
    event.summary = "older good summary"
    fake = FakeProvider([bad("nope"), bad("still nope")])

    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "failed"

    assert len(fake.calls) == 2  # exactly one retry, not a loop
    assert event.summary_status == "failed"
    assert "invalid output twice" in event.summary_error
    assert event.summary == "older good summary"  # a failure never wipes a good summary
    assert event.title == "first headline"


@pytest.mark.parametrize("error", [ProviderError("HTTP 401"), ProviderUnavailable("HTTP 503")])
def test_provider_failure_marks_failed_and_does_not_raise(db_session, source, event, error):
    add_article(db_session, source, event, 1)
    # Unavailable is retried 3 times inside complete_with_retry, so script enough failures.
    fake = FakeProvider([error] * 3)

    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "failed"

    assert event.summary_status == "failed"
    assert type(error).__name__ in event.summary_error


def test_fallback_model_name_is_the_one_stored(db_session, source, event):
    a1 = add_article(db_session, source, event, 1)
    primary = FakeProvider([ProviderUnavailable("503")] * 3)
    fallback = FakeProvider([answer([a1.id], model="groq-y")])

    s.summarise_event(db_session, event, [primary, fallback], sleep=no_sleep)

    assert event.summary_model == "groq-y"


def test_event_without_originals_fails_without_calling_the_llm(db_session, event):
    fake = FakeProvider([])
    assert s.summarise_event(db_session, event, [fake], sleep=no_sleep) == "failed"
    assert fake.calls == []
    assert event.summary_status == "failed"
