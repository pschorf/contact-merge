# contact-merge

Interactive deduplication for Nextcloud contacts via CardDAV.

## Setup

```bash
source .venv/bin/activate
pip install -e .
cp .env.example .env
# edit .env: server URL, username, app password (Settings -> Security -> Devices & sessions)
```

## Usage

```bash
cm fetch                # download all vCards to backup/<timestamp>/
cm detect               # build candidate clusters from latest backup
cm review               # walk clusters interactively (resumable)
cm apply --dry-run      # preview what will change
cm apply --yes          # write merges back to Nextcloud
```

`cm fetch --list` prints available addressbooks.

`cm review` keys: `m` merge, `e` edit in $EDITOR, `s` skip, `d` defer, `q` quit.

State lives in `state/`; backups in `backup/<ISO timestamp>/`. Both gitignored.
