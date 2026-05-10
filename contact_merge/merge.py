"""Merge a cluster of vCards into a single record."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

import vobject

from .dedupe import Contact
from .normalize import norm_email, norm_phone

# Single-valued fields: pick longest non-empty, tiebreak on REV.
SINGLE_FIELDS = ["fn", "n", "bday", "nickname", "org", "title", "role"]
# Multi-valued: union, deduped on normalized form, preserving TYPE params.
MULTI_FIELDS = ["email", "tel", "adr", "url", "impp"]

# Matches "first.last", "first_last", "first.middle.last", etc. — all-lowercase
# alpha tokens joined by '.' or '_', with no spaces. Common when a contact's
# full name was synthesized from an email local-part.
_DOTTED_NAME = re.compile(r"^[a-zA-Z]+(?:[._][a-zA-Z]+)+$")


def humanize_dotted_name(s: str) -> str:
    """'jane.doe' -> 'Jane Doe'. No-op if not a dotted name."""
    if not s or not _DOTTED_NAME.match(s):
        return s
    parts = re.split(r"[._]", s)
    return " ".join(p.capitalize() for p in parts if p)


def parse_name(s: str) -> vobject.vcard.Name:
    """Parse a display name into a structured vobject Name.

    Accepts:
      - "Jane Doe"            -> given=Jane, family=Doe
      - "Jane Q Doe"          -> given=Jane, additional=Q, family=Doe
      - "Doe, Jane"           -> family=Doe, given=Jane
      - "Madonna"             -> given=Madonna (no family)
    """
    s = (s or "").strip()
    if not s:
        return vobject.vcard.Name()
    if "," in s:
        family, _, given = s.partition(",")
        return vobject.vcard.Name(family=family.strip(), given=given.strip())
    tokens = s.split()
    if len(tokens) == 1:
        return vobject.vcard.Name(given=tokens[0])
    if len(tokens) == 2:
        return vobject.vcard.Name(given=tokens[0], family=tokens[1])
    # 3+ tokens: first = Given, last = Family, middle joined as Additional.
    return vobject.vcard.Name(
        given=tokens[0],
        additional=" ".join(tokens[1:-1]),
        family=tokens[-1],
    )


def set_name(card: vobject.vCard, full_name: str) -> None:
    """Set both FN and N on a vCard from a display name like "Jane Doe"."""
    full_name = (full_name or "").strip()
    if not full_name:
        return
    if "fn" in card.contents:
        del card.contents["fn"]
    card.add("fn").value = full_name
    if "n" in card.contents:
        del card.contents["n"]
    card.add("n").value = parse_name(full_name)


# Fields whose disagreement across a cluster means the merge is a judgment call.
# N is intentionally excluded: it's frequently malformed in source data, and
# the merger reconciles it from FN tokens. ROLE is excluded for the same
# reason (often empty/inconsistent and not load-bearing).
AUTOMERGE_FIELDS = ["fn", "bday", "org", "title", "nickname"]


def _normalize_for_compare(prop: str, value) -> str:
    s = str(value) if not isinstance(value, str) else value
    s = s.strip()
    if prop == "fn":
        s = humanize_dotted_name(s)
    return s.lower()


def auto_merge_reason(contacts: list[Contact]) -> str | None:
    """Return None if the cluster is safe to auto-merge, else a reason string
    explaining the field that disagrees. Safety = no conflicting non-empty
    values on any single-valued field that requires judgment."""
    for prop in AUTOMERGE_FIELDS:
        seen: dict[str, str] = {}    # normalized -> first raw value seen
        for c in contacts:
            for child in c.vcard.contents.get(prop, []):
                v = child.value
                if not v:
                    continue
                key = _normalize_for_compare(prop, v)
                if not key:
                    continue
                raw = str(v) if not isinstance(v, str) else v
                if key in seen:
                    continue
                seen[key] = raw
                if len(seen) > 1:
                    a, b = list(seen.values())
                    return f"{prop} differs: {a!r} vs {b!r}"
    return None


def name_quality(s: str) -> int:
    """Score how 'human-formatted' a name string looks. Higher = better."""
    if not s:
        return -1
    score = 0
    if " " in s:
        score += 3                      # multi-word with spaces
    if s != s.lower():
        score += 2                      # has any uppercase
    if "." in s and " " not in s:
        score -= 5                      # likely first.last
    if "_" in s and " " not in s:
        score -= 5                      # likely first_last
    if "@" in s:
        score -= 10                     # email leaked into name field
    return score


@dataclass
class MergeResult:
    survivor_uid: str
    losers: list[str]                # UIDs of contacts to delete
    survivor_href: str
    loser_hrefs: list[str]
    merged_text: str
    survivor_etag: str | None
    loser_etags: dict[str, str | None]


def _rev_key(c: Contact) -> str:
    if hasattr(c.vcard, "rev"):
        return c.vcard.rev.value
    return ""


def _pick_survivor(contacts: list[Contact]) -> Contact:
    # Oldest REV (lexicographic on ISO 8601 works); fall back to first UID.
    def key(c: Contact):
        rev = _rev_key(c) or "9999-99-99T99:99:99Z"
        return (rev, c.uid)
    return min(contacts, key=key)


def _norm_for_dedupe(field: str, value) -> str:
    if field == "email":
        return norm_email(str(value)) or str(value).strip().lower()
    if field == "tel":
        n = norm_phone(str(value), "DE")
        return n or "".join(ch for ch in str(value) if ch.isdigit() or ch == "+")
    if field == "adr":
        # adr value is a vobject Address; stringify all fields
        try:
            return " ".join(filter(None, [
                value.box, value.extended, value.street, value.city,
                value.region, value.code, value.country,
            ])).strip().lower()
        except AttributeError:
            return str(value).strip().lower()
    return str(value).strip().lower()


def _set_single(card: vobject.vCard, prop: str, value, params: dict[str, list[str]] | None = None) -> None:
    if prop in card.contents:
        del card.contents[prop]
    child = card.add(prop)
    child.value = value
    if params:
        for k, vs in params.items():
            child.params[k] = list(vs)


def merge_cluster(contacts: list[Contact]) -> tuple[vobject.vCard, str]:
    """Merge contacts into one vCard. Returns (merged_vcard, survivor_uid)."""
    survivor = _pick_survivor(contacts)
    others = [c for c in contacts if c.uid != survivor.uid]

    merged = vobject.readOne(survivor.raw)

    # Single-valued: pick best across all.
    # FN/N rank by name_quality first; other fields by length. Tiebreak on REV.
    for prop in SINGLE_FIELDS:
        best_val = None
        best_key: tuple = (-1, -1, "")  # (quality, length, rev)
        best_params: dict[str, list[str]] | None = None
        for c in contacts:
            for child in c.vcard.contents.get(prop, []):
                v = child.value
                if not v:
                    continue
                s = str(v) if not isinstance(v, str) else v
                quality = 0
                if prop == "fn":
                    quality = name_quality(s)
                elif prop == "n":
                    # Strongly prefer structurally-complete N (both family AND
                    # given populated). Without this, Google's "Other Contacts"
                    # records with `family='' given='jane.doe'` and phone-label
                    # leftovers like `family='' given='Doe Home'` would tie
                    # with proper iCloud `family='Doe' given='Jane'` records on
                    # a string-quality score, and length tiebreak is
                    # meaningless on padded `str(Name)`.
                    quality = name_quality(s)
                    if hasattr(v, "family") and hasattr(v, "given"):
                        if (v.family or "").strip() and (v.given or "").strip():
                            quality += 10
                key = (quality, len(s), _rev_key(c))
                if key > best_key:
                    best_val = v
                    best_key = key
                    best_params = {k: list(vs) for k, vs in (child.params or {}).items()}
        if best_val is not None:
            _set_single(merged, prop, best_val, best_params)

    # Post-process FN/N for consistency with each other.
    if "fn" in merged.contents:
        fn_child = merged.fn
        # Humanize dotted FN if no clean alternative was available.
        if isinstance(fn_child.value, str) and _DOTTED_NAME.match(fn_child.value):
            fn_child.value = humanize_dotted_name(fn_child.value)
        # If N disagrees with FN (e.g. landline label "Doe Home" got picked
        # but FN is "Jane Doe"), rebuild N from FN tokens.
        # Disagreement = neither family nor given is a token of FN.
        fn_str = fn_child.value if isinstance(fn_child.value, str) else ""
        fn_tokens = {t.lower() for t in fn_str.split() if t}
        n_child = merged.contents.get("n", [None])[0]
        n_val = n_child.value if n_child is not None else None
        n_ok = False
        if n_val is not None and hasattr(n_val, "family") and hasattr(n_val, "given"):
            fam = (n_val.family or "").strip().lower()
            giv = (n_val.given or "").strip().lower()
            n_ok = bool(fam and fam in fn_tokens) or bool(giv and giv in fn_tokens)
        if fn_tokens and not n_ok:
            tokens = fn_str.split()
            if len(tokens) >= 2:
                family = tokens[-1]
                given = " ".join(tokens[:-1])
                if "n" in merged.contents:
                    del merged.contents["n"]
                merged.add("n").value = vobject.vcard.Name(family=family, given=given)

    # Multi-valued: union by normalized form
    for prop in MULTI_FIELDS:
        seen: set[str] = set()
        # First seed from merged (survivor's) existing entries
        existing = list(merged.contents.get(prop, []))
        for child in existing:
            seen.add(_norm_for_dedupe(prop, child.value))
        for c in contacts:
            if c.uid == survivor.uid:
                continue
            for child in c.vcard.contents.get(prop, []):
                key = _norm_for_dedupe(prop, child.value)
                if not key or key in seen:
                    continue
                seen.add(key)
                new_child = merged.add(prop)
                new_child.value = child.value
                for k, vs in (child.params or {}).items():
                    new_child.params[k] = list(vs)

    # NOTE: concatenate distinct
    notes: list[str] = []
    for c in contacts:
        for n in c.vcard.contents.get("note", []):
            t = (n.value or "").strip()
            if t and t not in notes:
                notes.append(t)
    if notes:
        if "note" in merged.contents:
            del merged.contents["note"]
        merged.add("note").value = "\n\n---\n\n".join(notes)

    # PHOTO: largest by length
    best_photo = None
    best_photo_size = -1
    for c in contacts:
        for p in c.vcard.contents.get("photo", []):
            v = p.value
            size = len(v) if isinstance(v, (bytes, bytearray, str)) else 0
            if size > best_photo_size:
                best_photo = p
                best_photo_size = size
    if best_photo is not None:
        if "photo" in merged.contents:
            del merged.contents["photo"]
        new_photo = merged.add("photo")
        new_photo.value = best_photo.value
        for k, vs in (best_photo.params or {}).items():
            new_photo.params[k] = list(vs)

    # Categories: union
    cats: set[str] = set()
    for c in contacts:
        for cat in c.vcard.contents.get("categories", []):
            v = cat.value
            if isinstance(v, list):
                cats.update(x.strip() for x in v if x.strip())
            elif isinstance(v, str):
                cats.update(x.strip() for x in v.split(",") if x.strip())
    if cats:
        if "categories" in merged.contents:
            del merged.contents["categories"]
        merged.add("categories").value = sorted(cats)

    # UID: keep survivor's
    if "uid" in merged.contents:
        del merged.contents["uid"]
    merged.add("uid").value = survivor.uid

    # Fresh REV
    if "rev" in merged.contents:
        del merged.contents["rev"]
    merged.add("rev").value = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    return merged, survivor.uid


def make_merge_result(contacts: list[Contact]) -> MergeResult:
    merged, survivor_uid = merge_cluster(contacts)
    by_uid = {c.uid: c for c in contacts}
    survivor = by_uid[survivor_uid]
    losers = [c for c in contacts if c.uid != survivor_uid]
    return MergeResult(
        survivor_uid=survivor_uid,
        losers=[c.uid for c in losers],
        survivor_href=survivor.href,
        loser_hrefs=[c.href for c in losers],
        merged_text=merged.serialize(),
        survivor_etag=survivor.etag,
        loser_etags={c.uid: c.etag for c in losers},
    )
