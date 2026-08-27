from __future__ import annotations

import base64
import os
import uuid
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
]

BASE_DIR = Path(__file__).resolve().parent
TOKEN_FILE = BASE_DIR / "token.json"
CREDENTIALS_FILE = BASE_DIR / "credentials.json"
PROCESSED_LABEL = "AI_AGENT_PROCESSED"


def get_credentials() -> Credentials:
    creds = None
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not CREDENTIALS_FILE.exists():
                raise FileNotFoundError(
                    "Missing credentials.json. Download an OAuth Desktop App client from Google Cloud "
                    "and place it beside this file."
                )
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds


def get_services():
    creds = get_credentials()
    gmail = build("gmail", "v1", credentials=creds, cache_discovery=False)
    calendar = build("calendar", "v3", credentials=creds, cache_discovery=False)
    return gmail, calendar


def _header(headers: list[dict[str, str]], name: str) -> str:
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _decode_body(payload: dict[str, Any]) -> str:
    mime = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")

    if body_data and mime in {"text/plain", "text/html"}:
        raw = base64.urlsafe_b64decode(body_data.encode("utf-8"))
        return raw.decode("utf-8", errors="replace")

    text_plain: list[str] = []
    text_html: list[str] = []
    for part in payload.get("parts", []) or []:
        content = _decode_body(part)
        if not content:
            continue
        if part.get("mimeType") == "text/plain":
            text_plain.append(content)
        elif part.get("mimeType") == "text/html":
            text_html.append(content)
        else:
            text_plain.append(content)

    return "\n".join(text_plain) or "\n".join(text_html)


def get_or_create_processed_label(gmail) -> str:
    labels = gmail.users().labels().list(userId="me").execute().get("labels", [])
    for label in labels:
        if label.get("name") == PROCESSED_LABEL:
            return label["id"]

    created = gmail.users().labels().create(
        userId="me",
        body={
            "name": PROCESSED_LABEL,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show",
        },
    ).execute()
    return created["id"]


def list_unprocessed_messages(gmail, max_results: int = 10) -> list[str]:
    query = f'is:unread -label:"{PROCESSED_LABEL}"'
    resp = gmail.users().messages().list(
        userId="me", q=query, maxResults=max_results
    ).execute()
    return [m["id"] for m in resp.get("messages", [])]


def get_message(gmail, message_id: str) -> dict[str, str]:
    msg = gmail.users().messages().get(
        userId="me", id=message_id, format="full"
    ).execute()
    payload = msg.get("payload", {})
    headers = payload.get("headers", [])
    return {
        "id": message_id,
        "thread_id": msg.get("threadId", ""),
        "from": _header(headers, "From"),
        "to": _header(headers, "To"),
        "subject": _header(headers, "Subject"),
        "date": _header(headers, "Date"),
        "body": _decode_body(payload)[:30000],
        "snippet": msg.get("snippet", ""),
    }


def mark_processed(gmail, message_id: str, label_id: str) -> None:
    gmail.users().messages().modify(
        userId="me",
        id=message_id,
        body={"addLabelIds": [label_id], "removeLabelIds": ["UNREAD"]},
    ).execute()


def check_calendar_availability(calendar, start: str, end: str, timezone: str) -> dict[str, Any]:
    result = calendar.freebusy().query(
        body={
            "timeMin": start,
            "timeMax": end,
            "timeZone": timezone,
            "items": [{"id": "primary"}],
        }
    ).execute()
    busy = result.get("calendars", {}).get("primary", {}).get("busy", [])
    return {"available": len(busy) == 0, "busy": busy}


def create_calendar_event(
    calendar,
    title: str,
    start: str,
    end: str,
    timezone: str,
    description: str = "",
    location: str = "",
    attendees: list[str] | None = None,
    add_google_meet: bool = True,
    reminder_minutes: list[int] | None = None,
) -> dict[str, Any]:
    attendees = attendees or []
    reminder_minutes = reminder_minutes or [30, 10]

    availability = check_calendar_availability(calendar, start, end, timezone)
    if not availability["available"]:
        return {"status": "conflict", **availability}

    event: dict[str, Any] = {
        "summary": title,
        "description": description,
        "location": location,
        "start": {"dateTime": start, "timeZone": timezone},
        "end": {"dateTime": end, "timeZone": timezone},
        "attendees": [{"email": email} for email in attendees],
        "reminders": {
            "useDefault": False,
            "overrides": [
                {"method": "popup", "minutes": int(minutes)}
                for minutes in reminder_minutes
            ],
        },
    }

    conference_version = 0
    if add_google_meet:
        event["conferenceData"] = {
            "createRequest": {"requestId": str(uuid.uuid4())}
        }
        conference_version = 1

    created = calendar.events().insert(
        calendarId="primary",
        body=event,
        sendUpdates="all" if attendees else "none",
        conferenceDataVersion=conference_version,
    ).execute()

    return {
        "status": "created",
        "event_id": created.get("id"),
        "html_link": created.get("htmlLink"),
        "meet_link": created.get("hangoutLink"),
        "summary": created.get("summary"),
        "start": created.get("start"),
        "end": created.get("end"),
    }


def create_reminder(
    calendar,
    title: str,
    at: str,
    timezone: str,
    notes: str = "",
) -> dict[str, Any]:
    # A calendar reminder event lasting 10 minutes.
    from datetime import datetime, timedelta

    dt = datetime.fromisoformat(at)
    end = (dt + timedelta(minutes=10)).isoformat()

    event = {
        "summary": f"Reminder: {title}",
        "description": notes,
        "start": {"dateTime": at, "timeZone": timezone},
        "end": {"dateTime": end, "timeZone": timezone},
        "reminders": {
            "useDefault": False,
            "overrides": [{"method": "popup", "minutes": 0}],
        },
    }
    created = calendar.events().insert(
        calendarId="primary", body=event
    ).execute()
    return {
        "status": "created",
        "event_id": created.get("id"),
        "html_link": created.get("htmlLink"),
    }
