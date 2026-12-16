"""Aurora HUD, Voice Reply Mode, assets, memories, contacts, Google, MCP import and the background lane."""
from __future__ import annotations

import asyncio
import base64
import binascii
import secrets
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core.asset_manager import AssetError
from core.contacts import ContactError
from core.voice_input import WakeError
from connectors.custom_builder import BuilderError, webhook_connector
from connectors.google import CLIENT_ID, CLIENT_SECRET, SERVICES, GoogleError
from connectors.mcp_client import McpError
from tools.app_resolver import Resolution

if TYPE_CHECKING:
    from main import Engine

MAX_OPEN_TOKENS = 50


class RouteIn(BaseModel):
    text: str = Field(default="", max_length=4000)
    session: str | None = Field(default=None, max_length=32)
    via_voice: bool = False


class EventIn(BaseModel):
    session: str = Field(min_length=1, max_length=32)
    kind: Literal["silence", "pill_done", "send", "cancel", "pick"]
    value: str = Field(default="", max_length=200)


class OpenIn(BaseModel):
    id: str = Field(min_length=8, max_length=64)


class SessionIn(BaseModel):
    session: str = Field(min_length=1, max_length=32)


class SpeakIn(BaseModel):
    text: str = Field(min_length=1, max_length=1200)
    outcome: Literal["success", "blocked", "info"] = "info"


class AssetsIn(BaseModel):
    ids: list[str] | None = Field(default=None, max_length=20)


class WakeModelIn(BaseModel):
    model: str = Field(min_length=100, max_length=42_000_000)    # base64 .onnx, up to 30 MB


class MemoryTextIn(BaseModel):
    text: str = Field(default="", max_length=20_000)


class MemoryIn(BaseModel):
    rule_text: str = Field(min_length=1, max_length=500)
    category: str = Field(default="", max_length=40)


class MemoryPatch(BaseModel):
    rule_text: str | None = Field(default=None, min_length=1, max_length=500)
    category: str | None = Field(default=None, max_length=40)
    enabled: bool | None = None


class ContactIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    phone: str = Field(default="", max_length=40)
    email: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=300)


class VcfIn(BaseModel):
    text: str = Field(min_length=1, max_length=2_000_000)


class GoogleClientIn(BaseModel):
    client_id: str = Field(min_length=10, max_length=300)
    client_secret: str = Field(default="", max_length=300)


class McpImportIn(BaseModel):
    text: str = Field(min_length=2, max_length=200_000)


class WebhookIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    url: str = Field(min_length=8, max_length=2000)
    label: str | None = Field(default=None, max_length=60)
    method: Literal["POST", "PUT", "PATCH", "GET"] = "POST"
    secret: str | None = Field(default=None, max_length=64)
    secret_header: str | None = Field(default=None, max_length=60)


class ChipIn(BaseModel):
    chip: str = Field(min_length=1, max_length=60)
    hinglish: bool = False


def register(api: APIRouter, engine: "Engine") -> None:
    opens: dict[str, Resolution] = {}
    replies: set[asyncio.Task] = set()

    def issue_opens(payload: dict[str, Any]) -> dict[str, Any]:
        """The HUD never sends a path back: each open action gets a one-use id the engine launches."""
        for action in payload.get("actions") or []:
            if action.get("do") == "open":
                token = secrets.token_urlsafe(12)
                opens[token] = Resolution("app", action.get("label", ""), action.get("target", ""),
                                          action.get("launch", "url"))
                while len(opens) > MAX_OPEN_TOKENS:
                    opens.pop(next(iter(opens)))
                action["id"] = token
                action.pop("target", None)
        return payload

    def finished(payload: dict[str, Any]) -> dict[str, Any]:
        """Results that come straight back (not through the lane or a Tier 2 run) get their voice reply here."""
        result = payload.get("result") or {}
        if payload.get("state") in ("success", "blocked") and result.get("spoken_brief") and not result.get("job"):
            outcome = "success" if payload["state"] == "success" else "blocked"
            task = asyncio.create_task(engine.speak_result(payload.get("session"), result, outcome))
            replies.add(task)
            task.add_done_callback(replies.discard)
        return issue_opens(payload)

    def track(payload: dict[str, Any], via_voice: bool) -> dict[str, Any]:
        if via_voice:
            engine.mark_voice(payload.get("session"))
            engine.mark_voice((payload.get("result") or {}).get("job"))
        return finished(payload)

    # --- Aurora HUD -------------------------------------------------------------------
    @api.post("/aurora/route")
    async def aurora_route(body: RouteIn) -> dict:
        return track(await engine.router.route(body.text, session=body.session), body.via_voice)

    @api.post("/aurora/event")
    async def aurora_event(body: EventIn) -> dict:
        return finished(await engine.router.event(body.session, body.kind, body.value))

    @api.post("/aurora/cancel")
    def aurora_cancel(body: SessionIn) -> dict:
        engine.voice_out.cancel()
        return engine.router.cancel(body.session)

    @api.post("/aurora/open")
    async def aurora_open(body: OpenIn) -> dict:
        res = opens.pop(body.id, None)
        if res is None:
            raise HTTPException(404, "That open request has expired")
        try:
            await asyncio.to_thread(engine.apps.open, res)
        except OSError as exc:
            raise HTTPException(500, f"Couldn't open {res.label}: {exc}") from exc
        return {"opened": res.label}

    @api.post("/aurora/revert/{report_id}")
    async def aurora_revert(report_id: str) -> dict:
        try:
            return await engine.router.revert(report_id)
        except KeyError as exc:
            raise HTTPException(404, "That change can no longer be reverted from here. Use History.") from exc
        except Exception as exc:  # noqa: BLE001 - git errors reach the person as a message
            raise HTTPException(500, f"Revert failed: {exc}") from exc

    @api.get("/aurora/apps")
    def aurora_apps() -> dict:
        return engine.apps.status()

    @api.post("/aurora/apps/rebuild")
    async def aurora_apps_rebuild() -> dict:
        return await asyncio.to_thread(engine.apps.rebuild)

    @api.get("/governor")
    def governor_status() -> dict:
        return engine.governor.status()

    # --- background lane ----------------------------------------------------------------
    @api.get("/lane/jobs")
    def lane_jobs() -> list[dict]:
        return sorted(engine.lane.jobs.values(), key=lambda j: -j["started"])

    @api.post("/lane/chip")
    def lane_chip(body: ChipIn) -> dict:
        try:
            return engine.lane.chip(body.chip, hinglish=body.hinglish)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.post("/lane/jobs/{job_id}/cancel")
    def lane_cancel(job_id: str) -> dict:
        return {"cancelled": engine.lane.cancel(job_id)}

    # --- Voice Reply Mode ---------------------------------------------------------------
    @api.get("/voice/output")
    def voice_output_status() -> dict:
        return engine.voice_out.status()

    @api.post("/voice/speak")
    async def voice_speak(body: SpeakIn) -> dict:
        """A test line from Settings: spoken whatever the mode, except Chimes Only."""
        reply = await engine.voice_out.speak(body.text, via_voice=True, outcome=body.outcome)
        return reply.to_dict()

    @api.post("/voice/stop")
    def voice_stop() -> dict:
        return {"stopped": engine.voice_out.cancel()}

    # --- assets -------------------------------------------------------------------------
    @api.get("/assets")
    def assets_plan() -> dict:
        out = engine.assets.plan()
        out["installing"] = engine.assets_running()
        return out

    @api.post("/assets/install")
    def assets_install(body: AssetsIn | None = None) -> dict:
        if engine.assets_running():
            raise HTTPException(409, "Downloads are already running")
        known = {a.id for a in engine.assets.catalog()}
        ids = body.ids if body and body.ids else None
        if ids and set(ids) - known:
            raise HTTPException(400, f"Unknown asset(s): {', '.join(sorted(set(ids) - known))}")
        engine.start_assets(ids)
        return {"started": ids or engine.assets.plan()["recommended"]}

    @api.post("/assets/cancel")
    def assets_cancel() -> dict:
        if not engine.assets_running():
            return {"cancelled": False}
        engine.assets.cancel.set()
        return {"cancelled": True}

    @api.delete("/assets/{asset_id}")
    def assets_remove(asset_id: str) -> dict:
        try:
            return engine.assets.remove_voice(asset_id)
        except AssetError as exc:
            raise HTTPException(400, str(exc)) from exc

    # --- wake word ----------------------------------------------------------------------
    @api.get("/wake")
    def wake_status() -> dict:
        return engine.wake.status().to_dict()

    @api.post("/wake/model")
    def wake_install(body: WakeModelIn) -> dict:
        """Installs a hey_sutra.onnx the user picked; it is checked before it replaces the old one."""
        try:
            data = base64.b64decode(body.model, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(400, "The model was not sent as base64") from exc
        try:
            return engine.wake.install_custom(data).to_dict()
        except WakeError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.delete("/wake/model")
    def wake_remove() -> dict:
        return engine.wake.remove_custom().to_dict()

    # --- Settings > Memory --------------------------------------------------------------
    @api.get("/memories")
    def memories_list() -> dict:
        return {"text": engine.memories.text(), "memories": engine.memories.all()}

    @api.post("/memories/text")
    async def memories_text(body: MemoryTextIn) -> dict:
        return await engine.memories.save_text(body.text)

    @api.post("/memories")
    def memories_add(body: MemoryIn) -> dict:
        return engine.memories.add(body.rule_text, body.category)

    @api.patch("/memories/{mid}")
    def memories_update(mid: str, body: MemoryPatch) -> dict:
        row = engine.memories.update(mid, rule_text=body.rule_text, category=body.category, enabled=body.enabled)
        if row is None:
            raise HTTPException(404, "No such memory")
        return row

    @api.delete("/memories/{mid}")
    def memories_delete(mid: str) -> dict:
        if not engine.memories.delete(mid):
            raise HTTPException(404, "No such memory")
        return {"deleted": mid}

    # --- contacts (for "message Ravi ...") ----------------------------------------------
    @api.get("/contacts")
    def contacts_list() -> list[dict]:
        return [engine.contacts.public(c) for c in engine.contacts.all()]

    @api.post("/contacts")
    def contacts_add(body: ContactIn) -> dict:
        try:
            return engine.contacts.add(body.name, phone=body.phone, email=body.email, note=body.note)
        except ContactError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.post("/contacts/import")
    def contacts_import(body: VcfIn) -> dict:
        return {"imported": engine.contacts.import_vcf(body.text)}

    @api.delete("/contacts/{cid}")
    def contacts_delete(cid: str) -> dict:
        if not engine.contacts.delete(cid):
            raise HTTPException(404, "No such contact")
        return {"deleted": cid}

    # --- Google (Gmail, Calendar, Drive, Contacts) ---------------------------------------
    @api.get("/google")
    def google_status() -> dict:
        return {"configured": engine.google.configured(), "services": engine.google.status()}

    @api.put("/google/client")
    def google_client(body: GoogleClientIn) -> dict:
        engine.vault.set(CLIENT_ID, body.client_id.strip())
        if body.client_secret.strip():
            engine.vault.set(CLIENT_SECRET, body.client_secret.strip())
        return {"configured": True}

    @api.post("/google/{service}/connect")
    def google_connect(service: str) -> dict:
        if service not in SERVICES:
            raise HTTPException(404, "Unknown Google service")
        if not engine.google.configured():
            raise HTTPException(400, "Add your Google OAuth client ID first")
        engine.google.start_connect(service)
        return {"started": service}

    @api.post("/google/{service}/disconnect")
    async def google_disconnect(service: str) -> dict:
        if service not in SERVICES:
            raise HTTPException(404, "Unknown Google service")
        try:
            await engine.google.disconnect(service)
        except GoogleError as exc:
            raise HTTPException(502, str(exc)) from exc
        return {"disconnected": service}

    # --- MCP: import, discover, cached tools ---------------------------------------------
    @api.post("/mcp/import")
    def mcp_import(body: McpImportIn) -> dict:
        try:
            saved = engine.mcp.import_json(body.text)
        except McpError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"imported": [c.public() for c in saved]}

    @api.post("/mcp/servers/{name}/discover")
    async def mcp_discover(name: str) -> dict:
        try:
            return {"tools": await engine.mcp.discover(name)}
        except McpError as exc:
            raise HTTPException(400, str(exc)) from exc

    @api.get("/mcp/cached")
    def mcp_cached(server: str | None = None) -> list[dict]:
        return engine.mcp.cached(server)

    @api.get("/mcp/select")
    def mcp_select(q: str, k: int = 5) -> list[dict]:
        return engine.mcp.select(q[:500], max(1, min(k, 5)))

    # --- custom HTTP webhooks -------------------------------------------------------------
    @api.post("/connectors/webhook")
    def connectors_webhook(body: WebhookIn) -> dict:
        try:
            cfg = webhook_connector(body.name, body.url, label=body.label, method=body.method,
                                    secret=body.secret, secret_header=body.secret_header)
            return engine.connectors.save(cfg)
        except BuilderError as exc:
            raise HTTPException(400, str(exc)) from exc
