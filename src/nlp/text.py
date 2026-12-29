"""Portuguese text cleaning and the delivery keyword tagger."""
from __future__ import annotations

import re
import unicodedata

# Removing these would turn "não gostei" into "gostei", so they stay in the text.
NEGATIONS = {"nao", "não", "nem", "nunca", "sem"}
URL = re.compile(r"https?://\S+|www\.\S+")
NON_WORD = re.compile(r"[^a-zà-öø-ÿ\s]")  # drops digits, punctuation and emoji


def strip_accents(value: str) -> str:
    normal = unicodedata.normalize("NFKD", value)
    return "".join(c for c in normal if not unicodedata.combining(c))


def preprocess(value: object, accents: bool = False,
               stopwords: frozenset[str] = frozenset()) -> str:
    """Lowercase, remove URLs, numbers, symbols and stopwords. No stemming."""
    if not isinstance(value, str):
        return ""
    cleaned = NON_WORD.sub(" ", URL.sub(" ", unicodedata.normalize("NFC", value.lower())))
    drop = {w for w in stopwords if w not in NEGATIONS}
    words = [w for w in cleaned.split() if w not in drop]
    result = " ".join(words)
    return result if accents else strip_accents(result)


def is_delivery_related(value: str, keywords: list[str]) -> bool:
    """Whole-word match of any keyword, ignoring case and accents."""
    cleaned = f" {preprocess(value)} "
    return any(f" {preprocess(k)} " in cleaned for k in keywords)
