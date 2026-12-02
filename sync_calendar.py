"""
Scheduled job (GitHub Actions, hourly): 1) turns new Google Sheet rows into tickets,
2) makes Google Calendar match the tickets. Can also be run by hand:  python3 sync_calendar.py
"""
import db
import gcal
import sheet_import

db.init_db()  # makes sure the newest columns/tables exist, even if the app hasn't started yet
failed = False

if sheet_import.is_configured():
    try:
        result = sheet_import.import_new_rows()
        print("Sheet import:", sheet_import.summary(result))  # row mistakes are shown in the sheet itself
    except Exception as e:
        print("ERROR sheet import:", sheet_import.friendly(e))
        failed = True

if not gcal.is_configured():
    print("Google isn't connected (GOOGLE_SERVICE_ACCOUNT_JSON is missing). Nothing to sync.")
    raise SystemExit(1 if failed else 0)

counts, errors = gcal.sync_all()
print("Calendar sync finished:", counts or "nothing to do")
for e in errors:
    print("ERROR", e)

if failed or errors:
    raise SystemExit(1)  # marks the GitHub run as failed so you get an email
