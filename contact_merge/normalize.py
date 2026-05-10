"""Field normalization for matching."""
from __future__ import annotations

import re

import phonenumbers


def norm_email(value: str) -> str | None:
    v = (value or "").strip().lower()
    if "@" not in v:
        return None
    return v


def norm_phone(value: str, region: str = "DE") -> str | None:
    if not value:
        return None
    # Strip common noise (spaces, dashes, parens) before parsing.
    cleaned = re.sub(r"[^\d+]", "", value)
    if len(re.sub(r"\D", "", cleaned)) < 7:
        return None
    try:
        num = phonenumbers.parse(cleaned, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(num):
        return None
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


_NAME_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def norm_name(value: str) -> str:
    """Lowercased, punctuation-stripped, single-spaced. For fuzzy matching only."""
    v = (value or "").strip().lower()
    v = _NAME_PUNCT.sub(" ", v)
    v = re.sub(r"\s+", " ", v).strip()
    return v
