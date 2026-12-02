"""
Google Calendar sync for the BuzzKar Organiser.

- One calendar per person ("Tickets - Aakash"), owned by a service account (the app's "robot").
- One-way: tickets -> calendar. Only OPEN tickets WITH a due date get an event, one per assigned person.
- No due time = all-day event; with a due time = a short timed event (India time).
- Closing a ticket (or removing its due date) deletes its events; adding/removing people adds/removes theirs.
"""
import base64
import json
import os
from datetime import datetime, timedelta

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import db

SCOPES = ["https://www.googleapis.com/auth/calendar"]
PRIORITY_COLOR = {"Urgent": "11", "High": "6", "Medium": "5", "Low": "10"}  # Google event colour ids
TZ = "Asia/Kolkata"
EVENT_MINUTES = 30  # length of the block shown for a ticket that has a deadline time


# ---------- config ----------
def _secret(name):
    """Read from Streamlit secrets (the app) or environment variables (GitHub Actions)."""
    try:
        import streamlit as st
        value = st.secrets.get(name)
        if value:
            return value
    except Exception:
        pass
    return os.environ.get(name)


def is_configured():
    return bool(_secret("GOOGLE_SERVICE_ACCOUNT_JSON"))


def _creds(scopes):
    info = json.loads(_secret("GOOGLE_SERVICE_ACCOUNT_JSON"))
    return service_account.Credentials.from_service_account_info(info, scopes=scopes)


def robot_email():
    """The robot's email address (what calendars and sheets get shared with). None if not set up."""
    try:
        return json.loads(_secret("GOOGLE_SERVICE_ACCOUNT_JSON"))["client_email"]
    except Exception:
        return None


def _svc():
    return build("calendar", "v3", credentials=_creds(SCOPES), cache_discovery=False)


# ---------- calendars ----------
def _ensure_shared(svc, cal_id, emails):
    """Share the calendar (read-only) with each email that doesn't have access yet."""
    items = svc.acl().list(calendarId=cal_id).execute().get("items", [])
    have = {r["scope"]["value"].lower() for r in items if r.get("scope", {}).get("type") == "user"}
    for email in {e.lower() for e in emails if e}:
        if email not in have:
            svc.acl().insert(
                calendarId=cal_id,
                body={"role": "reader", "scope": {"type": "user", "value": email}},
                sendNotifications=True,
            ).execute()


def ensure_calendar(svc, user):
    """Return the person's calendar id, creating + sharing it the first time. None if no email yet."""
    if not user or not user["email"]:
        return None
    if user["calendar_id"]:
        return user["calendar_id"]
    cal = svc.calendars().insert(
        body={"summary": f"Tickets - {user['name']}", "timeZone": "Asia/Kolkata"}
    ).execute()
    db.set_user_calendar(user["id"], cal["id"])
    _ensure_shared(svc, cal["id"], [user["email"], *db.admin_emails()])
    return cal["id"]


def setup_calendars(svc=None):
    """Admin button: create everyone's calendar and make sure it's shared. Returns notes to show."""
    svc = svc or _svc()
    users = db.list_users_full()
    admins = [u["email"] for u in users if u["role"] == "admin" and u["email"]]
    notes = []
    for u in users:
        if not u["email"]:
            notes.append(f"{u['name']}: no email yet, skipped.")
            continue
        cal_id = ensure_calendar(svc, u)
        _ensure_shared(svc, cal_id, [u["email"], *admins])
    return notes


def add_calendar_links():
    """(name, link) pairs people can open to add their calendar if the share email doesn't arrive."""
    out = []
    for u in db.list_users_full():
        if u["calendar_id"]:
            cid = base64.b64encode(u["calendar_id"].encode()).decode().rstrip("=")
            out.append((u["name"], f"https://calendar.google.com/calendar/u/0?cid={cid}"))
    return out


# ---------- events ----------
def _event_body(t):
    due, tm = t["due_date"], t["due_time"]
    lines = [
        f"Due: {db.fmt_due(due, tm)}",
        f"Client: {t['client'] or '-'}",
        f"Category: {t['category'] or '-'}",
        f"Priority: {t['priority']}",
        f"Status: {t['status']}",
        f"Assigned to: {', '.join(t['assignees'])}",
    ]
    if t["description"]:
        lines += ["", t["description"]]
    app_url = _secret("APP_URL")
    if app_url:
        lines += ["", f"Open in organiser: {app_url}"]
    body = {
        "summary": f"#{t['id']} · {t['title']} [{t['priority']}]",
        "description": "\n".join(lines),
        "colorId": PRIORITY_COLOR.get(t["priority"], "5"),
        "transparency": "transparent",  # a task shouldn't mark the person as "busy"
    }
    if tm is None:  # date only -> all-day event (all-day events end the next day)
        body["start"] = {"date": due.isoformat()}
        body["end"] = {"date": (due + timedelta(days=1)).isoformat()}
    else:  # date + time -> a short timed event starting at the deadline time
        start = datetime.combine(due, tm)
        body["start"] = {"dateTime": start.isoformat(), "timeZone": TZ}
        body["end"] = {"dateTime": (start + timedelta(minutes=EVENT_MINUTES)).isoformat(), "timeZone": TZ}
    return body


def _delete_event(svc, cal_id, event_id):
    try:
        svc.events().delete(calendarId=cal_id, eventId=event_id).execute()
    except HttpError as e:
        if e.resp.status not in (404, 410):  # already gone is fine
            raise


def sync_ticket(tid, svc=None):
    """Make the calendars match one ticket (one event per assigned person).
    Returns counts: {"created": n, "updated": n, "deleted": n, "no_calendar": [names]}."""
    svc = svc or _svc()
    result = {"created": 0, "updated": 0, "deleted": 0, "no_calendar": []}
    t = db.get_ticket(tid)
    if not t:
        return result
    wanted = t["status"] != "Closed" and t["due_date"] is not None
    body = _event_body(t) if wanted else None

    for r in db.assignee_rows(tid):
        name, cal, ev = r["name"], r["gcal_calendar_id"], r["gcal_event_id"]
        keep = wanted and not r["removed"]
        target = ensure_calendar(svc, db.get_user_by_name(name)) if keep else None

        # Delete the old event if this person no longer needs one, or their calendar changed
        if ev and (not keep or target != cal):
            _delete_event(svc, cal, ev)
            db.set_assignee_gcal(tid, name, None, None)
            result["deleted"] += 1
            cal = ev = None
        if r["removed"]:
            db.purge_assignee(tid, name)  # their event is gone, so the record can go too
            continue
        if not keep:
            continue
        if not target:
            result["no_calendar"].append(name)
            continue

        if ev:
            try:
                svc.events().update(calendarId=target, eventId=ev, body=body).execute()
                result["updated"] += 1
                continue
            except HttpError as e:
                if e.resp.status not in (404, 410):  # event was deleted by hand: recreate below
                    raise
        event = svc.events().insert(calendarId=target, body=body).execute()
        db.set_assignee_gcal(tid, name, target, event["id"])
        result["created"] += 1
    return result


def safe_sync(tid):
    """For the app: never raises, so a Google hiccup can't stop a ticket from saving.
    Returns None (not set up), "ok", or a short message for the person."""
    if not is_configured():
        return None
    try:
        result = sync_ticket(tid)
    except Exception as e:
        return f"error: {e}"
    if result["no_calendar"]:
        return "no calendar yet for " + ", ".join(result["no_calendar"]) + " (add their email in the Admin tab)"
    return "ok"


def safe_remove(tid):
    """Delete all of a ticket's calendar events (used before deleting the ticket itself)."""
    if not is_configured():
        return
    try:
        svc = _svc()
        for r in db.assignee_rows(tid):
            if r["gcal_event_id"]:
                _delete_event(svc, r["gcal_calendar_id"], r["gcal_event_id"])
    except Exception:
        pass


def sync_all():
    """Reconcile everything (admin button + the scheduled job). Returns (counts, errors)."""
    svc = _svc()
    counts = {"created": 0, "updated": 0, "deleted": 0, "skipped": 0}
    errors = []
    for tid in db.tickets_needing_sync():
        try:
            res = sync_ticket(tid, svc)
            for key in ("created", "updated", "deleted"):
                counts[key] += res[key]
            counts["skipped"] += len(res["no_calendar"])  # people with no calendar yet
        except Exception as e:
            errors.append(f"#{tid}: {e}")
    counts = {k: v for k, v in counts.items() if v}
    if errors:
        counts["error"] = len(errors)
    return counts, errors
