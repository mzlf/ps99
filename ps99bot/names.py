"""Resolve Roblox user IDs to names. Legacy /api/clan only returns IDs."""
from __future__ import annotations

import asyncio
import logging
import os

import aiohttp

from .util import jdumps, jloads

log = logging.getLogger("ps99.names")
# Tried in order; the first one that answers 200 wins. Override with ROBLOX_USERS_URLS (comma-separated).
ROBLOX_ENDPOINTS = [u.strip() for u in os.environ.get(
    "ROBLOX_USERS_URLS",
    "https://users.roblox.com/v1/users,https://users.roproxy.com/v1/users").split(",") if u.strip()]


class Names:
    def __init__(self, cfg, db):
        self.cfg = cfg
        self.db = db
        self.pending: set[int] = set()
        self._s: aiohttp.ClientSession | None = None
        self._backoff_until = 0.0

    def want(self, uids):
        if not self.cfg.roblox_names:
            return
        uids = [int(u) for u in uids]
        known = self.db.names(uids)
        for u in uids:
            if u not in known and len(self.pending) < 5000:
                self.pending.add(u)

    async def _fetch(self, batch):
        """Try each endpoint in order; return the JSON of the first one that answers 200."""
        last = None
        for url in ROBLOX_ENDPOINTS:
            try:
                async with self._s.post(url, data=jdumps({"userIds": batch, "excludeBannedUsers": False}),
                                        headers={"Content-Type": "application/json"}) as r:
                    if r.status == 200:
                        return jloads(await r.read())
                    last = RuntimeError(f"{url} -> {r.status}")
            except Exception as e:  # noqa: BLE001
                last = e
        raise last or RuntimeError("no endpoints configured")

    async def tick(self) -> int:
        """Resolve up to 100 pending ids. Returns seconds until next useful run."""
        loop = asyncio.get_running_loop()
        if not self.pending:
            return 30
        if loop.time() < self._backoff_until:
            return 30
        batch = [self.pending.pop() for _ in range(min(100, len(self.pending)))]
        try:
            if self._s is None or self._s.closed:
                self._s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
            js = await self._fetch(batch)
            rows = [(d["id"], d.get("displayName") or d.get("name"), d.get("name")) for d in js.get("data", [])]
            self.db.set_names(rows)
            seen = {r[0] for r in rows}
            for u in batch:  # banned/deleted: remember a placeholder so we stop asking
                if u not in seen:
                    self.db.set_names([(u, f"User{u}", None)])
        except Exception as e:  # noqa: BLE001
            log.warning("name lookup failed on all endpoints: %s", e)
            self.pending.update(batch)
            self._backoff_until = loop.time() + 120
            return 120
        return 1 if self.pending else 30

    async def close(self):
        if self._s and not self._s.closed:
            await self._s.close()
