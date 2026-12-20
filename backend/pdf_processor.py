"""PDF extraction, chunking, embedding, and background processing."""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

from flask import current_app
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pypdf import PdfReader

from backend.database import Document, DocumentChunk, db, utcnow
from backend.embeddings import get_embedding_service, get_vector_store, vector_to_blob

logger = logging.getLogger(__name__)


class PDFProcessingError(Exception):
    """A user-facing error raised while validating or processing a PDF."""


class OCRUnavailableError(RuntimeError):
    """Raised when the OCR engine or the PDF renderer cannot be loaded."""


_OCR_ENGINE = None
_OCR_LOCK = threading.Lock()


def ocr_available() -> bool:
    """Return True when the OCR engine and the PDF renderer are installed."""
    import importlib.util

    return (
        importlib.util.find_spec("rapidocr_onnxruntime") is not None
        and importlib.util.find_spec("pypdfium2") is not None
    )


def _get_ocr_engine():
    """Load the local OCR engine once per process."""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except Exception as exc:
            raise OCRUnavailableError("The OCR engine is not installed.") from exc
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _open_pdfium_document(path: Path):
    try:
        import pypdfium2 as pdfium
    except Exception as exc:
        raise OCRUnavailableError("The PDF renderer is not installed.") from exc
    return pdfium.PdfDocument(str(path))


def _ocr_page_image(pdf_doc, page_index: int, dpi: int) -> str:
    """Render one PDF page to an image and return the recognized text."""
    import numpy as np

    page = pdf_doc[page_index]
    bitmap = None
    image = None
    try:
        scale = max(72, min(400, int(dpi))) / 72.0
        bitmap = page.render(scale=scale)
        image = np.array(bitmap.to_pil().convert("RGB"))[:, :, ::-1]
    finally:
        for handle in (bitmap, page):
            try:
                if handle is not None:
                    handle.close()
            except Exception:
                pass

    if image is None:
        return ""
    # OCR misses text that touches the page border. Add a white margin around
    # the rendered page so lines at the very top or bottom are still detected.
    pad = 16
    image = np.pad(image, ((pad, pad), (pad, pad), (0, 0)), mode="constant", constant_values=255)
    with _OCR_LOCK:
        engine = _get_ocr_engine()
        result, _elapsed = engine(image)

    if not result:
        return ""
    lines: list[str] = []
    for item in result:
        if not item or len(item) < 2:
            continue
        text = str(item[1] or "").strip()
        try:
            score = float(item[2]) if len(item) > 2 and item[2] is not None else 1.0
        except (TypeError, ValueError):
            score = 1.0
        if text and score >= 0.5:
            lines.append(text)
    return clean_text("\n".join(lines))


def clean_text(text: str) -> str:
    if not text:
        return ""
    text = text.replace("\x00", " ").replace("\u00a0", " ").replace("\u00ad", "")
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _table_to_markdown(table) -> str:
    """Convert a pypdf table (list of rows) into a compact Markdown table."""
    rows: list[list[str]] = []
    for raw_row in table or []:
        if raw_row is None:
            continue
        cells = [clean_text(str(cell)) if cell is not None else "" for cell in raw_row]
        cells = [cell.replace("\n", " ").replace("|", "\\|").strip() for cell in cells]
        if any(cells):
            rows.append(cells)
    if len(rows) < 2:
        return ""
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    header = rows[0]
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(["---"] * width) + " |",
    ]
    for row in rows[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _extract_tables_markdown(page) -> tuple[str, int]:
    """Best-effort table extraction. Unsupported or unsafe pages are skipped."""
    if not hasattr(page, "extract_tables"):
        return "", 0
    try:
        tables = page.extract_tables()
    except Exception:
        return "", 0
    rendered: list[str] = []
    for table in tables or []:
        markdown = _table_to_markdown(table)
        if markdown:
            rendered.append(markdown)
    return "\n\n".join(rendered), len(rendered)


def extract_pdf_pages(
    path: str | Path,
    on_progress=None,
    max_pages: int = 500,
    ocr: bool = True,
    ocr_min_chars: int = 25,
    ocr_dpi: int = 200,
    ocr_max_pages: int = 100,
) -> tuple[list[dict], int]:
    """Extract cleaned text and page numbers from a PDF. Returns (pages, table_count).

    Pages with fewer than ``ocr_min_chars`` characters of embedded text are
    rendered to images and read with OCR when OCR is enabled. Each page dict
    has an ``ocr`` flag that is True when OCR supplied its text.
    """
    path = Path(path)
    if not path.exists():
        raise PDFProcessingError("The uploaded PDF file could not be found on the server.")
    try:
        reader = PdfReader(str(path))
    except Exception as exc:
        raise PDFProcessingError("This file is not a readable PDF.") from exc

    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
        except Exception as exc:
            raise PDFProcessingError("This PDF is password-protected. Remove the password and upload it again.") from exc
        if not decrypted:
            raise PDFProcessingError("This PDF is password-protected. Remove the password and upload it again.")

    try:
        total_pages = len(reader.pages)
    except Exception as exc:
        raise PDFProcessingError("This PDF is damaged and its pages cannot be read.") from exc

    if total_pages == 0:
        raise PDFProcessingError("This PDF has no pages.")
    if total_pages > max_pages:
        raise PDFProcessingError(f"This PDF has {total_pages} pages. The limit is {max_pages} pages per document.")

    pages: list[dict] = []
    table_count = 0
    for index, page in enumerate(reader.pages):
        page_number = index + 1
        text = ""
        try:
            text = clean_text(page.extract_text() or "")
        except Exception:
            text = ""
        if not text:
            try:
                layout_text = page.extract_text(extraction_mode="layout") or ""
                text = clean_text(layout_text)
            except Exception:
                text = ""

        tables_markdown, tables_here = _extract_tables_markdown(page)
        if tables_markdown and table_count < 40:
            table_count += tables_here
            if tables_markdown not in text:
                text = (text + "\n\n[Extracted table]\n" + tables_markdown).strip()

        pages.append({"page": page_number, "text": text, "ocr": False})
        if on_progress is not None:
            on_progress(page_number, total_pages)

    scanned_pages = [page for page in pages if len(page["text"]) < max(0, ocr_min_chars)]
    # "missing": OCR packages cannot be loaded. "unreadable": OCR ran but could
    # not open or render the PDF (for example an encrypted file).
    ocr_blocked: str | None = None
    if scanned_pages and ocr:
        if not ocr_available():
            ocr_blocked = "missing"
            logger.warning("OCR packages are not installed; scanned pages in %s were skipped.", path.name)
        else:
            if len(scanned_pages) > max(1, ocr_max_pages):
                raise PDFProcessingError(
                    f"This PDF has {len(scanned_pages)} scanned pages that need OCR. "
                    f"The limit is {max(1, ocr_max_pages)} pages per document. "
                    "Split the PDF into smaller files or raise OCR_MAX_PAGES in .env."
                )
            logger.info(
                "Running OCR on %s of %s pages of %s", len(scanned_pages), len(pages), path.name
            )
            pdf_doc = None
            ocr_processed = 0
            ocr_errors = 0
            try:
                try:
                    pdf_doc = _open_pdfium_document(path)
                except OCRUnavailableError:
                    ocr_blocked = "missing"
                    logger.warning("OCR renderer is not available; scanned pages in %s were skipped.", path.name)
                except Exception:
                    ocr_blocked = "unreadable"
                    logger.exception("Could not open %s for OCR.", path.name)
                if pdf_doc is not None:
                    total_scanned = len(scanned_pages)
                    for scanned_index, page_info in enumerate(scanned_pages, start=1):
                        try:
                            ocr_text = _ocr_page_image(pdf_doc, int(page_info["page"]) - 1, ocr_dpi)
                        except OCRUnavailableError:
                            ocr_blocked = "missing"
                            logger.warning("OCR engine is not available; scanning stopped for %s.", path.name)
                            break
                        except Exception:
                            ocr_errors += 1
                            logger.exception("OCR failed for page %s of %s", page_info["page"], path.name)
                            ocr_text = ""
                        else:
                            ocr_processed += 1
                        if ocr_text and len(ocr_text) > len(page_info["text"]):
                            page_info["text"] = ocr_text
                            page_info["ocr"] = True
                        if on_progress is not None:
                            on_progress(scanned_index, total_scanned)
                    if ocr_processed == 0 and ocr_errors > 0:
                        ocr_blocked = "unreadable"
            finally:
                if pdf_doc is not None:
                    try:
                        pdf_doc.close()
                    except Exception:
                        pass

    if not any(page["text"].strip() for page in pages):
        if not ocr:
            raise PDFProcessingError(
                "No selectable text was found in this PDF. It is a scanned image PDF and OCR is turned off. "
                "Set OCR_ENABLED=1 in .env, or run OCR on the file first."
            )
        if ocr_blocked == "missing":
            raise PDFProcessingError(
                "No selectable text was found in this PDF, and OCR is not available right now. "
                "Install the OCR packages from requirements.txt, then upload it again."
            )
        if ocr_blocked == "unreadable":
            raise PDFProcessingError(
                "No selectable text was found in this PDF, and OCR could not read it. "
                "The file may be encrypted, damaged, or use an image format that OCR cannot open."
            )
        raise PDFProcessingError(
            "No readable text was found in this PDF, even with OCR. "
            "The pages may be blank or the scan quality may be too low."
        )
    return pages, table_count


def chunk_pages(pages: list[dict], chunk_size: int = 1000, chunk_overlap: int = 150) -> list[dict]:
    """Split page text into overlapping chunks while keeping page numbers."""
    if chunk_overlap >= chunk_size:
        chunk_overlap = max(0, chunk_size // 5)
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        length_function=len,
        separators=["\n\n", "\n", ". ", "! ", "? ", "; ", ", ", " ", ""],
    )
    chunks: list[dict] = []
    chunk_index = 0
    for page in pages:
        text = (page.get("text") or "").strip()
        if not text:
            continue
        for piece in splitter.split_text(text):
            piece = piece.strip()
            if not piece:
                continue
            # Drop stray page numbers and other tiny non-word fragments.
            if len(piece) < 15 and not re.search(r"[A-Za-z]{3,}", piece):
                continue
            chunks.append({"page": int(page["page"]), "chunk_index": chunk_index, "text": piece})
            chunk_index += 1
    return chunks


def _update_document(doc_id: int, **fields) -> None:
    doc = db.session.get(Document, doc_id)
    if doc is None:
        return
    for key, value in fields.items():
        setattr(doc, key, value)
    doc.updated_at = utcnow()
    db.session.commit()


def process_document(app, doc_id: int) -> None:
    """Full pipeline: extract -> chunk -> embed -> store in SQLite + FAISS."""
    with app.app_context():
        doc = db.session.get(Document, doc_id)
        if doc is None:
            return
        user_id = doc.user_id
        pdf_path = Path(app.config["UPLOAD_FOLDER"]) / f"user_{user_id}" / doc.stored_name
        store = get_vector_store()
        try:
            _update_document(doc_id, status=Document.STATUS_PROCESSING, progress=15, error=None)

            def extraction_progress(done: int, total: int) -> None:
                step = max(1, total // 10)
                if done == total or done % step == 0:
                    _update_document(doc_id, status=Document.STATUS_PROCESSING, progress=min(55, 20 + int(35 * done / total)))

            pages, table_count = extract_pdf_pages(
                pdf_path,
                on_progress=extraction_progress,
                max_pages=int(app.config["MAX_PDF_PAGES"]),
                ocr=bool(app.config.get("OCR_ENABLED", True)),
                ocr_min_chars=int(app.config.get("OCR_MIN_TEXT_CHARS", 25)),
                ocr_dpi=int(app.config.get("OCR_DPI", 200)),
                ocr_max_pages=int(app.config.get("OCR_MAX_PAGES", 100)),
            )
            _update_document(doc_id, status=Document.STATUS_PROCESSING, progress=58, page_count=len(pages), table_count=table_count)

            chunks = chunk_pages(pages, int(app.config["CHUNK_SIZE"]), int(app.config["CHUNK_OVERLAP"]))
            if not chunks:
                raise PDFProcessingError("No usable text could be extracted from this PDF.")

            _update_document(
                doc_id,
                status=Document.STATUS_EMBEDDING,
                progress=63,
                page_count=len(pages),
                chunk_count=len(chunks),
                table_count=table_count,
            )

            embedding_service = get_embedding_service()

            def embedding_progress(done: int, total: int) -> None:
                progress = 66 + int(27 * done / max(1, total))
                _update_document(doc_id, status=Document.STATUS_EMBEDDING, progress=min(93, progress))

            vectors = embedding_service.embed_texts([chunk["text"] for chunk in chunks], on_batch=embedding_progress)

            with store.lock:
                current = db.session.get(Document, doc_id)
                if current is None:
                    return
                DocumentChunk.query.filter_by(document_id=doc_id).delete(synchronize_session=False)
                for chunk, vector in zip(chunks, vectors):
                    db.session.add(
                        DocumentChunk(
                            document_id=doc_id,
                            page_number=int(chunk["page"]),
                            chunk_index=int(chunk["chunk_index"]),
                            content=chunk["text"],
                            embedding=vector_to_blob(vector),
                        )
                    )
                current.status = Document.STATUS_COMPLETED
                current.progress = 100
                current.page_count = len(pages)
                current.chunk_count = len(chunks)
                current.table_count = table_count
                current.error = None
                current.updated_at = utcnow()
                db.session.commit()
                store.rebuild_user_index(user_id)

            logger.info(
                "Processed PDF id=%s pages=%s chunks=%s ocr_pages=%s",
                doc_id,
                len(pages),
                len(chunks),
                sum(1 for page in pages if page.get("ocr")),
            )
        except Exception as exc:
            db.session.rollback()
            if isinstance(exc, PDFProcessingError):
                message = str(exc)
            else:
                logger.exception("Unexpected failure while processing PDF id=%s", doc_id)
                message = "Processing failed. Check the server log for details, then remove and re-upload the PDF."
            try:
                with store.lock:
                    DocumentChunk.query.filter_by(document_id=doc_id).delete(synchronize_session=False)
                    current = db.session.get(Document, doc_id)
                    if current is not None:
                        current.status = Document.STATUS_FAILED
                        current.error = message
                        current.progress = 0
                        current.updated_at = utcnow()
                        db.session.commit()
                        store.rebuild_user_index(user_id)
            except Exception:
                db.session.rollback()
                logger.exception("Could not mark PDF id=%s as failed", doc_id)


def start_document_processing(app, doc_id: int) -> None:
    """Process in the request (tests) or in a daemon thread (normal use)."""
    if app.config.get("DOCUMENT_PROCESSING_SYNC"):
        process_document(app, doc_id)
        return
    thread = threading.Thread(
        target=process_document,
        args=(app, doc_id),
        name=f"pdf-process-{doc_id}",
        daemon=True,
    )
    thread.start()
