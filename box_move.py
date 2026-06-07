#!/usr/bin/env python3
"""box_move — move all Box items you own into a destination folder.

Walks your Box account from a starting folder (default: root), finds items whose
owner is you, and moves the top-most ones to a destination folder you supply.

Usage:
    python box_move.py --dest <FOLDER_ID> [--dry-run] [--starting-folder <ID>]
"""

import argparse
import http.server
import json
import os
import sys
import threading
import time
import urllib.parse
import webbrowser
from collections import deque
from datetime import datetime, timezone

from boxsdk import Client, OAuth2
from boxsdk.exception import BoxAPIException, BoxOAuthException
from tqdm import tqdm


ITEM_FIELDS = ["id", "name", "type", "owned_by", "parent", "item_status"]
MOVE_SLEEP_SEC = 0.15
PREVIEW_ROWS = 20
DEFAULT_REDIRECT_URI = "http://localhost:8765/callback"
DEFAULT_TOKEN_STORE = "~/.box_move_tokens.json"
DEFAULT_CONFIG = "./box_config.json"
OAUTH_TIMEOUT_SEC = 300


def load_config(path):
    """Read client_id/client_secret (and any other settings) from a JSON file.

    Returns {} if the file doesn't exist. Exits on parse errors so misconfig
    doesn't silently fall through to no-config behavior.
    """
    if not path:
        return {}
    expanded = os.path.expanduser(path)
    if not os.path.exists(expanded):
        return {}
    try:
        with open(expanded) as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"Failed to read config file {expanded}: {e}")
    if not isinstance(data, dict):
        sys.exit(f"Config file {expanded} must contain a JSON object.")
    return data


def extract_box_credentials(cfg):
    """Pull (client_id, client_secret) from either:
      - flat shape: {"client_id": "...", "client_secret": "..."}, or
      - Box's downloaded app-config JSON:
            {"boxAppSettings": {"clientID": "...", "clientSecret": "..."}}
    Missing pieces come back as None.
    """
    if not isinstance(cfg, dict) or not cfg:
        return None, None
    cid = cfg.get("client_id")
    cs = cfg.get("client_secret")
    if cid or cs:
        return cid, cs
    app = cfg.get("boxAppSettings")
    if isinstance(app, dict):
        cid = app.get("clientID") or app.get("clientId")
        cs = app.get("clientSecret")
    return cid, cs


def _load_tokens(path):
    try:
        with open(path) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if data.get("access_token") and data.get("refresh_token"):
        return data
    return None


def _save_tokens(path, access_token, refresh_token):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"access_token": access_token, "refresh_token": refresh_token}, f)


def _run_oauth_callback(redirect_uri, expected_state, auth_url):
    parsed = urllib.parse.urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    result = {"code": None, "state": None, "error": None}
    done = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result["code"] = (qs.get("code") or [None])[0]
            result["state"] = (qs.get("state") or [None])[0]
            result["error"] = (qs.get("error_description") or qs.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            if result["error"]:
                body = f"<h2>Authorization failed: {result['error']}</h2>".encode()
            else:
                body = b"<h2>Authorized. You can close this tab and return to the CLI.</h2>"
            self.wfile.write(b"<html><body>" + body + b"</body></html>")
            done.set()

        def log_message(self, *args, **kwargs):
            pass

    try:
        server = http.server.HTTPServer((host, port), Handler)
    except OSError as e:
        sys.exit(
            f"Cannot bind {redirect_uri} for the OAuth callback: {e}.\n"
            f"  Pick a free port via --redirect-uri and ensure that URI is\n"
            f"  registered in the Box app's OAuth 2.0 Redirect URIs."
        )

    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Opening browser to authorize box_move:\n  {auth_url}")
    print("  If the browser doesn't open, paste that URL manually.")
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    if not done.wait(timeout=OAUTH_TIMEOUT_SEC):
        server.shutdown()
        sys.exit(f"OAuth flow timed out after {OAUTH_TIMEOUT_SEC}s.")
    server.shutdown()
    server.server_close()

    if result["error"]:
        sys.exit(f"OAuth authorization failed: {result['error']}")
    if not result["code"]:
        sys.exit("OAuth callback received no authorization code.")
    if result["state"] != expected_state:
        sys.exit("OAuth CSRF state mismatch — aborting for safety.")
    return result["code"]


def make_oauth_client(client_id, client_secret, token_store, redirect_uri, force_reauth):
    token_store = os.path.expanduser(token_store)
    stored = None if force_reauth else _load_tokens(token_store)

    def store_cb(access_token, refresh_token):
        _save_tokens(token_store, access_token, refresh_token)

    if stored:
        oauth = OAuth2(
            client_id=client_id,
            client_secret=client_secret,
            access_token=stored["access_token"],
            refresh_token=stored["refresh_token"],
            store_tokens=store_cb,
        )
        return Client(oauth)

    oauth = OAuth2(
        client_id=client_id,
        client_secret=client_secret,
        store_tokens=store_cb,
    )
    auth_url, csrf_token = oauth.get_authorization_url(redirect_uri)
    code = _run_oauth_callback(redirect_uri, csrf_token, auth_url)
    try:
        access_token, refresh_token = oauth.authenticate(code)
    except BoxOAuthException as e:
        sys.exit(f"Token exchange failed: {getattr(e, 'message', None) or e}")
    _save_tokens(token_store, access_token, refresh_token)
    return Client(oauth)


def authenticate(args):
    """Resolve OAuth credentials and return an authenticated boxsdk Client.

    Resolution order for each credential: CLI flag > env var > config file.
    """
    cfg = load_config(args.config)
    cfg_cid, cfg_cs = extract_box_credentials(cfg)
    client_id = args.client_id or os.environ.get("BOX_CLIENT_ID") or cfg_cid
    client_secret = args.client_secret or os.environ.get("BOX_CLIENT_SECRET") or cfg_cs
    if not (client_id and client_secret):
        cfg_path = os.path.expanduser(args.config) if args.config else None
        if cfg and cfg_path:
            cfg_note = (
                f"  Config file {cfg_path} was read but did not yield credentials.\n"
                "  Expected one of these shapes:\n"
                '    A) {"client_id": "...", "client_secret": "..."}\n'
                '    B) Box dev-console download:\n'
                '       {"boxAppSettings": {"clientID": "...", "clientSecret": "..."}}\n'
            )
        elif cfg_path:
            cfg_note = f"  No config file at {cfg_path}.\n"
        else:
            cfg_note = ""
        sys.exit(
            "Missing OAuth credentials.\n"
            + cfg_note
            + "  Provide credentials via one of:\n"
            + f"    - {args.config or DEFAULT_CONFIG} (see box_config.example.json)\n"
            + "    - BOX_CLIENT_ID / BOX_CLIENT_SECRET env vars\n"
            + "    - --client-id / --client-secret flags"
        )
    return make_oauth_client(
        client_id, client_secret, args.token_store, args.redirect_uri, args.reauth
    )


AUTH_HELP = (
    "\nTroubleshooting:\n"
    "  - Confirm Client ID and Client Secret match the Box custom app.\n"
    "  - Confirm the redirect URI is registered in the app's Configuration\n"
    "    (must match --redirect-uri exactly).\n"
    "  - Enterprise accounts (e.g. umn.app.box.com) require admin authorization\n"
    "    of the custom app before any token will work.\n"
    "  - If stored tokens are stale or you switched accounts, rerun with --reauth.\n"
)


def _attr(obj, name):
    """Return a nested attribute that may be a Box object, a dict, or absent."""
    val = getattr(obj, name, None)
    if val is None and isinstance(obj, dict):
        val = obj.get(name)
    return val


def owner_id(item):
    owner = _attr(item, "owned_by")
    return _attr(owner, "id") if owner is not None else None


def parent_id(item):
    parent = _attr(item, "parent")
    return _attr(parent, "id") if parent is not None else None


def destination_ancestors(dest_folder, dest_id):
    """Set of folder ids whose subtree contains the destination (including dest itself).

    Pulled from path_collection on the destination folder; entries run from root
    ("0") down to the direct parent of dest_id.
    """
    skip = {dest_id}
    pc = _attr(dest_folder, "path_collection") or {}
    entries = pc.get("entries") if isinstance(pc, dict) else getattr(pc, "entries", None)
    for entry in entries or []:
        eid = entry.get("id") if isinstance(entry, dict) else getattr(entry, "id", None)
        if eid:
            skip.add(eid)
    return skip


def validate_destination(client, dest_id, me_id, allow_foreign):
    try:
        dest = client.folder(dest_id).get(
            fields=["name", "owned_by", "parent", "item_status", "path_collection"]
        )
    except BoxAPIException as e:
        if e.status == 404:
            sys.exit(
                f"Destination folder {dest_id} not accessible (404): {e.message}.\n"
                f"  The authenticated user ({me_id}) cannot see this folder. Either:\n"
                f"  - The folder belongs to a different Box account — regenerate the\n"
                f"    developer token while logged into the account that owns it; or\n"
                f"  - You're using an admin/service account and need --as-user support\n"
                f"    (not yet implemented); or\n"
                f"  - The folder id is wrong or the folder is in trash."
            )
        sys.exit(f"Destination folder {dest_id} not accessible: {e.message}")
    if getattr(dest, "item_status", "active") != "active":
        sys.exit(f"Destination folder {dest_id} is not active.")
    dest_owner = owner_id(dest)
    if dest_owner != me_id and not allow_foreign:
        sys.exit(
            f"Destination folder {dest_id} is owned by user {dest_owner}, not you ({me_id}).\n"
            "Pass --allow-foreign-dest to override."
        )
    return dest


def walk(client, start_id, me_id, dest_id, ancestor_skip):
    """BFS from start_id. Yields top-most items owned by me_id.

    - Skips items already at dest_id (no-op moves).
    - Skips the destination folder and its ancestor folders, but descends through
      ancestor folders so owned items deeper in the tree (not on the dest path)
      are still found.
    - For owned folders, does NOT descend — moving the folder takes its contents.
    """
    queue = deque([start_id])
    seen = set()
    while queue:
        fid = queue.popleft()
        if fid in seen:
            continue
        seen.add(fid)
        try:
            items = client.folder(fid).get_items(
                limit=1000,
                fields=ITEM_FIELDS,
                use_marker=True,
            )
        except BoxAPIException as e:
            print(f"  warn: cannot list folder {fid}: {e.message}", file=sys.stderr)
            continue

        for item in items:
            if getattr(item, "item_status", "active") != "active":
                continue
            iid = item.id
            itype = item.object_type
            ownr = owner_id(item)
            pid = parent_id(item) or fid

            if iid in ancestor_skip:
                if itype == "folder":
                    queue.append(iid)
                continue

            if pid == dest_id:
                continue

            if ownr == me_id:
                yield {
                    "type": itype,
                    "id": iid,
                    "name": item.name,
                    "src_parent_id": pid,
                }
            elif itype == "folder":
                queue.append(iid)


def write_jsonl(path, rows):
    with open(path, "w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")


def append_jsonl(path, row):
    with open(path, "a") as f:
        f.write(json.dumps(row) + "\n")


def move_item(client, item, dest_id):
    data = {"parent": {"id": dest_id}}
    itype = item["type"]
    iid = item["id"]
    if itype == "file":
        client.file(iid).update_info(data=data)
    elif itype == "folder":
        client.folder(iid).update_info(data=data)
    elif itype == "web_link":
        client.web_link(iid).update_info(data=data)
    else:
        raise ValueError(f"Unknown item type: {itype}")


def parse_args():
    ap = argparse.ArgumentParser(
        description="Move all Box items you own into a destination folder."
    )
    ap.add_argument("--dest", required=True, help="Destination folder id (required).")
    ap.add_argument(
        "--config",
        default=DEFAULT_CONFIG,
        help=(
            f"Path to a JSON config file holding client_id and client_secret "
            f"(default: {DEFAULT_CONFIG}; ignored if missing)."
        ),
    )
    ap.add_argument(
        "--client-id",
        help="Box app Client ID for OAuth 2.0. Overrides env and config file.",
    )
    ap.add_argument(
        "--client-secret",
        help="Box app Client Secret for OAuth 2.0. Overrides env and config file.",
    )
    ap.add_argument(
        "--token-store",
        default=DEFAULT_TOKEN_STORE,
        help=f"Path to persist OAuth tokens (default: {DEFAULT_TOKEN_STORE}).",
    )
    ap.add_argument(
        "--redirect-uri",
        default=DEFAULT_REDIRECT_URI,
        help=(
            "OAuth redirect URI. Must match the URI registered in the Box app "
            f"(default: {DEFAULT_REDIRECT_URI})."
        ),
    )
    ap.add_argument(
        "--reauth",
        action="store_true",
        help="Discard stored OAuth tokens and re-run the browser flow.",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the plan and exit without moving anything.",
    )
    ap.add_argument(
        "--yes",
        action="store_true",
        help='Skip the "Proceed?" prompt before executing.',
    )
    ap.add_argument(
        "--starting-folder",
        default="0",
        help="Walk only this subtree instead of root (default: 0).",
    )
    ap.add_argument(
        "--allow-foreign-dest",
        action="store_true",
        help="Permit a destination folder not owned by you.",
    )
    ap.add_argument(
        "--log", default="./box_move_log.jsonl", help="Audit log path."
    )
    ap.add_argument(
        "--plan", default="./box_move_plan.jsonl", help="Plan output path."
    )
    return ap.parse_args()


def main():
    args = parse_args()

    client = authenticate(args)

    try:
        me = client.user(user_id="me").get()
    except (BoxAPIException, BoxOAuthException) as e:
        status = getattr(e, "status", "?")
        msg = getattr(e, "message", None) or str(e) or "(no message)"
        sys.exit(f"Auth failed ({status}): {msg}{AUTH_HELP}")
    me_id = me.id
    print(f"Authenticated as {me.name} <{me.login}> — user id {me_id}")

    dest = validate_destination(client, args.dest, me_id, args.allow_foreign_dest)
    ancestor_skip = destination_ancestors(dest, args.dest)
    print(f"Destination: '{dest.name}' (id {args.dest}, ancestors to skip: {len(ancestor_skip)})")
    if len(ancestor_skip) > 1:
        print(
            "  note: ancestor folders are walked through but never moved, since\n"
            "  moving them would move the destination. Owned items inside those\n"
            "  ancestors (off the destination path) will still be hoisted into dest."
        )

    print(f"Walking from folder {args.starting_folder}…")
    plan = []
    for row in walk(client, args.starting_folder, me_id, args.dest, ancestor_skip):
        plan.append(row)
        if len(plan) % 50 == 0:
            print(f"  found {len(plan)} owned items so far…", file=sys.stderr)

    print(f"\nPlan: {len(plan)} top-most owned item(s) to move.")
    write_jsonl(args.plan, plan)
    print(f"  wrote {args.plan}")
    for row in plan[:PREVIEW_ROWS]:
        print(
            f"  - [{row['type']:8}] {row['id']:<14} {row['name']}  "
            f"(from parent {row['src_parent_id']})"
        )
    if len(plan) > PREVIEW_ROWS:
        print(f"  … and {len(plan) - PREVIEW_ROWS} more (see {args.plan})")

    if not plan:
        print("Nothing to move.")
        return

    if args.dry_run:
        print("\nDry run — exiting without moves.")
        return

    if not args.yes:
        resp = input("\nProceed with moves? [y/N] ").strip().lower()
        if resp != "y":
            print("Aborted.")
            return

    print(f"\nMoving {len(plan)} item(s) → {args.dest}. Logging to {args.log}.")
    ok = 0
    failed = 0
    for item in tqdm(plan, unit="item"):
        ts = datetime.now(timezone.utc).isoformat()
        try:
            move_item(client, item, args.dest)
            append_jsonl(args.log, {
                "ts": ts,
                "type": item["type"],
                "id": item["id"],
                "name": item["name"],
                "src_parent_id": item["src_parent_id"],
                "dest_id": args.dest,
                "status": "ok",
            })
            ok += 1
        except BoxAPIException as e:
            append_jsonl(args.log, {
                "ts": ts,
                "type": item["type"],
                "id": item["id"],
                "name": item["name"],
                "src_parent_id": item["src_parent_id"],
                "dest_id": args.dest,
                "status": "error",
                "http_status": e.status,
                "code": e.code,
                "error": e.message,
            })
            failed += 1
            if e.status == 401:
                print(
                    "\nAuth failed mid-run (401). Try --reauth and rerun — already-moved\n"
                    "items won't reappear in the plan.",
                    file=sys.stderr,
                )
                break
        time.sleep(MOVE_SLEEP_SEC)

    print(f"\nDone. moved={ok}, failed={failed}, log={args.log}")


if __name__ == "__main__":
    main()
