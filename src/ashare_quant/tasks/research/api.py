"""HTTP routes for independent Python research runs (`/api/v1/research`)."""

from typing import Literal

from fastapi import Query, Request

from ashare_quant.contracts import DomainError
from ashare_quant.product.discovery import DiscoveryRead, discovery_status
from ashare_quant.strategies.files_api import workspace_handle
from ashare_quant.tasks.api import ActionRequest
from ashare_quant.tasks.contracts import JobID, JobLogs
from ashare_quant.tasks.research.contracts import (
    ResearchCreate,
    ResearchJobList,
    ResearchJobView,
    ResearchManifest,
    ResearchResult,
)
from ashare_quant.tasks.research.service import ResearchJobs


def mount(app, store, configuration=None):
    jobs = ResearchJobs(store, configuration, app.state.product)
    app.state.research_jobs = jobs
    prefix = "/api/v1/research"
    app.state.research_catalogue_read = DiscoveryRead()

    def closed(request: Request):
        if request.query_params:
            raise DomainError("RESEARCH_QUERY_UNSUPPORTED", "Use the typed request body", 422)

    @app.get(prefix + "/catalogue")
    def catalogue(request: Request) -> dict:
        closed(request)
        environment = jobs.environment(local=True)

        def availability(owner):
            release = getattr(owner, "release", None)
            if release is None:
                return None
            with release.metadata() as db:
                first = db.execute("SELECT date FROM calendar ORDER BY date LIMIT 1").fetchone()
                last = db.execute("SELECT date FROM calendar ORDER BY date DESC LIMIT 1").fetchone()
                sessions = db.execute("SELECT COUNT(*) FROM calendar").fetchone()[0]
            has_corporate = any(
                x.get("kind") == "financial_table" and x.get("table") == "corporate_action.events"
                for x in release.manifest.get("evidence", [])
            )
            return {
                "release_id": release.release_id,
                "manifest_sha256": release.sha256,
                "calendar_start": first[0] if first else None,
                "calendar_end": last[0] if last else None,
                "calendar_sessions": int(sessions),
                "corporate_actions_available": has_corporate,
            }

        def metadata():
            cfg = jobs.product.configured()
            factors = jobs.active_history_factors(config=cfg)
            return jobs.product.call(availability), factors

        try:
            data_availability, factors = app.state.research_catalogue_read.run(metadata)
            data_status = discovery_status()
        except DomainError as exc:
            data_availability, factors = None, jobs.history_factors
            data_status = discovery_status(exc)

        return {
            "environment_id": environment,
            "execution_mode": "single_pass_script",
            "virtual_account": False,
            "research_api": {
                "module": "aquant.research",
                "also_exposed_on": "aquant",
                "binding": "runtime_only",
                "queries": [
                    "get_price",
                    "get_bars",
                    "get_all_securities",
                    "get_index_stocks",
                    "get_industry_stocks",
                    "get_security_info",
                    "get_corporate_actions",
                    "get_dividends",
                    "get_trade_days",
                    "normalize_code",
                    "xirr",
                ],
                "outputs": [
                    "emit_text",
                    "emit_metric",
                    "emit_metrics",
                    "emit_table",
                    "emit_line_chart",
                    "emit_bar_chart",
                    "emit_figure",
                ],
                "parameters": ["parameters", "get_param", "get_parameters"],
            },
            "data_availability": data_availability,
            "data_status": data_status,
            "history_factors": factors["description"] if factors else None,
            "history_factors_dataset_id": factors["dataset_id"] if factors else None,
            "resource_budget": jobs.repo.policy.model_dump(mode="json"),
        }

    @app.post(prefix + "/jobs", status_code=201)
    def create(body: ResearchCreate, request: Request) -> ResearchJobView:
        closed(request)
        return jobs.create(body, workspace=workspace_handle(request))

    @app.get(prefix + "/jobs")
    def listing(request: Request) -> ResearchJobList:
        closed(request)
        return jobs.list()

    @app.get(prefix + "/jobs/{job_id}")
    def get(job_id: JobID) -> ResearchJobView:
        return jobs.get(job_id)

    @app.get(prefix + "/jobs/{job_id}/manifest")
    def manifest(job_id: JobID) -> ResearchManifest:
        return jobs.check(jobs.repo.row(job_id))

    @app.get(prefix + "/jobs/{job_id}/logs")
    def logs(job_id: JobID) -> JobLogs:
        return jobs.logs(job_id)

    @app.post(prefix + "/jobs/{job_id}/cancel")
    def cancel(job_id: JobID, body: ActionRequest = ActionRequest()) -> ResearchJobView:
        return jobs.cancel(job_id)

    @app.get(prefix + "/jobs/{job_id}/result")
    def result(job_id: JobID) -> ResearchResult:
        jobs.check(jobs.repo.row(job_id))
        return app.state.history.result_response(job_id)

    @app.get(prefix + "/jobs/{job_id}/result/brief")
    def result_brief(
        job_id: JobID,
        preview_rows: int = Query(default=20, ge=0, le=200),
    ) -> dict:
        return jobs.brief(job_id, preview_rows=preview_rows)

    @app.get(prefix + "/jobs/{job_id}/result/section")
    def result_section(
        job_id: JobID,
        section: Literal[
            "research_tables",
            "research_blocks",
            "research_logs",
            "research_provenance",
        ] = "research_tables",
        table_index: int = Query(default=0, ge=0),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict:
        return jobs.section_page(
            job_id,
            section=section,
            table_index=table_index,
            offset=offset,
            limit=limit,
        )
