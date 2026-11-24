"""Contracts for independent Python research jobs and structured output blocks."""

import math
from typing import Annotated, Literal

from pydantic import Field, JsonValue, model_validator

from ashare_quant.contracts import Contract
from ashare_quant.core.types import JSONObject, Sha
from ashare_quant.strategies.identity import StrategyID
from ashare_quant.tasks.contracts import JobID, JobView
from ashare_quant.tasks.minute.contracts import PythonProject, TaskProgress


def _is_flat_scalar(value: object) -> bool:
    if value is None or isinstance(value, (str, bool, int)):
        return True
    if isinstance(value, float):
        return math.isfinite(value)
    return False


def validate_flat_parameters(parameters: dict[str, JsonValue]) -> dict[str, JsonValue]:
    if not isinstance(parameters, dict):
        raise ValueError("parameters must be a flat key-value object")
    if len(parameters) > 64:
        raise ValueError("parameters supports at most 64 keys")
    for key, value in parameters.items():
        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 64 or key.strip() != key:
            raise ValueError("Parameter keys must be non-empty trimmed strings up to 64 chars")
        if _is_flat_scalar(value):
            continue
        if isinstance(value, list) and len(value) <= 200 and all(
            v is not None and _is_flat_scalar(v) for v in value
        ):
            continue
        raise ValueError(
            f"Parameter {key!r} must be a flat scalar (string, finite number, boolean, null) "
            "or a flat list of scalars"
        )
    return parameters


class ResearchCreate(Contract):
    environment_id: str = Field(default="0" * 64, min_length=1)
    name: str = Field(default="研究运行", min_length=1, max_length=120)
    idempotency_key: str = Field(min_length=1, max_length=96, pattern=r"^[A-Za-z0-9_-]+$")
    source: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    project: PythonProject | None = Field(default=None, exclude_if=lambda value: value is None)
    strategy_id: StrategyID | None = Field(default=None, exclude_if=lambda value: value is None)
    parameters: dict[str, JsonValue] = Field(default_factory=dict)
    reuse_release_from_job_id: JobID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    trusted_local_code: Literal[True] = True

    @model_validator(mode="after")
    def bounds(self):
        if (self.source is None) == (self.project is None):
            raise ValueError("Supply exactly one of source or project")
        if self.project is not None and self.strategy_id is not None and self.strategy_id != self.project.project_id:
            raise ValueError("strategy_id must match project.project_id")
        if self.project is None and self.strategy_id and self.strategy_id.startswith("aqproj-"):
            raise ValueError("Project identities require a complete project snapshot")
        validate_flat_parameters(self.parameters)
        return self


class ResearchReleaseReceipt(Contract):
    release_id: int | str
    manifest_sha256: Sha


class ResearchScope(Contract):
    mode: Literal["single_pass_script"] = "single_pass_script"


class ResearchManifest(Contract):
    schema_version: Literal["python-research-job.v1"] = "python-research-job.v1"
    job_id: JobID
    request: ResearchCreate
    source_sha256: Sha
    service_identity: JSONObject
    execution_scope: ResearchScope = ResearchScope()
    release: JSONObject
    reused_release_from_job_id: JobID | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    session: JSONObject
    session_sha256: Sha
    session_file_sha256: Sha
    files: dict[str, Sha]


class ResearchTextBlock(Contract):
    kind: Literal["text"] = "text"
    title: str | None = None
    content: str = Field(min_length=1, max_length=100_000)


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]


class ResearchMetricItem(Contract):
    name: str = Field(min_length=1, max_length=120)
    value: str | int | FiniteFloat
    unit: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=1000)


class ResearchMetricsBlock(Contract):
    kind: Literal["metrics"] = "metrics"
    title: str | None = Field(default=None, max_length=160)
    items: tuple[ResearchMetricItem, ...] = Field(min_length=1, max_length=64)


class ResearchTableColumn(Contract):
    key: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=160)
    dtype: Literal["number", "string", "boolean", "date"] = "string"


class ResearchTableBlock(Contract):
    kind: Literal["table"] = "table"
    title: str | None = Field(default=None, max_length=160)
    note: str | None = Field(default=None, max_length=2000)
    columns: tuple[ResearchTableColumn, ...]
    rows: tuple[dict[str, str | int | float | bool | None], ...]
    row_count: int = Field(ge=0)


class ResearchChartSeries(Contract):
    name: str = Field(min_length=1, max_length=120)
    values: tuple[float | int | None, ...]


class ResearchChartBlock(Contract):
    kind: Literal["chart"] = "chart"
    chart_type: Literal["line", "bar"]
    title: str | None = Field(default=None, max_length=160)
    note: str | None = Field(default=None, max_length=2000)
    x_label: str | None = Field(default=None, max_length=80)
    y_label: str | None = Field(default=None, max_length=80)
    y_unit: str | None = Field(default=None, max_length=32)
    categories: tuple[str, ...]
    series: tuple[ResearchChartSeries, ...] = Field(min_length=1, max_length=24)


class ResearchFigureBlock(Contract):
    kind: Literal["figure"] = "figure"
    title: str | None = Field(default=None, max_length=160)
    note: str | None = Field(default=None, max_length=2000)
    media_type: Literal["image/png", "image/svg+xml"]
    data_base64: str = Field(min_length=1)
    byte_length: int = Field(ge=1)


ResearchBlock = Annotated[
    ResearchTextBlock
    | ResearchMetricsBlock
    | ResearchTableBlock
    | ResearchChartBlock
    | ResearchFigureBlock,
    Field(discriminator="kind"),
]


class ResearchLogEntry(Contract):
    sequence: int = Field(ge=1)
    at: str
    stream: Literal["stdout", "stderr", "log"]
    level: str = "info"
    message: str


class ResearchJobView(JobView):
    contract_version: Literal["python-research-jobs.v1"] = "python-research-jobs.v1"
    request: ResearchCreate
    release: ResearchReleaseReceipt
    reused_release_from_job_id: JobID | None = None
    phase: str = "queued"
    progress: TaskProgress | None = None
    summary: JSONObject | None = None


class ResearchJobList(Contract):
    items: tuple[ResearchJobView, ...]


class ResearchResult(Contract):
    schema_version: Literal["aq.python-research.v1"] = "aq.python-research.v1"
    job_id: JobID
    name: str
    parameters: JSONObject
    release: ResearchReleaseReceipt
    reused_release_from_job_id: JobID | None = None
    blocks: tuple[ResearchBlock, ...]
    logs: tuple[ResearchLogEntry, ...]
    provenance: JSONObject
    summary: JSONObject
