# box_move

A small Python CLI that walks your Box account, finds every file/folder/web-link
you own, and moves the top-most ones into a destination folder you supply.

- Authenticates with **OAuth 2.0** — you log in as yourself in a browser; the
  refresh token is persisted at `~/.box_move_tokens.json` so subsequent runs
  skip the browser.
- Walks the tree from root (or a starting subfolder you pick).
- Picks **top-most** owned items only — moving an owned folder takes its
  contents along, so children of an owned folder aren't moved separately.
- Skips the destination folder and its ancestors, items already at the destination,
  and trashed items.
- Always writes a JSONL plan file before moving. Supports `--dry-run` and an
  interactive `Proceed? [y/N]` confirmation.
- Appends a JSONL audit log of every move attempt (success and error).

## Setup

### 1. Install

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Create a Box Custom App

Done once by whoever has Box developer console access (may need to be your Box
admin if the console is restricted at your org).

1. Go to <https://app.box.com/developers/console>.
2. **Create Platform App → Custom App → User Authentication (OAuth 2.0)**.
3. Name it (e.g. `box_move-cli`) and create.
4. In **Configuration**:
   - **OAuth 2.0 Redirect URIs**: add `http://localhost:8765/callback` (must
     match the CLI's `--redirect-uri`).
   - **Application Scopes**: enable **Read and write all files and folders
     stored in Box**.
   - Note the **Client ID** and **Client Secret** — you'll need them.
5. Save changes.
6. **Authorization → Submit for Authorization**, and have your Box admin
   approve the app under `app.box.com/master/custom-apps`. Enterprise-managed
   accounts (e.g. `umn.app.box.com`) require this step.

> **OAuth 2.0 lets a non-admin user authenticate against an app that someone
> else (e.g. a Box admin) created.** The app's Client ID/Secret can be shared
> with you; when you run the CLI, your browser handles the actual login as
> yourself, and the resulting access token belongs to your account.

### 3. Find the destination folder id

Create the destination folder in Box web UI **while logged in as the account
that will be authenticating**. Open the folder; the URL looks like
`https://umn.app.box.com/folder/384789952173`. The trailing number is the folder id.

## Usage

### Provide app credentials

Provide the Client ID and Client Secret in any of these places (CLI flag beats
env beats config file):

**Option A — `box_config.json` in the project directory** (default location).
Two shapes are accepted:

*A1. Flat shape* — copy [box_config.example.json](box_config.example.json) →
`box_config.json` and fill in the values:

```json
{
  "client_id": "abc123...",
  "client_secret": "xyz789..."
}
```

*A2. Box's native shape* — in the Box dev console, **Configuration → Download
as JSON** gives you a file that nests these keys. Drop it in unedited:

```json
{
  "boxAppSettings": {
    "clientID": "abc123...",
    "clientSecret": "xyz789...",
    "appAuth": { ... }
  },
  "enterpriseID": "..."
}
```

Either way: `chmod 600 box_config.json`. **Do not check this file into git.**

**Option B — environment variables**, e.g. in `~/.zshrc`:

```sh
export BOX_CLIENT_ID='...'
export BOX_CLIENT_SECRET='...'
```

**Option C — CLI flags**: `--client-id ... --client-secret ...`.

Then run:

```sh
# First run: a browser opens; log in as YOUR Box account and consent.
# The refresh token is saved to ~/.box_move_tokens.json (chmod 0600).
python box_move.py --dest 384789952173 --dry-run

# Subsequent runs reuse the refresh token, no browser needed.
python box_move.py --dest 384789952173

# If the stored token is bad or you want to switch accounts:
python box_move.py --dest 384789952173 --reauth
```

### Common combinations

```sh
# Dry run — shows the plan, writes box_move_plan.jsonl, doesn't move anything.
python box_move.py --dest 384789952173 --dry-run

# Execute without the interactive prompt.
python box_move.py --dest 384789952173 --yes

# Restrict to a subtree (useful for testing).
python box_move.py --dest 384789952173 --starting-folder 987654321098 --dry-run
```

### Credential precedence

For each of `client_id` and `client_secret`:
`--client-id` flag > `BOX_CLIENT_ID` env > `client_id` in `box_config.json`.
Both must resolve to a value; otherwise the CLI exits.

### Flags

| Flag                    | Default                          | Purpose                                          |
| ----------------------- | -------------------------------- | ------------------------------------------------ |
| `--dest <id>`           | required                         | Destination folder id.                           |
| `--config <path>`       | `./box_config.json`              | JSON file with `client_id` & `client_secret`.    |
| `--client-id <id>`      | env / config                     | Box app Client ID (enables OAuth).               |
| `--client-secret <s>`   | env / config                     | Box app Client Secret (enables OAuth).           |
| `--token-store <path>`  | `~/.box_move_tokens.json`        | Where OAuth refresh token is persisted (0600).   |
| `--redirect-uri <uri>`  | `http://localhost:8765/callback` | Must match the URI configured in the Box app.    |
| `--reauth`              | off                              | Discard stored tokens and re-run browser flow.   |
| `--dry-run`             | off                              | Plan only; don't move.                           |
| `--yes`                 | off                              | Skip the `Proceed?` prompt.                      |
| `--starting-folder <id>`| `0` (root)                       | Walk only this subtree.                          |
| `--allow-foreign-dest`  | off                              | Permit a destination not owned by you.           |
| `--plan <path>`         | `./box_move_plan.jsonl`          | Plan output path.                                |
| `--log <path>`          | `./box_move_log.jsonl`           | Audit log path.                                  |

## Output files

- **`box_move_plan.jsonl`** — one item per line, the plan written before any
  mutation runs.
  ```json
  {"type": "folder", "id": "12345", "name": "Tax 2024", "src_parent_id": "0"}
  ```
- **`box_move_log.jsonl`** — appended during the run, one row per move attempt.
  ```json
  {"ts": "2026-05-27T20:14:03+00:00", "type": "folder", "id": "12345", "name": "Tax 2024", "src_parent_id": "0", "dest_id": "999", "status": "ok"}
  {"ts": "2026-05-27T20:14:05+00:00", "type": "file",   "id": "67890", "name": "report.pdf", "src_parent_id": "55", "dest_id": "999", "status": "error", "http_status": 409, "code": "item_name_in_use", "error": "Item with the same name already exists"}
  ```

## How "top-most owned" works

If you own folder `A/` which contains owned file `A/b.txt`, only `A/` is moved —
`b.txt` is carried along. If you own `A/c.txt` but folder `A/` is owned by a
collaborator, only `c.txt` is moved.

If the **destination** itself is inside an owned folder (e.g. you put dest under
`/My Files/Archive/` and you own `My Files`), that ancestor folder is **never
moved** — moving it would move the destination too. But the walker still
descends through it, so other owned items inside `My Files/` that aren't on the
destination path get hoisted into dest.

## Common failures

- **`401 Unauthorized - Cannot authorize with this service`** — almost always
  the custom app hasn't been authorized for your enterprise. In the Box
  developer console, open your app → **Authorization → Submit for
  Authorization**, then have a Box admin approve it under
  `app.box.com/master/custom-apps`. Enterprise-managed accounts (e.g.
  `umn.app.box.com`) require this even for personal use.
- **`401` mid-run** — the stored refresh token is no longer valid. Rerun with
  `--reauth` to redo the browser flow; items already moved won't reappear in
  the plan because their parent is now the destination.
- **`403 access_denied_insufficient_permissions`** — usually means the
  destination forbids writes, or you lack collaboration rights to move from
  the source. Logged and skipped.
- **`409 item_name_in_use`** — the destination already contains an item with
  the same name. Logged and skipped. Rename the source in the Box UI and rerun,
  or move it manually.

## Limitations / not implemented (v1)

- No OAuth refresh-token flow — developer token only.
- No rename-on-conflict; collisions are logged and skipped.
- No moves from/to trash.
- No concurrent moves (sequential keeps rate limits comfortable).
- No cross-enterprise transfers.
