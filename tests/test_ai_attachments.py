"""Tests for AI agent attachments: extraction, per-model capabilities, request parsing."""

from __future__ import annotations

import base64
import io
import uuid

import pytest
from litestar import Litestar, post
from litestar.connection import Request
from litestar.testing import TestClient

from app.ai.attachments import (
    Attachment,
    build_user_content,
    extract_text,
    process_attachments,
)
from app.api.errors import ValidationError
from app.infrastructure.config import Settings

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def _minimal_pdf(text: str) -> bytes:
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] "
        "/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        None,
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET"
    objs[3] = f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream"
    out = b"%PDF-1.4\n"
    offsets = []
    for i, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out


def _docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph("Onboarding policy")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Day"
    table.rows[0].cells[1].text = "Task"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Staff"
    ws.append(["name", "dept"])
    ws.append(["Anna", "Sales, EU"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _pptx() -> bytes:
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "Quarterly goals"
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


class TestExtraction:
    def test_text_utf8_and_cp1251(self):
        assert extract_text("a.txt", "привет".encode("utf-8"), max_chars=100) == "привет"
        assert extract_text("a.csv", "привет".encode("cp1251"), max_chars=100) == "привет"

    def test_truncation(self):
        out = extract_text("a.txt", b"x" * 50, max_chars=10)
        assert out.startswith("x" * 10) and "truncated" in out

    def test_pdf(self):
        assert "Hello PDF" in extract_text("a.pdf", _minimal_pdf("Hello PDF"), max_chars=1000)

    def test_docx_includes_tables(self):
        out = extract_text("a.docx", _docx(), max_chars=1000)
        assert "Onboarding policy" in out and "Day | Task" in out

    def test_xlsx_quotes_commas(self):
        out = extract_text("a.xlsx", _xlsx(), max_chars=1000)
        assert "[sheet Staff]" in out and 'Anna,"Sales, EU"' in out

    def test_pptx(self):
        assert "Quarterly goals" in extract_text("a.pptx", _pptx(), max_chars=1000)

    def test_corrupt_file_is_validation_error(self):
        with pytest.raises(ValidationError):
            extract_text("a.docx", b"not a zip", max_chars=100)


class TestCapabilities:
    def test_defaults(self):
        s = _settings()
        assert s.ai_capabilities_for("gpt-6-luna") == ["text", "documents", "images"]
        assert s.ai_capabilities_for("glm-5.3") == ["text", "documents"]
        assert s.ai_capabilities_for("unknown") == ["text"]

    def test_env_json_override(self, monkeypatch):
        monkeypatch.setenv("AI_MODEL_CAPABILITIES", '{"glm-5.3": ["images"]}')
        assert _settings().ai_capabilities_for("glm-5.3") == ["text", "images"]

    @pytest.mark.asyncio
    async def test_image_rejected_for_text_documents_model(self):
        s = _settings()
        with pytest.raises(ValidationError) as exc:
            await process_attachments(
                [Attachment("p.png", PNG_1PX)],
                capabilities=s.ai_capabilities_for("glm-5.3"),
                model="glm-5.3",
                settings=s,
            )
        assert "does not accept images" in exc.value.detail

    @pytest.mark.asyncio
    async def test_document_rejected_for_text_only_model(self):
        s = _settings()
        with pytest.raises(ValidationError):
            await process_attachments(
                [Attachment("a.txt", b"hi")], capabilities=["text"], model="m", settings=s
            )

    @pytest.mark.asyncio
    async def test_image_and_document_build_multimodal_content(self):
        s = _settings()
        processed = await process_attachments(
            [Attachment("p.png", PNG_1PX), Attachment("a.txt", b"hello")],
            capabilities=s.ai_capabilities_for("gpt-6-luna"),
            model="gpt-6-luna",
            settings=s,
        )
        content = build_user_content("Summarize", processed)
        assert isinstance(content, list)
        assert content[0]["type"] == "text"
        assert 'name="a.txt"' in content[0]["text"] and "hello" in content[0]["text"]
        assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
        assert build_user_content("hi", None) == "hi"

    @pytest.mark.asyncio
    async def test_limits_and_unknown_types(self):
        s = _settings(ai_attachments_max_files=1, ai_attachment_max_file_size_bytes=5)
        caps = ["text", "documents", "images"]
        with pytest.raises(ValidationError):  # too many
            await process_attachments(
                [Attachment("a.txt", b"1"), Attachment("b.txt", b"2")],
                capabilities=caps, model="m", settings=s,
            )
        with pytest.raises(ValidationError):  # too large
            await process_attachments(
                [Attachment("a.txt", b"123456")], capabilities=caps, model="m", settings=s
            )
        with pytest.raises(ValidationError) as exc:  # legacy format hint
            await process_attachments(
                [Attachment("a.doc", b"1")], capabilities=caps, model="m", settings=s
            )
        assert ".docx" in exc.value.detail
        with pytest.raises(ValidationError):  # fake image
            await process_attachments(
                [Attachment("a.png", b"1")], capabilities=caps, model="m", settings=s
            )


class TestRequestParsing:
    def _client(self):
        from app.api.ai_controller import _read_execute_request
        from app.api.errors import AppError
        from app.api.exception_handlers import app_error_handler

        @post("/t")
        async def handler(request: Request) -> dict:
            data, files = await _read_execute_request(request)
            return {
                "prompt": data.prompt,
                "model": data.model,
                "action_type": data.action_type.value,
                "files": [f.filename for f in files],
            }

        return TestClient(Litestar([handler], exception_handlers={AppError: app_error_handler}))

    def test_multipart(self):
        with self._client() as c:
            r = c.post(
                "/t",
                data={"prompt": "go", "model": "glm-5.3"},
                files=[("files", ("a.txt", b"hi", "text/plain")), ("files", ("b.csv", b"1", "text/csv"))],
            )
        assert r.json() == {
            "prompt": "go",
            "model": "glm-5.3",
            "action_type": "agent",
            "files": ["a.txt", "b.csv"],
        }

    def test_json_still_works(self):
        with self._client() as c:
            r = c.post("/t", json={"prompt": "go"})
        assert r.json() == {"prompt": "go", "model": None, "action_type": "agent", "files": []}

    def test_multipart_scenario_fields(self):
        with self._client() as c:
            r = c.post(
                "/t",
                data={"action_type": "lesson_summary", "lesson_id": str(uuid.uuid4())},
                files=[("files", ("a.txt", b"hi", "text/plain"))],
            )
        assert r.json()["action_type"] == "lesson_summary"
        assert r.json()["prompt"] is None

    def test_unknown_action_type_is_422(self):
        with self._client() as c:
            r = c.post("/t", json={"action_type": "drop_tables", "prompt": "x"})
        assert r.status_code == 422

    def test_prompt_is_required_by_the_agent_scenario_not_by_parsing(self):
        from app.ai.scenarios import ActionType, ScenarioRequestError, validate_request

        with self._client() as c:
            r = c.post("/t", data={"model": "x"}, files=[("files", ("a.txt", b"hi", "text/plain"))])
        assert r.json()["prompt"] is None
        with pytest.raises(ScenarioRequestError):
            validate_request(
                action_type=ActionType.AGENT, prompt=None, lesson_id=None,
                block_id=None, block_type=None, conversation_id=None,
            )


class TestSessionAuditAndEvents:
    @pytest.mark.asyncio
    async def test_session_start_emits_event_and_audit_with_attachment_metadata(self, monkeypatch):
        import uuid

        from app.ai import service

        class FakeSession:
            def add(self, obj):
                obj.id = uuid.uuid4()

            async def flush(self):
                pass

            async def commit(self):
                pass

        class FakeFactory:
            def __call__(self):
                return self

            async def __aenter__(self):
                return FakeSession()

            async def __aexit__(self, *exc):
                return False

        events, audits = [], []

        async def fake_emit(session, **kw):
            events.append(kw)

        async def fake_audit(session, **kw):
            audits.append(kw)

        monkeypatch.setattr(service, "get_session_factory", lambda: FakeFactory())
        monkeypatch.setattr(service, "emit_event", fake_emit)
        monkeypatch.setattr(service, "record_action", fake_audit)

        items = [{"name": "a.pdf", "kind": "documents", "size_bytes": 10}]
        result = await service.create_ai_session(
            organization_id=uuid.uuid4(),
            actor_id=uuid.uuid4(),
            prompt="hi",
            model="gpt-6-luna",
            attachments=items,
        )

        assert events[0]["event_type"] == "ai.session.started"
        assert events[0]["payload"]["attachments_count"] == 1
        assert events[0]["payload"]["attachments"] == items
        assert audits[0]["action"] == "ai.session.started"
        assert audits[0]["target_type"] == "ai_session"
        assert str(audits[0]["target_id"]) == result["id"]
        assert audits[0]["metadata"] == {
            "model": "gpt-6-luna",
            "action_type": "agent",
            "attachments": items,
        }

    @pytest.mark.asyncio
    async def test_processed_attachments_carry_metadata_not_content(self):
        s = _settings()
        processed = await process_attachments(
            [Attachment("a.txt", b"secret"), Attachment("p.png", PNG_1PX)],
            capabilities=["text", "documents", "images"],
            model="m",
            settings=s,
        )
        assert processed.items == [
            {"name": "a.txt", "kind": "documents", "size_bytes": 6},
            {"name": "p.png", "kind": "images", "size_bytes": len(PNG_1PX)},
        ]
