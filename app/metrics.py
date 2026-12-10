"""Health numbers for the whole pipeline, in the Prometheus text format, read from the DB.

Why from the DB and not in-process counters: Pulse runs in several processes (API, Celery
worker, embedder, beat). A counter inside the worker can't be seen by the API, and is lost
on restart. The DB already records every article, event, source failure and LLM call, so
each scrape just asks it. Each number is a gauge (a current value), computed on request.
The cost: one scrape = a few COUNT queries, fine at this size (~10k articles).

The "seconds since" gauges exist because of a real bug: summaries silently stopped for 4
days (no API key in the worker) and only a log line said so. A dashboard alert on
`pulse_seconds_since{what="summary_ok"} > 3600` would have caught it in an hour.
Read later: https://prometheus.io/docs/instrumenting/exposition_formats/
"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass
class Metric:
    name: str
    help: str
    samples: list[tuple[dict[str, str], float]] = field(default_factory=list)


def _escape(value: str) -> str:
    """Label values are quoted; a feed name with " or \\ must not break the format."""
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render(metrics: list[Metric]) -> str:
    lines = []
    for m in metrics:
        lines += [f"# HELP {m.name} {m.help}", f"# TYPE {m.name} gauge"]
        for labels, value in m.samples:
            label_text = ",".join(f'{k}="{_escape(v)}"' for k, v in labels.items())
            number = "NaN" if math.isnan(value) else repr(float(value))
            lines.append(f"{m.name}{{{label_text}}} {number}" if labels else f"{m.name} {number}")
    return "\n".join(lines) + "\n"


# One round trip for the single-number gauges. FILTER = "count only rows matching this".
COUNTS_SQL = text("""
    SELECT
      (SELECT count(*) FILTER (WHERE duplicate_of_id IS NULL) FROM articles) AS originals,
      (SELECT count(*) FILTER (WHERE duplicate_of_id IS NOT NULL) FROM articles) AS duplicates,
      (SELECT count(*) FROM articles
        WHERE duplicate_of_id IS NULL AND embedding IS NULL) AS wait_embed,
      (SELECT count(*) FROM articles
        WHERE duplicate_of_id IS NULL AND embedding IS NOT NULL AND event_id IS NULL)
        AS wait_cluster,
      (SELECT count(*) FROM articles WHERE fetched_at > :hour_ago) AS fetched_last_hour,
      (SELECT max(fetched_at) FROM articles) AS last_article,
      (SELECT count(*) FILTER (WHERE summary_status = 'ok') FROM events) AS summary_ok,
      (SELECT count(*) FILTER (WHERE summary_status = 'failed') FROM events) AS summary_failed,
      (SELECT count(*) FILTER (WHERE summary_status IS NULL) FROM events) AS summary_none,
      (SELECT count(*) FILTER (WHERE is_active AND consecutive_failures = 0) FROM sources)
        AS sources_healthy,
      (SELECT count(*) FILTER (WHERE is_active AND consecutive_failures > 0) FROM sources)
        AS sources_failing,
      (SELECT count(*) FILTER (WHERE NOT is_active) FROM sources) AS sources_inactive,
      (SELECT max(created_at) FROM llm_calls WHERE error IS NULL AND purpose = 'summarise')
        AS last_summary_ok,
      (SELECT coalesce(sum(input_tokens), 0) FROM llm_calls WHERE created_at > :day_ago)
        AS tokens_in,
      (SELECT coalesce(sum(output_tokens), 0) FROM llm_calls WHERE created_at > :day_ago)
        AS tokens_out,
      (SELECT coalesce(sum(estimated_cost_usd), 0) FROM llm_calls WHERE created_at > :day_ago)
        AS cost
""")

LLM_CALLS_SQL = text("""
    SELECT model, (error IS NULL) AS ok, count(*) AS n
    FROM llm_calls WHERE created_at > :day_ago
    GROUP BY model, ok ORDER BY model, ok
""")


def _age(now: datetime, then: datetime | None) -> float:
    """Seconds since `then`; NaN (Prometheus' "no value") if it never happened."""
    return (now - then).total_seconds() if then else math.nan


def collect(session: Session, now: datetime) -> list[Metric]:
    params = {"hour_ago": now - timedelta(hours=1), "day_ago": now - timedelta(days=1)}
    c = session.execute(COUNTS_SQL, params).one()
    calls = session.execute(LLM_CALLS_SQL, params).all()
    return [
        Metric("pulse_articles", "Stored articles.",
               [({"kind": "original"}, c.originals), ({"kind": "duplicate"}, c.duplicates)]),
        Metric("pulse_articles_waiting", "Original articles not yet through a pipeline stage.",
               [({"stage": "embed"}, c.wait_embed), ({"stage": "cluster"}, c.wait_cluster)]),
        Metric("pulse_articles_fetched_last_hour", "Articles stored in the last hour.",
               [({}, c.fetched_last_hour)]),
        Metric("pulse_events", "Events by summary status.",
               [({"summary": "ok"}, c.summary_ok), ({"summary": "failed"}, c.summary_failed),
                ({"summary": "none"}, c.summary_none)]),
        Metric("pulse_sources", "Feeds by state (failing = last fetch failed, in backoff).",
               [({"state": "healthy"}, c.sources_healthy),
                ({"state": "failing"}, c.sources_failing),
                ({"state": "inactive"}, c.sources_inactive)]),
        Metric("pulse_seconds_since", "Seconds since the pipeline last did this (NaN = never).",
               [({"what": "article_fetched"}, _age(now, c.last_article)),
                ({"what": "summary_ok"}, _age(now, c.last_summary_ok))]),
        Metric("pulse_llm_calls_24h", "LLM calls in the last 24 h, including retries.",
               [({"model": r.model, "outcome": "ok" if r.ok else "error"}, r.n) for r in calls]),
        Metric("pulse_llm_tokens_24h", "LLM tokens in the last 24 h.",
               [({"direction": "in"}, c.tokens_in), ({"direction": "out"}, c.tokens_out)]),
        Metric("pulse_llm_cost_usd_24h", "Estimated LLM cost in the last 24 h at paid prices.",
               [({}, float(c.cost))]),
    ]  # fmt: skip
