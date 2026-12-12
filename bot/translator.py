from __future__ import annotations

import re
from typing import Optional

import requests

from bot.state import split_text

HEBREW_CHAR_RE = re.compile(r"[\u0590-\u05FF]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
STRIP_NON_PROSE_RE = re.compile(r"https?://\S+|@\w+|\$[A-Za-z]{1,6}\b|#\w+")


def needs_hebrew_translation(text: str, lang: Optional[str] = None) -> bool:
    if not text or not text.strip():
        return False
    if lang and lang.lower() in ("iw", "he"):
        return False

    prose = STRIP_NON_PROSE_RE.sub(" ", text)
    he_count = len(HEBREW_CHAR_RE.findall(prose))
    en_count = len(LATIN_CHAR_RE.findall(prose))

    # Do not translate Hebrew posts that merely mention English tickers or terms
    if he_count >= 5:
        return False
    return en_count >= 20 and en_count > he_count * 3


def _translate_via_google(session: requests.Session, text: str) -> Optional[str]:
    try:
        resp = session.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "auto", "tl": "iw", "dt": "t", "q": text},
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if isinstance(data, list) and data and isinstance(data[0], list):
            translated = "".join(
                str(seg[0]) for seg in data[0] if isinstance(seg, list) and seg and seg[0]
            )
            if translated.strip():
                return translated.strip()
    except Exception:
        pass
    return None


def _translate_chunk_via_mymemory(session: requests.Session, chunk: str) -> Optional[str]:
    try:
        resp = session.get(
            "https://api.mymemory.translated.net/get",
            params={"q": chunk, "langpair": "en|he"},
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if int(data.get("responseStatus") or 0) != 200:
            return None
        translated = str((data.get("responseData") or {}).get("translatedText") or "").strip()
        if translated and "MYMEMORY WARNING" not in translated.upper():
            return translated
    except Exception:
        pass
    return None


def translate_to_hebrew(session: requests.Session, text: str) -> Optional[str]:
    # 1. Try Google Translate in chunks of up to 1800 chars
    gt_chunks = split_text(text, 1800)
    gt_results: list[str] = []
    gt_ok = True
    for chunk in gt_chunks:
        res = _translate_via_google(session, chunk)
        if not res:
            gt_ok = False
            break
        gt_results.append(res)
    if gt_ok and gt_results:
        return "\n".join(gt_results).strip()

    # 2. Fallback: MyMemory API in <= 450-char chunks, preserving line breaks
    translated_lines: list[str] = []
    for para in text.split("\n"):
        stripped = para.strip()
        if not stripped:
            translated_lines.append("")
            continue
        sub_chunks = split_text(stripped, 450)
        sub_out: list[str] = []
        for sc in sub_chunks:
            res = _translate_chunk_via_mymemory(session, sc)
            if not res:
                return None
            sub_out.append(res)
        translated_lines.append(" ".join(sub_out))

    result = "\n".join(translated_lines).strip()
    return result or None
