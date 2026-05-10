"""Interactive cluster review using rich."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
import vobject

from .dedupe import Contact
from .merge import make_merge_result, MergeResult, set_name
from .state import Decision, StoredCluster

DISPLAY_FIELDS = ["fn", "n", "org", "title", "email", "tel", "adr", "url", "bday", "note", "categories"]


def _values_str(card: vobject.vCard, prop: str) -> list[str]:
    out: list[str] = []
    for child in card.contents.get(prop, []):
        v = child.value
        if isinstance(v, list):
            out.append(", ".join(str(x) for x in v))
        elif v is None:
            continue
        else:
            params = ""
            if child.params:
                t = child.params.get("TYPE")
                if t:
                    params = f" ({','.join(t)})"
            out.append(f"{v}{params}")
    return out


def render_cluster(console: Console, cluster: StoredCluster, contacts: list[Contact], merged: MergeResult, picked_note: str | None = None) -> None:
    title = f"Cluster {cluster.id}  ({len(contacts)} contacts)"
    if picked_note:
        title += f"  [yellow]{picked_note}[/yellow]"
    table = Table(title=title, show_lines=True)
    table.add_column("field", style="bold cyan", no_wrap=True)
    for i, c in enumerate(contacts, 1):
        marker = "  [green](survivor)[/green]" if c.uid == merged.survivor_uid else ""
        # Use parens not brackets so rich markup doesn't eat the digit
        table.add_column(f"({i}) {c.name or '(no name)'}\n[dim]{c.uid[:12]}[/dim]{marker}")

    for prop in DISPLAY_FIELDS:
        row = [prop]
        all_values = [_values_str(c.vcard, prop) for c in contacts]
        canon = {tuple(sorted(v)) for v in all_values}
        differs = len(canon) > 1
        for vals in all_values:
            cell = "\n".join(vals) if vals else "[dim]—[/dim]"
            if differs and vals:
                cell = f"[yellow]{cell}[/yellow]"
            row.append(cell)
        table.add_row(*row)

    console.print(table)
    console.print()
    if cluster.reasons:
        console.print(Panel("\n".join(cluster.reasons), title="match reasons", border_style="dim"))

    merged_card = vobject.readOne(merged.merged_text)
    preview = Table(title="merged preview", show_header=False, box=None)
    preview.add_column("field", style="bold cyan", no_wrap=True)
    preview.add_column("value")
    for prop in DISPLAY_FIELDS:
        vals = _values_str(merged_card, prop)
        if vals:
            preview.add_row(prop, "\n".join(vals))
    console.print(Panel(preview, title=f"will write to {merged.survivor_uid[:12]}", border_style="green"))


def edit_in_editor(text: str) -> str | None:
    editor = os.environ.get("EDITOR", "vi")
    with tempfile.NamedTemporaryFile("w", suffix=".vcf", delete=False) as f:
        f.write(text)
        path = f.name
    try:
        subprocess.call([editor, path])
        edited = Path(path).read_text()
        if edited.strip() == text.strip():
            return None
        try:
            vobject.readOne(edited)
        except Exception as e:
            return f"__INVALID__:{e}"
        return edited
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def parse_pick(spec: str, n: int) -> list[int] | None:
    """Parse '1,3,5' or '1-3,5' into 0-based indices. Returns None on bad input."""
    spec = spec.strip()
    if not spec:
        return None
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            try:
                a, b = part.split("-", 1)
                lo, hi = int(a), int(b)
            except ValueError:
                return None
            if lo > hi or lo < 1 or hi > n:
                return None
            for i in range(lo, hi + 1):
                out.add(i - 1)
        else:
            try:
                idx = int(part)
            except ValueError:
                return None
            if idx < 1 or idx > n:
                return None
            out.add(idx - 1)
    return sorted(out)


PROMPT = (
    r"[bold]\[m]erge / \[p]ick / \[r]ename / \[e]dit / \[s]kip / \[d]efer / \[q]uit[/bold] > "
)


def prompt_decision(
    console: Console,
    cluster: StoredCluster,
    contacts: list[Contact],
) -> tuple[str, Decision | None]:
    """Returns (action_taken, decision_or_None). action in {merge, skip, defer, quit}."""
    working = list(contacts)              # narrowed by 'pick'
    merged = make_merge_result(working)
    while True:
        console.clear()
        note = None
        if len(working) != len(contacts):
            note = f"(picked {len(working)} of {len(contacts)})"
        render_cluster(console, cluster, working, merged, picked_note=note)
        console.print()
        choice = console.input(PROMPT).strip().lower()

        if choice in ("m", "merge"):
            if len(working) < 2:
                console.print("[red]Need at least 2 records to merge.[/red]")
                console.input("press enter")
                continue
            return "merge", Decision(
                cluster_id=cluster.id,
                action="merge",
                survivor_uid=merged.survivor_uid,
                merged_text=merged.merged_text,
                losers=merged.losers,
                survivor_href=merged.survivor_href,
                loser_hrefs=merged.loser_hrefs,
                survivor_etag=merged.survivor_etag,
                loser_etags=merged.loser_etags,
            )
        if choice in ("s", "skip"):
            return "skip", Decision(cluster_id=cluster.id, action="skip")
        if choice in ("d", "defer", ""):
            return "defer", None
        if choice in ("q", "quit"):
            return "quit", None
        if choice in ("p", "pick"):
            spec = console.input(
                f"[bold]indices to keep (e.g. 1,3,5 or 1-3); 'all' to reset[/bold] (1..{len(contacts)}) > "
            ).strip().lower()
            if spec in ("all", "reset", ""):
                working = list(contacts)
                merged = make_merge_result(working)
                continue
            indices = parse_pick(spec, len(contacts))
            if indices is None:
                console.print(f"[red]Bad input: {spec!r}[/red]")
                console.input("press enter")
                continue
            if len(indices) < 2:
                console.print("[red]Pick at least 2 records (or use 'all' to reset).[/red]")
                console.input("press enter")
                continue
            working = [contacts[i] for i in indices]
            merged = make_merge_result(working)
            continue
        if choice in ("r", "rename"):
            new_name = console.input("[bold]new name (e.g. Jane Doe)[/bold] > ").strip()
            if not new_name:
                continue
            card = vobject.readOne(merged.merged_text)
            set_name(card, new_name)
            merged = MergeResult(
                survivor_uid=merged.survivor_uid,
                losers=merged.losers,
                survivor_href=merged.survivor_href,
                loser_hrefs=merged.loser_hrefs,
                merged_text=card.serialize(),
                survivor_etag=merged.survivor_etag,
                loser_etags=merged.loser_etags,
            )
            continue
        if choice in ("e", "edit"):
            edited = edit_in_editor(merged.merged_text)
            if edited is None:
                console.print("[yellow]No changes.[/yellow]")
                continue
            if edited.startswith("__INVALID__:"):
                console.print(f"[red]Edited vCard is invalid: {edited[len('__INVALID__:'):]}[/red]")
                console.input("press enter to retry")
                continue
            merged = MergeResult(
                survivor_uid=merged.survivor_uid,
                losers=merged.losers,
                survivor_href=merged.survivor_href,
                loser_hrefs=merged.loser_hrefs,
                merged_text=edited,
                survivor_etag=merged.survivor_etag,
                loser_etags=merged.loser_etags,
            )
            continue
        console.print(f"[red]Unknown choice: {choice!r}[/red]")
        console.input("press enter")
