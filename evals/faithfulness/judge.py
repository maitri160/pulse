"""LLM-as-judge: is every claim in a summary supported by the articles it cites?

Usage: uv run python -m evals.faithfulness.judge [--judge groq|gemini] [--limit N]

Reads cases.jsonl (see sample_cases.py), asks a judge model to split each summary into
claims and mark each one supported / unsupported / contradicted, then writes:
  - judgments.csv: one row per claim, with empty human_verdict / human_note columns for
    a manual spot-check of the judge itself;
  - the "faithfulness" section of evals/results.md.

The judge is a different vendor from the one that wrote most summaries (Gemini), because
a model grading its own output tends to be lenient. The judge's answer goes through the
same defences as the summariser: JSON checked by Pydantic, one retry with the error,
article text escaped inside tags. Not in the request path: run by hand, costs tokens.
Read later: https://arxiv.org/abs/2306.05685 (Judging LLM-as-a-judge)
"""

import argparse
import csv
import json
from collections.abc import Sequence
from dataclasses import dataclass
from html import escape
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.config import settings
from app.llm.gemini import GeminiProvider
from app.llm.groq import GroqProvider
from app.llm.metering import CallRecord, MeteredProvider
from app.llm.prompt_loader import load_prompt
from app.llm.provider import LLMProvider, ProviderError, complete_with_retry
from app.llm.summarise import build_user_message, describe_errors
from evals.report import write_section

HERE = Path(__file__).parent
CASES = HERE / "cases.jsonl"
JUDGMENTS = HERE / "judgments.csv"
PROMPT = "judge_faithfulness_v1"


class ClaimVerdict(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    claim: str = Field(min_length=1, max_length=500)
    verdict: Literal["supported", "unsupported", "contradicted"]
    article_ids: list[int] = []
    explanation: str = Field(default="", max_length=500)


class Judgment(BaseModel):
    model_config = ConfigDict(extra="ignore")

    claims: list[ClaimVerdict] = Field(min_length=1, max_length=40)


def build_judge_message(case: dict) -> str:
    """The summary (escaped, it's model output we're checking) followed by the cited
    articles, wrapped exactly as the summariser wraps them."""
    points = "\n".join(f"- {escape(p, quote=False)}" for p in case["key_points"])
    summary = (
        f"<summary>\nTitle: {escape(case['title'], quote=False)}\n"
        f"Summary: {escape(case['summary'], quote=False)}\nKey points:\n{points}\n</summary>"
    )
    # build_user_message expects (article, source) with .id/.title/.content; a
    # SimpleNamespace gives a dict those attributes without a DB model.
    articles = [
        (SimpleNamespace(id=a["id"], title=a["title"], content=a["body"], rss_summary=None),
         a["source"])
        for a in case["articles"]
    ]  # fmt: skip
    return f"{summary}\n\n{build_user_message(articles)}"


def judge_case(providers: Sequence[LLMProvider], case: dict, system: str) -> Judgment:
    """Ask the judge; on invalid JSON retry once with the error, then give up (raise)."""
    user = build_judge_message(case)
    # A free tier allows few tokens per minute, so wait longer than the summariser does.
    retry = {"timeout": settings.llm_timeout_seconds, "max_attempts": 6, "max_delay": 60.0}
    response = complete_with_retry(providers, system, user, **retry)
    try:
        return Judgment.model_validate_json(response.text)
    except ValidationError as first_error:
        retry_user = f"{user}\n\nYour previous answer was rejected: {describe_errors(first_error)}"
        response = complete_with_retry(providers, system, retry_user, **retry)
        return Judgment.model_validate_json(response.text)


@dataclass(frozen=True)
class Totals:
    events: int
    failed: int
    claims: int
    supported: int
    unsupported: int
    contradicted: int
    fully_faithful: int  # events where every claim is supported


def totals(results: list[tuple[dict, Judgment | None]]) -> Totals:
    judged = [j for _, j in results if j is not None]
    verdicts = [c.verdict for j in judged for c in j.claims]
    return Totals(
        events=len(results),
        failed=len(results) - len(judged),
        claims=len(verdicts),
        supported=verdicts.count("supported"),
        unsupported=verdicts.count("unsupported"),
        contradicted=verdicts.count("contradicted"),
        fully_faithful=sum(all(c.verdict == "supported" for c in j.claims) for j in judged),
    )


def build_report(
    results: list[tuple[dict, Judgment | None]], judge_model: str, calls: list[CallRecord]
) -> str:
    t = totals(results)
    judged = t.events - t.failed
    cost = sum(c.estimated_cost_usd or 0 for c in calls)
    tokens_in = sum(c.input_tokens for c in calls)
    tokens_out = sum(c.output_tokens for c in calls)
    summary_models = sorted({case["summary_model"] for case, _ in results})
    lines = [
        "## Summary faithfulness (LLM judge)",
        "",
        f"{t.events} random summarised events from the dev DB (summaries by "
        f"{', '.join(summary_models)}), judged by `{judge_model}` with prompt "
        f"`{load_prompt(PROMPT).version}`. The judge splits each summary into claims and checks "
        "each against the cited articles only. Spot-check of the judge: "
        "`evals/faithfulness/judgments.csv`.",
        "",
        "| events judged | claims | supported | unsupported | contradicted "
        "| events fully supported |",
        "|---|---|---|---|---|---|",
        f"| {judged} of {t.events} | {t.claims} | {t.supported / t.claims:.0%} "
        f"| {t.unsupported} | {t.contradicted} | {t.fully_faithful} of {judged} |"
        if t.claims
        else "| 0 | 0 | - | - | - | - |",
        "",
        f"Judge cost: {len(calls)} calls, {tokens_in:,} tokens in / {tokens_out:,} out, "
        f"about ${cost:.3f} at paid prices.",
        "",
        "### Claims not supported",
        "",
    ]  # fmt: skip
    flagged = [
        (case, c)
        for case, j in results
        if j is not None
        for c in j.claims
        if c.verdict != "supported"
    ]
    lines += [
        f"- event {case['event_id']}, **{c.verdict}**: {c.claim} ({c.explanation})"
        for case, c in flagged
    ] or ["- none"]
    return "\n".join(lines)


def write_judgments(results: list[tuple[dict, Judgment | None]], path: Path = JUDGMENTS) -> None:
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            ["event_id", "event_title", "claim", "verdict", "article_ids", "explanation",
             "human_verdict", "human_note"]
        )  # fmt: skip
        for case, j in results:
            if j is None:
                writer.writerow(
                    [case["event_id"], case["title"], "", "JUDGE FAILED", "", "", "", ""]
                )
                continue
            for c in j.claims:
                writer.writerow(
                    [case["event_id"], case["title"], c.claim, c.verdict,
                     " ".join(map(str, c.article_ids)), c.explanation, "", ""]
                )  # fmt: skip


def judge_provider(name: str) -> LLMProvider:
    if name == "groq":
        return GroqProvider(settings.groq_api_key.get_secret_value(), settings.groq_model)
    return GeminiProvider(settings.gemini_api_key.get_secret_value(), settings.gemini_model)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--judge", choices=["groq", "gemini"], default="groq")
    parser.add_argument("--limit", type=int, default=None, help="judge only the first N cases")
    args = parser.parse_args()

    cases = [json.loads(line) for line in CASES.open()][: args.limit]
    calls: list[CallRecord] = []
    provider = MeteredProvider(judge_provider(args.judge), calls.append)
    system = load_prompt(PROMPT).text
    results: list[tuple[dict, Judgment | None]] = []
    for n, case in enumerate(cases, start=1):
        try:
            judgment = judge_case([provider], case, system)
            print(f"[{n}/{len(cases)}] event {case['event_id']}: {len(judgment.claims)} claims")
        except (ProviderError, ValidationError) as e:
            judgment = None  # recorded as a failure; one bad case shouldn't stop the run
            print(f"[{n}/{len(cases)}] event {case['event_id']}: judge failed: {str(e)[:150]}")
        results.append((case, judgment))

    write_judgments(results)
    report = build_report(results, provider.model, calls)
    write_section("faithfulness", report)
    print(report)


if __name__ == "__main__":
    main()
