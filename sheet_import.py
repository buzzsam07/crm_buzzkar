"""
Google Sheet intake: new rows in a shared sheet become tickets. One-way, new rows only.

Sheet columns (row 1 = headers; order doesn't matter, the first tab is used):
  Title | Details | Client | Category | Priority | Assigned to | Due date | Due time | Ticket # | Import status
The app fills in the last two. A row that already has a Ticket # is never imported again.
"""
import re
import time
from datetime import date, datetime, timedelta
from datetime import time as dtime
from zoneinfo import ZoneInfo

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

import db
import gcal

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
HEADERS = ["Title", "Details", "Client", "Category", "Priority", "Assigned to",
           "Due date", "Due time", "Ticket #", "Import status"]
REQUIRED = ["Title", "Assigned to", "Ticket #", "Import status"]
IST = ZoneInfo("Asia/Kolkata")
LOCK_KEY = 73110205
DATE_FORMATS = ["%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y",
                "%d-%b-%Y", "%d/%m/%y", "%d %b, %Y"]
TIME_FORMATS = ["%I:%M%p", "%I%p", "%H:%M", "%H.%M", "%I.%M%p", "%H:%M:%S", "%I:%M:%S%p"]


# ---------- config ----------
def sheet_id():
    """TICKET_SHEET_ID can be the plain id or the whole sheet link."""
    raw = (gcal._secret("TICKET_SHEET_ID") or "").strip()
    match = re.search(r"/d/([A-Za-z0-9_-]+)", raw)
    return match.group(1) if match else raw


def sheet_url():
    return f"https://docs.google.com/spreadsheets/d/{sheet_id()}/edit"


def is_configured():
    return gcal.is_configured() and bool(sheet_id())


def _svc():
    return build("sheets", "v4", credentials=gcal._creds(SCOPES), cache_discovery=False)


def _execute(request, tries=4):
    """Run a Google request, waiting and retrying if Google says 'too many requests'."""
    for attempt in range(tries):
        try:
            return request.execute()
        except HttpError as e:
            if e.resp.status in (429, 500, 502, 503) and attempt < tries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise


def friendly(e):
    """Turn Google's long error text into something actionable."""
    text = str(e)
    if isinstance(e, HttpError):
        if "has not been used" in text or "is disabled" in text or "accessNotConfigured" in text:
            return "The Google Sheets API isn't switched on in your Google project yet."
        if e.resp.status in (403, 404):
            return (f"The robot can't open the sheet. Share it with {gcal.robot_email()} as an Editor "
                    "and check TICKET_SHEET_ID.")
    return text


# ---------- sheet helpers ----------
def _q(title):
    return "'" + title.replace("'", "''") + "'"


def _col_letter(i):
    letters = ""
    i += 1
    while i:
        i, rem = divmod(i - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _first_tab(svc):
    meta = _execute(svc.spreadsheets().get(spreadsheetId=sheet_id(), fields="sheets.properties(sheetId,title)"))
    props = meta["sheets"][0]["properties"]
    return props["sheetId"], props["title"]


def _read(svc, title):
    resp = _execute(svc.spreadsheets().values().get(
        spreadsheetId=sheet_id(), range=_q(title),
        valueRenderOption="UNFORMATTED_VALUE", dateTimeRenderOption="SERIAL_NUMBER"))
    return resp.get("values", [])


def _header_map(header_row):
    return {str(h).strip().lower(): i for i, h in enumerate(header_row) if str(h).strip()}


def prepare_sheet():
    """Add any missing columns, dropdowns, date/time formats and a frozen header. Safe to re-run."""
    svc = _svc()
    sid, title = _first_tab(svc)
    rows = _read(svc, title)
    header = list(rows[0]) if rows else []
    cols = _header_map(header)
    added = []
    for h in HEADERS:
        if h.lower() not in cols:
            header.append(h)
            cols[h.lower()] = len(header) - 1
            added.append(h)
    if added:
        _execute(svc.spreadsheets().values().update(
            spreadsheetId=sheet_id(), range=f"{_q(title)}!A1", valueInputOption="RAW",
            body={"values": [header]}))

    def col(name):
        return cols[name.lower()]

    def below_header(name):
        return {"sheetId": sid, "startRowIndex": 1, "startColumnIndex": col(name), "endColumnIndex": col(name) + 1}

    def dropdown(values):
        return {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in values]},
                "showCustomUi": True, "strict": True}

    def number_format(kind, pattern):
        return {"userEnteredFormat": {"numberFormat": {"type": kind, "pattern": pattern}}}

    requests = [
        {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "gridProperties.frozenRowCount"}},
        {"setDataValidation": {"range": below_header("Category"), "rule": dropdown(db.CATEGORIES)}},
        {"setDataValidation": {"range": below_header("Priority"), "rule": dropdown(db.PRIORITIES)}},
        {"setDataValidation": {"range": below_header("Due date"),
                               "rule": {"condition": {"type": "DATE_IS_VALID"}, "strict": False}}},
        {"repeatCell": {"range": below_header("Due date"), "cell": number_format("DATE", "dd mmm yyyy"),
                        "fields": "userEnteredFormat.numberFormat"}},
        {"repeatCell": {"range": below_header("Due time"), "cell": number_format("TIME", "h:mm AM/PM"),
                        "fields": "userEnteredFormat.numberFormat"}},
    ]
    notes = {
        "Assigned to": "Names: " + ", ".join(db.team_names()) + ". Separate several with commas.",
        "Due date": "Optional. Example: 25/12/2026",
        "Due time": "Optional, needs a due date. Example: 5:30 PM",
        "Ticket #": "Filled in by the app. Leave empty on new rows.",
    }
    for name, note in notes.items():
        requests.append({"repeatCell": {
            "range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1,
                      "startColumnIndex": col(name), "endColumnIndex": col(name) + 1},
            "cell": {"note": note}, "fields": "note"}})
    _execute(svc.spreadsheets().batchUpdate(spreadsheetId=sheet_id(), body={"requests": requests}))
    return (("Added columns: " + ", ".join(added) + ". ") if added else "") + "Dropdowns and formats are set."


# ---------- reading a row ----------
def _text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _frac_time(frac):
    minutes = round(frac * 1440) % 1440
    return dtime(minutes // 60, minutes % 60)


def _to_date(v):
    """Returns (date or None, time hidden in the same cell or None)."""
    if v is None or str(v).strip() == "":
        return None, None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        day = date(1899, 12, 30) + timedelta(days=int(v // 1))  # Google Sheets counts days from 30 Dec 1899
        frac = v % 1
        return day, (_frac_time(frac) if frac > 1e-6 else None)
    text = str(v).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date(), None
        except ValueError:
            pass
    raise ValueError(f"Can't read the due date '{text}' (try 25/12/2026)")


def _to_time(v):
    if v is None or str(v).strip() == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return _frac_time(v % 1)
    text = re.sub(r"\s+", "", str(v).upper())
    for fmt in TIME_FORMATS:
        try:
            return datetime.strptime(text, fmt).time().replace(second=0)
        except ValueError:
            pass
    raise ValueError(f"Can't read the due time '{v}' (try 5:30 PM)")


def _choice(value, options, default, label):
    text = _text(value)
    if not text:
        return default
    for option in options:
        if option.lower() == text.lower():
            return option
    raise ValueError(f"Unknown {label} '{text}' (use: {', '.join(options)})")


def _directory():
    """Lower-case name or username -> the person's display name."""
    out = {}
    for u in db.list_users_full():
        out[u["name"].lower()] = u["name"]
        out[u["username"].lower()] = u["name"]
    return out


def _people(text, directory):
    found, unknown = [], []
    for part in re.split(r"\s*(?:,|;|&|/|\n|\band\b)\s*", text, flags=re.I):
        part = part.strip()
        if not part:
            continue
        name = directory.get(part.lower())
        if name is None:
            unknown.append(part)
        elif name not in found:
            found.append(name)
    return found, unknown


def _parse_row(get, directory):
    title = _text(get("Title"))
    if not title:
        raise ValueError("Title is empty")
    people_text = _text(get("Assigned to"))
    if not people_text:
        raise ValueError("Assigned to is empty")
    people, unknown = _people(people_text, directory)
    if unknown:
        names = sorted({n for n in directory.values()})
        raise ValueError(f"Unknown person: {', '.join(unknown)} (use: {', '.join(names)})")
    due, time_in_date_cell = _to_date(get("Due date"))
    due_time = _to_time(get("Due time"))
    if due_time is None:
        due_time = time_in_date_cell
    if due_time is not None and due is None:
        raise ValueError("Due time needs a due date")
    return {
        "title": title,
        "details": _text(get("Details")),
        "client": _text(get("Client")),
        "category": _choice(get("Category"), db.CATEGORIES, "Other", "category"),
        "priority": _choice(get("Priority"), db.PRIORITIES, "Medium", "priority"),
        "people": people, "due": due, "due_time": due_time,
    }


# ---------- the import ----------
def _write(svc, title, cols, row_number, ticket_id, status):
    data = []
    if ticket_id is not None:
        data.append({"range": f"{_q(title)}!{_col_letter(cols['ticket #'])}{row_number}", "values": [[ticket_id]]})
    data.append({"range": f"{_q(title)}!{_col_letter(cols['import status'])}{row_number}", "values": [[status]]})
    _execute(svc.spreadsheets().values().batchUpdate(
        spreadsheetId=sheet_id(), body={"valueInputOption": "RAW", "data": data}))


def import_new_rows(created_by="Sheet import"):
    """Turn new rows into tickets. Returns {"imported": [ticket ids], "errors": n, "busy": bool}."""
    with db.advisory_lock(LOCK_KEY) as got:
        if not got:
            return {"imported": [], "errors": 0, "busy": True}
        return _import(created_by)


def _import(created_by):
    svc = _svc()
    _, title = _first_tab(svc)
    rows = _read(svc, title)
    if not rows:
        raise ValueError("The sheet is empty. Click 'Set up sheet' first.")
    cols = _header_map(rows[0])
    missing = [h for h in REQUIRED if h.lower() not in cols]
    if missing:
        raise ValueError("The sheet is missing these columns: " + ", ".join(missing) + ". Click 'Set up sheet' first.")
    directory = _directory()
    result = {"imported": [], "errors": 0, "busy": False}
    failed = []  # (row number, message) written at the end

    for number, row in enumerate(rows[1:], start=2):
        def get(name, row=row):
            i = cols.get(name.lower())
            return row[i] if i is not None and i < len(row) else ""

        if all(str(v).strip() == "" for v in row) or str(get("Ticket #")).strip() != "":
            continue  # empty row, or already imported
        try:
            f = _parse_row(get, directory)
        except ValueError as e:
            result["errors"] += 1
            message = f"Error: {e}"
            if message != str(get("Import status")):
                failed.append((number, message))
            continue
        tid = db.create_ticket(f["title"], f["details"], f["client"], f["category"], f["priority"],
                               f["people"], created_by, f["due"], f["due_time"])
        calendar_note = gcal.safe_sync(tid)
        stamp = datetime.now(IST).strftime("%d %b %Y %H:%M")
        status = f"Imported {stamp}" + (f" (calendar: {calendar_note})" if calendar_note not in (None, "ok") else "")
        # Written straight away, so a failed run can never import the same row twice
        _write(svc, title, cols, number, tid, status)
        result["imported"].append(tid)

    for number, message in failed:
        _write(svc, title, cols, number, None, message)
    return result


def summary(res):
    if res.get("busy"):
        return "Another import is already running. Try again in a minute."
    n = len(res["imported"])
    text = f"Imported {n} ticket(s)." if n else "No new rows to import."
    if res["errors"]:
        text += f" ⚠️ {res['errors']} row(s) need fixing, see the Import status column."
    return text
