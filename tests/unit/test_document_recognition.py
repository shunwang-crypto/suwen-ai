from __future__ import annotations

import asyncio
import base64

import pymupdf
import pytest
from eduagents_core.document_recognition import (
    PdfRecognitionPolicy,
    inspect_pdf,
    recognize_pdf,
    render_pdf_page,
)
from eduagents_core.gateway import ChatResult

_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class FakeVisionGateway:
    def __init__(self, responses: list[str | Exception]):
        self.responses = responses
        self.requests = []

    async def chat(self, request):
        self.requests.append(request)
        response = self.responses[len(self.requests) - 1]
        if isinstance(response, Exception):
            raise response
        return ChatResult(
            text=response,
            model="fake-vision",
            tier="standard",
            prompt_tokens=1,
            completion_tokens=1,
            cost_cny=0,
            latency_ms=1,
            mode="stub",
        )


def _pdf(*kinds: str) -> bytes:
    document = pymupdf.open()
    for index, kind in enumerate(kinds, start=1):
        page = document.new_page(width=400, height=500)
        if kind == "native":
            page.insert_textbox(
                pymupdf.Rect(30, 90, 370, 450),
                (f"Page {index} complete native exercise text and formula x squared. " * 20),
                fontsize=11,
            )
        elif kind == "short":
            page.insert_textbox(
                pymupdf.Rect(30, 180, 370, 320),
                "Solve x + 2 = 5 and explain each algebraic step. " * 2,
                fontsize=11,
            )
        elif kind == "scanned":
            page.insert_image(page.rect, stream=_PNG)
        elif kind == "mixed":
            page.insert_text((30, 35), f"Page {index} title", fontsize=12)
            page.insert_image(pymupdf.Rect(20, 80, 380, 470), stream=_PNG)
        else:
            raise AssertionError(kind)
    data = document.tobytes()
    document.close()
    return data


def _text_pdf(text: str) -> bytes:
    document = pymupdf.open()
    page = document.new_page(width=400, height=500)
    page.insert_textbox(pymupdf.Rect(30, 90, 370, 450), text, fontsize=11)
    data = document.tobytes()
    document.close()
    return data


def _policy(**changes) -> PdfRecognitionPolicy:
    values = {
        "max_pages": 10,
        "max_vision_pages": 5,
        "vision_concurrency": 1,
        "page_timeout_seconds": 1,
        "document_timeout_seconds": 3,
    }
    return PdfRecognitionPolicy(**{**values, **changes})


def test_inspection_classifies_native_scanned_and_mixed_pages_independently():
    result = inspect_pdf(_pdf("native", "scanned", "mixed"), _policy())

    assert [page.extraction_method for page in result.pages] == [
        "native_text",
        "scanned",
        "mixed",
    ]
    assert [page.page_number for page in result.pages] == [1, 2, 3]
    assert result.pages[1].native_text_chars == 0
    assert result.pages[2].image_count == 1


@pytest.mark.asyncio
async def test_native_pdf_uses_text_layer_without_vision():
    gateway = FakeVisionGateway([])
    result = await recognize_pdf(
        _pdf("native"),
        policy=_policy(),
        gateway=gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )

    assert gateway.requests == []
    assert result.pages[0].extraction_method == "native_text"
    assert result.pages[0].vision_used is False
    assert "<!-- page: 1 -->" in result.markdown
    assert "complete native exercise" in result.markdown


@pytest.mark.asyncio
async def test_trusted_short_text_without_visuals_uses_native_without_vision():
    gateway = FakeVisionGateway([])
    inspection = inspect_pdf(_pdf("short"), _policy())
    assert inspection.pages[0].native_text_chars < 180
    assert inspection.pages[0].extraction_method == "native_text"

    result = await recognize_pdf(
        _pdf("short"),
        policy=_policy(),
        gateway=gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )

    assert gateway.requests == []
    assert result.pages[0].vision_used is False


@pytest.mark.parametrize("text", ["?" * 160, "\ufffd" * 160, "a" * 160])
def test_repeated_or_replacement_text_layer_is_not_trusted_as_native(text):
    result = inspect_pdf(_text_pdf(text), _policy())

    assert result.pages[0].extraction_method == "mixed"
    assert result.pages[0].warning_code == "PDF_NATIVE_TEXT_INCOMPLETE"


@pytest.mark.asyncio
async def test_scanned_and_mixed_pages_use_platform_vision_and_preserve_math():
    gateway = FakeVisionGateway(
        [
            "## 扫描题\n求 $x^2$。",
            "# Page 2 title\n\n计算：$$\\sum_{n=1}^{10} n$$",
        ]
    )
    result = await recognize_pdf(
        _pdf("scanned", "mixed"),
        policy=_policy(),
        gateway=gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )

    assert [page.extraction_method for page in result.pages] == ["scanned", "mixed"]
    assert all(page.vision_used for page in result.pages)
    assert all(request.credential_policy == "platform" for request in gateway.requests)
    assert all(request.model_override == "fake-vision" for request in gateway.requests)
    assert all(request.request_id.startswith("pdfocr-") for request in gateway.requests)
    assert len({request.request_id for request in gateway.requests}) == 2
    assert "$x^2$" in result.markdown
    assert "$$\\sum_{n=1}^{10} n$$" in result.markdown
    assert "<!-- page: 1 -->" in result.markdown
    assert "<!-- page: 2 -->" in result.markdown
    # mixed uses the whole-page visual transcription as the primary body; the
    # native title is not blindly concatenated a second time.
    assert result.pages[1].markdown.count("Page 2 title") == 1


@pytest.mark.asyncio
async def test_single_page_failure_is_bounded_and_other_pages_continue():
    gateway = FakeVisionGateway(["第一页正文", TimeoutError()])
    result = await recognize_pdf(
        _pdf("scanned", "scanned"),
        policy=_policy(),
        gateway=gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )

    assert [page.recognition_status for page in result.pages] == ["ready", "failed"]
    assert result.pages[1].error_code == "PDF_PAGE_RECOGNITION_TIMEOUT"
    assert result.warnings == ("PDF_PARTIAL_PAGE_FAILURE:2",)
    assert "第一页正文" in result.markdown


@pytest.mark.asyncio
async def test_all_visual_pages_failed_are_reported_without_partial_markdown():
    gateway = FakeVisionGateway([RuntimeError("first"), TimeoutError()])
    result = await recognize_pdf(
        _pdf("scanned", "scanned"),
        policy=_policy(),
        gateway=gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )

    assert result.successful_pages == ()
    assert [page.page_number for page in result.failed_pages] == [1, 2]
    assert result.warnings == ("PDF_PARTIAL_PAGE_FAILURE:1,2",)
    assert result.markdown == ""


class _OutOfOrderVisionGateway(FakeVisionGateway):
    async def chat(self, request):
        prompt = request.messages[0].content[0]["text"]
        page_number = int(prompt.split("第 ", 1)[1].split(" 页", 1)[0])
        await asyncio.sleep((4 - page_number) * 0.005)
        self.responses = [f"第 {page_number} 页识别结果"] * 3
        return await super().chat(request)


@pytest.mark.asyncio
async def test_page_request_ids_are_stable_across_retries_and_completion_order():
    data = _pdf("scanned", "scanned", "scanned")
    first_gateway = _OutOfOrderVisionGateway([])
    second_gateway = _OutOfOrderVisionGateway([])
    first = await recognize_pdf(
        data,
        policy=_policy(vision_concurrency=3),
        gateway=first_gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
        request_namespace="kb:doc:version:7",
    )
    second = await recognize_pdf(
        data,
        policy=_policy(vision_concurrency=3),
        gateway=second_gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
        request_namespace="kb:doc:version:7",
    )

    def ids_by_page(gateway):
        return {
            int(request.messages[0].content[0]["text"].split("第 ", 1)[1].split(" 页", 1)[0]): request.request_id
            for request in gateway.requests
        }

    first_ids = ids_by_page(first_gateway)
    second_ids = ids_by_page(second_gateway)
    assert [page.page_number for page in first.pages] == [1, 2, 3]
    assert [page.page_number for page in second.pages] == [1, 2, 3]
    assert len(set(first_ids.values())) == 3
    assert set(first_ids.values()) == set(second_ids.values())
    assert all("user-key" not in request_id for request_id in first_ids.values())


def test_render_pixel_limit_is_enforced_before_vision():
    with pytest.raises(ValueError, match="PDF_RENDER_PIXEL_LIMIT_EXCEEDED"):
        render_pdf_page(
            _pdf("native"),
            1,
            _policy(render_dpi=72, max_render_pixels=1_000),
        )


@pytest.mark.asyncio
async def test_page_and_visual_limits_fail_before_unbounded_calls():
    data = _pdf("scanned", "scanned")
    with pytest.raises(ValueError, match="PDF_PAGE_LIMIT_EXCEEDED"):
        inspect_pdf(data, _policy(max_pages=1))

    gateway = FakeVisionGateway([])
    with pytest.raises(ValueError, match="PDF_VISION_PAGE_LIMIT_EXCEEDED"):
        await recognize_pdf(
            data,
            policy=_policy(max_vision_pages=1),
            gateway=gateway,
            vision_model="fake-vision",
            tenant_id="tenant",
            user_id="user",
        )
    assert gateway.requests == []


def test_disguised_and_damaged_pdf_are_rejected_with_stable_codes():
    with pytest.raises(ValueError, match="PDF_FILE_TYPE_MISMATCH"):
        inspect_pdf(b"not a pdf", _policy())
    with pytest.raises(ValueError, match="PDF_DAMAGED"):
        inspect_pdf(b"%PDF-broken", _policy())


@pytest.mark.asyncio
async def test_mineru_basic_parses_complex_pages_without_default_vision_and_falls_back_on_error(monkeypatch):
    import io
    import json
    import zipfile

    import httpx
    from eduagents_core.document_recognition import mineru_client

    structured_payload = {
        "pages": [
            {
                "page_idx": 1,
                "blocks": [
                    {"type": "paragraph_title", "level": 2, "content": "2.1 矩阵与表格"},
                    {"type": "table", "content": "| A | B |\n| --- | --- |\n| 1 | 2 |"},
                    {"type": "equation", "content": "\\sum_{i=1}^{n} x_i"},
                ],
            }
        ],
        "extensions": {"mineru": {"tier": "basic", "parse_mode": "ocr"}},
    }
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("structured_content.json", json.dumps(structured_payload, ensure_ascii=False))
    zip_bytes = zip_buf.getvalue()
    mineru_calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        mineru_calls.append((request.method, request.url.path, request.content))
        if request.method == "POST" and request.url.path == "/v1/tasks":
            body = json.loads(request.content)
            return httpx.Response(
                202,
                json={
                    "task_id": "job_test_1",
                    "status": "waiting-file",
                    "files": [
                        {
                            "file_id": "file_1",
                            "file_name": body["files"][0]["file_name"],
                            "status": "waiting-file",
                            "upload": {"url": "http://mineru.local/v1/tasks/job_test_1/uploads/file_1"},
                        }
                    ],
                },
            )
        if request.method == "PUT":
            return httpx.Response(200, json={"status": "pending"})
        if request.method == "GET" and request.url.path == "/v1/tasks/job_test_1":
            return httpx.Response(
                200,
                json={
                    "task_id": "job_test_1",
                    "status": "completed",
                    "files": [{"file_id": "file_1", "status": "completed", "result_url": "/v1/files/file_1/content"}],
                },
            )
        if request.method == "GET" and request.url.path == "/v1/files/file_1/content":
            return httpx.Response(200, content=zip_bytes)
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        mineru_client.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(respond), **kw),
    )

    # Page 1 is plain native text (lightweight path); Page 2 is scanned (routed to MinerU Basic)
    gateway = FakeVisionGateway([])
    result = await recognize_pdf(
        _pdf("native", "scanned"),
        policy=_policy(mineru_api_url="http://mineru.local", max_vision_pages=1),
        gateway=gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )

    # Zero vision API calls made because page 1 used lightweight native text and page 2 used MinerU Basic
    assert gateway.requests == []
    assert result.pages[0].mineru_used is False
    assert result.pages[0].parser_tier == "lightweight"
    assert result.pages[1].mineru_used is True
    assert result.pages[1].parser_tier == "basic"
    assert result.pages[1].vision_used is False
    assert [el.type for el in result.pages[1].elements] == ["heading", "table", "formula"]
    assert all(el.page == 2 for el in result.pages[1].elements)
    # Verify only page 2 was sent in page_range to MinerU
    post_payload = json.loads(mineru_calls[0][2])
    assert post_payload["files"][0]["page_range"] == "2"

    # When MinerU service fails, vision fallback activates seamlessly
    def broken_respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    monkeypatch.setattr(
        mineru_client.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(broken_respond), **kw),
    )
    fallback_gateway = FakeVisionGateway(["## 视觉兜底识别成功"])
    fallback_result = await recognize_pdf(
        _pdf("native", "scanned"),
        policy=_policy(mineru_api_url="http://mineru.local", max_vision_pages=1),
        gateway=fallback_gateway,
        vision_model="fake-vision",
        tenant_id="tenant",
        user_id="user",
    )
    assert len(fallback_gateway.requests) == 1
    assert fallback_result.pages[1].vision_used is True
    assert fallback_result.pages[1].mineru_used is False
    assert "视觉兜底识别成功" in fallback_result.markdown


@pytest.mark.asyncio
async def test_lightweight_native_pdf_preserves_font_size_heading_hierarchy():
    doc = pymupdf.open()
    page = doc.new_page(width=500, height=700)
    page.insert_text((40, 80), "Chapter 1 Differential Calculus", fontsize=18)
    page.insert_text((40, 115), "1.1 Critical Points and Monotonicity", fontsize=14)
    page.insert_textbox(
        pymupdf.Rect(40, 140, 460, 520),
        (
            "Let f be continuous on [a, b] and differentiable on (a, b). "
            "If the first derivative remains strictly positive on (a, b), then f is strictly increasing. "
        )
        * 6,
        fontsize=11,
    )
    data = doc.tobytes()
    doc.close()

    result = await recognize_pdf(
        data,
        policy=_policy(mineru_api_url="http://mineru.local"),
        gateway=FakeVisionGateway([]),
        vision_model="",
        tenant_id="tenant",
        user_id="user",
    )
    assert result.pages[0].parser_tier == "lightweight"
    assert result.pages[0].mineru_used is False
    assert "# Chapter 1 Differential Calculus" in result.markdown
    assert "## 1.1 Critical Points and Monotonicity" in result.markdown


@pytest.mark.parametrize("text", ["√", "𝑑以", "qᵀk / √d", "x = y + z"])
def test_native_math_fragments_are_not_section_headings(text):
    from eduagents_core.document_recognition.pdf import _is_math_fragment
    assert _is_math_fragment(text)


@pytest.mark.parametrize("text", ["10.2 点积注意力", "矩阵 Q ∈ R 的性质", "Scaled Dot-Product Attention", "Equation x = y"])
def test_descriptive_headings_with_math_remain_headings(text):
    from eduagents_core.document_recognition.pdf import _is_math_fragment
    assert not _is_math_fragment(text)


@pytest.mark.parametrize("text", ["𝑄𝐾ᵀ / 𝑑", r"\mathrm{probability}(x)", r"\operatorname{rank}(A)"])
def test_general_math_notation_routes_to_structured_pdf_parser(text):
    from eduagents_core.document_recognition.mineru_client import page_needs_basic_mode

    assert page_needs_basic_mode(
        extraction_method="native_text", native_text=text, image_count=0, drawing_count=0
    )


def test_native_pdf_font_sizes_do_not_turn_a_radical_into_a_heading():
    from eduagents_core.document_recognition.pdf import _extract_lightweight_markdown
    class Page:
        def get_text(self, *_args, **_kwargs):
            return {"blocks": [{"type": 0, "lines": [
                {"spans": [{"size": 18, "text": "注意力评分函数"}]},
            ]}, {"type": 0, "lines": [
                {"spans": [{"size": 10, "text": "This is a complete paragraph explaining the scoring function and variance."}]},
                {"spans": [{"size": 22, "text": "√"}]},
                {"spans": [{"size": 18, "text": "𝑑以"}]},
            ]}]}
    markdown = _extract_lightweight_markdown(Page(), "fallback")
    assert "# 注意力评分函数" in markdown
    assert not any(line.startswith("#") and ("√" in line or "𝑑以" in line) for line in markdown.splitlines())
    assert "√" in markdown and "𝑑以" in markdown
