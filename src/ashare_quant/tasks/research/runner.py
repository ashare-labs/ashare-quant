"""Supervised one-shot Python research script runner."""

import json
import runpy
import sys
import threading
import traceback
from pathlib import Path

from ashare_quant.storage.artifacts import atomic, digest, regular, sha
from ashare_quant.storage.streams import atomic_json, file_hash

ACTIVE_SESSION = None


def run(args):
    global ACTIVE_SESSION
    root = Path(args["root"]).resolve()
    session = json.loads(regular(root / "session.json"))
    complete = False
    if args["action"] == "run":
        from ashare_quant.execution.rqalpha.guards import install_network_guard
        from ashare_quant.tasks.control import watch_control
        from ashare_quant.tasks.progress import EngineProgress
        from ashare_quant.tasks.research.contracts import ResearchCreate
        from ashare_quant.tasks.research.sdk import ResearchSession, capture_streams

        threading.Thread(
            target=watch_control,
            args=(args["control"],),
            daemon=True,
        ).start()
        install_network_guard()
        request = ResearchCreate.model_validate_json(regular(root / "submission.json"))
        progress = EngineProgress(root, args["invocation"])
        print("Binding pinned formal market release", flush=True)
        research = ResearchSession(
            root,
            session["release"],
            request.parameters,
            session.get("history_factors"),
        )
        ACTIVE_SESSION = research
        progress.update(phase="executing", force=True)
        print("Executing Python research script", flush=True)
        try:
            init_globals = research.bind_modules()
            if request.project is not None:
                source_dir = root / "source"
                sys.path.insert(0, str(source_dir))
                entrypoint = source_dir / request.project.entrypoint
            else:
                entrypoint = root / "research.py"
            with capture_streams(research):
                runpy.run_path(str(entrypoint), init_globals=init_globals, run_name="__main__")
            progress.update(phase="finalizing", force=True)
            provenance = {
                "release": {
                    "release_id": research.owner.release.release_id,
                    "manifest_sha256": research.owner.release.sha256,
                },
                "reused_release_from_job_id": session.get("reused_release_from_job_id"),
                "history_factors": session.get("history_factors"),
                "calendar_start": research.calendar[0] if research.calendar else None,
                "calendar_end": research.calendar[-1] if research.calendar else None,
                "calendar_sessions": len(research.calendar),
                "query_count": len(research.queries),
                "queries": research.queries[:200],
                "truncated_queries": max(0, len(research.queries) - 200),
                "truncated_logs": research.truncated_logs,
                "network_isolated": True,
                "execution_mode": "single_pass_script",
            }
            payload = {
                "blocks": [b.model_dump(mode="json") for b in research.blocks],
                "logs": [entry.model_dump(mode="json") for entry in research.logs],
                "provenance": provenance,
                "summary": research.summary(),
            }
        finally:
            research.close()
        result_hash = atomic_json(root / "result.json", payload)
        atomic(root / "completed.json", {"result_sha256": result_hash})
        progress.update(force=True)
        complete = True
    elif (root / "completed.json").exists():
        complete = json.loads(regular(root / "completed.json"))["result_sha256"] == file_hash(
            root / "result.json"
        )
    proof = {
        "cursor": int(complete),
        "complete": complete,
        "checkpoint_sha256": None,
        "session_sha256": digest(session),
        "session_file_sha256": sha(regular(root / "session.json")),
        "receipt_sha256": file_hash(root / "result.json") if complete else None,
    }
    atomic(root / (args["invocation"] + ".proof.json"), proof)


def _display_filename(filename: str, root: Path) -> str | None:
    try:
        path = Path(filename).resolve()
    except OSError:
        return None
    if path == (root / "research.py").resolve():
        return "research.py"
    source_root = (root / "source").resolve()
    if path.is_relative_to(source_root):
        return path.relative_to(source_root).as_posix()
    return None


def source_location(exc: BaseException, root: str | Path) -> tuple[str | None, int | None]:
    resolved_root = Path(root).resolve()
    locations = [(f.filename, f.lineno) for f in traceback.extract_tb(exc.__traceback__)]
    if isinstance(exc, SyntaxError) and exc.filename:
        locations.append((exc.filename, exc.lineno))
    for filename, line in reversed(locations):
        rel = _display_filename(filename, resolved_root)
        if rel is not None:
            return rel, line
    return None, None


def format_user_traceback(exc: BaseException, root: str | Path) -> str:
    resolved_root = Path(root).resolve()
    frames = traceback.extract_tb(exc.__traceback__)
    user_frames = [
        (f, _display_filename(f.filename, resolved_root))
        for f in frames
    ]
    only_user = [(f, rel) for f, rel in user_frames if rel is not None]
    lines = ["Traceback (most recent call last):"]
    if only_user:
        for frame, rel in only_user:
            lines.append(f'  File "{rel}", line {frame.lineno}, in {frame.name}')
            if frame.line:
                lines.append(f"    {frame.line}")
    else:
        for frame, _ in user_frames[-4:]:
            lines.append(
                f'  File "{Path(frame.filename).name}", line {frame.lineno}, in {frame.name}'
            )
            if frame.line:
                lines.append(f"    {frame.line}")
    if isinstance(exc, SyntaxError) and exc.filename:
        rel = _display_filename(exc.filename, resolved_root) or Path(exc.filename).name
        lines.append(f'  File "{rel}", line {exc.lineno}')
        if exc.text:
            lines.append(f"    {exc.text.strip()}")
    lines.extend(line.rstrip("\n") for line in traceback.format_exception_only(type(exc), exc))
    return "\n".join(lines)[-6000:]


if __name__ == "__main__":
    try:
        run(TASK_ARGUMENTS)  # noqa: F821
    except BaseException as exc:
        args = TASK_ARGUMENTS  # noqa: F821
        underlying = getattr(getattr(exc, "error", None), "exc_val", exc)
        source_file, source_line = source_location(underlying, args["root"])
        cause_code = getattr(underlying, "code", None)
        if isinstance(underlying, MemoryError):
            cause_code = "RESEARCH_MEMORY_ALLOCATION_FAILED"
        elif isinstance(underlying, OSError):
            import errno

            if underlying.errno in {errno.ENOSPC, errno.EDQUOT}:
                cause_code = "RESEARCH_STORAGE_WRITE_FAILED"
        prefix = f"{source_file} 第 {source_line} 行：" if source_file else ""
        detail_msg = (f"{cause_code}: " if cause_code else "") + str(underlying)
        message = (prefix + detail_msg)[:2000]
        user_tb = format_user_traceback(underlying, args["root"])
        recent_logs = (
            [entry.model_dump(mode="json") for entry in ACTIVE_SESSION.logs[-50:]]
            if ACTIVE_SESSION is not None
            else []
        )
        code = (
            cause_code
            if str(cause_code).startswith(("RESEARCH_", "PYTHON_"))
            else "RESEARCH_RUN_FAILED"
        )
        atomic(
            Path(args["root"]) / (args["invocation"] + ".runner-error.json"),
            {
                "code": code,
                "cause_code": cause_code,
                "message": message,
                "details": getattr(underlying, "details", None),
                "source_file": source_file,
                "source_line": source_line,
                "type": type(underlying).__name__,
                "traceback": user_tb,
                "user_traceback": user_tb,
                "research_logs": recent_logs,
            },
        )
        raise
