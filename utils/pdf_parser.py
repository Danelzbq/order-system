from __future__ import annotations

import io
import os
import re
from dataclasses import dataclass
from datetime import date
from typing import Literal

import pandas as pd


ParseMode = Literal["auto", "text", "image"]
PARSER_VERSION = "v2026.02.14-fullpage-ocr-26"


@dataclass
class ParseResult:
    rows: list[dict]
    parser_used: str
    raw_text: str


def parse_pdf_rows(pdf_bytes: bytes, mode: ParseMode = "auto") -> ParseResult:
    if mode not in {"auto", "text", "image"}:
        raise ValueError("mode 必须是 auto/text/image")

    text_content = ""
    text_rows = []
    if mode in {"auto", "text"}:
        try:
            text_content = _extract_text_pdf(pdf_bytes)
            text_rows = _parse_purchase_order_text(text_content)
            if mode == "text":
                return ParseResult(rows=text_rows, parser_used="text", raw_text=text_content)
        except ValueError:
            if mode == "text":
                raise
            text_content = ""
            text_rows = []

    if mode == "auto" and text_rows:
        return ParseResult(rows=text_rows, parser_used="text", raw_text=text_content)

    image_text = _extract_ocr_text(pdf_bytes)
    image_rows = _parse_consumption_ocr_text(image_text)
    return ParseResult(rows=image_rows, parser_used="image", raw_text=image_text)


def rows_to_dataframe(rows: list[dict]) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=["material", "qty", "date"])
    df = pd.DataFrame(rows)
    for column in ["material", "qty", "date"]:
        if column not in df.columns:
            df[column] = ""
    return df[["material", "qty", "date"]]


def _extract_text_pdf(pdf_bytes: bytes) -> str:
    try:
        import pdfplumber
    except ImportError as exc:
        raise ValueError("缺少依赖：pdfplumber，请先安装。") from exc

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        parts = []
        for page in pdf.pages:
            text = page.extract_text() or ""
            if text.strip():
                parts.append(text)
    return "\n".join(parts)


def _extract_ocr_text(pdf_bytes: bytes) -> str:
    try:
        import fitz
    except ImportError as exc:
        raise ValueError("缺少依赖：PyMuPDF，请先安装。") from exc

    try:
        from PIL import Image
    except ImportError as exc:
        raise ValueError("缺少依赖：Pillow，请先安装。") from exc

    try:
        import pytesseract
    except ImportError as exc:
        raise ValueError("缺少依赖：pytesseract，请先安装。") from exc

    tesseract_cmd = _resolve_tesseract_cmd()
    if not tesseract_cmd:
        raise ValueError("未找到 Tesseract 可执行文件，请安装并配置 PATH。")
    pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    full_text_parts = []
    for page in doc:
        matrix = fitz.Matrix(2.5, 2.5)
        pix = page.get_pixmap(matrix=matrix, alpha=False)
        img = Image.open(io.BytesIO(pix.tobytes("png")))

        text = pytesseract.image_to_string(img, lang="eng", config="--psm 6")
        if text.strip():
            full_text_parts.append(text)
    doc.close()
    return "\n".join(full_text_parts)


def _resolve_tesseract_cmd() -> str | None:
    candidates = [
        os.environ.get("TESSERACT_CMD", "").strip(),
        r"C:\Program Files\Tesseract-OCR\tesseract.exe",
        r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        r"C:\Users\33516\AppData\Local\Programs\Tesseract-OCR\tesseract.exe",
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


def _parse_purchase_order_text(text: str) -> list[dict]:
    if not text.strip():
        return []

    rows = []
    pattern = re.compile(
        r"\b\d{5}\s+(\d{5,7})\b(?:(?!\b\d{5}\s+\d{5,7}\b)[\s\S]){0,220}?\b(\d+(?:\.\d+)?)\s+Piece\b",
        re.IGNORECASE,
    )
    for material, qty in pattern.findall(text):
        rows.append(
            {
                "material": material,
                "qty": _to_number_string(qty),
                "date": date.today().isoformat(),
            }
        )

    if rows:
        return _deduplicate_rows(rows)

    fallback = re.compile(r"\b(\d{5,7})\b\s+(\d+(?:\.\d+)?)\s+Piece\b", re.IGNORECASE)
    for material, qty in fallback.findall(text):
        rows.append(
            {
                "material": material,
                "qty": _to_number_string(qty),
                "date": date.today().isoformat(),
            }
        )
    return _deduplicate_rows(rows)


def _parse_consumption_ocr_text(text: str) -> list[dict]:
    if not text.strip():
        return []

    rows = []
    normalized_lines = [line.strip() for line in text.splitlines() if line.strip()]
    material_line = re.compile(r"\b(6\d{5,6})\b")
    qty_line = re.compile(r"Total\s+consumption\s*:?\s*([\d.,]+)", re.IGNORECASE)

    pending_materials = []
    for line in normalized_lines:
        material_match = material_line.search(line)
        if material_match:
            pending_materials.append(material_match.group(1))

        qty_match = qty_line.search(line)
        if qty_match:
            material = pending_materials.pop(0) if pending_materials else ""
            rows.append(
                {
                    "material": material,
                    "qty": _to_number_string(qty_match.group(1)),
                    "date": date.today().isoformat(),
                }
            )

    return rows


def _to_number_string(value: str) -> str:
    clean = value.replace(",", "").strip()
    try:
        number = float(clean)
    except ValueError:
        return value.strip()
    if number.is_integer():
        return str(int(number))
    return str(number)


def _deduplicate_rows(rows: list[dict]) -> list[dict]:
    dedup = []
    seen = set()
    for row in rows:
        key = (row.get("material"), row.get("qty"), row.get("date"))
        if key in seen:
            continue
        seen.add(key)
        dedup.append(row)
    return dedup
