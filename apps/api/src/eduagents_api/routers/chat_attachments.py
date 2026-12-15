from __future__ import annotations

import asyncio
import os
import signal
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from eduagents_core.config import get_settings
from eduagents_core.logging import get_logger
from eduagents_core.parsing.base import ParsedDocument
from eduagents_core.parsing.registry import get_parser
from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from sqlalchemy import delete, func, select

from ..db import tenant_session
from ..deps import AuthContext, api_rate_limited, get_app_settings
from ..models import ChatAttachment
from ..schemas import ChatAttachmentOut
from ..uploads import read_chat_attachment

router = APIRouter(prefix="/api/chat/attachments", tags=["chat"])
log = get_logger("chat_attachments")

_DOCUMENT_SUFFIXES = {".pdf", ".docx", ".pptx", ".md", ".txt"}
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_MIME_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_MAGIC = {
    ".pdf": (b"%PDF",),
    ".docx": (b"PK\x03\x04",),
    ".pptx": (b"PK\x03\x04",),
    ".png": (b"\x89PNG\r\n\x1a\n",),
    ".jpg": (b"\xff\xd8\xff",),
    ".jpeg": (b"\xff\xd8\xff",),
    ".webp": (b"RIFF",),
}


def safe_attachment_filename(value: str | None) -> str:
    """文件名净化具名入口 (chat_attachments 与 error_imports 共用, 消跨路由私有依赖)。"""
    name = Path((value or "attachment").replace("\\", "/")).name.strip().replace("\x00", "")
    name = name.replace("\r", "").replace("\n", "")
    return (name or "attachment")[:255]


def validate_attachment_file(filename: str, data: bytes, *, vision_enabled: bool) -> tuple[str, str]:
    """类型/魔数校验具名入口 (chat_attachments 与 error_imports 共用)。"""
    suffix = Path(filename).suffix.lower()
    if suffix in _IMAGE_SUFFIXES:
        if not vision_enabled:
            raise HTTPException(status_code=503, detail="VISION_MODEL_UNAVAILABLE")
        kind = "image"
    elif suffix in _DOCUMENT_SUFFIXES:
        kind = "document"
    else:
        raise HTTPException(status_code=400, detail="UNSUPPORTED_CHAT_ATTACHMENT_TYPE")
    signatures = _MAGIC.get(suffix)
    if signatures and not any(data.startswith(magic) for magic in signatures):
        raise HTTPException(status_code=400, detail="FILE_SIGNATURE_MISMATCH")
    if suffix == ".webp" and data[8:12] != b"WEBP":
        raise HTTPException(status_code=400, detail="FILE_SIGNATURE_MISMATCH")
    if suffix in {".docx", ".pptx"}:
        from ..resource_utils import validate_office_archive

        validate_office_archive(suffix, data)
    if suffix in {".md", ".txt"}:
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(status_code=400, detail="FILE_SIGNATURE_MISMATCH") from None
    return kind, _MIME_TYPES[suffix]


def _render_document(parsed: ParsedDocument) -> str:
    parts: list[str] = []
    current_page: int | None = None
    for element in parsed.elements:
        if element.page is not None and element.page != current_page:
            current_page = element.page
            parts.append(f"\n[第 {current_page} 页]\n")
        if element.type == "heading":
            parts.append(f"{'#' * max(1, min(element.level or 2, 6))} {element.text}")
        else:
            parts.append(element.text)
    return "\n\n".join(part for part in parts if part.strip()).strip()


_SUBPROCESS_PARSE_CODE = """
import asyncio
import os
import signal
import sys
from pathlib import Path

# Keep the result pipe separate from Python and native-library diagnostics.
_OUTPUT = os.fdopen(os.dup(sys.stdout.fileno()), "wb", buffering=0)
os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

from eduagents_core.config import get_settings
from eduagents_core.document_recognition import PdfRecognitionPolicy, recognize_pdf
from eduagents_core.parsing.base import Element, ParsedDocument, ParseError
from eduagents_core.parsing.registry import get_parser
from eduagents_api.routers.chat_attachments import _render_document

async def _recognize(data, policy):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await recognize_pdf(data, policy=policy, gateway=None, vision_model="",
                                   tenant_id="attachment", user_id="attachment")
    finally:
        loop.remove_signal_handler(signal.SIGTERM)

def _output(text):
    if len(text) > int(sys.argv[3]):
        return 4
    _OUTPUT.write(text.encode("utf-8"))
    return 0

def _main() -> int:
    path = Path(sys.argv[1])
    suffix = sys.argv[2]
    try:
        if suffix == ".pdf":
            settings = get_settings()
            policy = PdfRecognitionPolicy.from_settings(settings)
            if policy.mineru_api_url.strip() and policy.mineru_basic_enabled:
                result = asyncio.run(_recognize(path.read_bytes(), policy))
                elements: list[Element] = []
                for page in result.pages:
                    if page.recognition_status != "ready":
                        continue
                    if page.elements:
                        elements.extend(page.elements)
                    elif page.markdown.strip():
                        md_parser = get_parser(".md")
                        tmp_md = path.with_suffix(".page.md")
                        try:
                            tmp_md.write_text(page.markdown, encoding="utf-8")
                            sub = md_parser.parse(tmp_md)
                            for el in sub.elements:
                                elements.append(
                                    Element(type=el.type, text=el.text, page=page.page_number, level=el.level)
                                )
                        finally:
                            tmp_md.unlink(missing_ok=True)
                if elements:
                    text = _render_document(ParsedDocument(elements=elements, page_count=result.page_count))
                    return _output(text)
        parsed = get_parser(suffix).parse(path)
    except ParseError:
        return 2
    except Exception:
        return 3
    text = _render_document(parsed)
    return _output(text)

raise SystemExit(_main())
"""


async def _stop_parse_process(proc):
    if proc.returncode is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=5)
    except TimeoutError:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()


async def _parse_output(stream, limit, *, discard_overflow=False):
    result = bytearray()
    while block := await stream.read(65536):
        if len(result) + len(block) > limit:
            if not discard_overflow:
                raise HTTPException(status_code=413, detail="CHAT_ATTACHMENT_TEXT_TOO_LARGE")
            result.extend(block[:max(0, limit - len(result))])
        else:
            result.extend(block)
    return bytes(result)


async def extract_attachment_document(filename: str, data: bytes, max_chars: int) -> str:
    """文档解析提取具名入口 (独立子进程隔离执行，不在 FastAPI 请求线程内直接解析文档)。"""
    suffix = Path(filename).suffix.lower()
    get_parser(suffix)
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", _SUBPROCESS_PARSE_CODE, str(tmp_path), suffix, str(max_chars),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        # Use the configured document deadline, including MinerU's own deadline.
        async with asyncio.timeout(get_settings().pdf_document_timeout_seconds):
            stdout, stderr, _ = await asyncio.gather(
                _parse_output(proc.stdout, max_chars * 4 + 65536),
                _parse_output(proc.stderr, 16384, discard_overflow=True), proc.wait(),
            )
    except TimeoutError:
        raise HTTPException(status_code=408, detail="CHAT_ATTACHMENT_PARSE_TIMEOUT") from None
    except OSError as exc:
        log.warning("attachment_parser_unavailable", error_type=type(exc).__name__)
        raise HTTPException(status_code=503, detail="CHAT_ATTACHMENT_PARSER_UNAVAILABLE") from None
    finally:
        try:
            if proc is not None:
                cleanup = asyncio.create_task(_stop_parse_process(proc))
                await asyncio.shield(cleanup)
        finally:
            tmp_path.unlink(missing_ok=True)
    if proc.returncode == 4:
        raise HTTPException(status_code=413, detail="CHAT_ATTACHMENT_TEXT_TOO_LARGE")
    if proc.returncode != 0:
        log.warning("attachment_parse_failed", suffix=suffix, exit_code=proc.returncode,
                    stderr_bytes=len(stderr))
        raise HTTPException(status_code=422, detail="CHAT_ATTACHMENT_PARSE_FAILED")
    text = stdout.decode("utf-8", errors="replace").strip()
    if not text:
        raise HTTPException(status_code=422, detail="CHAT_ATTACHMENT_EMPTY_TEXT")
    if len(text) > max_chars:
        raise HTTPException(status_code=413, detail="CHAT_ATTACHMENT_TEXT_TOO_LARGE")
    return text


def _out(row: ChatAttachment) -> ChatAttachmentOut:
    return ChatAttachmentOut(
        id=row.id,
        filename=row.filename,
        mime_type=row.mime_type,
        kind=row.kind,
        size_bytes=row.size_bytes,
        created_at=row.created_at,
    )


@router.get("/capabilities")
async def attachment_capabilities(settings=Depends(get_app_settings)):
    return {
        "max_file_mb": settings.max_chat_attachment_mb,
        "max_files_per_message": settings.max_chat_attachments_per_message,
        "document_suffixes": sorted(_DOCUMENT_SUFFIXES),
        "image_suffixes": sorted(_IMAGE_SUFFIXES) if settings.routing_vision_enabled else [],
        "vision_enabled": settings.routing_vision_enabled,
        "thinking_enabled": bool(settings.strong_api_key and settings.strong_model),
        "web_search_enabled": bool(settings.tavily_api_key),
    }


@router.post("", response_model=ChatAttachmentOut, status_code=201)
async def upload_chat_attachment(
    file: UploadFile,
    request: Request,
    ctx: AuthContext = Depends(api_rate_limited),
    settings=Depends(get_app_settings),
):
    filename = safe_attachment_filename(file.filename)
    data = await read_chat_attachment(file, settings)
    kind, mime_type = validate_attachment_file(
        filename, data, vision_enabled=settings.routing_vision_enabled
    )

    # Bound rows are lifecycle-owned by their message. Cap unbound uploads to
    # prevent abandoned composer selections from becoming unlimited storage.
    stale_ids: list[uuid.UUID] = []
    async with tenant_session(ctx.tenant_id) as session:
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        stale_ids = list(
            (
                await session.scalars(
                    select(ChatAttachment.id).where(
                        ChatAttachment.user_id == ctx.user_id,
                        ChatAttachment.message_id.is_(None),
                        ChatAttachment.created_at < cutoff,
                    )
                )
            ).all()
        )
        if stale_ids:
            await session.execute(
                delete(ChatAttachment).where(ChatAttachment.id.in_(stale_ids))
            )
        pending = await session.scalar(
            select(func.count())
            .select_from(ChatAttachment)
            .where(
                ChatAttachment.user_id == ctx.user_id,
                ChatAttachment.message_id.is_(None),
            )
        )
        if (pending or 0) >= 20:
            raise HTTPException(status_code=429, detail="TOO_MANY_PENDING_ATTACHMENTS")
    for stale_id in stale_ids:
        await request.app.state.storage.delete_prefix(
            f"{ctx.tenant_id}/chat-attachments/{stale_id}"
        )

    extracted_text = None
    if kind == "document":
        extracted_text = await extract_attachment_document(
            filename, data, settings.max_chat_attachment_text_chars
        )

    attachment_id = uuid.uuid4()
    storage_prefix = f"{ctx.tenant_id}/chat-attachments/{attachment_id}"
    storage_key = f"{storage_prefix}/{filename}"
    await request.app.state.storage.save(storage_key, data)
    try:
        async with tenant_session(ctx.tenant_id) as session:
            row = ChatAttachment(
                id=attachment_id,
                tenant_id=ctx.tenant_id,
                user_id=ctx.user_id,
                filename=filename,
                mime_type=mime_type,
                kind=kind,
                size_bytes=len(data),
                storage_key=storage_key,
                extracted_text=extracted_text,
            )
            session.add(row)
            await session.flush()
            return _out(row)
    except BaseException:
        await request.app.state.storage.delete_prefix(storage_prefix)
        raise


@router.delete("/{attachment_id}", status_code=204)
async def delete_chat_attachment(
    attachment_id: uuid.UUID,
    request: Request,
    ctx: AuthContext = Depends(api_rate_limited),
):
    async with tenant_session(ctx.tenant_id) as session:
        row = await session.get(ChatAttachment, attachment_id)
        if row is None or row.user_id != ctx.user_id or row.message_id is not None:
            raise HTTPException(status_code=404, detail="NOT_FOUND")
        storage_prefix = f"{ctx.tenant_id}/chat-attachments/{row.id}"
        await request.app.state.storage.delete_prefix(storage_prefix)
        await session.execute(delete(ChatAttachment).where(ChatAttachment.id == row.id))
