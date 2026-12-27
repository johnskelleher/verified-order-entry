"""Structure-preserving multimodal document gatherer.

Why this module exists:
Flattening a purchase-order PDF or spreadsheet into a single text blob destroys
column boundaries (e.g., merging an ordered ``Qty`` column of ``1`` with a
``Pack Size`` column of ``100``). Every structural boundary the source document
carries — page, sheet, row, and column coordinate — is preserved explicitly.

Design rules:
1. Never concatenate a multi-page or tabular document into one flat string.
2. Never add heuristic semantic classifiers (such as ``is_signature_logo``).
   Instead, expose objective measured facts (filename, MIME type, byte size,
   pixel dimensions, megapixels) and let the model reason over them.
3. Keep tool-result JSON free of base64 blobs: return ``GatherResult`` with
   ``payload`` (JSON-serializable metadata/structure) and ``images`` (side-channel
   multimodal image payloads delivered as separate content blocks).
"""
from __future__ import annotations

import base64
import csv
import io
import json
import struct
import zlib
from dataclasses import dataclass, field
from typing import Any

from openpyxl import load_workbook
from pypdf import PdfReader

MAX_SPREADSHEET_ROWS = 200
MAX_PDF_PAGES = 20


@dataclass(frozen=True)
class AttachmentInput:
    """An immutable raw attachment belonging to an inbound order source."""

    name: str
    mime_type: str
    content: bytes


@dataclass(frozen=True)
class DocumentSource:
    """Normalized inbound order source (email, portal payload, or upload)."""

    source_id: str
    channel: str
    sender: str
    subject: str
    body: str
    received_at: str
    attachments: tuple[AttachmentInput, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ImagePayload:
    """Side-channel image payload kept out of JSON tool outputs."""

    label: str
    mime_type: str
    base64_data: str
    width: int
    height: int

    @property
    def megapixels(self) -> float:
        return round((self.width * self.height) / 1_000_000.0, 4)

    def data_url(self) -> str:
        return f"data:{self.mime_type};base64,{self.base64_data}"


@dataclass(frozen=True)
class GatherResult:
    """Split tool output: structured JSON payload + optional multimodal images."""

    payload: dict[str, Any]
    images: tuple[ImagePayload, ...] = ()

    def output_json(self) -> str:
        return json.dumps(self.payload, ensure_ascii=False, sort_keys=True)


def _column_letter(index_zero_based: int) -> str:
    result = ""
    n = index_zero_based + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


def _measure_image(content: bytes) -> tuple[int, int] | None:
    # Read the fixed-size IHDR for the PNG fixture without decoding any pixels.
    # Header dimensions are descriptive only, never evidence of file safety.
    if len(content) >= 33 and content.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
        if zlib.crc32(content[12:29]) != int.from_bytes(content[29:33], "big"):
            return None
        width, height = struct.unpack(">II", content[16:24])
        return (width, height) if width and height else None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(content), formats=("PNG", "JPEG", "WEBP")) as img:
            width, height = img.size
            return int(width), int(height)
    except Exception:
        return None


def _measure_pdf_pages(content: bytes) -> int | None:
    try:
        reader = PdfReader(io.BytesIO(content))
        return len(reader.pages)
    except Exception:
        return None


def _measure_xlsx_sheets(content: bytes) -> list[str] | None:
    try:
        wb = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            return list(wb.sheetnames)
        finally:
            wb.close()
    except Exception:
        return None


def list_attachments(source: DocumentSource) -> GatherResult:
    """Return measured facts for every attachment without heuristic labels."""
    items: list[dict[str, Any]] = []
    for att in source.attachments:
        entry: dict[str, Any] = {
            "name": att.name,
            "mime_type": att.mime_type,
            "bytes": len(att.content),
        }
        lower_mime = att.mime_type.lower()
        lower_name = att.name.lower()

        if lower_mime.startswith("image/") or lower_name.endswith((".png", ".jpg", ".jpeg", ".webp")):
            dims = _measure_image(att.content)
            if dims is not None:
                width, height = dims
                entry["width_px"] = width
                entry["height_px"] = height
                entry["megapixels"] = round((width * height) / 1_000_000.0, 4)
        elif lower_mime == "application/pdf" or lower_name.endswith(".pdf"):
            page_count = _measure_pdf_pages(att.content)
            if page_count is not None:
                entry["page_count"] = page_count
        elif lower_name.endswith(".xlsx") or "spreadsheetml" in lower_mime:
            sheets = _measure_xlsx_sheets(att.content)
            if sheets is not None:
                entry["sheet_names"] = sheets

        items.append(entry)

    return GatherResult(
        payload={
            "source_id": source.source_id,
            "attachment_count": len(items),
            "attachments": items,
        }
    )


def _extract_csv(att: AttachmentInput) -> GatherResult:
    text = att.content.decode("utf-8-sig", errors="replace")
    reader = csv.reader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    truncated = False
    for row_idx, raw_row in enumerate(reader, start=1):
        if row_idx > MAX_SPREADSHEET_ROWS:
            truncated = True
            break
        cells = {
            f"{_column_letter(col_idx)}{row_idx}": value.strip()
            for col_idx, value in enumerate(raw_row)
            if value.strip() != ""
        }
        if cells:
            rows.append({"row": row_idx, "cells": cells})
    return GatherResult(
        payload={
            "name": att.name,
            "format": "csv",
            "row_count": len(rows),
            "truncated": truncated,
            "rows": rows,
        }
    )


def _extract_xlsx(att: AttachmentInput) -> GatherResult:
    wb = load_workbook(io.BytesIO(att.content), read_only=True, data_only=True)
    sheets_out: list[dict[str, Any]] = []
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows: list[dict[str, Any]] = []
            truncated = False
            for row_idx, raw_row in enumerate(ws.iter_rows(values_only=True), start=1):
                if row_idx > MAX_SPREADSHEET_ROWS:
                    truncated = True
                    break
                cells: dict[str, Any] = {}
                for col_idx, cell_val in enumerate(raw_row):
                    if cell_val is None:
                        continue
                    text_val = str(cell_val).strip()
                    if text_val:
                        cells[f"{_column_letter(col_idx)}{row_idx}"] = cell_val
                if cells:
                    rows.append({"row": row_idx, "cells": cells})
            sheets_out.append(
                {
                    "sheet": sheet_name,
                    "row_count": len(rows),
                    "truncated": truncated,
                    "rows": rows,
                }
            )
    finally:
        wb.close()

    return GatherResult(
        payload={
            "name": att.name,
            "format": "xlsx",
            "sheets": sheets_out,
        }
    )


def _extract_pdf(att: AttachmentInput) -> GatherResult:
    reader = PdfReader(io.BytesIO(att.content))
    pages: list[dict[str, Any]] = []
    total_pages = len(reader.pages)
    for page_num, page in enumerate(reader.pages[:MAX_PDF_PAGES], start=1):
        extracted = page.extract_text(extraction_mode="layout") or ""
        lines = [line.rstrip() for line in extracted.splitlines() if line.strip()]
        pages.append(
            {
                "page": page_num,
                "line_count": len(lines),
                "lines": lines,
            }
        )
    return GatherResult(
        payload={
            "name": att.name,
            "format": "pdf",
            "page_count": total_pages,
            "truncated": total_pages > MAX_PDF_PAGES,
            "pages": pages,
        }
    )


def _extract_image(att: AttachmentInput) -> GatherResult:
    dims = _measure_image(att.content)
    if dims is None:
        return GatherResult(payload={"error": "unavailable_or_invalid_image"})
    width, height = dims
    encoded = base64.b64encode(att.content).decode("ascii")
    image_payload = ImagePayload(
        label=att.name,
        mime_type=att.mime_type or "image/png",
        base64_data=encoded,
        width=width,
        height=height,
    )
    return GatherResult(
        payload={
            "name": att.name,
            "format": "image",
            "mime_type": image_payload.mime_type,
            "width_px": width,
            "height_px": height,
            "megapixels": image_payload.megapixels,
            "image_attached_in_followup": True,
        },
        images=(image_payload,),
    )


def open_attachment(source: DocumentSource, name: str) -> GatherResult:
    """Open a named attachment while preserving its native structural boundaries."""
    target = next((att for att in source.attachments if att.name == name), None)
    if target is None:
        return GatherResult(
            payload={"error": "attachment_not_found", "requested_name": name}
        )

    lower_mime = target.mime_type.lower()
    lower_name = target.name.lower()

    if lower_mime == "text/csv" or lower_name.endswith(".csv"):
        return _extract_csv(target)
    if lower_name.endswith(".xlsx") or "spreadsheetml" in lower_mime:
        return _extract_xlsx(target)
    if lower_mime == "application/pdf" or lower_name.endswith(".pdf"):
        return _extract_pdf(target)
    if lower_mime.startswith("image/") or lower_name.endswith((".png", ".jpg", ".jpeg", ".webp")):
        return _extract_image(target)
    if lower_mime.startswith("text/") or lower_name.endswith((".txt", ".json")):
        return GatherResult(
            payload={
                "name": target.name,
                "format": "text",
                "text": target.content.decode("utf-8", errors="replace"),
            }
        )

    return GatherResult(
        payload={
            "name": target.name,
            "format": "unsupported",
            "mime_type": target.mime_type,
            "bytes": len(target.content),
        }
    )
