"""MedTech Moodle MCP server for Claude connectors (claude.ai, Claude Duet), hosted on Vercel.

Environment variables (set on Vercel):
  MOODLE_TOKEN   Moodle mobile web service token. Used until a token is saved through /renew.
  BLOB_STORE_ID / BLOB_READ_WRITE_TOKEN
                 Set by Vercel when a private Blob store is connected. The token saved
                 through /renew lives there and takes precedence over MOODLE_TOKEN.
  MOODLE_USERID  Optional. The Moodle user id that /renew accepts; otherwise the id of the
                 account the current token belongs to.
  CONNECTOR_KEY  Secret that claude.ai sends as "Authorization: Bearer <key>".
                 Requests without it get 401; if it is unset, every request gets 503.

The MCP endpoint is /mcp. GET / answers without a key and reveals nothing.
GET /renew links to Moodle's own app sign-in (tool/mobile/launch.php), which works with any
login the school uses, OpenID Connect included, and ends in a <scheme>://token=... link.
POST /renew takes that link and saves its token, if it belongs to the same Moodle account.
No password ever reaches this server.
GET /file/<name>?u=&e=&s= streams one Moodle file to whoever holds a link made by the
get_file_link tool: the link is signed with a key derived from CONNECTOR_KEY, expires
after an hour, and never contains the Moodle key.
"""
import base64
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import parse_qs, quote, unquote, urlparse
from zoneinfo import ZoneInfo

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pypdf import PdfReader
from vercel import blob
from vercel.headers import headers_from_asgi_scope, set_headers

SITE = "https://moodle.medtech.tn"
API = f"{SITE}/webservice/rest/server.php"
TZ = ZoneInfo(os.environ.get("MOODLE_TZ", "Africa/Tunis"))
MAX_TEXT = 60_000  # characters of file text returned per call
LINK_TTL = 3600    # seconds a download link from get_file_link stays valid
TOKEN_BLOB = "moodle-token.json"  # where /renew saves the token, in the private Blob store
TOKEN_CACHE = 60   # seconds an instance reuses the token it read from the Blob store

# httpx logs each request URL at INFO, and Moodle file URLs carry the Moodle key.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

mcp = MCPServer(
    "medtech-moodle",
    instructions="Read-only access to my MedTech Moodle: courses, course materials, "
                 "deadlines, assignments and grades. Times are in Tunisia time.",
)
_userid = None
_saved = {"at": 0.0, "record": None}  # last read of TOKEN_BLOB


def public_host():
    return os.environ.get("PUBLIC_HOST") or os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") \
        or "medtech-moodle-mcp.vercel.app"


def has_storage():
    return bool(os.environ.get("BLOB_STORE_ID") or os.environ.get("BLOB_READ_WRITE_TOKEN"))


async def saved_record():
    """The token record saved by /renew ({token, userid, saved_at}), or None."""
    if not has_storage():
        return None
    if time.time() - _saved["at"] < TOKEN_CACHE:
        return _saved["record"]
    try:
        record = json.loads((await blob.get_blob(TOKEN_BLOB, access="private")).body)
    except blob.BlobNotFoundError:
        record = None
    except Exception:  # storage trouble: fall back to MOODLE_TOKEN rather than fail
        logging.exception("Couldn't read the saved Moodle token")
        return _saved["record"]
    _saved.update(at=time.time(), record=record)
    return record


async def current_token():
    """The Moodle token to use: the one saved by /renew, else MOODLE_TOKEN; '' if none."""
    record = await saved_record()
    if record and record.get("token"):
        return record["token"]
    return os.environ.get("MOODLE_TOKEN", "").strip()


async def moodle_token():
    token = await current_token()
    if not token:
        raise ToolError(f"The server has no Moodle key yet. Open https://{public_host()}/renew "
                        "and sign in with your Moodle account.")
    return token


async def fetch(method, url, **kwargs):
    """HTTP request to Moodle, turning failures into messages Claude can pass on."""
    try:
        async with httpx.AsyncClient(timeout=kwargs.pop("timeout", 60),
                                     follow_redirects=True) as client:
            r = await client.request(method, url, **kwargs)
        r.raise_for_status()
        return r
    except httpx.ConnectError as e:
        if "CERTIFICATE_VERIFY_FAILED" in str(e):
            raise ToolError("Couldn't connect securely to moodle.medtech.tn: its security "
                            "certificate is expired or invalid. The school has to fix it.") from e
        raise ToolError(f"Couldn't reach moodle.medtech.tn: {e}") from e
    except httpx.TimeoutException as e:
        raise ToolError("moodle.medtech.tn didn't answer in time.") from e
    except httpx.HTTPStatusError as e:
        raise ToolError(f"moodle.medtech.tn answered with HTTP {e.response.status_code}.") from e


async def call(function, **params):
    """Call a Moodle web service function and return its JSON result."""
    data = {"wstoken": await moodle_token(), "wsfunction": function,
            "moodlewsrestformat": "json", **params}
    out = (await fetch("POST", API, data=data)).json()
    if isinstance(out, dict) and "exception" in out:
        if out.get("errorcode") in ("invalidtoken", "accessexception"):
            raise ToolError(f"The Moodle key has expired or was revoked. Open "
                            f"https://{public_host()}/renew and sign in with your Moodle "
                            "account to get a new one.")
        raise ToolError(f"Moodle error ({out.get('errorcode')}): {out.get('message')}")
    return out


async def userid():
    global _userid
    if _userid is None:
        _userid = (await call("core_webservice_get_site_info"))["userid"]
    return _userid


def when(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M") if ts else None


@mcp.tool()
async def list_courses() -> list:
    """List the courses I'm enrolled in, with their ids."""
    return [{"id": c["id"], "name": c["fullname"], "short_name": c["shortname"]}
            for c in await call("core_enrol_get_users_courses", userid=await userid())]


@mcp.tool()
async def course_contents(course_id: int) -> list:
    """Sections, activities and file links of one course (course_id from list_courses)."""
    sections = []
    for s in await call("core_course_get_contents", courseid=course_id):
        activities = []
        for m in s.get("modules", []):
            activities.append({
                "name": m["name"],
                "type": m["modname"],
                "url": m.get("url"),
                "files": [{"name": f["filename"], "url": f["fileurl"]}
                          for f in m.get("contents", []) if f.get("type") == "file"],
            })
        sections.append({"section": s["name"], "activities": activities})
    return sections


@mcp.tool()
async def upcoming_deadlines(days: int = 14) -> list:
    """Assignments, quizzes and other activities due in the next N days."""
    now = int(time.time())
    events = (await call("core_calendar_get_action_events_by_timesort",
                         timesortfrom=now, timesortto=now + days * 86400, limitnum=50))["events"]
    return [{"name": e["name"],
             "course": (e.get("course") or {}).get("fullname"),
             "due": when(e["timesort"]),
             "url": e.get("url")} for e in events]


@mcp.tool()
async def assignments(course_id: int | None = None) -> list:
    """All my assignments with due dates, optionally for one course."""
    params = {"courseids[0]": course_id} if course_id else {}
    result = []
    for c in (await call("mod_assign_get_assignments", **params))["courses"]:
        for a in c["assignments"]:
            result.append({"course": c["fullname"], "name": a["name"], "assign_id": a["id"],
                           "due": when(a.get("duedate")), "cutoff": when(a.get("cutoffdate"))})
    return result


@mcp.tool()
async def assignment_status(assign_id: int) -> dict:
    """Whether I submitted an assignment and its grade (assign_id from assignments)."""
    s = await call("mod_assign_get_submission_status", assignid=assign_id)
    attempt = s.get("lastattempt") or {}
    submission = attempt.get("submission") or {}
    feedback = s.get("feedback") or {}
    return {"submission_status": submission.get("status"),
            "last_modified": when(submission.get("timemodified")),
            "grading_status": attempt.get("gradingstatus"),
            "grade": feedback.get("gradefordisplay")}


@mcp.tool()
async def my_grades() -> list:
    """My overall grade in each course."""
    names = {c["id"]: c["fullname"]
             for c in await call("core_enrol_get_users_courses", userid=await userid())}
    return [{"course": names.get(g["courseid"], g["courseid"]), "grade": g.get("grade")}
            for g in (await call("gradereport_overview_get_course_grades"))["grades"]]


def is_moodle_url(url):
    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.netloc == urlparse(SITE).netloc


def file_name(url):
    return unquote(PurePosixPath(urlparse(url).path).name) or "file"


def _b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _sign(u, exp):
    """Signature for a download link; '' if the server has no CONNECTOR_KEY."""
    key = os.environ.get("CONNECTOR_KEY", "").strip()
    if not key:
        return ""
    link_key = hmac.new(key.encode(), b"file-link-v1", hashlib.sha256).digest()
    return _b64(hmac.new(link_key, f"{u}|{exp}".encode(), hashlib.sha256).digest()[:24])


@mcp.tool()
async def get_file_link(file_url: str) -> dict:
    """Make a download link for a course file (a file url from course_contents), so I can
    open or save the file itself. Give me the link as is; it works for 1 hour, in any
    browser, without signing in."""
    if not is_moodle_url(file_url):
        raise ToolError("Only https://moodle.medtech.tn file links can be shared.")
    await moodle_token()  # fail now, not when the link is opened, if the server has no key
    exp = int(time.time()) + LINK_TTL
    u = _b64(file_url.encode())
    name = file_name(file_url)
    return {"name": name,
            "download_url": f"https://{public_host()}/file/{quote(name)}?u={u}&e={exp}&s={_sign(u, exp)}",
            "link_expires": when(exp)}


@mcp.tool()
async def read_course_file(file_url: str) -> dict:
    """Read the text of a course file (a file url from course_contents) to summarize or
    answer questions about it. Works for PDFs with a text layer and plain-text files; long
    text is cut off. To give me the file itself, use get_file_link."""
    if not is_moodle_url(file_url):
        raise ToolError("Only https://moodle.medtech.tn file links can be read.")
    sep = "&" if "?" in file_url else "?"
    r = await fetch("GET", f"{file_url}{sep}token={await moodle_token()}", timeout=120)
    ctype = r.headers.get("content-type", "").split(";")[0].strip()
    if ctype == "application/json":
        raise ToolError(f"Moodle refused the file: {r.text[:200]}")
    name = file_name(file_url)
    if ctype == "application/pdf" or name.lower().endswith(".pdf"):
        reader = PdfReader(io.BytesIO(r.content))
        text = "\n\n".join(f"[page {i}]\n{p.extract_text() or ''}"
                           for i, p in enumerate(reader.pages, 1))
        info = {"pages": len(reader.pages)}
    elif ctype.startswith("text/"):
        text, info = r.text, {}
    else:
        return {"name": name, "type": ctype, "size_bytes": len(r.content),
                "text": None, "note": "This file type can't be read as text here."}
    return {"name": name, "type": ctype, **info, "text": text[:MAX_TEXT],
            "truncated": len(text) > MAX_TEXT}


_mcp_app = mcp.streamable_http_app(
    streamable_http_path="/mcp",
    stateless_http=True,   # serverless: no session state kept between requests
    json_response=True,
    # Vercel serves a public hostname; access is controlled by CONNECTOR_KEY instead.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)


async def _plain(send, status, text, headers=()):
    body = text.encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode()), *headers]})
    await send({"type": "http.response.body", "body": body})


async def serve_file(scope, send):
    """Stream one Moodle file for a link made by get_file_link."""
    if scope["method"] not in ("GET", "HEAD"):
        return await _plain(send, 405, "Method not allowed.\n")
    q = parse_qs(scope.get("query_string", b"").decode("latin-1"))
    u, s = q.get("u", [""])[0], q.get("s", [""])[0]
    try:
        exp = int(q.get("e", ["0"])[0])
    except ValueError:
        exp = 0
    expected = _sign(u, exp)
    if not expected:
        return await _plain(send, 503, "Server is not configured (CONNECTOR_KEY missing).\n")
    if not (u and s and hmac.compare_digest(s.encode(), expected.encode())):
        return await _plain(send, 403, "This link isn't valid.\n")
    if exp < time.time():
        return await _plain(send, 410, "This link has expired. Ask Claude for a new one.\n")
    try:
        file_url = base64.urlsafe_b64decode(u + "=" * (-len(u) % 4)).decode()
    except ValueError:
        return await _plain(send, 403, "This link isn't valid.\n")
    token = await current_token()
    if not is_moodle_url(file_url) or not token:
        return await _plain(send, 403, "This link isn't valid.\n")
    sep = "&" if "?" in file_url else "?"
    try:
        async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
            async with client.stream("GET", f"{file_url}{sep}token={token}") as r:
                ctype = r.headers.get("content-type", "application/octet-stream")
                if r.status_code != 200 or ctype.startswith("application/json"):
                    await r.aread()
                    return await _plain(send, 502, f"Moodle didn't send the file "
                                        f"(HTTP {r.status_code}). The Moodle key may have expired.\n")
                name = file_name(file_url)
                shown = "inline" if ctype.split(";")[0] in ("application/pdf", "image/png",
                                                            "image/jpeg", "text/plain") else "attachment"
                headers = [(b"content-type", ctype.encode("latin-1")),
                           (b"content-disposition",
                            f"{shown}; filename*=UTF-8''{quote(name)}".encode("latin-1")),
                           (b"cache-control", b"private, no-store"),
                           (b"x-content-type-options", b"nosniff")]
                if r.headers.get("content-length"):
                    headers.append((b"content-length", r.headers["content-length"].encode()))
                await send({"type": "http.response.start", "status": 200, "headers": headers})
                if scope["method"] == "GET":
                    async for chunk in r.aiter_bytes(64 * 1024):
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                await send({"type": "http.response.body", "body": b""})
    except httpx.ConnectError as e:
        msg = ("moodle.medtech.tn's security certificate is expired or invalid; the school has "
               "to fix it." if "CERTIFICATE_VERIFY_FAILED" in str(e) else "Couldn't reach Moodle.")
        return await _plain(send, 502, msg + "\n")
    except httpx.HTTPError:
        return await _plain(send, 502, "Moodle didn't answer in time.\n")


KEY_SCHEME = "web+moodlekey"  # a scheme browsers let this site register for, see RENEW_SCRIPT

# The key arrives after the "#", which browsers never send to a server, so it stays out of
# request logs; the script then submits it in the form body.
RENEW_SCRIPT = """
const setup = document.getElementById("setup"), field = document.getElementById("link");
if (location.hash.length > 1) {
  const link = decodeURIComponent(location.hash.slice(1));
  history.replaceState(null, "", "/renew");
  field.value = link;
  field.form.submit();
} else if (navigator.registerProtocolHandler) {
  document.getElementById("auto").hidden = false;
  setup.addEventListener("click", () => {
    navigator.registerProtocolHandler("web+moodlekey", location.origin + "/renew#%s");
  });
}
"""
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(RENEW_SCRIPT.encode()).digest())

RENEW_STYLE = """
body{font:16px/1.5 system-ui,sans-serif;max-width:28rem;margin:2rem auto;padding:0 1rem;color:#1a1a1a}
h1{font-size:1.4rem} h2{font-size:1.1rem;margin-top:2rem}
textarea{width:100%;box-sizing:border-box;padding:.6rem;font-size:1rem;border:1px solid #bbb;
border-radius:6px}
button,.button{display:block;box-sizing:border-box;margin:.75rem 0;width:100%;padding:.7rem;
font:inherit;text-align:center;text-decoration:none;border:0;border-radius:6px;
background:#1d4f91;color:#fff}
.msg{padding:.75rem 1rem;border-radius:6px} .ok{background:#e5f4e8} .err{background:#fbe9e9}
small{color:#555}
"""


def launch_url(scheme):
    return (f"{SITE}/admin/tool/mobile/launch.php?service=moodle_mobile_app"
            f"&passport={secrets.randbelow(10**9)}&urlscheme={quote(scheme)}")


async def _html(send, status, message="", ok=False):
    box = f'<p class="msg {"ok" if ok else "err"}">{html.escape(message)}</p>' if message else ""
    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Renew Moodle key</title>
<style>{RENEW_STYLE}</style></head><body>
<h1>Renew the Moodle key</h1>
{box}
<section id="auto" hidden>
<h2>On a computer</h2>
<p>First time in this browser: press the button and choose Allow.</p>
<button type="button" id="setup">1. Let this page receive the key</button>
<a class="button" href="{html.escape(launch_url(KEY_SCHEME))}">2. Sign in to Moodle</a>
</section>
<h2>By pasting the link</h2>
<p><a href="{html.escape(launch_url("moodlemobile"))}">Sign in to Moodle</a>, copy the link that
starts with <code>moodlemobile://token=</code>, and paste it here.</p>
<form method="post" action="/renew">
<textarea id="link" name="link" rows="3" aria-label="Link from Moodle" autocomplete="off"
spellcheck="false" autocapitalize="off" required></textarea>
<button type="submit">Save key</button>
</form>
<p><small>You sign in on the school's own page; this site never sees your password. Only a key
for the same Moodle account as before is accepted. Don't share the link: it contains the key.
</small></p>
<script>{RENEW_SCRIPT}</script>
</body></html>
""".encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/html; charset=utf-8"),
                            (b"content-length", str(len(body)).encode()),
                            (b"cache-control", b"no-store"),
                            (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer"),
                            (b"content-security-policy",
                             b"default-src 'none'; style-src 'unsafe-inline'; "
                             b"script-src 'sha256-" + _SCRIPT_HASH + b"'; base-uri 'none'; "
                             b"form-action 'self'; frame-ancestors 'none'")]})
    await send({"type": "http.response.body", "body": body})


def token_from_link(link):
    """The Moodle token in a <scheme>://token=<base64> link, or None. The base64 part is
    signature:::token or signature:::token:::private token."""
    found = re.search(r"token=([A-Za-z0-9+/_=-]+)", unquote(link))
    if not found:
        return None
    data = found.group(1).rstrip("=").replace("-", "+").replace("_", "/")
    try:
        parts = base64.b64decode(data + "=" * (-len(data) % 4)).decode("ascii").split(":::")
    except ValueError:
        return None
    if len(parts) < 2 or not re.fullmatch(r"[A-Za-z0-9]{16,128}", parts[1]):
        return None
    return parts[1]


async def _site_userid(token):
    """Moodle user id a token belongs to, or None if Moodle doesn't accept it."""
    try:
        r = await fetch("POST", API, data={"wstoken": token, "moodlewsrestformat": "json",
                                           "wsfunction": "core_webservice_get_site_info"})
        return r.json().get("userid")
    except (ToolError, ValueError, AttributeError):
        return None


async def _expected_userid():
    """The Moodle account /renew may save a key for, or None if it can't be told."""
    if os.environ.get("MOODLE_USERID", "").strip().isdigit():
        return int(os.environ["MOODLE_USERID"])
    record = await saved_record()
    if record and record.get("userid"):
        return record["userid"]
    token = await current_token()
    return await _site_userid(token) if token else None


async def renew(scope, receive, send):
    """GET: the page. POST: save the key in the link that Moodle's app sign-in produced."""
    if scope["method"] in ("GET", "HEAD"):
        return await _html(send, 200)
    if scope["method"] != "POST":
        return await _plain(send, 405, "Method not allowed.\n")
    if not has_storage():
        return await _html(send, 503, "The server has no storage for the key yet "
                                      "(connect a private Blob store to the Vercel project).")
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if len(body) > 10_000:
            return await _plain(send, 413, "Too much data.\n")
        if not message.get("more_body"):
            break
    link = parse_qs(body.decode("utf-8", "replace")).get("link", [""])[0]
    token = token_from_link(link)
    if not token:
        return await _html(send, 400, "That isn't a Moodle key link. It should start with "
                                      "moodlemobile://token= and be copied in full.")

    new_userid = await _site_userid(token)
    if new_userid is None:
        return await _html(send, 502, "Moodle didn't accept that key, or couldn't be reached. Sign in again for a new link.")
    expected = await _expected_userid()
    if expected is None:
        return await _html(send, 409, "The server can't tell which Moodle account it belongs "
                                      "to. Set MOODLE_USERID on Vercel, then try again.")
    if new_userid != expected:
        return await _html(send, 403, "That's a different Moodle account from the one this "
                                      "server is set up for. Nothing was changed.")

    record = {"token": token, "userid": new_userid, "saved_at": int(time.time())}
    try:
        await blob.put_blob(TOKEN_BLOB, json.dumps(record).encode(), access="private",
                            content_type="application/json", allow_overwrite=True,
                            cache_control_max_age=60)
    except Exception:
        logging.exception("Couldn't save the Moodle token")
        return await _html(send, 502, "The key is good but the server couldn't save it. "
                                      "Try again in a minute.")
    global _userid
    _saved.update(at=time.time(), record=record)
    _userid = new_userid
    return await _html(send, 200, f"Done. The key was saved on {when(record['saved_at'])} "
                                  "and is used right away.", ok=True)


async def app(scope, receive, send):
    """ASGI entrypoint: a key check in front of the MCP app."""
    if scope["type"] != "http":  # lifespan events go straight to the MCP app
        return await _mcp_app(scope, receive, send)
    set_headers(headers_from_asgi_scope(scope))  # Blob storage credentials come in a header
    if scope["path"] in ("/", "/health"):
        return await _plain(send, 200, "MedTech Moodle MCP server. Connect to /mcp.\n")
    if scope["path"].startswith("/file/"):
        return await serve_file(scope, send)
    if scope["path"] in ("/renew", "/renew/"):
        return await renew(scope, receive, send)
    expected = os.environ.get("CONNECTOR_KEY", "").strip()
    if not expected:
        return await _plain(send, 503, "Server is not configured (CONNECTOR_KEY missing).\n")
    auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
    given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return await _plain(send, 401, "Missing or wrong key.\n",
                            [(b"www-authenticate", b'Bearer realm="medtech-moodle"')])
    return await _mcp_app(scope, receive, send)
