#!/usr/bin/env python3
"""Keep the MedTech Moodle key working for Claude: the local server and the Vercel connector.

MedTech Moodle signs in through Office 365, so the key comes from the Moodle app's sign-in
link (admin/tool/mobile/launch.php), opened in a browser profile that stays signed in.
Moodle hands out the same key until it expires, so this checks it and gets a new one as
soon as the old one stops working. The systemd timer runs it every hour.

  renew_token.py                      check the key; get a new one only if it stopped working
  renew_token.py --login              open a visible browser to sign in (first time, or when asked)
  renew_token.py --force              fetch a key from Moodle even if the current one works
  renew_token.py --push               send the current key to Vercel and redeploy
  renew_token.py --new-connector-key  make a new claude.ai connector key and send it to Vercel

Run it with:  uv run --with httpx --with playwright local/renew_token.py [options]

Files, readable only by you:
  ~/.config/moodle-mcp/moodle-token    the Moodle key (the local server reads it)
  ~/.config/moodle-mcp/connector-key   the key claude.ai sends to the Vercel server
  ~/.config/moodle-mcp/browser/        browser profile that remembers your Office 365 sign-in
"""
import argparse
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

SITE = "https://moodle.medtech.tn"
API = f"{SITE}/webservice/rest/server.php"
CONF = Path("~/.config/moodle-mcp").expanduser()
TOKEN_FILE = CONF / "moodle-token"
KEY_FILE = CONF / "connector-key"
PROFILE = CONF / "browser"
# The folder linked to the Vercel project (`vercel link`): MOODLE_MCP_VERCEL_DIR if set, else a
# "cloud" folder next to this script, else the folder above it (this repo's root).
_here = Path(__file__).resolve().parent
CLOUD = Path(os.environ["MOODLE_MCP_VERCEL_DIR"]).expanduser() if os.environ.get("MOODLE_MCP_VERCEL_DIR") \
    else _here / "cloud" if (_here / "cloud").is_dir() else _here.parent
CLAUDE_JSON = Path("~/.claude.json").expanduser()


class NeedsAttention(Exception):
    """Something only the user can fix (sign in, a broken Moodle site, Vercel login)."""


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def notify(msg):
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Moodle key", "Moodle key", msg], check=False)


def write_private(path, text):
    CONF.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def current_token():
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    try:  # first run: start from the key Claude Code's config already has
        servers = json.loads(CLAUDE_JSON.read_text()).get("mcpServers", {})
        token = servers.get("medtech-moodle", {}).get("env", {}).get("MOODLE_TOKEN", "").strip()
    except (OSError, ValueError):
        token = ""
    if token:
        write_private(TOKEN_FILE, token)
        log(f"Copied the existing key into {TOKEN_FILE}.")
    return token


def check(token):
    """'ok', 'expired', or raise NeedsAttention when Moodle itself can't be reached."""
    if not token:
        return "expired"
    try:
        r = httpx.post(API, data={"wstoken": token, "wsfunction": "core_webservice_get_site_info",
                                  "moodlewsrestformat": "json"}, timeout=30)
        r.raise_for_status()
        out = r.json()
    except httpx.ConnectError as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            raise NeedsAttention("moodle.medtech.tn's security certificate is expired or invalid; "
                                 "the school has to fix it. Nothing was changed.") from e
        raise NeedsAttention(f"Couldn't reach moodle.medtech.tn ({e}).") from e
    except (httpx.HTTPError, ValueError) as e:
        raise NeedsAttention(f"moodle.medtech.tn gave an unexpected answer ({e}).") from e
    if isinstance(out, dict) and out.get("errorcode") in ("invalidtoken", "accessexception"):
        return "expired"
    if isinstance(out, dict) and "exception" in out:
        raise NeedsAttention(f"Moodle error ({out.get('errorcode')}): {out.get('message')}")
    return "ok"


def decode_launch(location, passport):
    """moodlemobile://token=BASE64 -> the key. BASE64 is 'signature:::key[:::privatekey]'."""
    payload = base64.b64decode(unquote(location.split("token=", 1)[1]) + "==").decode()
    parts = payload.split(":::")
    if len(parts) < 2 or not re.fullmatch(r"[0-9a-f]{32}", parts[1]):
        raise NeedsAttention("Moodle's sign-in link returned something that isn't a key.")
    if parts[0] != hashlib.md5((SITE + passport).encode()).hexdigest():
        log("Note: the sign-in link's signature didn't match; checking the key with Moodle anyway.")
    return parts[1]


def fetch_from_moodle(interactive):
    """Open the Moodle app sign-in link in the saved browser profile and catch the key."""
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ImportError as e:
        raise NeedsAttention("Playwright isn't available. Run this with "
                             "'uv run --with httpx --with playwright'.") from e
    passport = secrets.token_hex(8)
    launch = (f"{SITE}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
              f"&passport={passport}&urlscheme=moodlemobile")
    host = urlparse(SITE).netloc
    found = []

    def on_response(resp):
        loc = resp.headers.get("location", "")
        if loc.startswith("moodlemobile://token="):
            found.append(loc)

    PROFILE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(str(PROFILE), headless=not interactive)
        except PlaywrightError as e:
            raise NeedsAttention("Couldn't start the browser. Install it once with: "
                                 "uv run --with playwright playwright install chromium") from e
        try:
            ctx.on("response", on_response)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            if interactive:
                log("A browser window is open. Sign in to Moodle with Office 365 there "
                    "(tick 'Stay signed in'). It closes by itself once the key arrives.")
            try:
                page.goto(launch, wait_until="domcontentloaded", timeout=60_000)
            except PlaywrightError as e:
                if "ERR_CERT" in str(e):
                    raise NeedsAttention("moodle.medtech.tn's security certificate is expired "
                                         "or invalid; the school has to fix it.") from e
                # The last hop goes to moodlemobile://, which a browser can't open: expected.
            deadline = time.time() + (300 if interactive else 60)
            sso_clicked = False
            while not found and time.time() < deadline:
                where = urlparse(page.url)
                if where.netloc == host:
                    try:
                        html = page.content()
                    except PlaywrightError:
                        html = ""
                    m = re.search(r"moodlemobile://token=[A-Za-z0-9+/=%]+", html)
                    if m:
                        found.append(m.group(0))
                        break
                    if where.path.startswith("/login/") and not sso_clicked:
                        sso = page.locator('a[href*="/auth/oauth2/login.php"]')
                        if sso.count():
                            sso_clicked = True
                            try:
                                sso.first.click(timeout=10_000)
                            except PlaywrightError:
                                pass
                            continue
                    confirm = page.locator('form[action*="launch.php"] [type="submit"], '
                                           'a[href*="launch.php"][href*="confirmed=1"]')
                    if "launch.php" in where.path and confirm.count():
                        try:
                            confirm.first.click(timeout=10_000)
                        except PlaywrightError:
                            pass
                elif not interactive and where.netloc.endswith("login.microsoftonline.com"):
                    # Still on the Microsoft page after a while: the saved sign-in ran out.
                    if time.time() > deadline - 40:
                        break
                page.wait_for_timeout(1000)
        finally:
            ctx.close()
    if not found:
        raise NeedsAttention("Couldn't get a new key without you: the Office 365 sign-in ran "
                             "out. Run renew_token.py --login and sign in once.")
    return decode_launch(found[0], passport)


def vercel(*args, value=None):
    if not (CLOUD / ".vercel" / "project.json").exists():
        raise NeedsAttention(f"{CLOUD} isn't linked to a Vercel project yet.")
    exe = shutil.which("vercel") or str(Path("~/.local/bin/vercel").expanduser())
    cmd = [exe, *args, "--cwd", str(CLOUD)] if Path(exe).exists() else \
          ["npx", "--yes", "vercel@latest", *args, "--cwd", str(CLOUD)]
    return subprocess.run(cmd, input=value, text=True, capture_output=True, timeout=600)


def push_env(name, value):
    vercel("env", "rm", name, "production", "--yes")  # fine if it wasn't there
    r = vercel("env", "add", name, "production", value=value)
    if r.returncode:
        raise NeedsAttention(f"Vercel didn't take {name}: {(r.stderr or r.stdout).strip()[-300:]} "
                             "(Is the Vercel CLI signed in? Run: vercel login)")


def redeploy():
    r = vercel("deploy", "--prod", "--yes")
    if r.returncode:
        raise NeedsAttention(f"Vercel redeploy failed: {(r.stderr or r.stdout).strip()[-300:]}")
    log("Vercel redeployed with the new setting.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--login", action="store_true", help="open a visible browser to sign in")
    ap.add_argument("--force", action="store_true", help="fetch a key even if the current one works")
    ap.add_argument("--push", action="store_true", help="send the current key to Vercel and redeploy")
    ap.add_argument("--new-connector-key", action="store_true",
                    help="make a new claude.ai connector key and send it to Vercel")
    args = ap.parse_args()

    CONF.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(CONF / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if args.new_connector_key:
                key = secrets.token_urlsafe(32)
                write_private(KEY_FILE, key)
                push_env("CONNECTOR_KEY", key)
                redeploy()
                log(f"New connector key saved in {KEY_FILE} and sent to Vercel.")
                if sys.stdout.isatty():
                    print(f"\nPaste this into claude.ai as the connector's API key:\n\n{key}\n")
                return 0

            token = current_token()
            changed = False
            if args.login or args.force or (not args.push and check(token) == "expired"):
                log("Getting a key from Moodle...")
                new = fetch_from_moodle(interactive=args.login)
                if check(new) != "ok":
                    raise NeedsAttention("Moodle gave a key that doesn't work.")
                changed = new != token
                if changed:
                    write_private(TOKEN_FILE, new)
                    log(f"Saved the new Moodle key in {TOKEN_FILE}.")
                else:
                    log("Moodle returned the same key, which still works.")
            elif args.push:
                log("Sending the saved key without checking it with Moodle.")
            else:
                log("The Moodle key works.")
            if changed or args.push:
                push_env("MOODLE_TOKEN", TOKEN_FILE.read_text().strip())
                redeploy()
            return 0
        except NeedsAttention as e:
            log(f"Needs attention: {e}")
            notify(str(e))
            return 1


if __name__ == "__main__":
    sys.exit(main())
