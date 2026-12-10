"""GET /metrics: pipeline health for Prometheus (or a human with curl). See app/metrics.py."""

from datetime import UTC, datetime

from fastapi import APIRouter
from fastapi.responses import PlainTextResponse

from app.api.events import SessionDep
from app.metrics import collect, render

router = APIRouter(tags=["metrics"])

# The content type Prometheus expects for its text format.
PROMETHEUS_TEXT = "text/plain; version=0.0.4; charset=utf-8"


@router.get("/metrics", response_class=PlainTextResponse)
def metrics(session: SessionDep) -> PlainTextResponse:
    return PlainTextResponse(
        render(collect(session, datetime.now(UTC))), media_type=PROMETHEUS_TEXT
    )
