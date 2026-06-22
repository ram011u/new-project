#!/usr/bin/env python3
"""
AI AGENT — all-in-one (full features + easy setup).

Just run it. On the first run it installs what it needs and asks for your key.

RUN (in Command Prompt / Terminal):
    python ai_agent.py                 # chat with it (you approve email sends)
    python ai_agent.py schedule        # run timed tasks
    python ai_agent.py schedule --now  # run every task once, right now
    python ai_agent.py watch           # watch inbox, draft replies  (needs Google login)
    python ai_agent.py all             # scheduler + watcher together, 24/7

WHAT IT CAN DO:
    time, reminders, notes, send email, read inbox, draft replies,
    Google Sheets (read/append), Google Calendar (create/list).

SETUP:
    - First run asks for your Anthropic API key (free: https://console.anthropic.com).
      It is saved to agent_settings.json so you're only asked once.
    - To SEND email, add these to agent_settings.json (app password from
      https://myaccount.google.com/apppasswords):
          "gmail_address": "you@gmail.com",
          "gmail_app_password": "xxxx xxxx xxxx xxxx"
    - For inbox watch / Sheets / Calendar: put a Google OAuth "Desktop app"
      credentials.json next to this file (Google Cloud Console).
"""
import base64
import json
import logging
import os
import smtplib
import subprocess
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage

# ======================================================================
# PATHS & SETTINGS  (no .env needed — settings live in agent_settings.json)
# ======================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

SETTINGS_FILE = os.path.join(BASE_DIR, "agent_settings.json")
REMINDERS_FILE = os.path.join(DATA_DIR, "reminders.json")
NOTES_FILE = os.path.join(DATA_DIR, "notes.json")
LOG_FILE = os.path.join(DATA_DIR, "agent.log")
TASKS_FILE = os.path.join(BASE_DIR, "tasks.json")
CREDENTIALS_FILE = os.path.join(BASE_DIR, "credentials.json")
TOKEN_FILE = os.path.join(DATA_DIR, "token.json")

GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/calendar.events",
]


def load_settings():
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return {}
    return {}


def save_settings(settings):
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)


SETTINGS = load_settings()


def _setting(key, env, default=None):
    return os.environ.get(env) or SETTINGS.get(key) or default


MODEL = _setting("model", "AGENT_MODEL", "claude-sonnet-4-6")
TIMEZONE = _setting("timezone", "TIMEZONE", "Asia/Kolkata")
GMAIL_ADDRESS = _setting("gmail_address", "GMAIL_ADDRESS")
GMAIL_APP_PASSWORD = _setting("gmail_app_password", "GMAIL_APP_PASSWORD")
WATCH_POLL_SECONDS = int(_setting("watch_poll_seconds", "WATCH_POLL_SECONDS", "60"))
API_KEY = None  # set during startup

DEFAULT_TASKS = [
    {
        "name": "Morning briefing",
        "cron": "0 7 * * *",
        "enabled": True,
        "prompt": (
            "It is the start of my day. Check the date/time, list my reminders and notes, "
            f"then send me a short friendly summary email to {GMAIL_ADDRESS or 'you@gmail.com'} "
            "with subject 'Your morning briefing'. Keep it under 120 words."
        ),
    }
]

SYSTEM_PROMPT = (
    "You are a personal automation assistant. You help with email, reminders, notes, "
    "Google Sheets, Google Calendar, and everyday tasks. Use tools when they help. "
    "Write emails in a clear, simple, professional tone. Confirm important details "
    "before anything irreversible. Be concise."
)


# ======================================================================
# AUTO-INSTALL HELPERS  (so friends don't need to install anything first)
# ======================================================================
def ensure(pkg, import_name=None):
    try:
        __import__(import_name or pkg)
        return True
    except ImportError:
        print(f"Installing '{pkg}' (one time)...")
        try:
            subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
            return True
        except Exception:  # noqa: BLE001
            print(f"Couldn't auto-install. Please run:  pip install {pkg}")
            return False


def ensure_google():
    ok = ensure("google-api-python-client", "googleapiclient")
    ok = ensure("google-auth", "google.auth") and ok
    ok = ensure("google-auth-oauthlib", "google_auth_oauthlib") and ok
    return ok


# ======================================================================
# SMALL HELPERS
# ======================================================================
def _load(path):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def _save(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


_logger = None


def get_logger():
    global _logger
    if _logger is None:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s  %(message)s",
            handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
        )
        _logger = logging.getLogger("agent")
    return _logger


# ======================================================================
# GOOGLE (loaded only when a Google tool is used)
# ======================================================================
_google_services = {}


def _google_credentials():
    ensure_google()
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if os.path.exists(TOKEN_FILE):
        creds = Credentials.from_authorized_user_file(TOKEN_FILE, GOOGLE_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not os.path.exists(CREDENTIALS_FILE):
                raise FileNotFoundError(
                    "credentials.json not found. Download an OAuth Desktop client from "
                    "Google Cloud Console and place it next to this file."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_FILE, GOOGLE_SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return creds


def _google_service(name, version):
    from googleapiclient.discovery import build

    key = f"{name}:{version}"
    if key not in _google_services:
        _google_services[key] = build(name, version, credentials=_google_credentials(), cache_discovery=False)
    return _google_services[key]


# ======================================================================
# TOOLS
# ======================================================================
def get_current_datetime(_):
    return datetime.now().astimezone().strftime("%A, %d %B %Y, %I:%M %p %Z")


def send_email(inp):
    if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD:
        return ("Email isn't set up. Add 'gmail_address' and 'gmail_app_password' to "
                "agent_settings.json (app password: myaccount.google.com/apppasswords).")
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = GMAIL_ADDRESS, inp["to"], inp["subject"]
    msg.set_content(inp["body"])
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
            s.send_message(msg)
        return f"Email sent to {inp['to']}."
    except Exception as exc:  # noqa: BLE001
        return f"ERROR sending email: {exc}"


def add_reminder(inp):
    rems = _load(REMINDERS_FILE)
    rems.append({"id": len(rems) + 1, "text": inp["text"], "due": inp.get("due", ""),
                 "created": datetime.now().isoformat(timespec="seconds")})
    _save(REMINDERS_FILE, rems)
    return f"Reminder saved: {inp['text']}" + (f" (due {inp['due']})" if inp.get("due") else "")


def list_reminders(_):
    rems = _load(REMINDERS_FILE)
    return "\n".join(f"#{r['id']} {r['text']}" + (f" (due {r['due']})" if r['due'] else "") for r in rems) or "No reminders."


def save_note(inp):
    notes = _load(NOTES_FILE)
    notes.append({"text": inp["text"], "created": datetime.now().isoformat(timespec="seconds")})
    _save(NOTES_FILE, notes)
    return "Note saved."


def list_notes(_):
    notes = _load(NOTES_FILE)
    return "\n".join(f"- {n['text']}" for n in notes) or "No notes."


def read_recent_emails(inp):
    n = int(inp.get("max_results", 5))
    svc = _google_service("gmail", "v1")
    resp = svc.users().messages().list(userId="me", maxResults=n, labelIds=["INBOX"]).execute()
    out = []
    for m in resp.get("messages", []):
        msg = svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                          metadataHeaders=["From", "Subject"]).execute()
        h = {x["name"]: x["value"] for x in msg.get("payload", {}).get("headers", [])}
        out.append(f"From: {h.get('From', '?')} | Subject: {h.get('Subject', '(none)')} | {msg.get('snippet', '')[:140]}")
    return "\n".join(out) if out else "No recent emails."


def create_email_draft(inp):
    msg = EmailMessage()
    msg["To"], msg["Subject"] = inp["to"], inp["subject"]
    msg.set_content(inp["body"])
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
    draft = _google_service("gmail", "v1").users().drafts().create(
        userId="me", body={"message": {"raw": raw}}).execute()
    return f"Draft created (id {draft['id']}). Review and send it from Gmail."


def read_sheet(inp):
    res = _google_service("sheets", "v4").spreadsheets().values().get(
        spreadsheetId=inp["spreadsheet_id"], range=inp["range"]).execute()
    values = res.get("values", [])
    return "\n".join(", ".join(map(str, row)) for row in values) if values else "No data in that range."


def append_sheet(inp):
    _google_service("sheets", "v4").spreadsheets().values().append(
        spreadsheetId=inp["spreadsheet_id"], range=inp["range"],
        valueInputOption="USER_ENTERED", body={"values": inp["values"]}).execute()
    return "Row(s) appended to the sheet."


def create_calendar_event(inp):
    event = {"summary": inp["summary"],
             "start": {"dateTime": inp["start"], "timeZone": TIMEZONE},
             "end": {"dateTime": inp["end"], "timeZone": TIMEZONE}}
    if inp.get("description"):
        event["description"] = inp["description"]
    created = _google_service("calendar", "v3").events().insert(calendarId="primary", body=event).execute()
    return f"Calendar event created: {created.get('htmlLink', '(created)')}"


def list_calendar_events(inp):
    kwargs = {"calendarId": "primary", "singleEvents": True, "orderBy": "startTime",
              "timeMin": inp.get("time_min") or datetime.now(timezone.utc).isoformat(),
              "maxResults": int(inp.get("max_results", 10))}
    if inp.get("time_max"):
        kwargs["timeMax"] = inp["time_max"]
    events = _google_service("calendar", "v3").events().list(**kwargs).execute().get("items", [])
    if not events:
        return "No upcoming events."
    return "\n".join(f"{e['start'].get('dateTime', e['start'].get('date'))} - {e.get('summary', '(no title)')}" for e in events)


TOOLS = [
    {"name": "get_current_datetime", "description": "Get the current date and time.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "send_email", "description": "Send an email from the user's Gmail.",
     "input_schema": {"type": "object", "properties": {
         "to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
         "required": ["to", "subject", "body"]}},
    {"name": "add_reminder", "description": "Save a reminder.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string"}, "due": {"type": "string", "description": "Optional"}},
         "required": ["text"]}},
    {"name": "list_reminders", "description": "List reminders.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "save_note", "description": "Save a note.",
     "input_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "list_notes", "description": "List notes.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "read_recent_emails", "description": "Read recent inbox emails.",
     "input_schema": {"type": "object", "properties": {"max_results": {"type": "integer"}}}},
    {"name": "create_email_draft", "description": "Create a Gmail DRAFT reply (does not send).",
     "input_schema": {"type": "object", "properties": {
         "to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
         "required": ["to", "subject", "body"]}},
    {"name": "read_sheet", "description": "Read a Google Sheet range.",
     "input_schema": {"type": "object", "properties": {
         "spreadsheet_id": {"type": "string"}, "range": {"type": "string", "description": "e.g. 'Sheet1!A1:C20'"}},
         "required": ["spreadsheet_id", "range"]}},
    {"name": "append_sheet", "description": "Append rows to a Google Sheet.",
     "input_schema": {"type": "object", "properties": {
         "spreadsheet_id": {"type": "string"}, "range": {"type": "string"},
         "values": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}},
         "required": ["spreadsheet_id", "range", "values"]}},
    {"name": "create_calendar_event", "description": "Create a Google Calendar event.",
     "input_schema": {"type": "object", "properties": {
         "summary": {"type": "string"}, "start": {"type": "string", "description": "e.g. '2026-06-25T18:00:00'"},
         "end": {"type": "string"}, "description": {"type": "string"}},
         "required": ["summary", "start", "end"]}},
    {"name": "list_calendar_events", "description": "List upcoming calendar events.",
     "input_schema": {"type": "object", "properties": {
         "time_min": {"type": "string"}, "time_max": {"type": "string"}, "max_results": {"type": "integer"}}}},
]

REQUIRES_APPROVAL = {"send_email"}

DISPATCH = {
    "get_current_datetime": get_current_datetime, "send_email": send_email,
    "add_reminder": add_reminder, "list_reminders": list_reminders,
    "save_note": save_note, "list_notes": list_notes,
    "read_recent_emails": read_recent_emails, "create_email_draft": create_email_draft,
    "read_sheet": read_sheet, "append_sheet": append_sheet,
    "create_calendar_event": create_calendar_event, "list_calendar_events": list_calendar_events,
}


def execute_tool(name, tool_input):
    fn = DISPATCH.get(name)
    if fn is None:
        return f"ERROR: unknown tool '{name}'"
    try:
        return fn(tool_input)
    except Exception as exc:  # noqa: BLE001
        return f"ERROR in {name}: {exc}"


# ======================================================================
# AGENT (Claude + tool-use loop)
# ======================================================================
class Agent:
    def __init__(self, confirm_callback=None, on_tool=None):
        import anthropic
        self.client = anthropic.Anthropic(api_key=API_KEY)
        self.messages = []
        self.confirm_callback = confirm_callback or (lambda n, i: True)
        self.on_tool = on_tool or (lambda n, i: None)

    def send(self, user_message):
        self.messages.append({"role": "user", "content": user_message})
        while True:
            resp = self.client.messages.create(
                model=MODEL, max_tokens=4096, system=SYSTEM_PROMPT, tools=TOOLS, messages=self.messages)
            self.messages.append({"role": "assistant", "content": resp.content})
            if resp.stop_reason != "tool_use":
                return "".join(b.text for b in resp.content if b.type == "text").strip()
            results = []
            for b in resp.content:
                if b.type != "tool_use":
                    continue
                self.on_tool(b.name, b.input)
                if b.name in REQUIRES_APPROVAL and not self.confirm_callback(b.name, b.input):
                    out = "User declined this action. Do not retry it."
                else:
                    out = execute_tool(b.name, b.input)
                results.append({"type": "tool_result", "tool_use_id": b.id, "content": out})
            self.messages.append({"role": "user", "content": results})


# ======================================================================
# MODES
# ======================================================================
def _cli_confirm(name, inp):
    print(f"\n  [!] Agent wants to use '{name}':")
    for k, v in inp.items():
        s = str(v)
        print(f"      {k}: {s[:300] + '...' if len(s) > 300 else s}")
    return input("      Allow? [y/N] ").strip().lower() in ("y", "yes")


def chat_mode():
    agent = Agent(confirm_callback=_cli_confirm, on_tool=lambda n, i: print(f"  ... using {n}"))
    print("Your AI agent is ready! Type a task, or 'quit' to exit.\n")
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if text.lower() in ("quit", "exit", "q"):
            break
        if not text:
            continue
        print(f"\nagent> {agent.send(text)}\n")


def _load_tasks():
    return _load(TASKS_FILE) if os.path.exists(TASKS_FILE) else DEFAULT_TASKS


def _run_task(task):
    log = get_logger()
    log.info("RUNNING TASK: %s", task["name"])
    try:
        agent = Agent(confirm_callback=lambda n, i: True, on_tool=lambda n, i: log.info("tool used: %s", n))
        log.info("TASK DONE: %s -> %s", task["name"], agent.send(task["prompt"]))
    except Exception as exc:  # noqa: BLE001
        log.error("TASK FAILED: %s -> %s", task["name"], exc)


def scheduler_mode(run_now=False):
    tasks = [t for t in _load_tasks() if t.get("enabled", True)]
    if not tasks:
        print("No enabled tasks. Edit tasks.json and retry.")
        return
    if run_now:
        print(f"Running {len(tasks)} task(s) once, now...\n")
        for t in tasks:
            _run_task(t)
        return
    if not ensure("apscheduler"):
        return
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.cron import CronTrigger
    log = get_logger()
    sched = BlockingScheduler()
    for t in tasks:
        sched.add_job(_run_task, trigger=CronTrigger.from_crontab(t["cron"]),
                      args=[t], id=t["name"], name=t["name"], misfire_grace_time=3600)
        log.info("scheduled '%s' on cron '%s'", t["name"], t["cron"])
    print(f"Scheduler started with {len(tasks)} task(s). Ctrl+C to stop. Log: {LOG_FILE}\n")
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        print("\nScheduler stopped.")


_WATCH_PROMPT = """A new email just arrived:

From: {sender}
Subject: {subject}
Preview: {snippet}

Decide if it needs action. If a reply is warranted, use create_email_draft to
prepare a reply (DO NOT send). You may also save a note or add a reminder.
Then give a one-line summary of what you did."""


def _watch_confirm(name, _i):
    if name == "send_email":
        get_logger().info("blocked auto-send in watcher (use a draft)")
        return False
    return True


def watch_mode():
    log = get_logger()
    svc = _google_service("gmail", "v1")
    log.info("email watcher started (every %ss)", WATCH_POLL_SECONDS)
    while True:
        try:
            resp = svc.users().messages().list(userId="me", q="is:unread", labelIds=["INBOX"], maxResults=10).execute()
            for m in resp.get("messages", []):
                msg = svc.users().messages().get(userId="me", id=m["id"], format="metadata",
                                                  metadataHeaders=["From", "Subject"]).execute()
                h = {x["name"]: x["value"] for x in msg.get("payload", {}).get("headers", [])}
                log.info("NEW EMAIL from %s | %s", h.get("From", "?"), h.get("Subject", "(none)"))
                agent = Agent(confirm_callback=_watch_confirm, on_tool=lambda n, i: log.info("tool used: %s", n))
                log.info("HANDLED: %s", agent.send(_WATCH_PROMPT.format(
                    sender=h.get("From", "unknown"), subject=h.get("Subject", "(no subject)"),
                    snippet=msg.get("snippet", ""))))
                svc.users().messages().modify(userId="me", id=m["id"], body={"removeLabelIds": ["UNREAD"]}).execute()
        except Exception as exc:  # noqa: BLE001
            log.error("watcher error: %s", exc)
        time.sleep(WATCH_POLL_SECONDS)


def all_mode():
    import threading

    def _safe_watch():
        try:
            watch_mode()
        except Exception as exc:  # noqa: BLE001
            print(f"[all] email watcher not running: {exc}")

    threading.Thread(target=_safe_watch, daemon=True).start()
    scheduler_mode()


# ======================================================================
# STARTUP
# ======================================================================
def get_api_key():
    key = os.environ.get("ANTHROPIC_API_KEY") or SETTINGS.get("api_key")
    if not key:
        print("First-time setup. Paste your Anthropic API key.")
        print("(Get a key at https://console.anthropic.com -> Settings -> API keys)\n")
        key = input("API key: ").strip()
        SETTINGS["api_key"] = key
        save_settings(SETTINGS)
        print("Saved! You won't be asked again.\n")
    return key


def main():
    args = sys.argv[1:]
    mode = args[0] if args else "chat"
    if mode not in ("chat", "schedule", "watch", "all"):
        print(__doc__)
        return

    if not ensure("anthropic"):
        return
    global API_KEY
    API_KEY = get_api_key()

    if mode == "chat":
        chat_mode()
    elif mode == "schedule":
        scheduler_mode(run_now="--now" in args)
    elif mode == "watch":
        watch_mode()
    elif mode == "all":
        all_mode()


if __name__ == "__main__":
    main()
