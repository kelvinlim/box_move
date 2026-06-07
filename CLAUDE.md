# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-file Python CLI (`box_move.py`) that walks a user's Box account, finds files/folders they own, and moves the **top-most** owned items into a destination folder. Built for a UMN enterprise account where the user can log into Box as themselves but only an admin account (`mntic009@umn.edu`) has dev-console access.

## Commands

Everything runs out of `.venv/`. Activate or call the binaries directly:

```sh
# Initial setup (only once)
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Dry-run — writes ./box_move_plan.jsonl, no mutation
./box_move.py --dest <FOLDER_ID> --dry-run

# Real run — interactive prompt before any move
./box_move.py --dest <FOLDER_ID>

# Test on a subtree instead of the full account
./box_move.py --dest <FOLDER_ID> --starting-folder <SUBTREE_ID> --dry-run

# Force re-doing the browser OAuth flow (discards stored refresh token)
./box_move.py --dest <FOLDER_ID> --reauth

# Syntax check (no test suite or linter is configured)
.venv/bin/python -m py_compile box_move.py
```

There are no tests, no linter, no build step. The full flag reference is in `argparse` (`./box_move.py --help`) and [README.md](README.md).

## Architecture

### Auth (OAuth 2.0 only — no dev-token path)

Resolution order per credential, both must resolve:
1. `--client-id` / `--client-secret` flags
2. `BOX_CLIENT_ID` / `BOX_CLIENT_SECRET` env vars
3. `box_config.json` (path overridable via `--config`)

`extract_box_credentials()` accepts **two JSON shapes** in the config file:
- Flat: `{"client_id": "...", "client_secret": "..."}`
- Box's native dev-console download: `{"boxAppSettings": {"clientID": "...", "clientSecret": "..."}}` (note the capital `ID`)

This means the user can drop the unedited JSON from the Box dev console straight in as `box_config.json`. Don't break this.

First run starts a local HTTP server on `http://localhost:8765/callback`, opens a browser for the OAuth consent screen, captures the auth code, exchanges it for tokens, and persists them at `~/.box_move_tokens.json` (chmod 0600). Subsequent runs reuse the refresh token; `boxsdk` auto-refreshes via the `store_tokens` callback.

### Discovery — the top-most owned algorithm

`walk()` is the core trick. BFS from a starting folder (default `"0"` = root) using marker pagination on `get_items()`. Per item:

- **Owned by user, any type**: yield it. If it's a folder, **do not descend** — moving the folder takes its contents along, so descending would yield redundant moves of already-included children.
- **Not owned by user, folder**: descend (owned items may live deeper in a collaborator's folder).
- **Not owned by user, file/weblink**: ignore.
- **Already at destination**: skip (no-op move).
- **Destination folder or its ancestors**: never yielded. Ancestors are still descended through, so owned items in their non-destination subtrees do get hoisted into dest. This is why `destination_ancestors()` builds the skip set from `path_collection`.

Editing this function is the most error-prone change in the codebase — preserve the "don't descend into owned folders" + "do descend through ancestors" invariants or correctness breaks.

### Execution

Sequential moves, 150ms inter-call sleep (`MOVE_SLEEP_SEC`) to stay under Box's ~10 req/s soft limit. `boxsdk` handles 429/5xx retries internally. Three item types — file, folder, web_link — each has its own SDK accessor (`client.file()`, `client.folder()`, `client.web_link()`), all moved via `update_info(data={"parent": {"id": dest_id}})`.

### Output files

- `box_move_plan.jsonl` — written before any mutation, full plan.
- `box_move_log.jsonl` — appended per-attempt during execution; rows are `{ts, type, id, name, src_parent_id, dest_id, status, http_status?, code?, error?}`. The 401 branch breaks the loop with a "rerun with `--reauth`" message; other errors are logged and the loop continues.

## Box-side gotchas (UMN context)

- The custom app **must be admin-authorized** for the UMN enterprise before any token (OAuth or dev) works. The 401 `Cannot authorize with this service` error means this hasn't happened. Submit via dev-console → Authorization → Submit for Authorization.
- The OAuth Redirect URI `http://localhost:8765/callback` **must be registered in the app's Configuration → OAuth 2.0 Redirect URI field**. This is a different field from "Allowed Origins (CORS Domains)" — confusing them gets you `redirect_uri_mismatch`.
- The dev console is mntic009-only; the actual file owner authenticates via OAuth as their personal account. The CLI's auth model exists specifically to bridge this split.
- Box `/s/<slug>` URLs are shared links, not folder IDs. Folder IDs live in `/folder/<numeric-id>` URLs.

## Files not in git

`.gitignore` keeps secrets and run artifacts out: `box_config.json`, `.box_move_tokens.json`, `*.token`, both JSONL outputs, `.venv/`, `__pycache__/`. The user has at times had a `umn_box_config.json` lying around — that's also a secrets file (Box's downloaded JSON with client_id/secret); add it to `.gitignore` if it's intended to stay, or delete it.
