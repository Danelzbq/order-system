from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date

import pandas as pd
import requests

from utils.pdf_parser import parse_pdf_rows, rows_to_dataframe


KIMI_BASE_URL = "https://api.moonshot.cn/v1"
KIMI_MODEL = os.environ.get("KIMI_MODEL", "kimi-k2.5")
KIMI_FALLBACK_MODEL = os.environ.get("KIMI_FALLBACK_MODEL", "moonshot-v1-128k")


def parse_with_kimi(pdf_bytes: bytes, api_key: str | None = None) -> pd.DataFrame:
    key = (api_key or os.environ.get("KIMI_API_KEY", "")).strip()
    if not key:
        raise ValueError("未提供 Kimi API Key。")

    source = parse_pdf_rows(pdf_bytes, mode="auto")
    if not source.raw_text.strip():
        return pd.DataFrame(columns=["material", "qty", "date"])

    prompt = (
        "你是一个工业单据结构化助手。"
        "请从下面文本中提取 material 和 qty,返回 JSON 数组，"
        "每个元素包含 material, qty, date 三个字段。"
        "date 若缺失请留空字符串。"
        "material 只保留 5-7 位数字料号。"
        "qty 仅保留数字字符串(如 30 或 30.5)。"
        "不要输出任何解释，只输出 JSON。\n\n"
        f"文本内容：\n{source.raw_text}"
    )

    messages = [
        {"role": "system", "content": "你只输出合法 JSON。"},
        {"role": "user", "content": prompt},
    ]

    models = [KIMI_MODEL]
    if KIMI_FALLBACK_MODEL and KIMI_FALLBACK_MODEL != KIMI_MODEL:
        models.append(KIMI_FALLBACK_MODEL)

    content = _request_kimi_with_fallback(messages, key, models)
    rows = _parse_rows_from_content(content)
    if not rows:
        return pd.DataFrame(columns=["material", "qty", "date"])

    normalized = []
    for row in rows:
        material = str(row.get("material", "")).strip()
        qty = str(row.get("qty", "")).strip()
        row_date = str(row.get("date", "")).strip() or date.today().isoformat()
        if not re.fullmatch(r"\d{5,7}", material):
            continue
        if not re.fullmatch(r"\d+(?:\.\d+)?", qty):
            continue
        normalized.append({"material": material, "qty": qty, "date": row_date})

    return rows_to_dataframe(normalized)


def compare_ocr_kimi(ocr_df: pd.DataFrame, kimi_df: pd.DataFrame) -> dict:
    ocr_pairs = Counter(_pairs_from_df(ocr_df))
    kimi_pairs = Counter(_pairs_from_df(kimi_df))

    missing_in_ocr = list((kimi_pairs - ocr_pairs).elements())
    extra_in_ocr = list((ocr_pairs - kimi_pairs).elements())

    return {
        "ocr_count": sum(ocr_pairs.values()),
        "kimi_count": sum(kimi_pairs.values()),
        "match_count": sum((ocr_pairs & kimi_pairs).values()),
        "missing_in_ocr": missing_in_ocr,
        "extra_in_ocr": extra_in_ocr,
    }


def _pairs_from_df(df: pd.DataFrame) -> list[tuple[str, str]]:
    if df is None or df.empty:
        return []
    pairs: list[tuple[str, str]] = []
    for row in df.to_dict(orient="records"):
        material = str(row.get("material", "")).strip()
        qty = str(row.get("qty", "")).strip()
        if material and qty:
            pairs.append((material, qty))
    return pairs


def _parse_rows_from_content(content: str) -> list[dict]:
    clean = content.strip()
    clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
    clean = re.sub(r"\s*```$", "", clean)

    try:
        data = json.loads(clean)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Kimi 返回不是合法 JSON:{exc}") from exc

    if isinstance(data, dict):
        if "rows" in data and isinstance(data["rows"], list):
            return data["rows"]
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    return []


def _request_kimi_with_fallback(messages: list[dict], api_key: str, models: list[str]) -> str:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    endpoint = f"{KIMI_BASE_URL}/chat/completions"

    last_error = None
    for model in models:
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0,
        }
        response = requests.post(endpoint, json=payload, headers=headers, timeout=120)
        if response.status_code < 400:
            return response.json()["choices"][0]["message"]["content"]
        last_error = f"model={model}, status={response.status_code}, body={response.text}"

    raise ValueError(f"Kimi 请求失败：{last_error}")
