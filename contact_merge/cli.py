"""CLI: cm fetch / detect / review / apply."""
from __future__ import annotations

import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import click
from dotenv import load_dotenv
from rich.console import Console
from rich.progress import Progress, BarColumn, TextColumn, TimeRemainingColumn

import vobject

from . import state
from .carddav import CardDAVClient
from .dedupe import build_clusters, parse_contact
from .merge import auto_merge_reason, make_merge_result, set_name

console = Console()


def _load_env() -> dict[str, str]:
    load_dotenv(state.PROJECT_ROOT / ".env")
    required = ["NEXTCLOUD_URL", "NEXTCLOUD_USERNAME", "NEXTCLOUD_APP_PASSWORD"]
    missing = [k for k in required if not os.environ.get(k)]
    if missing:
        console.print(f"[red]Missing env vars: {', '.join(missing)}[/red]")
        console.print("Copy .env.example to .env and fill in.")
        sys.exit(2)
    return {
        "url": os.environ["NEXTCLOUD_URL"].rstrip("/"),
        "user": os.environ["NEXTCLOUD_USERNAME"],
        "pw": os.environ["NEXTCLOUD_APP_PASSWORD"],
        "book": os.environ.get("NEXTCLOUD_ADDRESSBOOK", "Contacts"),
        "region": os.environ.get("PHONE_DEFAULT_REGION", "DE"),
    }


def _safe_filename(uid: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", uid)[:120] + ".vcf"


@click.group()
def cli():
    """Nextcloud contact deduplication tool."""


@cli.command("fetch")
@click.option("--list", "list_books", is_flag=True, help="List addressbooks and exit.")
def cmd_fetch(list_books: bool):
    """Download all vCards to backup/<timestamp>/."""
    env = _load_env()
    client = CardDAVClient(env["url"], env["user"], env["pw"])

    if list_books:
        for b in client.list_addressbooks():
            console.print(f"  [cyan]{b.name}[/cyan]  {b.href}")
        return

    book = client.find_addressbook(env["book"])
    console.print(f"Addressbook: [cyan]{book.name}[/cyan]")

    state.ensure_dirs()
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = state.BACKUP_ROOT / ts
    out_dir.mkdir(parents=True)

    refs = client.list_contacts(book)
    console.print(f"Found {len(refs)} contacts. Downloading…")

    index_lines: list[str] = []
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("fetching", total=len(refs))
        for ref in refs:
            client.fetch(ref)
            # Use last URL segment as filename to avoid collisions
            fname = _safe_filename(ref.href.rsplit("/", 1)[-1])
            (out_dir / fname).write_text(ref.raw, encoding="utf-8")
            index_lines.append(f"{fname}\t{ref.etag or ''}\t{ref.href}")
            progress.advance(task)
    (out_dir / "_index.tsv").write_text("\n".join(index_lines), encoding="utf-8")
    console.print(f"[green]Saved {len(refs)} vCards to {out_dir}[/green]")


@cli.command("detect")
@click.option("--name-threshold", default=92, show_default=True, help="rapidfuzz token_sort_ratio threshold for name matching.")
def cmd_detect(name_threshold: int):
    """Build clusters from the latest backup."""
    env = _load_env()
    backup = state.latest_backup()
    if backup is None:
        console.print("[red]No backup found. Run `cm fetch` first.[/red]")
        sys.exit(2)
    console.print(f"Reading backup: [cyan]{backup}[/cyan]")
    index_file = backup / "_index.tsv"
    if not index_file.exists():
        console.print("[red]_index.tsv missing in backup directory.[/red]")
        sys.exit(2)
    contacts = []
    for line in index_file.read_text().splitlines():
        if not line.strip():
            continue
        fname, etag, href = line.split("\t", 2)
        raw = (backup / fname).read_text(encoding="utf-8")
        c = parse_contact(href=href, etag=etag or None, raw=raw, region=env["region"])
        if c is not None:
            contacts.append(c)
    console.print(f"Parsed {len(contacts)} contacts. Clustering…")
    clusters = build_clusters(contacts, name_threshold=name_threshold)
    stored = [
        state.StoredCluster(id=state.cluster_id(c.uids), uids=c.uids, reasons=c.reasons)
        for c in clusters
    ]
    state.save_clusters(stored)
    n_dupes = sum(len(c.uids) for c in clusters)
    console.print(f"[green]{len(clusters)} clusters covering {n_dupes} contacts.[/green]")
    console.print(f"Saved to {state.CLUSTERS_FILE}")


@cli.command("review")
@click.option("--limit", type=int, default=None, help="Stop after N decisions.")
@click.option("--reset", is_flag=True, help="Discard prior decisions and start over.")
def cmd_review(limit: int | None, reset: bool):
    """Walk clusters interactively (resumable)."""
    from .review import prompt_decision  # local import: rich startup cost

    env = _load_env()
    backup = state.latest_backup()
    if backup is None:
        console.print("[red]No backup found.[/red]")
        sys.exit(2)
    clusters = state.load_clusters()
    if not clusters:
        console.print("[red]No clusters. Run `cm detect`.[/red]")
        sys.exit(2)

    # Load all contacts from backup
    index_file = backup / "_index.tsv"
    contacts_by_uid = {}
    for line in index_file.read_text().splitlines():
        if not line.strip():
            continue
        fname, etag, href = line.split("\t", 2)
        raw = (backup / fname).read_text(encoding="utf-8")
        c = parse_contact(href=href, etag=etag or None, raw=raw, region=env["region"])
        if c is not None:
            contacts_by_uid[c.uid] = c

    decisions = {} if reset else state.load_decisions()
    pending = [c for c in clusters if c.id not in decisions]

    console.print(
        f"[cyan]{len(decisions)}[/cyan] decided, [yellow]{len(pending)}[/yellow] pending of {len(clusters)} total."
    )
    if not pending:
        console.print("[green]Nothing left to review.[/green]")
        return

    n_done = 0
    for cluster in pending:
        members = [contacts_by_uid[u] for u in cluster.uids if u in contacts_by_uid]
        if len(members) < 2:
            console.print(f"[dim]skipping {cluster.id}: <2 members in backup[/dim]")
            decisions[cluster.id] = state.Decision(cluster_id=cluster.id, action="skip", note="orphaned")
            state.save_decisions(decisions)
            continue
        action, decision = prompt_decision(console, cluster, members)
        if action == "quit":
            console.print("[yellow]quit. progress saved.[/yellow]")
            break
        if action == "defer":
            continue
        if decision is not None:
            decisions[cluster.id] = decision
            state.save_decisions(decisions)
            n_done += 1
        if limit is not None and n_done >= limit:
            console.print(f"[cyan]limit {limit} reached[/cyan]")
            break

    merge_count = sum(1 for d in decisions.values() if d.action == "merge")
    skip_count = sum(1 for d in decisions.values() if d.action == "skip")
    console.print(f"Decisions: [green]{merge_count} merge[/green], [dim]{skip_count} skip[/dim]")


@cli.command("apply")
@click.option("--yes", is_flag=True, help="Actually mutate. Without this, dry-run.")
@click.option("--dry-run", is_flag=True, help="Preview only (this is also the default).")
@click.option("--max-backup-age-hours", type=int, default=24, show_default=True)
def cmd_apply(yes: bool, dry_run: bool, max_backup_age_hours: int):
    """Apply approved merges to Nextcloud."""
    if dry_run and yes:
        console.print("[red]--dry-run and --yes are mutually exclusive.[/red]")
        sys.exit(2)
    env = _load_env()
    decisions = state.load_decisions()
    merges = [d for d in decisions.values() if d.action == "merge"]
    if not merges:
        console.print("Nothing to apply.")
        return

    backup = state.latest_backup()
    if backup is None:
        console.print("[red]No backup; refusing to apply.[/red]")
        sys.exit(2)
    age = datetime.now() - datetime.fromtimestamp(backup.stat().st_mtime)
    if age > timedelta(hours=max_backup_age_hours):
        console.print(
            f"[red]Backup is {age} old (>{max_backup_age_hours}h). "
            "Run `cm fetch` to take a fresh snapshot before applying.[/red]"
        )
        sys.exit(2)

    console.print(f"{len(merges)} merges to apply.")
    if not yes:
        console.print("[yellow]DRY RUN — pass --yes to actually mutate.[/yellow]")
        for d in merges:
            console.print(
                f"  merge {len(d.losers) + 1} -> 1: PUT {d.survivor_href} ; "
                f"DELETE {len(d.loser_hrefs)} losers"
            )
        return

    client = CardDAVClient(env["url"], env["user"], env["pw"])
    ok = 0
    failed = 0
    with Progress(
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        TextColumn("{task.completed}/{task.total}"),
        TextColumn("[green]{task.fields[ok]} ok[/green] [red]{task.fields[fail]} fail[/red]"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        task = progress.add_task("applying", total=len(merges), ok=0, fail=0)
        for d in merges:
            try:
                assert d.survivor_href and d.merged_text
                client.put(d.survivor_href, d.merged_text, if_match=d.survivor_etag)
                # losers and loser_hrefs are parallel lists by construction in make_merge_result
                for uid, href in zip(d.losers, d.loser_hrefs):
                    client.delete(href, if_match=d.loser_etags.get(uid))
                state.append_apply_log(f"OK\t{d.cluster_id}\t{d.survivor_uid}\t{len(d.losers)} deleted")
                ok += 1
            except Exception as e:
                state.append_apply_log(f"ERR\t{d.cluster_id}\t{e}")
                console.print(f"[red]Failed cluster {d.cluster_id}: {e}[/red]")
                failed += 1
                progress.advance(task)
                progress.update(task, ok=ok, fail=failed)
                break  # stop on first failure
            progress.advance(task)
            progress.update(task, ok=ok, fail=failed)
    console.print(f"[green]{ok} applied[/green], [red]{failed} failed[/red]")


@cli.command("automerge")
@click.option("--yes", is_flag=True, help="Write decisions to state. Without this, dry-run.")
@click.option("--explain", is_flag=True, help="Print the reason each non-eligible cluster was skipped.")
def cmd_automerge(yes: bool, explain: bool):
    """Auto-decide clusters with no field conflicts.

    A cluster is eligible when every single-valued field (FN, BDAY, ORG, TITLE,
    NICKNAME) either agrees across all members or is empty. Multi-valued fields
    (email, phone, address) are always safely unioned by the merger.

    Eligible clusters get an action='merge' decision saved to state. The rest
    are left alone for `cm review`. Apply with `cm apply --yes` as usual.
    """
    env = _load_env()
    backup = state.latest_backup()
    if backup is None:
        console.print("[red]No backup; run `cm fetch` first.[/red]")
        sys.exit(2)
    clusters = state.load_clusters()
    if not clusters:
        console.print("[red]No clusters; run `cm detect`.[/red]")
        sys.exit(2)

    # Load contacts from backup
    index_file = backup / "_index.tsv"
    contacts_by_uid = {}
    for line in index_file.read_text().splitlines():
        if not line.strip():
            continue
        fname, etag, href = line.split("\t", 2)
        raw = (backup / fname).read_text(encoding="utf-8")
        c = parse_contact(href=href, etag=etag or None, raw=raw, region=env["region"])
        if c is not None:
            contacts_by_uid[c.uid] = c

    decisions = state.load_decisions()
    pending = [c for c in clusters if c.id not in decisions]

    eligible: list[tuple[state.StoredCluster, state.Decision]] = []
    skipped_reasons: dict[str, int] = {}
    for cluster in pending:
        members = [contacts_by_uid[u] for u in cluster.uids if u in contacts_by_uid]
        if len(members) < 2:
            skipped_reasons["<2 members in backup"] = skipped_reasons.get("<2 members in backup", 0) + 1
            continue
        reason = auto_merge_reason(members)
        if reason is not None:
            skipped_reasons[reason.split(":", 1)[0]] = skipped_reasons.get(reason.split(":", 1)[0], 0) + 1
            if explain:
                console.print(f"  [dim]{cluster.id}[/dim]  skip: {reason}")
            continue
        m = make_merge_result(members)
        eligible.append((cluster, state.Decision(
            cluster_id=cluster.id,
            action="merge",
            survivor_uid=m.survivor_uid,
            merged_text=m.merged_text,
            losers=m.losers,
            survivor_href=m.survivor_href,
            loser_hrefs=m.loser_hrefs,
            survivor_etag=m.survivor_etag,
            loser_etags=m.loser_etags,
            note="automerge",
        )))

    console.print(
        f"Pending clusters: {len(pending)}.  "
        f"[green]Eligible: {len(eligible)}[/green].  "
        f"Skipped: {sum(skipped_reasons.values())}."
    )
    if skipped_reasons:
        console.print("Skip reasons:")
        for reason, count in sorted(skipped_reasons.items(), key=lambda x: -x[1]):
            console.print(f"  [dim]{count:5d}[/dim]  {reason}")

    if not eligible:
        return
    if not yes:
        console.print("[yellow]DRY RUN — pass --yes to write decisions.[/yellow]")
        for cl, dec in eligible[:10]:
            console.print(f"  would merge cluster {cl.id} ({len(cl.uids)} -> 1)")
        if len(eligible) > 10:
            console.print(f"  ... +{len(eligible) - 10} more")
        return

    for cl, dec in eligible:
        decisions[cl.id] = dec
    state.save_decisions(decisions)
    console.print(f"[green]Wrote {len(eligible)} merge decisions to {state.DECISIONS_FILE}[/green]")
    console.print("Run `cm apply --dry-run` to preview, then `cm apply --yes` to push.")


@cli.command("rename")
@click.argument("uid")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Actually write to Nextcloud. Without this, dry-run.")
def cmd_rename(uid: str, name: str, yes: bool):
    """Set FN and N on an existing contact: cm rename <uid> "First Last"."""
    env = _load_env()
    backup = state.latest_backup()
    if backup is None:
        console.print("[red]No backup; run `cm fetch` first.[/red]")
        sys.exit(2)
    index_file = backup / "_index.tsv"
    target_href = target_etag = target_fname = None
    for line in index_file.read_text().splitlines():
        if not line.strip():
            continue
        f, e, h = line.split("\t", 2)
        text = (backup / f).read_text(encoding="utf-8")
        m = re.search(r"^UID:(.+)$", text, re.M)
        if m and m.group(1).strip() == uid:
            target_href, target_etag, target_fname = h, e, f
            break
    if target_href is None:
        console.print(f"[red]UID {uid} not found in latest backup.[/red]")
        sys.exit(2)
    raw = (backup / target_fname).read_text(encoding="utf-8")
    card = vobject.readOne(raw)
    set_name(card, name)
    if "rev" in card.contents:
        del card.contents["rev"]
    card.add("rev").value = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    new_text = card.serialize()
    console.print(f"[cyan]FN[/cyan]: {card.fn.value}")
    console.print(f"[cyan]N [/cyan]: family={card.n.value.family!r} given={card.n.value.given!r} additional={card.n.value.additional!r}")
    if not yes:
        console.print("[yellow]DRY RUN — pass --yes to write to Nextcloud.[/yellow]")
        return
    client = CardDAVClient(env["url"], env["user"], env["pw"])
    client.put(target_href, new_text, if_match=target_etag or None)
    console.print(f"[green]Updated {uid}[/green]")


if __name__ == "__main__":
    cli()
