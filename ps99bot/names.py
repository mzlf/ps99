"""Resolve Roblox user IDs to names. Legacy /api/clan only returns IDs."""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from .util import jdumps, jloads

log = logging.getLogger("ps99.names")
ROBLOX_USERS = "https://users.roblox.com/v1/users"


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
            async with self._s.post(ROBLOX_USERS, data=jdumps({"userIds": batch, "excludeBannedUsers": False}),
                                    headers={"Content-Type": "application/json"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"roblox users api {r.status}")
                js = jloads(await r.read())
            rows = [(d["id"], d.get("displayName") or d.get("name"), d.get("name")) for d in js.get("data", [])]
            self.db.set_names(rows)
            seen = {r[0] for r in rows}
            for u in batch:  # banned/deleted: remember a placeholder so we stop asking
                if u not in seen:
                    self.db.set_names([(u, f"User{u}", None)])
        except Exception as e:  # noqa: BLE001
            log.warning("name lookup failed: %s", e)
            self.pending.update(batch)
            self._backoff_until = loop.time() + 120
            return 120
        return 5 if self.pending else 30

    async def close(self):
        if self._s and not self._s.closed:
            await self._s.close()
