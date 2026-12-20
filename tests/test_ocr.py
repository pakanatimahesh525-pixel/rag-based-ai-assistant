"""OCR tests: scanned (image-only) PDFs are read, indexed, and used in Document AI."""

from __future__ import annotations

import pytest
from pypdf import PdfReader

from backend import chat as chat_module
from backend.database import DocumentChunk
from backend.pdf_processor import PDFProcessingError, extract_pdf_pages, ocr_available
from tests.conftest import HELIOS_PAGE_ONE, HELIOS_PAGE_TWO, events_named, parse_sse
from tests.pdf_fixture import build_blank_image_pdf, build_image_pdf, build_pdf, render_pdf_pages

pytestmark = pytest.mark.skipif(not ocr_available(), reason="OCR packages are not installed")


def _scanned_pdf(text: str, dpi: int = 200) -> bytes:
    """Render a text page to an image and wrap it in a PDF with no text layer."""
    return build_image_pdf(render_pdf_pages(build_pdf([text]), dpi=dpi))


def _headers(token):
    return {"X-CSRF-Token": token, "Accept": "application/json"}


def test_scanned_pdf_has_no_text_layer_and_is_read_with_ocr(tmp_path):
    pdf_bytes = _scanned_pdf(HELIOS_PAGE_ONE)
    pdf_path = tmp_path / "scanned_manual.pdf"
    pdf_path.write_bytes(pdf_bytes)

    reader = PdfReader(str(pdf_path))
    assert not (reader.pages[0].extract_text() or "").strip()

    progress = []
    pages, _table_count = extract_pdf_pages(pdf_path, on_progress=lambda done, total: progress.append((done, total)))
    assert len(pages) == 1
    assert pages[0]["page"] == 1
    assert pages[0]["ocr"] is True
    assert progress

    text = pages[0]["text"].lower()
    assert "helios" in text
    assert "solar sails" in text
    assert "arden" in text
    assert "2031" in text


def test_ocr_reads_text_near_the_top_edge(tmp_path):
    text = (
        "Helios Project Handbook. The Helios solar array was launched in March 2024 from the "
        "Kourou spaceport. Its main mission is to beam clean energy to remote research "
        "stations. The project cost 42 million euros and is led by Dr. Elena Vasquez."
    )
    pdf_path = tmp_path / "scan_top_line.pdf"
    pdf_path.write_bytes(_scanned_pdf(text))

    pages, _table_count = extract_pdf_pages(pdf_path)
    assert pages[0]["ocr"] is True
    joined = " ".join(pages[0]["text"].split())
    assert "Helios Project Handbook" in joined
    assert "March 2024" in joined
    assert "42 million euros" in joined


def test_ocr_can_be_disabled_and_has_a_page_limit(tmp_path):
    pdf_path = tmp_path / "scanned.pdf"
    pdf_path.write_bytes(_scanned_pdf(HELIOS_PAGE_ONE, dpi=150))

    with pytest.raises(PDFProcessingError) as disabled:
        extract_pdf_pages(pdf_path, ocr=False)
    assert "OCR is turned off" in str(disabled.value)

    two_pages = tmp_path / "two_scans.pdf"
    two_pages.write_bytes(build_image_pdf(render_pdf_pages(build_pdf([HELIOS_PAGE_ONE, HELIOS_PAGE_TWO]), dpi=150)))
    with pytest.raises(PDFProcessingError) as limited:
        extract_pdf_pages(two_pages, ocr_max_pages=1)
    assert "2 scanned pages" in str(limited.value)
    assert "OCR_MAX_PAGES" in str(limited.value)


def test_blank_scanned_pdf_reports_no_readable_text(tmp_path):
    pdf_path = tmp_path / "blank_scan.pdf"
    pdf_path.write_bytes(build_blank_image_pdf())

    with pytest.raises(PDFProcessingError) as error:
        extract_pdf_pages(pdf_path)
    assert "even with OCR" in str(error.value)


def test_text_pages_are_not_sent_to_ocr(tmp_path):
    pdf_path = tmp_path / "text.pdf"
    pdf_path.write_bytes(build_pdf([HELIOS_PAGE_ONE]))

    pages, _table_count = extract_pdf_pages(pdf_path)
    assert pages[0]["ocr"] is False
    assert "solar sails" in pages[0]["text"]


def test_scanned_upload_is_indexed_and_answers_with_citations(
    app, client, register_user, csrf, upload_pdf, monkeypatch
):
    register_user(client)
    token = csrf(client)
    scanned = _scanned_pdf(HELIOS_PAGE_TWO)

    response = upload_pdf(scanned, name="scanned_manual.pdf", token=token)
    assert response.status_code == 202, response.get_data(as_text=True)
    doc_id = response.get_json()["documents"][0]["id"]

    documents = client.get("/api/documents").get_json()["documents"]
    document = next(doc for doc in documents if doc["id"] == doc_id)
    assert document["status"] == "completed", document.get("error")
    assert document["page_count"] == 1
    assert document["chunk_count"] >= 1

    with app.app_context():
        chunks = DocumentChunk.query.filter_by(document_id=doc_id).all()
        joined = " ".join(chunk.content for chunk in chunks).lower()
        assert "saltcore" in joined
        assert "ninety minutes" in joined
        assert all(len(chunk.embedding) == 384 * 4 for chunk in chunks)

    captured = []

    def fake_stream(messages):
        captured.append(messages)
        yield "The Helios battery uses SaltCore [1]."

    monkeypatch.setattr(chat_module, "stream_llm_tokens", fake_stream)
    stream = client.post(
        "/api/chat/stream",
        json={"message": "Which battery chemistry does the Helios battery use?", "mode": "document"},
        headers=_headers(token),
    )
    assert stream.status_code == 200
    events = parse_sse(stream.get_data(as_text=True))
    sources = events_named(events, "sources")[0]["sources"]
    assert any(source["document_name"] == "scanned_manual.pdf" and source["page"] == 1 for source in sources)

    assert len(captured) == 1
    assert "SaltCore" in captured[0][0].content
    assert "scanned_manual.pdf" in captured[0][0].content
    answer = events_named(events, "done")[0]["assistant_message"]
    assert answer["status"] == "complete"
    assert answer["content"] == "The Helios battery uses SaltCore [1]."


def test_ocr_can_be_turned_off_in_app_config(app, client, register_user, csrf, upload_pdf):
    register_user(client)
    token = csrf(client)
    original = app.config["OCR_ENABLED"]
    app.config["OCR_ENABLED"] = False
    try:
        response = upload_pdf(_scanned_pdf(HELIOS_PAGE_ONE, dpi=150), name="scan_off.pdf", token=token)
        assert response.status_code == 202
        doc_id = response.get_json()["documents"][0]["id"]
        documents = client.get("/api/documents").get_json()["documents"]
        document = next(doc for doc in documents if doc["id"] == doc_id)
        assert document["status"] == "failed"
        assert "OCR is turned off" in document["error"]
    finally:
        app.config["OCR_ENABLED"] = original


def test_failed_scan_can_be_retried_after_enabling_ocr(app, client, register_user, csrf, upload_pdf):
    register_user(client)
    token = csrf(client)
    headers = _headers(token)
    original = app.config["OCR_ENABLED"]
    app.config["OCR_ENABLED"] = False
    try:
        response = upload_pdf(_scanned_pdf(HELIOS_PAGE_ONE, dpi=150), name="scan_retry.pdf", token=token)
        assert response.status_code == 202
        doc_id = response.get_json()["documents"][0]["id"]
        document = next(
            doc for doc in client.get("/api/documents").get_json()["documents"] if doc["id"] == doc_id
        )
        assert document["status"] == "failed"
    finally:
        app.config["OCR_ENABLED"] = original

    retried = client.post(f"/api/documents/{doc_id}/retry", headers=headers)
    assert retried.status_code == 202, retried.get_data(as_text=True)
    assert retried.get_json()["document"]["id"] == doc_id
    assert retried.get_json()["document"]["status"] == "processing"

    document = next(
        doc for doc in client.get("/api/documents").get_json()["documents"] if doc["id"] == doc_id
    )
    assert document["status"] == "completed", document.get("error")
    assert document["error"] is None
    assert document["progress"] == 100
    assert document["page_count"] == 1
    assert document["chunk_count"] >= 1

    with app.app_context():
        chunks = DocumentChunk.query.filter_by(document_id=doc_id).all()
        joined = " ".join(chunk.content for chunk in chunks).lower()
        assert "solar sails" in joined
        assert "arden" in joined

    # A completed document cannot be retried again.
    again = client.post(f"/api/documents/{doc_id}/retry", headers=headers)
    assert again.status_code == 400
    assert again.get_json()["code"] == "not_failed"
