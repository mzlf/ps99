"""Failover + data sync between nodes (e.g. laptop <-> free/cheap VPS).

* Every node polls its peers' /health. A node is ACTIVE (runs the collector and sends
  notifications) iff no peer with a *better* priority has been healthy recently.
* Every node can ALWAYS answer slash commands (reads its own DB + the live API); only the
  collector/notifier is gated by `active`. The Cloudflare Worker routes commands to the
  best healthy node.
* Nodes pull each other's append-only history since a watermark (idempotent INSERT OR
  IGNORE / newest-wins upserts), so after an outage the laptop back-fills what the
  fallback collected, and the fallback always has fresh history to take over with.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time

import aiohttp

from .db import SYNC
from .util import jdumps, jloads, now

log = logging.getLogger("ps99.cluster")
OVERLAP = 900  # seconds of overlap when pulling, to tolerate clock skew


def sign(secret: str, ts: int, body: bytes | str = b"") -> str:
    if isinstance(body, str):
        body = body.encode()
    return hmac.new(secret.encode(), str(ts).encode() + b"." + body, hashlib.sha256).hexdigest()


def verify(secret: str, ts: str | None, sig: str | None, body: bytes | str = b"", skew: int = 300) -> bool:
    if not secret or not ts or not sig:
        return False
    try:
        if abs(now() - int(ts)) > skew:
            return False
    except ValueError:
        return False
    return hmac.compare_digest(sign(secret, int(ts), body), sig)


class Cluster:
    def __init__(self, cfg, db, on_change=None):
        self.cfg = cfg
        self.db = db
        self.on_change = on_change            # async callback(active: bool)
        self.peers: dict[str, dict] = {u: {"ok": 0, "prio": None, "name": "", "fails": 0} for u in cfg.peers}
        self._checked = not cfg.peers
        self._was_active: bool | None = None
        self._s: aiohttp.ClientSession | None = None
        self.last_sync = 0
        self.synced_rows = 0

    # ---------- state ----------
    @property
    def active(self) -> bool:
        if not self.peers:
            return True
        if not self._checked and self.cfg.node_priority > 0:
            return False  # standby waits for its first look at the peers
        t = now()
        mine = (self.cfg.node_priority, self.cfg.node_name)
        for p in self.peers.values():
            if p["prio"] is None:
                continue
            if (p["prio"], p["name"]) < mine and t - p["ok"] <= self.cfg.failover_after:
                return False
        return True

    def role(self) -> str:
        return "active" if self.active else "standby"

    def healthy_peers(self):
        t = now()
        return [u for u, p in self.peers.items() if t - p["ok"] <= self.cfg.failover_after]

    def health(self) -> dict:
        return {"ok": True, "node": self.cfg.node_name, "prio": self.cfg.node_priority,
                "active": self.active, "ts": now()}

    # ---------- loops ----------
    def session(self) -> aiohttp.ClientSession:
        if self._s is None or self._s.closed:
            self._s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30, connect=5))
        return self._s

    async def check_once(self):
        async def one(url, p):
            try:
                async with self.session().get(url + "/health", timeout=aiohttp.ClientTimeout(total=5)) as r:
                    js = jloads(await r.read())
                    if r.status == 200 and js.get("ok"):
                        p.update(ok=now(), prio=int(js.get("prio", 0)), name=str(js.get("node", "")), fails=0)
                        return
            except Exception:  # noqa: BLE001
                pass
            p["fails"] += 1

        await asyncio.gather(*(one(u, p) for u, p in self.peers.items()))
        self._checked = True
        a = self.active
        if a != self._was_active:
            log.info("node %s is now %s", self.cfg.node_name, "ACTIVE" if a else "STANDBY")
            was = self._was_active
            self._was_active = a
            if self.on_change and was is not None:
                try:
                    await self.on_change(a)
                except Exception:  # noqa: BLE001
                    log.exception("on_change failed")

    async def run(self):
        if not self.peers:
            return
        next_sync = 0.0
        while True:
            try:
                await self.check_once()
                if time.monotonic() >= next_sync and self.healthy_peers():
                    await self.sync_all()
                    next_sync = time.monotonic() + self.cfg.sync_every
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("cluster loop")
            await asyncio.sleep(20)

    # ---------- sync ----------
    async def sync_all(self):
        for url in self.healthy_peers():
            try:
                n = await self.pull(url)
                if n:
                    log.info("synced %d rows from %s", n, url)
            except Exception as e:  # noqa: BLE001
                log.warning("sync from %s failed: %s", url, e)

    async def pull(self, url: str) -> int:
        if not self.cfg.shared_secret:
            return 0
        wm_key = "sync_wm:" + url
        since = int(self.db.kget(wm_key, 0) or 0)
        start = now()
        ts = now()
        q = f"since={max(0, since - OVERLAP) if since else 0}"
        headers = {"X-Ts": str(ts), "X-Sig": sign(self.cfg.shared_secret, ts, q)}
        total = 0
        async with self.session().get(f"{url}/internal/export?{q}", headers=headers,
                                      timeout=aiohttp.ClientTimeout(total=300, connect=5)) as r:
            if r.status != 200:
                raise RuntimeError(f"export {r.status}")
            buf: dict[str, list] = {}
            async for line in r.content:
                line = line.strip()
                if not line:
                    continue
                table, rows = jloads(line)
                buf.setdefault(table, []).extend(rows)
                if len(buf[table]) >= 2000:
                    total += self.db.import_rows(table, buf.pop(table))
            for table, rows in buf.items():
                total += self.db.import_rows(table, rows)
        self.db.kset(wm_key, start)
        self.last_sync = now()
        self.synced_rows += total
        return total

    def export_stream_lines(self, since: int):
        """Generator of NDJSON lines (bytes) for the /internal/export endpoint."""
        rdb = self.db.reader()
        try:
            for spec in SYNC:
                for rows in rdb.export_rows(spec[0], since):
                    yield (jdumps([spec[0], rows]) + "\n").encode()
        finally:
            rdb.c.close()

    async def close(self):
        if self._s and not self._s.closed:
            await self._s.close()
