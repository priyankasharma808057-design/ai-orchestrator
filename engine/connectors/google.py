"""Native Google connectors: Gmail, Google Calendar, Google Drive and Google Contacts.

Sign-in uses the person's OWN Google Cloud OAuth client (type "Desktop app"), stored in
the vault as GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET. Sutra has no client of its own,
so no Sutra server ever sees a token. The flow is the loopback + PKCE flow Google
documents for installed apps:

1. Sutra listens on http://127.0.0.1:<random port>/ for one request.
2. The default browser opens Google's consent page (S256 code challenge, random state).
3. Google redirects back with a code; Sutra swaps it for tokens and keeps only the
   refresh token, in the vault (Windows Credential Manager) as GOOGLE_REFRESH_<SERVICE>.

Each service asks only for its own scope, and read-only where that is enough. Tools that
send, create or change something are marked as writes, so the MCP manager puts them
behind the Aurora Send/Cancel pill before they run.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
import urllib.parse
from email.message import EmailMessage
from typing import Any, Awaitable, Callable

import httpx

log = logging.getLogger("engine.google")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
CAL = "https://www.googleapis.com/calendar/v3"
DRIVE = "https://www.googleapis.com/drive/v3"
PEOPLE = "https://people.googleapis.com/v1"

SERVICES: dict[str, dict[str, Any]] = {
    "gmail": {"label": "Gmail", "scopes": ["https://www.googleapis.com/auth/gmail.readonly",
                                           "https://www.googleapis.com/auth/gmail.send"]},
    "calendar": {"label": "Google Calendar", "scopes": ["https://www.googleapis.com/auth/calendar.events"]},
    "drive": {"label": "Google Drive", "scopes": ["https://www.googleapis.com/auth/drive.readonly"]},
    "contacts": {"label": "Google Contacts", "scopes": ["https://www.googleapis.com/auth/contacts.readonly"]},
}
CLIENT_ID, CLIENT_SECRET = "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"
MAX_TEXT = 12_000
PAGE = """<!doctype html><meta charset="utf-8"><title>Sutra</title>
<body style="background:#121316;color:#e8e6e3;font:16px system-ui;display:grid;place-items:center;height:90vh">
<div>{msg}</div></body>"""


class GoogleError(RuntimeError):
    pass


def refresh_name(service: str) -> str:
    return f"GOOGLE_REFRESH_{service.upper()}"


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _header(msg: dict[str, Any], name: str) -> str:
    for h in (msg.get("payload") or {}).get("headers") or []:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _decode(data: str) -> str:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", errors="replace")


def message_text(payload: dict[str, Any]) -> str:
    """The text/plain body of a Gmail message (falls back to text/html with tags removed)."""
    plain, html = [], []

    def walk(part: dict[str, Any]) -> None:
        mime = part.get("mimeType", "")
        data = (part.get("body") or {}).get("data")
        if data and mime == "text/plain":
            plain.append(_decode(data))
        elif data and mime == "text/html":
            html.append(_decode(data))
        for sub in part.get("parts") or []:
            walk(sub)
    walk(payload)
    if plain:
        return "\n".join(plain)
    import re
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", "\n".join(html))).strip()


def _tool(name: str, service: str, about: str, props: dict[str, Any], required: list[str], *, write: bool) -> dict:
    return {"name": name, "service": service, "description": about,
            "inputSchema": {"type": "object", "properties": props, "required": required},
            "annotations": {"readOnlyHint": not write, "destructiveHint": False, "openWorldHint": write}}


TOOLS = [
    _tool("gmail_search", "gmail", "Find emails with a Gmail search (e.g. 'is:unread newer_than:1d', 'from:ravi').",
          {"query": {"type": "string"}, "max": {"type": "integer"}}, ["query"], write=False),
    _tool("gmail_read", "gmail", "Read one email by id.", {"id": {"type": "string"}}, ["id"], write=False),
    _tool("gmail_send", "gmail", "Send an email from the person's Gmail.",
          {"to": {"type": "string"}, "subject": {"type": "string"}, "body": {"type": "string"}},
          ["to", "subject", "body"], write=True),
    _tool("calendar_events", "calendar", "List calendar events between two ISO times (default: today).",
          {"time_min": {"type": "string"}, "time_max": {"type": "string"}, "max": {"type": "integer"}}, [],
          write=False),
    _tool("calendar_create_event", "calendar", "Create a calendar event (ISO start and end).",
          {"summary": {"type": "string"}, "start": {"type": "string"}, "end": {"type": "string"},
           "attendees": {"type": "array", "items": {"type": "string"}}}, ["summary", "start", "end"], write=True),
    _tool("drive_search", "drive", "Find Google Drive files by name or text.",
          {"query": {"type": "string"}, "max": {"type": "integer"}}, ["query"], write=False),
    _tool("drive_read", "drive", "Read a Google Doc, Sheet (as CSV) or text file by id.",
          {"id": {"type": "string"}}, ["id"], write=False),
    _tool("contacts_list", "contacts", "List Google Contacts with phone numbers and emails.",
          {"max": {"type": "integer"}}, [], write=False),
]


class GoogleAccount:
    def __init__(self, vault, *, client_factory: Callable[[], httpx.AsyncClient] | None = None,
                 open_url: Callable[[str], Any] | None = None):
        self.vault = vault
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=30.0))
        self._open_url = open_url
        self._tokens: dict[str, tuple[str, float]] = {}
        self._pending: dict[str, asyncio.Task] = {}

    # --- state --------------------------------------------------------------------------
    def configured(self) -> bool:
        return bool(self.vault.get(CLIENT_ID))

    def connected(self, service: str) -> bool:
        return bool(self.vault.get(refresh_name(service)))

    def status(self) -> list[dict[str, Any]]:
        ok = self.configured()
        return [{"service": k, "label": v["label"], "connected": ok and self.connected(k),
                 "client_set": ok, "pending": k in self._pending and not self._pending[k].done(),
                 "tools": [t["name"] for t in TOOLS if t["service"] == k]} for k, v in SERVICES.items()]

    def tools(self) -> list[dict[str, Any]]:
        return [t for t in TOOLS if self.connected(t["service"])]

    # --- sign-in ------------------------------------------------------------------------
    def auth_url(self, service: str, redirect: str, state: str, challenge: str) -> str:
        q = {"client_id": self.vault.get(CLIENT_ID), "redirect_uri": redirect, "response_type": "code",
             "scope": " ".join(SERVICES[service]["scopes"]), "state": state, "code_challenge": challenge,
             "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent"}
        return f"{AUTH_URL}?{urllib.parse.urlencode(q)}"

    async def connect(self, service: str, *, timeout: float = 300.0) -> dict[str, Any]:
        """Runs the loopback sign-in. Returns when the browser comes back (or after `timeout`)."""
        if service not in SERVICES:
            raise GoogleError(f"Unknown Google service {service}")
        if not self.configured():
            raise GoogleError("Add your own OAuth client first: GOOGLE_CLIENT_ID (and GOOGLE_CLIENT_SECRET).")
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        got: asyncio.Future = asyncio.get_running_loop().create_future()

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
                while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                    pass
                target = line.split(" ")[1] if " " in line else "/"
                params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(target).query))
                if params.get("state") != state or ("code" not in params and "error" not in params):
                    body, status = PAGE.format(msg="This sign-in link is not for this window."), "400 Bad Request"
                elif "error" in params:
                    body, status = PAGE.format(msg="Google sign-in was cancelled. You can close this tab."), "200 OK"
                    if not got.done():
                        got.set_exception(GoogleError(f"Google sign-in was cancelled ({params['error']})"))
                else:
                    body, status = PAGE.format(msg="Signed in. You can close this tab and go back to Sutra."), "200 OK"
                    if not got.done():
                        got.set_result(params["code"])
                data = body.encode()
                writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                             f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
                await writer.drain()
            except (asyncio.TimeoutError, OSError, IndexError):
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        redirect = f"http://127.0.0.1:{port}/"
        url = self.auth_url(service, redirect, state, challenge)
        try:
            if self._open_url:
                self._open_url(url)
            code = await asyncio.wait_for(got, timeout)
        except asyncio.TimeoutError as exc:
            raise GoogleError("Google sign-in timed out. Try again.") from exc
        finally:
            server.close()
        form = {"code": code, "client_id": self.vault.get(CLIENT_ID), "redirect_uri": redirect,
                "grant_type": "authorization_code", "code_verifier": verifier}
        if self.vault.get(CLIENT_SECRET):
            form["client_secret"] = self.vault.get(CLIENT_SECRET)
        async with self._client_factory() as client:
            resp = await client.post(TOKEN_URL, data=form)
        if resp.status_code != 200:
            raise GoogleError(f"Google refused the sign-in (HTTP {resp.status_code})")
        body = resp.json()
        if not body.get("refresh_token"):
            raise GoogleError("Google sent no refresh token. Remove Sutra's access at myaccount.google.com and retry.")
        self.vault.set(refresh_name(service), body["refresh_token"])
        if body.get("access_token"):
            self._tokens[service] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)) - 60)
        return {"service": service, "connected": True}

    def start_connect(self, service: str) -> None:
        task = self._pending.get(service)
        if task and not task.done():
            return
        self._pending[service] = asyncio.create_task(self.connect(service))

    async def disconnect(self, service: str) -> None:
        token = self.vault.get(refresh_name(service))
        if token:
            try:
                async with self._client_factory() as client:
                    await client.post(REVOKE_URL, data={"token": token})
            except httpx.HTTPError:
                pass
            self.vault.delete(refresh_name(service))
        self._tokens.pop(service, None)

    async def token(self, service: str) -> str:
        cached = self._tokens.get(service)
        if cached and cached[1] > time.time():
            return cached[0]
        refresh = self.vault.get(refresh_name(service))
        if not refresh:
            raise GoogleError(f"{SERVICES[service]['label']} is not connected. Connect it in Settings > Connectors & MCP.")
        form = {"client_id": self.vault.get(CLIENT_ID), "refresh_token": refresh, "grant_type": "refresh_token"}
        if self.vault.get(CLIENT_SECRET):
            form["client_secret"] = self.vault.get(CLIENT_SECRET)
        async with self._client_factory() as client:
            resp = await client.post(TOKEN_URL, data=form)
        if resp.status_code != 200:
            raise GoogleError(f"{SERVICES[service]['label']} needs signing in again (HTTP {resp.status_code}).")
        body = resp.json()
        self._tokens[service] = (body["access_token"], time.time() + int(body.get("expires_in", 3600)) - 60)
        return body["access_token"]

    async def _api(self, service: str, method: str, url: str, **kw: Any) -> httpx.Response:
        headers = {"Authorization": f"Bearer {await self.token(service)}"}
        async with self._client_factory() as client:
            resp = await client.request(method, url, headers=headers, **kw)
        if resp.status_code == 401:
            self._tokens.pop(service, None)
        if resp.status_code >= 400:
            raise GoogleError(f"{SERVICES[service]['label']} returned HTTP {resp.status_code}")
        return resp

    # --- tools --------------------------------------------------------------------------
    async def call(self, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        handler: Callable[[dict[str, Any]], Awaitable[Any]] | None = getattr(self, f"_t_{tool}", None)
        meta = next((t for t in TOOLS if t["name"] == tool), None)
        if handler is None or meta is None:
            raise GoogleError(f"No Google tool named {tool}")
        return await handler(args or {})

    async def _t_gmail_search(self, a: dict[str, Any]) -> dict[str, Any]:
        n = max(1, min(int(a.get("max") or 10), 25))
        resp = await self._api("gmail", "GET", f"{GMAIL}/messages", params={"q": a.get("query", ""), "maxResults": n})
        items = []
        for m in (resp.json().get("messages") or [])[:n]:
            meta = (await self._api("gmail", "GET", f"{GMAIL}/messages/{m['id']}",
                                    params={"format": "metadata",
                                            "metadataHeaders": ["From", "Subject", "Date"]})).json()
            items.append({"id": m["id"], "from": _header(meta, "From"), "subject": _header(meta, "Subject"),
                          "date": _header(meta, "Date"), "snippet": meta.get("snippet", ""),
                          "unread": "UNREAD" in (meta.get("labelIds") or [])})
        return {"messages": items}

    async def _t_gmail_read(self, a: dict[str, Any]) -> dict[str, Any]:
        msg = (await self._api("gmail", "GET", f"{GMAIL}/messages/{a['id']}", params={"format": "full"})).json()
        return {"id": msg.get("id"), "from": _header(msg, "From"), "to": _header(msg, "To"),
                "subject": _header(msg, "Subject"), "date": _header(msg, "Date"),
                "text": message_text(msg.get("payload") or {})[:MAX_TEXT]}

    async def _t_gmail_send(self, a: dict[str, Any]) -> dict[str, Any]:
        mail = EmailMessage()
        mail["To"], mail["Subject"] = str(a["to"]), str(a["subject"])
        mail.set_content(str(a["body"]))
        raw = base64.urlsafe_b64encode(mail.as_bytes()).decode()
        sent = (await self._api("gmail", "POST", f"{GMAIL}/messages/send", json={"raw": raw})).json()
        return {"sent": True, "id": sent.get("id")}

    async def _t_calendar_events(self, a: dict[str, Any]) -> dict[str, Any]:
        from datetime import datetime, timedelta
        now = datetime.now().astimezone()
        start = a.get("time_min") or now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        end = a.get("time_max") or (now.replace(hour=0, minute=0, second=0, microsecond=0)
                                    + timedelta(days=1)).isoformat()
        resp = await self._api("calendar", "GET", f"{CAL}/calendars/primary/events",
                               params={"timeMin": start, "timeMax": end, "singleEvents": "true",
                                       "orderBy": "startTime", "maxResults": max(1, min(int(a.get("max") or 20), 50))})
        return {"events": [{"id": e.get("id"), "summary": e.get("summary", "(no title)"),
                            "start": (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date"),
                            "end": (e.get("end") or {}).get("dateTime") or (e.get("end") or {}).get("date"),
                            "location": e.get("location", "")} for e in resp.json().get("items", [])]}

    async def _t_calendar_create_event(self, a: dict[str, Any]) -> dict[str, Any]:
        body = {"summary": a["summary"], "start": {"dateTime": a["start"]}, "end": {"dateTime": a["end"]}}
        if a.get("attendees"):
            body["attendees"] = [{"email": e} for e in a["attendees"]][:20]
        made = (await self._api("calendar", "POST", f"{CAL}/calendars/primary/events", json=body)).json()
        return {"created": True, "id": made.get("id"), "link": made.get("htmlLink")}

    async def _t_drive_search(self, a: dict[str, Any]) -> dict[str, Any]:
        q = str(a.get("query", "")).replace("\\", "\\\\").replace("'", "\\'")
        resp = await self._api("drive", "GET", f"{DRIVE}/files", params={
            "q": f"(name contains '{q}' or fullText contains '{q}') and trashed = false",
            "pageSize": max(1, min(int(a.get("max") or 10), 25)),
            "fields": "files(id,name,mimeType,modifiedTime,webViewLink)"})
        return {"files": resp.json().get("files", [])}

    async def _t_drive_read(self, a: dict[str, Any]) -> dict[str, Any]:
        meta = (await self._api("drive", "GET", f"{DRIVE}/files/{a['id']}",
                                params={"fields": "id,name,mimeType"})).json()
        mime = meta.get("mimeType", "")
        if mime == "application/vnd.google-apps.spreadsheet":
            resp = await self._api("drive", "GET", f"{DRIVE}/files/{a['id']}/export", params={"mimeType": "text/csv"})
        elif mime.startswith("application/vnd.google-apps."):
            resp = await self._api("drive", "GET", f"{DRIVE}/files/{a['id']}/export", params={"mimeType": "text/plain"})
        elif mime.startswith("text/") or mime in ("application/json",):
            resp = await self._api("drive", "GET", f"{DRIVE}/files/{a['id']}", params={"alt": "media"})
        else:
            return {"name": meta.get("name"), "text": "", "note": f"{mime} files can't be read as text here"}
        return {"name": meta.get("name"), "text": resp.text[:MAX_TEXT]}

    async def _t_contacts_list(self, a: dict[str, Any]) -> dict[str, Any]:
        people, token = [], None
        limit = max(1, min(int(a.get("max") or 1000), 2000))
        while len(people) < limit:
            params = {"personFields": "names,phoneNumbers,emailAddresses", "pageSize": 500}
            if token:
                params["pageToken"] = token
            body = (await self._api("contacts", "GET", f"{PEOPLE}/people/me/connections", params=params)).json()
            for p in body.get("connections", []):
                name = ((p.get("names") or [{}])[0]).get("displayName", "")
                phone = ((p.get("phoneNumbers") or [{}])[0]).get("value", "")
                email = ((p.get("emailAddresses") or [{}])[0]).get("value", "")
                if name and (phone or email):
                    people.append({"name": name, "phone": phone, "email": email})
            token = body.get("nextPageToken")
            if not token:
                break
        return {"contacts": people[:limit]}
