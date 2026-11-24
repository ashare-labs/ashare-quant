"""Research task manifests in the shared SQLite queue and lease protocol."""

from ashare_quant.contracts import DomainError
from ashare_quant.storage.artifacts import require
from ashare_quant.tasks.repository import Repository as Base
from ashare_quant.tasks.research.contracts import (
    ResearchJobView,
    ResearchManifest,
    ResearchReleaseReceipt,
)


class Repository(Base):
    view_type = ResearchJobView

    @staticmethod
    def manifest(row):
        try:
            value = ResearchManifest.model_validate_json(row["manifest"])
            require(value.job_id == row["job_id"])
            return value
        except (ValueError, KeyError, TypeError, DomainError) as exc:
            raise DomainError(
                "M2_JOB_IDENTITY_CONFLICT",
                "Stored research task identity is malformed or belongs to another task type",
                409,
            ) from exc

    def _view(self, row):
        manifest = self.manifest(row)
        import json

        from ashare_quant.tasks.contracts import ResultReference, execution_presentation

        view = ResearchJobView(
            job_id=row["job_id"],
            request=manifest.request,
            release=ResearchReleaseReceipt(
                release_id=manifest.release["release_id"],
                manifest_sha256=str(manifest.release["manifest_sha256"]),
            ),
            reused_release_from_job_id=manifest.reused_release_from_job_id,
            status=row["status"],
            account_id=row["account_id"],
            manifest_sha256=row["manifest_sha256"],
            session_sha256=manifest.session_sha256,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            attempt_count=row["attempt_count"],
            committed_cursor=row["committed_cursor"],
            total_cursors=1,
            checkpoint_complete=bool(row["checkpoint_complete"]),
            cancellation_requested_at=row["cancellation_requested_at"],
            recovery_required=False,
            can_resume=False,
            result=ResultReference.model_validate_json(row["result"]) if row["result"] else None,
            error=json.loads(row["error"]) if row["error"] else None,
        )
        if self.execution_source is not None:
            view = view.model_copy(
                update=execution_presentation(
                    row["status"], json.loads(row["manifest"]), self.execution_source
                )
            )
        return view
