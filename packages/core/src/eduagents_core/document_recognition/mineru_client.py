"""Isolated MinerU 4.x Basic/Flash client and structured element converter.

MinerU runs out-of-process via its v1 Tasks HTTP API (`mineru-kit api-server`
in a dedicated container or process). FastAPI request threads never load ONNX
or render PDF pages inline.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
import time
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx

from ..logging import get_logger
from ..parsing.base import Element
from .markdown import normalize_page_markdown

_POLL_INTERVAL_SECONDS = 0.5
log = get_logger("mineru_client")
_TABLE_PIPE_RE = re.compile(r"^\|.*\|$", re.MULTILINE)
_COMPLEX_TEXT_RE = re.compile(
    r"(\$\$"
    r"|\\(?:frac|sum|int|prod|lim|sqrt|begin|end|matrix|bmatrix|pmatrix|partial|nabla|infty|alpha|beta|gamma|lambda|sigma|theta)\b"
    r"|[∫∑∏√∂∇±×÷≤≥≠≈∞∈∉⊂⊆∪∩]"
    r"|\t.*\t)"
)


@dataclass(frozen=True)
class MineruPageOutput:
    page_number: int
    tier: str
    parse_mode: str
    markdown: str
    elements: tuple[Element, ...]
    has_complex_visual: bool = False
    visual_captions: tuple[str, ...] = ()


def page_needs_basic_mode(
    *,
    extraction_method: str,
    native_text: str,
    image_count: int,
    drawing_count: int,
) -> bool:
    """Route plain native text to lightweight extraction and tables/math/scans to Basic."""
    if extraction_method in {"scanned", "mixed"}:
        return True
    if drawing_count >= 12 or image_count >= 1:
        return True
    if _TABLE_PIPE_RE.search(native_text):
        return True
    if _COMPLEX_TEXT_RE.search(native_text):
        return True
    return False


def format_page_range(pages: Iterable[int]) -> str:
    ordered = sorted({int(p) for p in pages})
    if not ordered:
        raise ValueError("PDF_INVALID_PAGE_SELECTION")
    ranges: list[str] = []
    start = prev = ordered[0]
    for page in ordered[1:]:
        if page == prev + 1:
            prev = page
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = page
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(ranges)


def _clean_formula(content: str) -> str:
    value = content.strip()
    if not value:
        return ""
    if value.startswith("$$") and value.endswith("$$"):
        inner = value[2:-2].strip()
        return f"$$\n{inner}\n$$" if inner else ""
    return f"$$\n{value}\n$$"


def _join_annotations(items: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(items, list):
        return out
    for item in items:
        if isinstance(item, dict):
            text = str(item.get("content") or "").strip()
        else:
            text = str(item or "").strip()
        if text:
            out.append(text)
    return out


def structured_page_to_elements(
    page_obj: dict[str, Any],
    *,
    fallback_page_number: int,
) -> tuple[list[Element], str, bool, tuple[str, ...]]:
    """Convert one MinerU structured_content page into typed Elements and page Markdown."""
    raw_idx = page_obj.get("page_idx")
    page_no = int(raw_idx) + 1 if isinstance(raw_idx, int) and raw_idx >= 0 else fallback_page_number
    blocks = page_obj.get("blocks")
    if not isinstance(blocks, list):
        return [], "", False, ()

    elements: list[Element] = []
    md_parts: list[str] = []
    has_complex_visual = False
    visual_captions: list[str] = []

    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        content = str(block.get("content") or "").strip()
        captions = _join_annotations(block.get("captions"))
        footnotes = _join_annotations(block.get("footnotes"))

        if btype in {"header", "footer", "page_number", "page_header", "page_footer", "aside_text"}:
            continue

        if btype in {"doc_title", "title", "paragraph_title", "section_title"}:
            title = content.lstrip("#").strip()
            if not title:
                continue
            raw_level = block.get("level")
            default_level = 1 if btype == "doc_title" else 2
            level = max(1, min(int(raw_level) if isinstance(raw_level, int) else default_level, 6))
            elements.append(Element(type="heading", text=title, page=page_no, level=level))
            md_parts.append(f"{'#' * level} {title}")
            continue

        if btype in {"table", "table_body"}:
            parts = [p for p in (*captions, content, *footnotes) if p]
            table_text = "\n".join(parts).strip()
            if table_text:
                elements.append(Element(type="table", text=table_text, page=page_no))
                md_parts.append(table_text)
            continue

        if btype in {"equation", "interline_equation", "formula"}:
            formula_text = _clean_formula(content)
            if formula_text:
                elements.append(Element(type="formula", text=formula_text, page=page_no))
                md_parts.append(formula_text)
            continue

        if btype in {"list", "index"}:
            items = block.get("items") or block.get("blocks") or block.get("children")
            lines: list[str] = []
            if isinstance(items, list) and items:
                for child in items:
                    child_text = (
                        str(child.get("content") or "").strip()
                        if isinstance(child, dict)
                        else str(child or "").strip()
                    )
                    if child_text:
                        lines.append(child_text if child_text.startswith(("-", "*", "+")) else f"- {child_text}")
            elif content:
                lines.append(content)
            joined = "\n".join(lines).strip()
            if joined:
                elements.append(Element(type="paragraph", text=joined, page=page_no))
                md_parts.append(joined)
            continue

        if btype in {"code", "algorithm", "code_body", "algorithm_body"}:
            code_body = content if content.startswith("```") else f"```\n{content}\n```" if content else ""
            parts = [p for p in (*captions, code_body, *footnotes) if p]
            joined = "\n".join(parts).strip()
            if joined:
                elements.append(Element(type="paragraph", text=joined, page=page_no))
                md_parts.append(joined)
            continue

        if btype in {"image", "chart", "figure", "image_body", "chart_body"}:
            has_complex_visual = True
            note_parts = [*captions, *footnotes]
            if content and not content.startswith("!["):
                note_parts.insert(0, content)
            if note_parts:
                caption_text = " ".join(note_parts).strip()
                visual_captions.append(caption_text)
                elements.append(Element(type="paragraph", text=caption_text, page=page_no))
                md_parts.append(caption_text)
            continue

        # Default prose / footnote / ref_text block
        if content:
            # MinerU escapes leading '-' in plain text blocks as '\-'; unescape clean list bullets
            cleaned = re.sub(r"^\\-\s+", "- ", content)
            elements.append(Element(type="paragraph", text=cleaned, page=page_no))
            md_parts.append(cleaned)

    markdown = "\n\n".join(part for part in md_parts if part.strip()).strip()
    return elements, markdown, has_complex_visual, tuple(visual_captions)


def parse_mineru_structured_json(
    structured: dict[str, Any],
    *,
    requested_pages: Iterable[int] | None = None,
    default_tier: str = "basic",
) -> dict[int, MineruPageOutput]:
    """Parse MinerU `structured_content.json` into per-physical-page results."""
    pages_raw = structured.get("pages")
    if not isinstance(pages_raw, list):
        raise ValueError("PDF_MINERU_INVALID_RESPONSE")
    ext = (structured.get("extensions") or {}).get("mineru") or {}
    tier = str(ext.get("tier") or default_tier)
    parse_mode = str(ext.get("parse_mode") or "auto")
    wanted = set(requested_pages) if requested_pages is not None else None

    outputs: dict[int, MineruPageOutput] = {}
    for index, page_obj in enumerate(pages_raw, start=1):
        if not isinstance(page_obj, dict):
            continue
        raw_idx = page_obj.get("page_idx")
        page_no = int(raw_idx) + 1 if isinstance(raw_idx, int) and raw_idx >= 0 else index
        if wanted is not None and page_no not in wanted:
            continue
        elements, raw_md, has_visual, captions = structured_page_to_elements(
            page_obj, fallback_page_number=page_no
        )
        normalized_md = (
            normalize_page_markdown(raw_md, page_no, f"mineru_{tier}") if raw_md else ""
        )
        outputs[page_no] = MineruPageOutput(
            page_number=page_no,
            tier=tier,
            parse_mode=parse_mode,
            markdown=normalized_md,
            elements=tuple(elements),
            has_complex_visual=has_visual,
            visual_captions=captions,
        )
    return outputs


async def parse_pdf_via_mineru_api(
    data: bytes,
    *,
    api_url: str,
    pages: Iterable[int],
    tier: str = "basic",
    api_key: str = "",
    timeout_seconds: float = 240.0,
    filename: str = "document.pdf",
) -> dict[int, MineruPageOutput]:
    """Submit selected PDF pages to an isolated `mineru-kit api-server` instance."""
    page_list = sorted({int(p) for p in pages})
    if not page_list:
        return {}
    base_url = api_url.rstrip("/")
    if not base_url:
        raise ValueError("PDF_MINERU_UNAVAILABLE")
    page_range = format_page_range(page_list)
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    payload = {
        "files": [
            {
                "file_name": filename,
                "bytes": len(data),
                "sha256sum": hashlib.sha256(data).hexdigest(),
                "page_range": page_range,
            }
        ],
        "output_formats": ["default"],
        "tier": tier,
    }
    if timeout_seconds <= 0:
        raise ValueError("PDF_INVALID_TIMEOUT")
    deadline = time.monotonic() + timeout_seconds
    http_timeout = httpx.Timeout(min(60.0, max(10.0, timeout_seconds)), connect=10.0)

    async with httpx.AsyncClient(
        base_url=base_url,
        timeout=http_timeout,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        state = {"task_id": None, "terminal": False}
        try:
            async with asyncio.timeout(timeout_seconds):
                return await _submit_and_read(client, payload, data, headers, page_list, tier,
                                              deadline, state)
        finally:
            # Cancellation and I/O failure must also release the remote CPU job.
            if state["task_id"] and not state["terminal"]:
                cleanup = asyncio.create_task(_cancel_task(client, state["task_id"], headers))
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    # Finish before the HTTP client's context exits, even if
                    # the owner receives a second cancellation.
                    await cleanup
                    raise


async def _cancel_task(client, task_id, headers):
    try:
        async with asyncio.timeout(3):
            response = await client.post(f"/v1/tasks/{task_id}/cancel", headers=headers)
            if response.status_code not in (404, 409):
                response.raise_for_status()
    except Exception as exc:
        log.warning("mineru_cancel_failed", task_id=task_id, error_type=type(exc).__name__)


async def _submit_and_read(client, payload, data, headers, page_list, tier, deadline, state):
    create_resp = await client.post("/v1/tasks", json=payload, headers=headers)
    if create_resp.status_code >= 400:
        raise ValueError("PDF_MINERU_TASK_REJECTED")
    task = create_resp.json()
    task_id = task.get("task_id")
    files = task.get("files") or []
    if not isinstance(task_id, str) or not task_id or not files:
        raise ValueError("PDF_MINERU_INVALID_RESPONSE")
    state["task_id"] = task_id
    file_entry = files[0]
    file_id = file_entry.get("file_id")
    if file_entry.get("status") == "waiting-file" or task.get("status") == "waiting-file":
        upload_info = file_entry.get("upload") or {}
        upload_url = upload_info.get("url") or f"/v1/tasks/{task_id}/uploads/{file_id}"
        upload_headers = {**headers, **(upload_info.get("headers") or {})}
        upload_headers.setdefault("Content-Type", "application/octet-stream")
        up_resp = await client.put(upload_url, content=data, headers=upload_headers)
        if up_resp.status_code >= 400:
            raise ValueError("PDF_MINERU_UPLOAD_FAILED")

    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("PDF_PAGE_RECOGNITION_TIMEOUT")
        status_resp = await client.get(f"/v1/tasks/{task_id}", headers=headers)
        if status_resp.status_code >= 400:
            raise ValueError("PDF_MINERU_STATUS_FAILED")
        snapshot = status_resp.json()
        status = snapshot.get("status")
        if status in {"completed", "partial"}:
            state["terminal"] = True
            file_snap = (snapshot.get("files") or [{}])[0]
            result_url = file_snap.get("result_url")
            if not isinstance(result_url, str) or not result_url:
                raise ValueError("PDF_MINERU_RESULT_MISSING")
            res_resp = await client.get(result_url, headers=headers)
            if res_resp.status_code >= 400:
                raise ValueError("PDF_MINERU_DOWNLOAD_FAILED")
            with zipfile.ZipFile(io.BytesIO(res_resp.content)) as zf:
                if "structured_content.json" not in zf.namelist():
                    raise ValueError("PDF_MINERU_STRUCTURED_MISSING")
                structured = json.loads(zf.read("structured_content.json").decode("utf-8"))
            return parse_mineru_structured_json(
                structured, requested_pages=page_list, default_tier=tier
            )
        if status in {"failed", "canceled"}:
            state["terminal"] = True
            raise ValueError("PDF_MINERU_PARSE_FAILED")
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)
