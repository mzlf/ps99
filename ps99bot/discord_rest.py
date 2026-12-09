"""Minimal Discord REST client (no gateway => tiny memory footprint)."""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from .util import jdumps, jloads

log = logging.getLogger("ps99.rest")
BASE = "https://discord.com/api/v10"


class RestError(Exception):
    def __init__(self, status: int, body: str = ""):
        super().__init__(f"discord {status}: {body}")
        self.status = status
        self.body = body


class Rest:
    def __init__(self, cfg):
        self.cfg = cfg
        self._s: aiohttp.ClientSession | None = None

    def session(self) -> aiohttp.ClientSession:
        if self._s is None or self._s.closed:
            self._s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30),
                                            headers={"User-Agent": "DiscordBot (ps99-clan-bot, 1.0)"})
        return self._s

    async def close(self):
        if self._s and not self._s.closed:
            await self._s.close()

    @staticmethod
    def _form(payload: dict, file):
        if file:
            payload = dict(payload)
            payload["attachments"] = [{"id": 0, "filename": file[0]}]
        fd = aiohttp.FormData()
        fd.add_field("payload_json", jdumps(payload), content_type="application/json")
        if file:
            fd.add_field("files[0]", file[1], filename=file[0], content_type="image/png")
        return fd

    async def call(self, method: str, url: str, payload: dict | None = None, file=None, auth=True, retries=3):
        headers = {"Authorization": f"Bot {self.cfg.bot_token}"} if auth else {}
        for attempt in range(retries):
            kw = {}
            if file:
                kw["data"] = self._form(payload or {}, file)
            elif payload is not None:
                kw["data"] = jdumps(payload)
                headers["Content-Type"] = "application/json"
            async with self.session().request(method, url, headers=headers, proxy=self.cfg.proxy or None, **kw) as r:
                body = await r.read()
                if r.status == 429:
                    try:
                        wait = float(jloads(body).get("retry_after", 1))
                    except Exception:  # noqa: BLE001
                        wait = 1.0
                    await asyncio.sleep(min(wait, 30))
                    continue
                if r.status >= 500:
                    await asyncio.sleep(1 + attempt)
                    continue
                if r.status >= 400:
                    raise RestError(r.status, body[:300].decode("utf-8", "replace"))
                return jloads(body) if body else None
        raise RestError(599, "retries exhausted")

    async def post_message(self, channel_id: str, payload: dict, file=None):
        return await self.call("POST", f"{BASE}/channels/{channel_id}/messages", payload, file)

    async def post_webhook(self, url: str, payload: dict, file=None):
        return await self.call("POST", url, payload, file, auth=False)

    async def edit_original(self, token: str, payload: dict, file=None):
        return await self.call("PATCH", f"{BASE}/webhooks/{self.cfg.app_id}/{token}/messages/@original",
                               payload, file, auth=False)

    async def callback(self, iid: str, token: str, resp: dict):
        return await self.call("POST", f"{BASE}/interactions/{iid}/{token}/callback", resp, auth=False)

    async def followup(self, token: str, payload: dict, file=None):
        return await self.call("POST", f"{BASE}/webhooks/{self.cfg.app_id}/{token}", payload, file, auth=False)

    async def register_commands(self, defs: list[dict]):
        return await self.call("PUT", f"{BASE}/applications/{self.cfg.app_id}/commands", defs)
