"""MedTech Moodle MCP server for Claude connectors (claude.ai, Claude Duet), hosted on Vercel.

Environment variables (set on Vercel; ../renew_token.py keeps them up to date):
  MOODLE_TOKEN   Moodle mobile web service token.
  CONNECTOR_KEY  Secret that claude.ai sends as "Authorization: Bearer <key>".
                 Requests without it get 401; if it is unset, every request gets 503.

The MCP endpoint is /mcp. GET / answers without a key and reveals nothing.
GET /file/<name>?u=&e=&s= streams one Moodle file to whoever holds a link made by the
get_file_link tool: the link is signed with a key derived from CONNECTOR_KEY, expires
after an hour, and never contains the Moodle key.
"""
import base64
import hashlib
import hmac
import io
import logging
import os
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

SITE = "https://moodle.medtech.tn"
API = f"{SITE}/webservice/rest/server.php"
TZ = ZoneInfo(os.environ.get("MOODLE_TZ", "Africa/Tunis"))
MAX_TEXT = 60_000  # characters of file text returned per call
LINK_TTL = 3600    # seconds a download link from get_file_link stays valid

# httpx logs each request URL at INFO, and Moodle file URLs carry the Moodle key.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)

mcp = MCPServer(
    "medtech-moodle",
    instructions="Read-only access to my MedTech Moodle: courses, course materials, "
                 "deadlines, assignments and grades. Times are in Tunisia time.",
)
_userid = None


def moodle_token():
    token = os.environ.get("MOODLE_TOKEN", "").strip()
    if not token:
        raise ToolError("The Moodle key (MOODLE_TOKEN) is not set on the server yet.")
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
    data = {"wstoken": moodle_token(), "wsfunction": function,
            "moodlewsrestformat": "json", **params}
    out = (await fetch("POST", API, data=data)).json()
    if isinstance(out, dict) and "exception" in out:
        if out.get("errorcode") in ("invalidtoken", "accessexception"):
            raise ToolError("The Moodle key has expired or was revoked. On the laptop, run "
                            "renew_token.py (with --login if it asks) to get a new one.")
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
    moodle_token()  # fail now, not when the link is opened, if the server has no key
    exp = int(time.time()) + LINK_TTL
    u = _b64(file_url.encode())
    host = os.environ.get("PUBLIC_HOST") or os.environ.get("VERCEL_PROJECT_PRODUCTION_URL") \
        or "medtech-moodle-mcp.vercel.app"
    name = file_name(file_url)
    return {"name": name,
            "download_url": f"https://{host}/file/{quote(name)}?u={u}&e={exp}&s={_sign(u, exp)}",
            "link_expires": when(exp)}


@mcp.tool()
async def read_course_file(file_url: str) -> dict:
    """Read the text of a course file (a file url from course_contents) to summarize or
    answer questions about it. Works for PDFs with a text layer and plain-text files; long
    text is cut off. To give me the file itself, use get_file_link."""
    if not is_moodle_url(file_url):
        raise ToolError("Only https://moodle.medtech.tn file links can be read.")
    sep = "&" if "?" in file_url else "?"
    r = await fetch("GET", f"{file_url}{sep}token={moodle_token()}", timeout=120)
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
    token = os.environ.get("MOODLE_TOKEN", "").strip()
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


async def app(scope, receive, send):
    """ASGI entrypoint: a key check in front of the MCP app."""
    if scope["type"] != "http":  # lifespan events go straight to the MCP app
        return await _mcp_app(scope, receive, send)
    if scope["path"] in ("/", "/health"):
        return await _plain(send, 200, "MedTech Moodle MCP server. Connect to /mcp.\n")
    if scope["path"].startswith("/file/"):
        return await serve_file(scope, send)
    expected = os.environ.get("CONNECTOR_KEY", "").strip()
    if not expected:
        return await _plain(send, 503, "Server is not configured (CONNECTOR_KEY missing).\n")
    auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
    given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return await _plain(send, 401, "Missing or wrong key.\n",
                            [(b"www-authenticate", b'Bearer realm="medtech-moodle"')])
    return await _mcp_app(scope, receive, send)
