"""Persistent state: backup index, clusters, decisions."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKUP_ROOT = PROJECT_ROOT / "backup"
STATE_DIR = PROJECT_ROOT / "state"
CLUSTERS_FILE = STATE_DIR / "clusters.json"
DECISIONS_FILE = STATE_DIR / "decisions.json"
APPLY_LOG = STATE_DIR / "apply.log"

Action = Literal["merge", "skip"]


@dataclass
class StoredCluster:
    id: str            # stable hash of sorted UIDs
    uids: list[str]
    reasons: list[str]


@dataclass
class Decision:
    cluster_id: str
    action: Action
    survivor_uid: str | None = None       # for merge
    merged_text: str | None = None        # for merge (post-edit)
    losers: list[str] = field(default_factory=list)
    survivor_href: str | None = None
    loser_hrefs: list[str] = field(default_factory=list)
    survivor_etag: str | None = None
    loser_etags: dict[str, str | None] = field(default_factory=dict)
    note: str = ""


def ensure_dirs() -> None:
    BACKUP_ROOT.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def latest_backup() -> Path | None:
    if not BACKUP_ROOT.exists():
        return None
    children = sorted([p for p in BACKUP_ROOT.iterdir() if p.is_dir()])
    return children[-1] if children else None


def cluster_id(uids: list[str]) -> str:
    import hashlib
    h = hashlib.sha1("|".join(sorted(uids)).encode("utf-8")).hexdigest()
    return h[:16]


def save_clusters(clusters: list[StoredCluster]) -> None:
    ensure_dirs()
    CLUSTERS_FILE.write_text(json.dumps([asdict(c) for c in clusters], indent=2))


def load_clusters() -> list[StoredCluster]:
    if not CLUSTERS_FILE.exists():
        return []
    raw = json.loads(CLUSTERS_FILE.read_text())
    return [StoredCluster(**c) for c in raw]


def load_decisions() -> dict[str, Decision]:
    if not DECISIONS_FILE.exists():
        return {}
    raw = json.loads(DECISIONS_FILE.read_text())
    return {k: Decision(**v) for k, v in raw.items()}


def save_decisions(decisions: dict[str, Decision]) -> None:
    ensure_dirs()
    DECISIONS_FILE.write_text(
        json.dumps({k: asdict(v) for k, v in decisions.items()}, indent=2)
    )


def append_apply_log(line: str) -> None:
    ensure_dirs()
    with APPLY_LOG.open("a") as f:
        f.write(line.rstrip() + "\n")
