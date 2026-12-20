"""Build small, valid PDFs with selectable text for tests (no extra dependencies)."""

from __future__ import annotations

import zlib


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _wrap(text: str, width: int = 86) -> list[str]:
    lines: list[str] = []
    for raw_line in text.splitlines():
        raw_line = raw_line.rstrip()
        if not raw_line:
            lines.append("")
            continue
        words = raw_line.split()
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if len(candidate) <= width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
    return lines


def build_pdf(pages: list[str]) -> bytes:
    """Return PDF bytes with one page per string, drawn in Helvetica 12pt."""
    if not pages:
        raise ValueError("At least one page is required.")

    objects: dict[int, bytes] = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"

    kids: list[str] = []
    page_objects: list[tuple[int, int, str]] = []
    number = 4
    for text in pages:
        page_number = number
        content_number = number + 1
        number += 2
        kids.append(f"{page_number} 0 R")
        page_objects.append((page_number, content_number, text))

    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(pages)} >>".encode("ascii")

    for page_number, content_number, text in page_objects:
        commands = ["BT", "/F1 12 Tf", "50 780 Td", "15 TL"]
        lines = _wrap(text)
        for index, line in enumerate(lines):
            if index > 0:
                commands.append("T*")
            if line:
                commands.append(f"({_escape_pdf_text(line)}) Tj")
        commands.append("ET")
        stream = "\n".join(commands).encode("latin-1", errors="replace")
        objects[content_number] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        objects[page_number] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_number} 0 R >>"
        ).encode("ascii")

    max_object = max(objects)
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0] * (max_object + 1)
    for obj_number in range(1, max_object + 1):
        offsets[obj_number] = len(output)
        output += f"{obj_number} 0 obj\n".encode("ascii")
        output += objects[obj_number]
        output += b"\nendobj\n"

    xref_position = len(output)
    output += f"xref\n0 {max_object + 1}\n".encode("ascii")
    output += b"0000000000 65535 f \n"
    for obj_number in range(1, max_object + 1):
        output += f"{offsets[obj_number]:010d} 00000 n \n".encode("ascii")
    output += (
        f"trailer\n<< /Size {max_object + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_position}\n%%EOF\n"
    ).encode("ascii")
    return bytes(output)


def build_image_pdf(images: list[tuple[int, int, bytes]]) -> bytes:
    """Return a PDF with one full-page RGB image per page and no text layer.

    Each image is ``(width, height, rgb_bytes)`` where ``rgb_bytes`` is raw
    RGB pixel data of length ``width * height * 3``. This models a scanned
    PDF that needs OCR.
    """
    if not images:
        raise ValueError("At least one image is required.")

    objects: dict[int, bytes] = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids: list[str] = []
    number = 3
    for width, height, rgb in images:
        if len(rgb) != width * height * 3:
            raise ValueError("RGB byte length does not match width and height")
        content_number = number
        image_number = number + 1
        page_number = number + 2
        number += 3
        kids.append(f"{page_number} 0 R")
        commands = f"q 612 0 0 792 0 0 cm /Im0 Do Q".encode("ascii")
        objects[content_number] = (
            f"<< /Length {len(commands)} >>\nstream\n".encode("ascii") + commands + b"\nendstream"
        )
        compressed = zlib.compress(rgb, 6)
        objects[image_number] = (
            f"<< /Type /XObject /Subtype /Image /Width {width} /Height {height} "
            f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /FlateDecode "
            f"/Length {len(compressed)} >>\nstream\n".encode("ascii")
            + compressed
            + b"\nendstream"
        )
        objects[page_number] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /XObject << /Im0 {image_number} 0 R >> >> "
            f"/Contents {content_number} 0 R >>"
        ).encode("ascii")

    objects[2] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(images)} >>".encode("ascii")

    max_object = max(objects)
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0] * (max_object + 1)
    for obj_number in range(1, max_object + 1):
        offsets[obj_number] = len(output)
        output += f"{obj_number} 0 obj\n".encode("ascii")
        output += objects[obj_number]
        output += b"\nendobj\n"

    xref_position = len(output)
    output += f"xref\n0 {max_object + 1}\n".encode("ascii")
    output += b"0000000000 65535 f \n"
    for obj_number in range(1, max_object + 1):
        output += f"{offsets[obj_number]:010d} 00000 n \n".encode("ascii")
    output += (
        f"trailer\n<< /Size {max_object + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_position}\n%%EOF\n"
    ).encode("ascii")
    return bytes(output)


def build_blank_image_pdf(width: int = 600, height: int = 800) -> bytes:
    """Return a one-page image PDF with a plain white page (no text at all)."""
    return build_image_pdf([(width, height, b"\xff" * (width * height * 3))])


def render_pdf_pages(pdf_bytes: bytes, dpi: int = 200) -> list[tuple[int, int, bytes]]:
    """Render each PDF page to a raw RGB image using pypdfium2 (for OCR tests)."""
    import os
    import tempfile

    import numpy as np
    import pypdfium2 as pdfium

    handle, temp_path = tempfile.mkstemp(suffix=".pdf")
    os.close(handle)
    try:
        with open(temp_path, "wb") as file_handle:
            file_handle.write(pdf_bytes)
        document = pdfium.PdfDocument(temp_path)
        images: list[tuple[int, int, bytes]] = []
        try:
            scale = dpi / 72.0
            for index in range(len(document)):
                page = document[index]
                bitmap = page.render(scale=scale)
                rgb = np.array(bitmap.to_pil().convert("RGB"))
                bitmap.close()
                page.close()
                images.append((int(rgb.shape[1]), int(rgb.shape[0]), rgb.tobytes()))
        finally:
            document.close()
        return images
    finally:
        try:
            os.remove(temp_path)
        except OSError:
            pass
