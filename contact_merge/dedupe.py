"""Detect duplicate clusters from a list of parsed vCards."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from rapidfuzz import fuzz
import vobject

from .normalize import norm_email, norm_name, norm_phone


@dataclass
class Contact:
    uid: str
    href: str
    etag: str | None
    raw: str
    vcard: vobject.vCard
    emails: list[str]   # normalized
    phones: list[str]   # normalized E.164
    name: str           # FN, original case
    name_norm: str      # normalized for matching


def _values(card: vobject.vCard, prop: str) -> list[str]:
    out: list[str] = []
    if prop not in card.contents:
        return out
    for c in card.contents.get(prop, []):
        v = getattr(c, "value", None)
        if isinstance(v, str) and v.strip():
            out.append(v)
    return out


def parse_contact(href: str, etag: str | None, raw: str, region: str) -> Contact | None:
    try:
        card = vobject.readOne(raw)
    except Exception:
        return None
    if not hasattr(card, "fn"):
        return None
    uid = card.uid.value if hasattr(card, "uid") else href
    fn = card.fn.value if card.fn.value else ""
    emails = sorted({e for e in (norm_email(v) for v in _values(card, "email")) if e})
    phones = sorted({p for p in (norm_phone(v, region) for v in _values(card, "tel")) if p})
    return Contact(
        uid=uid,
        href=href,
        etag=etag,
        raw=raw,
        vcard=card,
        emails=emails,
        phones=phones,
        name=fn,
        name_norm=norm_name(fn),
    )


class _UnionFind:
    def __init__(self, items: Iterable[str]):
        self.parent = {x: x for x in items}

    def find(self, x: str) -> str:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb

    def groups(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = defaultdict(list)
        for x in self.parent:
            out[self.find(x)].append(x)
        return out


@dataclass
class Cluster:
    uids: list[str]
    reasons: list[str] = field(default_factory=list)


def build_clusters(contacts: list[Contact], name_threshold: int = 92) -> list[Cluster]:
    by_uid = {c.uid: c for c in contacts}
    uf = _UnionFind(by_uid.keys())

    # Reasons keyed on frozenset of two UIDs (canonical pair)
    reasons: dict[frozenset, list[str]] = defaultdict(list)

    # 1) email
    by_email: dict[str, list[str]] = defaultdict(list)
    for c in contacts:
        for e in c.emails:
            by_email[e].append(c.uid)
    for email, uids in by_email.items():
        if len(uids) > 1:
            anchor = uids[0]
            for other in uids[1:]:
                uf.union(anchor, other)
                reasons[frozenset({anchor, other})].append(f"email={email}")

    # 2) phone
    by_phone: dict[str, list[str]] = defaultdict(list)
    for c in contacts:
        for p in c.phones:
            by_phone[p].append(c.uid)
    for phone, uids in by_phone.items():
        if len(uids) > 1:
            anchor = uids[0]
            for other in uids[1:]:
                uf.union(anchor, other)
                reasons[frozenset({anchor, other})].append(f"phone={phone}")

    # 3) fuzzy name via rapidfuzz token_sort_ratio.
    # For 2000 contacts, O(n^2) ~= 4M comparisons; the rapidfuzz C scorer handles this in a couple seconds.
    named = [c for c in contacts if c.name_norm]
    n = len(named)
    for i in range(n):
        a_name = named[i].name_norm
        a_uid = named[i].uid
        for j in range(i + 1, n):
            score = fuzz.token_sort_ratio(a_name, named[j].name_norm)
            if score >= name_threshold:
                b_uid = named[j].uid
                uf.union(a_uid, b_uid)
                reasons[frozenset({a_uid, b_uid})].append(
                    f"name~{int(score)}:{named[i].name}|{named[j].name}"
                )

    clusters: list[Cluster] = []
    for _, uids in uf.groups().items():
        if len(uids) < 2:
            continue
        cluster_reasons: list[str] = []
        for i in range(len(uids)):
            for j in range(i + 1, len(uids)):
                cluster_reasons.extend(reasons.get(frozenset({uids[i], uids[j]}), []))
        clusters.append(Cluster(uids=sorted(uids), reasons=sorted(set(cluster_reasons))))
    clusters.sort(key=lambda c: (-len(c.uids), c.uids[0]))
    return clusters
