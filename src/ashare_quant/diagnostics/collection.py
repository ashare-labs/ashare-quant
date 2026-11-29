"""Serve the latest collector monitor snapshot without entering market data paths."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import Response
from pydantic import BaseModel, Field

from ashare_quant.contracts import DomainError

SCHEMA = "ad-collection-status.v1"

RunState = Literal["running", "complete", "incomplete", "failed", "not_run", "unavailable"]
FeedState = Literal[
    "running", "complete", "incomplete", "failed", "not_run", "unavailable",
    "partial", "lagging", "current", "checked", "calendar_unknown", "unverified",
]


class CollectionRelease(BaseModel):
    id: int
    sha256: str


class CollectionFeed(BaseModel):
    id: str
    label: str
    frequency: str
    official_date: str | None
    expected_date: str | None
    expected_scopes: int | None
    unresolved_scopes: int | None
    status: FeedState
    last_run_at: str | None
    last_run_status: RunState | None


class CollectionJob(BaseModel):
    id: str
    label: str
    state: RunState
    at: str | None
    completed: int | None
    errors: int | None
    incomplete: int | None
    provider_limitations: int | None = None


class CollectionStatus(BaseModel):
    schema_id: Literal["ad-collection-status.v1"] = Field(alias="schema")
    generated_at: str
    fresh_until: str
    stale: bool
    formal_release: CollectionRelease | None
    data: list[CollectionFeed]
    jobs: list[CollectionJob]
    alerts: dict[str, str]


def read_status(path, *, now=None):
    if not path:
        raise DomainError("COLLECTION_STATUS_NOT_CONFIGURED", "尚未配置采集监控。", 503)
    try:
        value = json.loads(Path(path).expanduser().read_bytes())
        if not isinstance(value, dict) or value.get("schema") != SCHEMA:
            raise ValueError("unexpected monitor schema")
        until = datetime.fromisoformat(value["fresh_until"])
        generated = datetime.fromisoformat(value["generated_at"])
        if until.tzinfo is None or generated.tzinfo is None or until < generated:
            raise ValueError("invalid collection report")
        return CollectionStatus.model_validate({
            **value, "stale": (now or datetime.now(timezone.utc)) > until,
        })
    except FileNotFoundError as exc:
        raise DomainError("COLLECTION_STATUS_WAITING", "采集监控还未生成报告。", 503) from exc
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise DomainError("COLLECTION_STATUS_UNAVAILABLE", "采集监控报告不可读。", 503) from exc



def configured_path(configuration=None):
    if path := os.getenv("ASHARE_COLLECTION_STATUS_PATH"):
        return path
    if configuration is not None:
        document, profile = configuration.document, configuration.profile
        base = configuration.data_root
    else:
        from ashare_quant.deployment.configuration import deployment_path

        if not (deployment := deployment_path()):
            return None
        try:
            document = json.loads(deployment.read_bytes())
            root = Path(document["data_root"]).expanduser()
            base = deployment.resolve().parent / root
            profile = os.getenv("ASHARE_PROFILE", "product")
        except (OSError, ValueError, KeyError, TypeError):
            return None
    value = document.get("profiles", {}).get(profile, {}).get("collection_status_path")
    return base / Path(value).expanduser() if isinstance(value, str) and value else None


def mount(app, configuration=None):
    @app.get("/api/v1/collection-status")
    def collection_status(response: Response) -> CollectionStatus:
        response.headers["Cache-Control"] = "no-store"
        return read_status(configured_path(configuration))
