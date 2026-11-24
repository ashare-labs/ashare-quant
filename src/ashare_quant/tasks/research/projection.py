"""Bounded server-side projections for research results so MCP never fetches multi-MiB tables."""

from __future__ import annotations

import json
from pathlib import Path

from ashare_quant.contracts import DomainError
from ashare_quant.storage.artifacts import digest, regular, require

MAX_BRIEF_PREVIEW_ROWS = 200
MAX_BRIEF_TABLE_BYTES = 256 * 1024
MAX_SECTION_PAGE_BYTES = 64 * 1024


def build_brief_artifact(result_dict: dict, snapshot_sha256: str) -> dict:
    """Create a compact sidecar artifact containing conclusions, metrics, chart metadata, and <=200 preview rows."""
    compact_blocks: list[dict] = []
    for block in result_dict.get("blocks") or []:
        kind = block.get("kind")
        if kind == "table":
            rows = list(block.get("rows") or [])
            total_rows = int(block.get("row_count", len(rows)))
            capped_rows: list[dict] = []
            used_bytes = 0
            for row in rows[:MAX_BRIEF_PREVIEW_ROWS]:
                row_bytes = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                if capped_rows and used_bytes + row_bytes > MAX_BRIEF_TABLE_BYTES:
                    break
                if row_bytes <= MAX_BRIEF_TABLE_BYTES:
                    capped_rows.append(row)
                    used_bytes += row_bytes
                else:
                    break
            compact_blocks.append(
                {
                    "kind": "table",
                    "title": block.get("title"),
                    "note": block.get("note"),
                    "columns": block.get("columns") or [],
                    "row_count": total_rows,
                    "rows": capped_rows,
                }
            )
        elif kind == "figure":
            compact_blocks.append(
                {
                    "kind": "figure",
                    "title": block.get("title"),
                    "note": block.get("note"),
                    "media_type": block.get("media_type"),
                    "byte_length": block.get("byte_length"),
                }
            )
        elif kind == "chart":
            compact_blocks.append(
                {
                    "kind": "chart",
                    "chart_type": block.get("chart_type"),
                    "title": block.get("title"),
                    "note": block.get("note"),
                    "point_count": len(block.get("categories") or []),
                    "series_names": [s.get("name") for s in (block.get("series") or [])],
                    "y_unit": block.get("y_unit"),
                }
            )
        else:
            compact_blocks.append(dict(block))

    return {
        "schema_version": "aq.python-research-brief.v1",
        "job_id": result_dict["job_id"],
        "snapshot_sha256": snapshot_sha256,
        "name": result_dict.get("name"),
        "parameters": result_dict.get("parameters") or {},
        "release": result_dict.get("release"),
        "reused_release_from_job_id": result_dict.get("reused_release_from_job_id"),
        "summary": result_dict.get("summary") or {},
        "blocks": compact_blocks,
        "log_count": len(result_dict.get("logs") or []),
    }


def render_brief_response(brief: dict, *, preview_rows: int = 20) -> dict:
    """Slice table preview rows to `preview_rows` and enforce strict byte budget for MCP."""
    blocks = brief.get("blocks") or []
    conclusions: list[dict] = []
    metrics: list[dict] = []
    tables: list[dict] = []
    charts: list[dict] = []
    remaining_table_bytes = 44 * 1024
    remaining_text_bytes = 24 * 1024
    table_idx = 0

    for idx, block in enumerate(blocks):
        kind = block.get("kind")
        if kind == "text":
            raw_content = str(block.get("content", ""))
            encoded = raw_content.encode("utf-8")
            truncated = False
            if len(encoded) > remaining_text_bytes:
                raw_content = encoded[: max(0, remaining_text_bytes)].decode(
                    "utf-8", errors="ignore"
                )
                truncated = True
            remaining_text_bytes = max(0, remaining_text_bytes - len(raw_content.encode("utf-8")))
            item: dict = {"block_index": idx, "content": raw_content}
            if block.get("title"):
                item["title"] = block["title"]
            if truncated:
                item["truncated"] = True
            conclusions.append(item)
        elif kind == "metrics":
            for m in block.get("items") or []:
                m_item: dict = {"name": m["name"], "value": m["value"]}
                if m.get("unit"):
                    m_item["unit"] = m["unit"]
                if m.get("note"):
                    m_item["note"] = m["note"]
                metrics.append(m_item)
        elif kind == "table":
            stored_rows = list(block.get("rows") or [])
            total_rows = int(block.get("row_count", len(stored_rows)))
            preview: list[dict] = []
            for row in stored_rows[: max(0, preview_rows)]:
                row_bytes = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
                if preview and row_bytes > remaining_table_bytes:
                    break
                if row_bytes <= remaining_table_bytes:
                    preview.append(row)
                    remaining_table_bytes -= row_bytes
                else:
                    break
            returned_rows = len(preview)
            tables.append(
                {
                    "table_index": table_idx,
                    "block_index": idx,
                    "title": block.get("title"),
                    "note": block.get("note"),
                    "columns": block.get("columns") or [],
                    "total_rows": total_rows,
                    "returned_rows": returned_rows,
                    "truncated": total_rows > returned_rows,
                    "rows": preview,
                }
            )
            table_idx += 1
        elif kind == "chart":
            charts.append(
                {
                    "block_index": idx,
                    "kind": "chart",
                    "chart_type": block.get("chart_type"),
                    "title": block.get("title"),
                    "note": block.get("note"),
                    "point_count": block.get(
                        "point_count", len(block.get("categories") or [])
                    ),
                    "series_names": block.get("series_names")
                    if "series_names" in block
                    else [s.get("name") for s in (block.get("series") or [])],
                    "y_unit": block.get("y_unit"),
                }
            )
        elif kind == "figure":
            charts.append(
                {
                    "block_index": idx,
                    "kind": "figure",
                    "media_type": block.get("media_type"),
                    "title": block.get("title"),
                    "note": block.get("note"),
                    "byte_length": block.get("byte_length"),
                }
            )

    return {
        "job_id": brief["job_id"],
        "snapshot_sha256": brief["snapshot_sha256"],
        "name": brief.get("name"),
        "parameters": brief.get("parameters") or {},
        "release": brief.get("release"),
        "reused_release_from_job_id": brief.get("reused_release_from_job_id"),
        "summary": brief.get("summary") or {},
        "conclusions": conclusions,
        "metrics": metrics,
        "tables": tables,
        "charts": charts,
        "log_count": int(brief.get("log_count", 0)),
    }


def read_research_brief(
    root: Path,
    job_id: str,
    snapshot_sha256: str,
    *,
    preview_rows: int = 20,
) -> dict:
    brief_path = Path(root) / "brief.json"
    if brief_path.is_file() and not brief_path.is_symlink():
        brief = json.loads(regular(brief_path))
        require(
            brief.get("job_id") == job_id and brief.get("snapshot_sha256") == snapshot_sha256,
            "RESEARCH_RESULT_CHANGED",
            "Research brief does not match published result snapshot",
        )
        return render_brief_response(brief, preview_rows=preview_rows)

    published = json.loads(regular(Path(root) / "published.json"))
    require(published.get("job_id") == job_id, "RESEARCH_RESULT_CHANGED")
    brief = build_brief_artifact(published, snapshot_sha256)
    return render_brief_response(brief, preview_rows=preview_rows)


def read_research_section_page(
    root: Path,
    job_id: str,
    snapshot_sha256: str,
    *,
    section: str,
    table_index: int = 0,
    offset: int = 0,
    limit: int = 50,
) -> dict:
    published = json.loads(regular(Path(root) / "published.json"))
    require(published.get("job_id") == job_id, "RESEARCH_RESULT_CHANGED")
    blocks = published.get("blocks") or []

    if section == "research_logs":
        rows = list(published.get("logs") or [])
    elif section == "research_provenance":
        rows = [published.get("provenance") or {}]
    elif section == "research_blocks":
        rows = []
        for idx, b in enumerate(blocks):
            if b.get("kind") == "figure":
                rows.append(
                    {"block_index": idx, **{k: v for k, v in b.items() if k != "data_base64"}}
                )
            elif b.get("kind") == "table":
                rows.append(
                    {
                        "block_index": idx,
                        **{k: v for k, v in b.items() if k != "rows"},
                        "hint": "Use section='research_tables' with table_index to page rows.",
                    }
                )
            else:
                rows.append({"block_index": idx, **b})
    elif section == "research_tables":
        tables = [b for b in blocks if b.get("kind") == "table"]
        if not tables:
            rows = []
        else:
            if table_index < 0 or table_index >= len(tables):
                raise DomainError(
                    "TABLE_INDEX_OUT_OF_RANGE",
                    f"table_index {table_index} out of range (run produced {len(tables)} table(s))",
                    422,
                )
            rows = list(tables[table_index].get("rows") or [])
    else:
        raise DomainError(
            "RESULT_SECTION_UNAVAILABLE",
            f"Unsupported research section '{section}'",
            422,
        )

    total = len(rows)
    if offset > total:
        raise DomainError("PAGE_OFFSET_OUT_OF_RANGE", "Page offset exceeds total rows", 422)

    end = offset
    size = 0
    for row in rows[offset : offset + limit]:
        row_bytes = len(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        if size + row_bytes > MAX_SECTION_PAGE_BYTES:
            if end == offset:
                raise DomainError(
                    "ROW_TOO_LARGE",
                    "One row exceeds 64 KiB; narrow table columns",
                    422,
                )
            break
        size += row_bytes
        end += 1

    section_snapshot = digest(
        {"snapshot_sha256": snapshot_sha256, "section": section, "table_index": table_index}
    )
    return {
        "job_id": job_id,
        "snapshot_sha256": snapshot_sha256,
        "page_snapshot_sha256": section_snapshot,
        "section": section,
        "table_index": table_index,
        "total": total,
        "offset": offset,
        "next_offset": end if end < total else None,
        "items": rows[offset:end],
    }
