"""Service admitting, pinning, listing, and publishing independent Python research runs."""

import ast
import json
import shutil
import uuid

from ashare_data import DataError
from ashare_data.storage.market_release import MarketRelease

from ashare_quant import __version__
from ashare_quant.contracts import DomainError
from ashare_quant.storage.artifacts import (
    atomic,
    canonical,
    digest,
    lock,
    regular,
    require,
    sha,
)
from ashare_quant.storage.streams import atomic_json, file_hash
from ashare_quant.tasks.base import TaskService
from ashare_quant.tasks.contracts import ResultReference
from ashare_quant.tasks.minute.contracts import TaskProgress
from ashare_quant.tasks.progress import snapshot
from ashare_quant.tasks.research.contracts import (
    ResearchJobList,
    ResearchManifest,
    ResearchReleaseReceipt,
    ResearchResult,
    ResearchScope,
)
from ashare_quant.tasks.research.executor import Executor
from ashare_quant.tasks.research.projection import (
    build_brief_artifact,
    read_research_brief,
    read_research_section_page,
)
from ashare_quant.tasks.research.repository import Repository
from ashare_quant.tasks.storage_budget import admit_storage, check_task_storage


class ResearchJobs(TaskService):
    active_queue = True

    def __init__(self, store, configuration=None, product=None):
        from ashare_quant.providers.daily.history import configured_factors

        super().__init__(store, configuration)
        self.repo = Repository(store, self.repo.policy, execution_source=self.source)
        self.executor = Executor(self.root, self.config, self.repo.policy)
        self.product = product
        self.history_factors = configured_factors()

    def active_history_factors(self, *, config=None):
        if self.history_factors is not None:
            return self.history_factors
        from ashare_quant.providers.daily.history import configured_factors, deployment_factors

        if config is not None:
            return deployment_factors(config)
        return configured_factors(self.product)

    def for_job(self, row):
        if json.loads(row["manifest"]).get("schema_version") == "python-research-job.v1":
            return self
        from ashare_quant.tasks.service import Jobs

        return Jobs(self.repo.store, self.config).for_job(row)

    def environment(self, *, local=False):
        self.guard()
        require(
            self.product is not None,
            "RESEARCH_DATA_NOT_CONFIGURED",
            "Configure the formal product profile",
        )
        config = self.product.local_configured() if local else self.product.configured()
        factors = self.active_history_factors(config=config)
        return digest(
            {
                "source": self.source,
                "configuration": config.document,
                "data_root": str(config.data_root),
                "control": str(self.repo.store.path),
                "history_factors": factors["dataset_id"] if factors else None,
                "resource_policy_sha256": digest(self.repo.policy),
                "family": "research",
            }
        )

    def _resolve_reused_release(self, source_job_id: str) -> tuple[dict, str | None, dict | None]:
        row = self.repo.row(source_job_id)
        try:
            raw_manifest = json.loads(row["manifest"])
        except ValueError as exc:
            raise DomainError(
                "RESEARCH_SOURCE_RELEASE_UNAVAILABLE",
                "原任务元数据无法解析",
                422,
            ) from exc
        pin = raw_manifest.get("release") or raw_manifest.get("session", {}).get("release")
        if not isinstance(pin, dict) or not {"root", "release_id", "manifest_sha256"} <= pin.keys():
            raise DomainError(
                "RESEARCH_SOURCE_RELEASE_UNAVAILABLE",
                f"原任务 {source_job_id} 未记录可复用的正式数据版本",
                422,
                details={"source_job_id": source_job_id},
            )
        try:
            verified = MarketRelease(
                pin["root"],
                pin["release_id"],
                expected_manifest_sha256=pin["manifest_sha256"],
            )
        except (OSError, ValueError, DataError) as exc:
            raise DomainError(
                "RESEARCH_SOURCE_RELEASE_UNAVAILABLE",
                f"原任务绑定的数据版本 {pin.get('release_id')} 当前不可读取或校验未通过",
                422,
                details={"source_job_id": source_job_id, "release_id": pin.get("release_id")},
            ) from exc
        resolved_pin = {
            "root": str(verified.root),
            "release_id": verified.release_id,
            "manifest_sha256": verified.sha256,
        }
        source_session = raw_manifest.get("session") or {}
        source_factors = source_session.get("history_factors")
        if source_factors is None:
            return resolved_pin, None, None
        source_factor_dir = self.directory(source_job_id) / "history-factors"
        if not isinstance(source_factors, dict) or not source_factor_dir.is_dir():
            raise DomainError(
                "RESEARCH_SOURCE_FACTORS_UNAVAILABLE",
                f"原任务 {source_job_id} 绑定的复权因子快照不可读取，拒绝静默改用当前复权因子",
                422,
                details={"source_job_id": source_job_id},
            )
        return resolved_pin, str(source_factor_dir), source_factors

    def create(self, request, *, workspace=None):
        from ashare_quant.strategies.files import validate_workspace

        validate_workspace(workspace)
        self.guard()
        with lock(self.root / "creation.lock", timeout=self.repo.policy.admission_wait_seconds):
            existing = self.repo.existing(request)
            if existing:
                frozen_workspace = json.loads(existing["manifest"])["session"].get(
                    "strategy_workspace"
                )
                require(
                    frozen_workspace == workspace,
                    "STRATEGY_WORKSPACE_CONFLICT",
                    "The idempotency key belongs to a different storage workspace",
                )
                return self.view(existing)

            submitted_strategy_id = request.strategy_id
            if request.project is not None:
                from ashare_quant.strategies.projects import (
                    ProjectFiles,
                    validate_project_sources,
                )

                sources = validate_project_sources(
                    request.project.entrypoint,
                    request.project.files,
                    total_bytes=self.repo.policy.artifact_bytes,
                )
                if self.product is not None:
                    ProjectFiles(
                        self.product.configured().control_db.parent,
                        total_bytes=self.repo.policy.artifact_bytes,
                        workspace=workspace,
                    ).read_id(request.project.project_id)
            else:
                sources = {"research.py": request.source}

            if request.project is None and request.strategy_id is not None and self.product is not None:
                from ashare_quant.strategies.files import StrategyFiles

                saved = StrategyFiles(
                    self.product.configured().control_db.parent, workspace=workspace
                ).read(request.strategy_id)
                request = request.model_copy(update={"strategy_id": saved["strategy_id"]})

            self.repo.capacity()
            require(
                self.unaccepted_directories() < self.repo.policy.max_pending,
                "RESEARCH_PREPARATION_RESIDUE_LIMIT",
                "Inspect unaccepted task directories before submitting more",
            )
            admit_storage(self)
            require(
                len(canonical(request.parameters)) <= 16384,
                "RESEARCH_PARAMETER_SIZE",
                "Parameters must fit 16 KiB",
            )
            for name, source in sources.items():
                try:
                    ast.parse(source, filename=name)
                except SyntaxError as exc:
                    raise DomainError(
                        "RESEARCH_SYNTAX_ERROR",
                        f"{name}:{exc.lineno}: {exc.msg}",
                        422,
                        details={"line": exc.lineno, "column": exc.offset, "source_file": name},
                    ) from exc

            reused_from = request.reuse_release_from_job_id
            copied_factor_dir: str | None = None
            copied_factor_meta: dict | None = None
            if reused_from is not None:
                pin, copied_factor_dir, copied_factor_meta = self._resolve_reused_release(
                    reused_from
                )
            else:
                require(
                    self.product is not None,
                    "RESEARCH_DATA_NOT_CONFIGURED",
                    "Configure a formal market release",
                )

                def pin_release(owner):
                    release = getattr(owner, "release", None)
                    require(
                        release is not None,
                        "RESEARCH_RELEASE_REQUIRED",
                        "Select an immutable formal market release",
                    )
                    return dict(
                        root=str(release.root),
                        release_id=release.release_id,
                        manifest_sha256=release.sha256,
                    )

                pin = self.product.call(pin_release)

            self.executor.package()
            job_id = "m2job-" + uuid.uuid4().hex
            root = self.directory(job_id)
            root.mkdir(mode=0o700)

            from ashare_quant.providers.daily.history import freeze_factors, frozen_factors
            from ashare_quant.providers.runtime import pin as owner_pin
            from ashare_quant.runtime import runtime_fingerprint

            if reused_from is not None:
                if copied_factor_dir is not None and copied_factor_meta is not None:
                    shutil.copytree(copied_factor_dir, root / "history-factors")
                    try:
                        frozen_factors(root, copied_factor_meta)
                    except (OSError, ValueError, KeyError, DataError, DomainError) as exc:
                        raise DomainError(
                            "RESEARCH_SOURCE_FACTORS_UNAVAILABLE",
                            f"原任务 {reused_from} 的复权因子快照校验未通过，拒绝改用当前复权因子",
                            422,
                        ) from exc
                    frozen_factor_meta = copied_factor_meta
                else:
                    # Source job ran with history_factors=None; preserve None strictly!
                    frozen_factor_meta = None
            else:
                frozen_factor_meta = freeze_factors(self.active_history_factors(), root)

            session = {
                "runtime": runtime_fingerprint(native=True),
                "owner_pin_sha256": digest(owner_pin()),
                "run_id": job_id.removeprefix("m2job-"),
                "release": pin,
                "request_sha256": digest(request),
                "execution": "single_pass_python_research",
                "data_access": "research.v1",
                "resource_policy": self.repo.policy.model_dump(mode="json"),
                "history_factors": frozen_factor_meta,
            }
            if reused_from is not None:
                session["reused_release_from_job_id"] = reused_from
            if workspace is not None:
                session["strategy_workspace"] = workspace
            if submitted_strategy_id != request.strategy_id:
                session["submitted_strategy_id"] = submitted_strategy_id
            if request.project is not None:
                session["project_sha256"] = digest(request.project)

            files = {
                "submission.json": canonical(request),
                "session.json": canonical(session),
                **{
                    ("source/" + name if request.project is not None else name): source.encode()
                    for name, source in sources.items()
                },
            }
            manifest = ResearchManifest(
                schema_version="python-research-job.v1",
                job_id=job_id,
                request=request,
                source_sha256=self.source,
                service_identity={"source_sha256": self.source, "backend_version": __version__},
                execution_scope=ResearchScope(),
                release=pin,
                reused_release_from_job_id=reused_from,
                session=session,
                session_sha256=digest(session),
                session_file_sha256=sha(files["session.json"]),
                files={name: sha(raw) for name, raw in files.items()},
            )
            check_task_storage(
                root,
                self.repo.policy,
                additional_bytes=sum(map(len, files.values())) + len(canonical(manifest)),
            )
            for name, raw in files.items():
                (root / name).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                atomic(root / name, raw)
            atomic(root / "accepted-manifest.json", manifest)
            check_task_storage(root, self.repo.policy)
            return self.view(self.repo.insert(manifest))

    def check(self, row, *, execution=False):
        self.guard()
        return self.repo.manifest(row)

    def view(self, row):
        self.check(row)
        view = self.repo.view(row)
        phase = view.display_status or view.status
        job_dir = self.directory(view.job_id)
        phase_path = job_dir / "phase.json"
        if phase == "running" and phase_path.exists():
            phase = json.loads(regular(phase_path)).get("phase", "running")
        observed = snapshot(job_dir, row)
        summary = None
        summary_path = job_dir / "summary.json"
        if row["status"] == "succeeded" and summary_path.is_file() and not summary_path.is_symlink():
            try:
                summary = json.loads(regular(summary_path))
            except (OSError, ValueError):
                summary = None
        return view.model_copy(
            update={
                "phase": phase,
                "progress": TaskProgress.model_validate(observed) if observed else None,
                "summary": summary,
            }
        )

    def list(self):
        rows = [
            r
            for r in self.repo.rows()
            if json.loads(r["manifest"]).get("schema_version") == "python-research-job.v1"
        ]
        rows.sort(key=lambda r: (r["created_at"], r["job_id"]), reverse=True)
        return ResearchJobList(items=tuple(self.view(r) for r in rows))

    def result(self, job_id):
        row = self.repo.row(job_id)
        self.check(row)
        require(
            row["status"] == "succeeded" and row["result"],
            "M2_JOB_RESULT_NOT_READY",
            "Run has no completed result",
        )
        reference = ResultReference.model_validate_json(row["result"])
        require(
            reference.result_id == job_id,
            "RESEARCH_RESULT_CHANGED",
            "Published result belongs to another task",
        )
        raw = regular(self.directory(job_id) / "published.json")
        value = ResearchResult.model_validate_json(raw)
        require(value.job_id == job_id, "RESEARCH_RESULT_CHANGED")
        return value

    def brief(self, job_id: str, *, preview_rows: int = 20) -> dict:
        row = self.repo.row(job_id)
        self.check(row)
        require(
            row["status"] == "succeeded" and row["result"],
            "M2_JOB_RESULT_NOT_READY",
            "Run has no completed result",
        )
        reference = ResultReference.model_validate_json(row["result"])
        require(
            reference.result_id == job_id,
            "RESEARCH_RESULT_CHANGED",
            "Published result belongs to another task",
        )
        return read_research_brief(
            self.directory(job_id),
            job_id,
            reference.snapshot_sha256,
            preview_rows=preview_rows,
        )

    def section_page(
        self,
        job_id: str,
        *,
        section: str,
        table_index: int = 0,
        offset: int = 0,
        limit: int = 50,
    ) -> dict:
        row = self.repo.row(job_id)
        self.check(row)
        require(
            row["status"] == "succeeded" and row["result"],
            "M2_JOB_RESULT_NOT_READY",
            "Run has no completed result",
        )
        reference = ResultReference.model_validate_json(row["result"])
        require(
            reference.result_id == job_id,
            "RESEARCH_RESULT_CHANGED",
            "Published result belongs to another task",
        )
        return read_research_section_page(
            self.directory(job_id),
            job_id,
            reference.snapshot_sha256,
            section=section,
            table_index=table_index,
            offset=offset,
            limit=limit,
        )

    def publish(self, root, manifest, invocation, attempt_count, logs):
        raw = json.loads(regular(root / "result.json"))
        proof = json.loads(regular(root / (invocation + ".proof.json")))
        require(
            proof["complete"] and proof["receipt_sha256"] == file_hash(root / "result.json"),
            "RESEARCH_RESULT_CHANGED",
        )
        value = ResearchResult(
            job_id=manifest.job_id,
            name=manifest.request.name,
            parameters=manifest.request.parameters,
            release=ResearchReleaseReceipt(
                release_id=manifest.release["release_id"],
                manifest_sha256=str(manifest.release["manifest_sha256"]),
            ),
            reused_release_from_job_id=manifest.reused_release_from_job_id,
            blocks=raw["blocks"],
            logs=raw["logs"],
            provenance=raw["provenance"],
            summary=raw["summary"],
        )
        atomic_json(root / "summary.json", value.summary)
        snapshot_sha = atomic_json(
            root / "published.json",
            value,
            before_publish=lambda: check_task_storage(
                root, self.repo.policy, host_policy=getattr(self, "host_policy", None)
            ),
        )
        brief_doc = build_brief_artifact(value.model_dump(mode="json"), snapshot_sha)
        atomic_json(root / "brief.json", brief_doc)
        return ResultReference(
            result_id=manifest.job_id,
            href=f"/api/v1/research/jobs/{manifest.job_id}/result",
            snapshot_sha256=snapshot_sha,
            evidence_manifest_sha256=digest(manifest),
            publication=f"publication-{attempt_count}",
        )
