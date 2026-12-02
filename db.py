"""Database + auth layer for the BuzzKar Organiser (Supabase / Postgres)."""
import datetime as dt
import os
from contextlib import contextmanager

import bcrypt
import pandas as pd
import psycopg2
import psycopg2.errors
import psycopg2.extras
import psycopg2.pool

CATEGORIES = ["Content/Copy", "Design", "Video", "Meta Ads", "Google Ads",
              "SEO", "Client call/Meeting", "Research", "Admin", "Other"]
PRIORITIES = ["Low", "Medium", "High", "Urgent"]

# Columns the ticket list query returns (assignees / due_at are added afterwards in pandas)
_LIST_COLS = ["id", "title", "description", "client", "category", "priority", "status", "created_by",
              "due_date", "due_time", "created_at", "updated_at", "closed_at", "assignee_list"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id SERIAL PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    name TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    must_change BOOLEAN NOT NULL DEFAULT TRUE
);
CREATE TABLE IF NOT EXISTS tickets (
    id SERIAL PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT,
    client TEXT,
    category TEXT,
    priority TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Open',
    assignee TEXT NOT NULL,
    created_by TEXT NOT NULL,
    due_date DATE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS updates (
    id SERIAL PRIMARY KEY,
    ticket_id INT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    author TEXT NOT NULL,
    note TEXT NOT NULL,
    hours REAL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Calendar sync columns (safe to run on an existing database)
ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS calendar_id TEXT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS gcal_calendar_id TEXT;
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS gcal_event_id TEXT;
-- Several people per ticket + deadline time
ALTER TABLE tickets ADD COLUMN IF NOT EXISTS due_time TIME;
ALTER TABLE tickets ALTER COLUMN assignee DROP NOT NULL;
CREATE TABLE IF NOT EXISTS ticket_assignees (
    ticket_id INT NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    removed BOOLEAN NOT NULL DEFAULT FALSE,
    gcal_calendar_id TEXT,
    gcal_event_id TEXT,
    PRIMARY KEY (ticket_id, name)
);
-- One-time carry-over of the old single assignee (only touches tickets with no people listed yet)
INSERT INTO ticket_assignees (ticket_id, name, gcal_calendar_id, gcal_event_id)
SELECT t.id, t.assignee, t.gcal_calendar_id, t.gcal_event_id FROM tickets t
WHERE t.assignee IS NOT NULL
  AND NOT EXISTS (SELECT 1 FROM ticket_assignees a WHERE a.ticket_id = t.id)
ON CONFLICT DO NOTHING;
-- Lock the tables away from Supabase's public REST API. Our app connects
-- directly as the database owner, which is not affected by this.
ALTER TABLE users ENABLE ROW LEVEL SECURITY;
ALTER TABLE tickets ENABLE ROW LEVEL SECURITY;
ALTER TABLE updates ENABLE ROW LEVEL SECURITY;
ALTER TABLE ticket_assignees ENABLE ROW LEVEL SECURITY;
"""


# ---------- connection ----------
def _db_url():
    try:
        import streamlit as st
        url = st.secrets.get("DATABASE_URL")
        if url:
            return url
    except Exception:
        pass
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set (see README steps).")
    return url


# Connections are reused (a pool) instead of opening a new one per query,
# which is what made pages slow to load.
_pool = None


def _get_pool():
    global _pool
    if _pool is None:
        _pool = psycopg2.pool.ThreadedConnectionPool(1, 5, _db_url(), connect_timeout=10)
    return _pool


def _reset_pool():
    global _pool
    if _pool is not None:
        try:
            _pool.closeall()
        except Exception:
            pass
    _pool = None


def _run(sql, params, fetch):
    pool = _get_pool()
    conn = pool.getconn()
    broken = False
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(sql, params)
            if fetch == "one":
                result = cur.fetchone()
            elif fetch == "all":
                result = cur.fetchall()
            else:
                result = None
        conn.commit()
        return result
    except psycopg2.OperationalError:
        broken = True
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn, close=broken or bool(conn.closed))


def _exec(sql, params=(), fetch=None):
    try:
        return _run(sql, params, fetch)
    except psycopg2.OperationalError:
        # Connection went stale (idle timeout etc.): rebuild the pool and retry once
        _reset_pool()
        return _run(sql, params, fetch)


def init_db():
    _exec(SCHEMA)


@contextmanager
def advisory_lock(key):
    """Yields True if we got the lock (held until the block ends), False if someone else holds it.
    Used so two imports can never run at once (e.g. the button and the hourly job)."""
    conn = psycopg2.connect(_db_url(), connect_timeout=10)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (key,))
            got = cur.fetchone()[0]
        yield got
    finally:
        conn.close()  # closing the connection releases the lock


# ---------- users & auth ----------
def _hash(pw):
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def password_error(pw):
    if len(pw) < 8:
        return "Use at least 8 characters."
    if len(pw.encode()) > 72:
        return "Password is too long (max 72 characters)."
    return None


def get_user(username):
    return _exec("SELECT * FROM users WHERE lower(username) = lower(%s)", (username,), fetch="one")


def create_user(username, name, password, role="member"):
    """Returns an error string, or None on success. New users must change password on first login."""
    err = password_error(password)
    if err:
        return err
    try:
        _exec("INSERT INTO users (username, name, password_hash, role, must_change) "
              "VALUES (%s, %s, %s, %s, TRUE)", (username, name, _hash(password), role))
    except psycopg2.errors.UniqueViolation:
        return "That username or display name already exists."
    return None


def verify_login(username, password):
    row = get_user(username)
    if row and bcrypt.checkpw(password.encode(), row["password_hash"].encode()):
        return {"username": row["username"], "name": row["name"],
                "role": row["role"], "must_change": row["must_change"]}
    return None


def change_password(username, new_pw):
    err = password_error(new_pw)
    if err:
        return err
    row = get_user(username)
    if bcrypt.checkpw(new_pw.encode(), row["password_hash"].encode()):
        return "Pick a password different from your current one."
    _exec("UPDATE users SET password_hash = %s, must_change = FALSE WHERE id = %s",
          (_hash(new_pw), row["id"]))
    return None


def reset_password(username, temp_pw):
    """Admin reset: sets a temporary password the user must change at next login."""
    err = password_error(temp_pw)
    if err:
        return err
    _exec("UPDATE users SET password_hash = %s, must_change = TRUE WHERE lower(username) = lower(%s)",
          (_hash(temp_pw), username))
    return None


def team_names():
    return [r["name"] for r in _exec("SELECT name FROM users ORDER BY name", fetch="all")]


def list_users():
    rows = _exec("SELECT username, name, email, role, must_change, "
                 "(calendar_id IS NOT NULL) AS calendar FROM users ORDER BY id", fetch="all")
    return pd.DataFrame(rows, columns=["username", "name", "email", "role", "must_change", "calendar"])


def list_users_full():
    return _exec("SELECT * FROM users ORDER BY id", fetch="all")


def get_user_by_name(name):
    return _exec("SELECT * FROM users WHERE name = %s", (name,), fetch="one")


def admin_emails():
    rows = _exec("SELECT email FROM users WHERE role = 'admin' AND email IS NOT NULL", fetch="all")
    return [r["email"] for r in rows]


def set_user_email(username, email):
    _exec("UPDATE users SET email = %s WHERE lower(username) = lower(%s)", (email or None, username))


def set_user_calendar(user_id, calendar_id):
    _exec("UPDATE users SET calendar_id = %s WHERE id = %s", (calendar_id, user_id))


# ---------- tickets ----------
def fmt_due(d, tm=None):
    """'20 Nov 2026' or '20 Nov 2026, 5:00 PM'; 'none' when there is no date."""
    if d is None:
        return "none"
    text = d.strftime("%d %b %Y")
    return f"{text}, {tm.strftime('%I:%M %p').lstrip('0')}" if tm is not None else text


_ASSIGNEES_SQL = ("COALESCE((SELECT array_agg(a.name ORDER BY a.name) FROM ticket_assignees a "
                  "WHERE a.ticket_id = t.id AND NOT a.removed), '{}')")


def create_ticket(title, description, client, category, priority, assignees, created_by, due, due_time=None):
    people = sorted(set(assignees))
    due_time = due_time if due else None
    row = _exec(
        "WITH t AS (INSERT INTO tickets (title, description, client, category, priority, created_by, "
        "                                due_date, due_time) "
        "           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id), "
        "     a AS (INSERT INTO ticket_assignees (ticket_id, name) "
        "           SELECT t.id, n FROM t, unnest(%s::text[]) AS n RETURNING ticket_id) "
        "SELECT id FROM t",
        (title, description, client, category, priority, created_by, due, due_time, people), fetch="one")
    add_update(row["id"], created_by, f"Ticket created and assigned to {', '.join(people)}")
    return row["id"]


def get_ticket(tid):
    """One ticket, with `assignees` (list of names) and `on_calendar` (True if any event exists)."""
    return _exec(
        f"SELECT t.*, {_ASSIGNEES_SQL} AS assignees, "
        "EXISTS (SELECT 1 FROM ticket_assignees a WHERE a.ticket_id = t.id "
        "        AND a.gcal_event_id IS NOT NULL) AS on_calendar "
        "FROM tickets t WHERE t.id = %s", (tid,), fetch="one")


def _due_at(d, tm):
    """Deadline as a naive India-time datetime. A date with no time counts as the end of that day."""
    if d is None or pd.isna(d):
        return None
    tm = None if tm is None or pd.isna(tm) else tm
    return dt.datetime.combine(d.date(), tm if tm is not None else dt.time(23, 59, 59))


def list_tickets(assignee=None, open_only=False):
    q = ("SELECT t.id, t.title, t.description, t.client, t.category, t.priority, t.status, t.created_by, "
         "t.due_date, t.due_time, t.created_at, t.updated_at, t.closed_at, "
         f"{_ASSIGNEES_SQL} AS assignee_list FROM tickets t WHERE TRUE")
    p = []
    if assignee:
        q += (" AND EXISTS (SELECT 1 FROM ticket_assignees a WHERE a.ticket_id = t.id "
              "AND a.name = %s AND NOT a.removed)")
        p.append(assignee)
    if open_only:
        q += " AND t.status <> 'Closed'"
    q += (" ORDER BY CASE t.priority WHEN 'Urgent' THEN 0 WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END,"
          " t.due_date NULLS LAST, t.due_time NULLS LAST, t.id DESC")
    df = pd.DataFrame(_exec(q, p, fetch="all"), columns=_LIST_COLS)
    df["due_date"] = pd.to_datetime(df["due_date"])
    df["closed_at"] = pd.to_datetime(df["closed_at"], utc=True)
    df["assignees"] = [", ".join(names or []) for names in df["assignee_list"]]
    df["due_at"] = pd.to_datetime([_due_at(d, tm) for d, tm in zip(df["due_date"], df["due_time"])])
    return df


def get_updates(tid):
    return _exec("SELECT author, note, hours, created_at FROM updates "
                 "WHERE ticket_id = %s ORDER BY id DESC", (tid,), fetch="all")


def add_update(tid, author, note, hours=0):
    _exec("INSERT INTO updates (ticket_id, author, note, hours) VALUES (%s,%s,%s,%s)",
          (tid, author, note, hours))
    _exec("UPDATE tickets SET updated_at = now() WHERE id = %s", (tid,))


def set_status(tid, status, who):
    t = get_ticket(tid)
    if not t or t["status"] == status:
        return
    _exec("UPDATE tickets SET status = %s, updated_at = now(), "
          "closed_at = CASE WHEN %s = 'Closed' THEN now() ELSE NULL END WHERE id = %s",
          (status, status, tid))
    add_update(tid, who, f"Status: {t['status']} → {status}")


def set_assignees(tid, names, who):
    """Replace the ticket's people. Returns True if anything changed. People who are taken off stay
    marked as removed until the calendar sync has deleted their event."""
    names = set(names)
    if not names:
        return False
    rows = _exec("SELECT name FROM ticket_assignees WHERE ticket_id = %s AND NOT removed", (tid,), fetch="all")
    current = {r["name"] for r in rows}
    added, removed = sorted(names - current), sorted(current - names)
    if not added and not removed:
        return False
    if removed:
        _exec("UPDATE ticket_assignees SET removed = TRUE WHERE ticket_id = %s AND name = ANY(%s)",
              (tid, removed))
        _exec("DELETE FROM ticket_assignees WHERE ticket_id = %s AND removed AND gcal_event_id IS NULL", (tid,))
    if added:
        _exec("INSERT INTO ticket_assignees (ticket_id, name) SELECT %s, n FROM unnest(%s::text[]) AS n "
              "ON CONFLICT (ticket_id, name) DO UPDATE SET removed = FALSE", (tid, added))
    parts = ([f"added {', '.join(added)}"] if added else []) + ([f"removed {', '.join(removed)}"] if removed else [])
    _exec("UPDATE tickets SET updated_at = now() WHERE id = %s", (tid,))
    add_update(tid, who, "People changed: " + "; ".join(parts))
    return True


def set_due_date(tid, due, due_time, who):
    due_time = due_time if due else None  # a time only makes sense with a date
    t = get_ticket(tid)
    if not t or (t["due_date"] == due and t["due_time"] == due_time):
        return
    _exec("UPDATE tickets SET due_date = %s, due_time = %s, updated_at = now() WHERE id = %s",
          (due, due_time, tid))
    add_update(tid, who, f"Due: {fmt_due(t['due_date'], t['due_time'])} → {fmt_due(due, due_time)}")


# ---------- calendar bookkeeping (one event per assigned person) ----------
def assignee_rows(tid):
    return _exec("SELECT name, removed, gcal_calendar_id, gcal_event_id FROM ticket_assignees "
                 "WHERE ticket_id = %s ORDER BY name", (tid,), fetch="all")


def set_assignee_gcal(tid, name, calendar_id, event_id):
    _exec("UPDATE ticket_assignees SET gcal_calendar_id = %s, gcal_event_id = %s "
          "WHERE ticket_id = %s AND name = %s", (calendar_id, event_id, tid, name))


def purge_assignee(tid, name):
    _exec("DELETE FROM ticket_assignees WHERE ticket_id = %s AND name = %s AND removed", (tid, name))


def tickets_needing_sync():
    rows = _exec("SELECT t.id FROM tickets t WHERE (t.status <> 'Closed' AND t.due_date IS NOT NULL) "
                 "OR EXISTS (SELECT 1 FROM ticket_assignees a WHERE a.ticket_id = t.id "
                 "           AND (a.gcal_event_id IS NOT NULL OR a.removed)) ORDER BY t.id", fetch="all")
    return [r["id"] for r in rows]


def delete_ticket(tid):
    _exec("DELETE FROM tickets WHERE id = %s", (tid,))


def hours_by_person():
    rows = _exec("SELECT author, SUM(hours) AS hours FROM updates GROUP BY author ORDER BY hours DESC",
                 fetch="all")
    return pd.DataFrame(rows, columns=["author", "hours"])
