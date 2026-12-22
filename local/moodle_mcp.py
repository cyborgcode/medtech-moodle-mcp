"""MCP server for MedTech Moodle (moodle.medtech.tn)."""
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
from mcp.server.mcpserver import MCPServer

SITE = "https://moodle.medtech.tn"
API = f"{SITE}/webservice/rest/server.php"
TOKEN_FILE = Path(os.environ.get("MOODLE_TOKEN_FILE", "~/.config/moodle-mcp/moodle-token")).expanduser()

# httpx logs each request URL at INFO, and Moodle file URLs carry the Moodle key.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


def token():
    """The Moodle key: the file renew_token.py keeps fresh, else MOODLE_TOKEN."""
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    return os.environ["MOODLE_TOKEN"]


mcp = MCPServer("medtech-moodle")
_userid = None


def call(function, **params):
    """Call a Moodle web service function and return its JSON result."""
    data = {"wstoken": token(), "wsfunction": function, "moodlewsrestformat": "json", **params}
    r = httpx.post(API, data=data, timeout=60)
    r.raise_for_status()
    out = r.json()
    if isinstance(out, dict) and "exception" in out:
        raise RuntimeError(f"Moodle error ({out.get('errorcode')}): {out.get('message')}")
    return out


def userid():
    global _userid
    if _userid is None:
        _userid = call("core_webservice_get_site_info")["userid"]
    return _userid


def when(ts):
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else None


@mcp.tool()
def list_courses() -> list:
    """List the courses I'm enrolled in, with their ids."""
    return [{"id": c["id"], "name": c["fullname"], "short_name": c["shortname"]}
            for c in call("core_enrol_get_users_courses", userid=userid())]


@mcp.tool()
def course_contents(course_id: int) -> list:
    """Sections, activities and file links of one course (course_id from list_courses)."""
    sections = []
    for s in call("core_course_get_contents", courseid=course_id):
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
def upcoming_deadlines(days: int = 14) -> list:
    """Assignments, quizzes and other activities due in the next N days."""
    now = int(time.time())
    events = call("core_calendar_get_action_events_by_timesort",
                  timesortfrom=now, timesortto=now + days * 86400, limitnum=50)["events"]
    return [{"name": e["name"],
             "course": (e.get("course") or {}).get("fullname"),
             "due": when(e["timesort"]),
             "url": e.get("url")} for e in events]


@mcp.tool()
def assignments(course_id: int | None = None) -> list:
    """All my assignments with due dates, optionally for one course."""
    params = {"courseids[0]": course_id} if course_id else {}
    result = []
    for c in call("mod_assign_get_assignments", **params)["courses"]:
        for a in c["assignments"]:
            result.append({"course": c["fullname"], "name": a["name"], "assign_id": a["id"],
                           "due": when(a.get("duedate")), "cutoff": when(a.get("cutoffdate"))})
    return result


@mcp.tool()
def assignment_status(assign_id: int) -> dict:
    """Whether I submitted an assignment and its grade (assign_id from assignments)."""
    s = call("mod_assign_get_submission_status", assignid=assign_id)
    attempt = s.get("lastattempt") or {}
    submission = attempt.get("submission") or {}
    feedback = s.get("feedback") or {}
    return {"submission_status": submission.get("status"),
            "last_modified": when(submission.get("timemodified")),
            "grading_status": attempt.get("gradingstatus"),
            "grade": feedback.get("gradefordisplay")}


@mcp.tool()
def my_grades() -> list:
    """My overall grade in each course."""
    names = {c["id"]: c["fullname"] for c in call("core_enrol_get_users_courses", userid=userid())}
    return [{"course": names.get(g["courseid"], g["courseid"]), "grade": g.get("grade")}
            for g in call("gradereport_overview_get_course_grades")["grades"]]


@mcp.tool()
def download_file(file_url: str, folder: str = "~/Downloads/moodle") -> str:
    """Download a course file (a files url from course_contents) and return where it was saved."""
    if urlparse(file_url).netloc != urlparse(SITE).netloc:
        raise ValueError("Only moodle.medtech.tn file links can be downloaded.")
    sep = "&" if "?" in file_url else "?"
    r = httpx.get(f"{file_url}{sep}token={token()}", timeout=120, follow_redirects=True)
    r.raise_for_status()
    if r.headers.get("content-type", "").startswith("application/json"):
        raise RuntimeError(f"Moodle refused the download: {r.text[:200]}")
    dest = Path(folder).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / unquote(Path(urlparse(file_url).path).name)
    path.write_bytes(r.content)
    return str(path)


if __name__ == "__main__":
    mcp.run()
