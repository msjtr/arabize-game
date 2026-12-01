"""Checks that keep a bad translation off the screen, and a small language guesser for the local engine.

Every engine's answer passes check() before it is shown or remembered. A failed check sends the line to the next
engine; when no engine gives a good answer, nothing is shown (never English or a broken line dressed up as Arabic).
"""
from __future__ import annotations

import re
import unicodedata

_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_NUM = re.compile(r"(?<![A-Za-z])\d+(?:[.,:]\d+)*(?![A-Za-z\d])")   # not 1st, x2, MP5, 3D: names and ordinals
# things a game shows that must come back exactly: {0} %s %d [E] [LB] <b> ${name}
_KEEP = re.compile(r"\{[^{}\s]{0,24}\}|%\d*\$?[sdif]|\[[A-Za-z0-9 +]{1,8}\]|<[A-Za-z/][^<>]{0,20}>|\$\{[^}]{1,24}\}")
_TOKEN_LEFT = re.compile(r"Q\s*X\s*Z\s*\d", re.I)
_LOOP_WORD = re.compile(r"(\b\S{2,}\b)(?:[\s،,]+\1\b){3,}")
_LOOP_CHUNK = re.compile(r"(.{2,12}?)\1{5,}", re.S)

RTL_TARGETS = {"ar", "fa", "ur", "he"}


def _script_share(text: str, block) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    if not letters:
        return 1.0
    return sum(1 for ch in letters if block(ch)) / len(letters)


def _is_arabic(ch: str) -> bool:
    return "؀" <= ch <= "ۿ" or "ݐ" <= ch <= "ݿ" or "ࢠ" <= ch <= "ࣿ" or "ﭐ" <= ch <= "﻿"


def _is_hebrew(ch: str) -> bool:
    return "֐" <= ch <= "׿"


def numbers(text: str) -> list[str]:
    return [n.replace(",", "").replace("٬", "") for n in _NUM.findall((text or "").translate(_AR_DIGITS))]


def check(src: str, out: str, tgt: str) -> str | None:
    """None when the translation looks right, otherwise a short reason (for the log, never shown as is)."""
    src, out = (src or "").strip(), (out or "").strip()
    if not out:
        return "empty"
    if _TOKEN_LEFT.search(out):
        return "token_lost"                       # a dictionary name did not come back
    if _LOOP_WORD.search(out) or _LOOP_CHUNK.search(out):
        return "repeats"                          # the model got stuck repeating itself
    if len(out) > 4 * len(src) + 30:
        return "too_long"                         # the model invented text
    if len(src) > 24 and len(out) < 0.18 * len(src):
        return "too_short"                        # half of the line was dropped
    if tgt in RTL_TARGETS:
        block = _is_hebrew if tgt == "he" else _is_arabic
        src_letters = sum(ch.isalpha() for ch in src)
        if src_letters >= 3 and _script_share(src, block) < 0.5 and len(src.split()) > 2 and _script_share(out, block) < 0.4:
            return "not_translated"               # English came back as the "translation"
    have = numbers(out)
    for n in numbers(src):
        if n in have:
            have.remove(n)
        else:
            return "number_lost"                  # 250 gold must not become 25 gold
    for k in _KEEP.findall(src):
        if k not in out:
            return "placeholder_lost"             # [E], {0}, %s must stay as they are
    return None


# ------------------------------------------------------------------ keep [E], {0}, %s exactly as they are
def mask_keep(text: str) -> tuple[str, dict[str, str]]:
    """Swap button names and placeholders for plain numbers before translation: engines copy numbers faithfully,
    while "[E]" or "{0}" are often translated, moved or dropped. unmask() puts them back."""
    mapping: dict[str, str] = {}
    n = 7301

    def sub(m):
        nonlocal n
        while str(n) in text:
            n += 1
        tok = str(n); n += 1
        mapping[tok] = m.group(0)
        return tok
    return _KEEP.sub(sub, text), mapping


def unmask(text: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return text
    text = text.translate(_AR_DIGITS)
    for tok, orig in mapping.items():
        text = re.sub(rf"(?<!\d){tok}(?!\d)", lambda _m, o=orig: o, text)
    return text


# ------------------------------------------------------------------ language of a line (for the local engine)
_STOP = {
    "en": "the and you to of is it that in for this with your have are not be on what we can was my me",
    "fr": "le la les et vous de des est que pas une un pour dans je tu il nous avec ce qui",
    "es": "el la los las y de que en es un una por para con no se tu su lo al",
    "de": "der die das und ist nicht ich du sie wir mit ein eine zu den dem auf für es",
    "it": "il lo la gli le e di che non un una per con sono mi ti si è del della",
    "pt": "o a os as e de que não um uma para com você eu do da em é se",
    "tr": "ve bir bu için ne da de ile ben sen o mi değil var çok gibi daha",
    "pl": "i w nie na się to jest że z do jak ale co tak ja ty go",
    "id": "dan yang di ini itu tidak aku kamu untuk dengan ada ke dari apa kita",
}
_STOPS = {k: set(v.split()) for k, v in _STOP.items()}


def detect(text: str, fallback: str = "en") -> str:
    """Best guess of the language of a game line: by alphabet, then by common words for Latin-script languages."""
    t = unicodedata.normalize("NFKC", text or "")
    letters = [ch for ch in t if ch.isalpha()]
    if not letters:
        return fallback
    n = len(letters)

    def share(lo, hi):
        return sum(1 for ch in letters if lo <= ch <= hi) / n

    if share("؀", "ۿ") > 0.4:
        return "ar"
    if share("Ѐ", "ӿ") > 0.4:
        return "uk" if any(ch in t for ch in "єїіґЄЇІҐ") else "ru"
    if share("가", "힯") + share("ᄀ", "ᇿ") > 0.3:
        return "ko"
    if share("぀", "ヿ") > 0.1:
        return "ja"
    if share("一", "鿿") > 0.3:
        return "zh-CN"
    words = re.findall(r"[a-zà-ÿğışçöüąćęłńóśźż']+", t.lower())
    if not words:
        return fallback
    best, score = fallback, 0
    for lang, stops in _STOPS.items():
        s = sum(1 for w in words if w in stops)
        if s > score:
            best, score = lang, s
    if any(ch in t for ch in "ğış") and best in ("en", fallback):
        return "tr"
    return best if score else fallback
