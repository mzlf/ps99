"""Client for biggamesapi.io: token-bucket limiter, TTL cache, single-flight, retries."""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from urllib.parse import urlencode

import aiohttp

from .util import jloads, now

log = logging.getLogger("ps99.api")


class ApiError(Exception):
    def __init__(self, status: int, msg: str = ""):
        super().__init__(f"{status}: {msg}")
        self.status = status
        self.msg = msg


class Api:
    CACHE_MAX = 96

    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg.api_base
        self._s: aiohttp.ClientSession | None = None
        self._cache: OrderedDict[str, tuple[float, object]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future] = {}
        self._cap = float(cfg.api_rpm)
        self._tokens = self._cap
        self._last = time.monotonic()
        self.fail_streak = 0
        self.last_ok = 0
        self.last_err = ""
        self.requests = 0

    # ---------- plumbing ----------
    def session(self) -> aiohttp.ClientSession:
        if self._s is None or self._s.closed:
            self._s = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=20, connect=8),
                headers={"User-Agent": "ps99-clan-bot/1.0 (+discord)", "Accept": "application/json"},
                connector=aiohttp.TCPConnector(limit=4, ttl_dns_cache=600),
            )
        return self._s

    async def close(self):
        if self._s and not self._s.closed:
            await self._s.close()

    async def _take(self):
        rpm = self.cfg.api_rpm
        while True:
            t = time.monotonic()
            self._tokens = min(self._cap, self._tokens + (t - self._last) * rpm / 60.0)
            self._last = t
            if self._tokens >= 1:
                self._tokens -= 1
                return
            await asyncio.sleep((1 - self._tokens) * 60.0 / rpm)

    async def _fetch(self, path: str, params):
        url = self.base + path
        last_exc: Exception | None = None
        for attempt in range(3):
            await self._take()
            self.requests += 1
            try:
                async with self.session().get(url, params=params) as r:
                    if r.status == 429:
                        wait = min(float(r.headers.get("Retry-After", "5") or 5), 60)
                        log.warning("429 from API, sleeping %.0fs", wait)
                        await asyncio.sleep(wait)
                        continue
                    raw = await r.read()
                    if r.status >= 500:
                        raise ApiError(r.status, "server error")
                    try:
                        js = jloads(raw)
                    except Exception:
                        raise ApiError(r.status, "bad json")
                    self.fail_streak = 0
                    self.last_ok = now()
                    if r.status == 200 and js.get("status") == "ok":
                        return js.get("data")
                    err = (js.get("error") or {}).get("message", "") if isinstance(js, dict) else ""
                    raise ApiError(r.status, err)
            except ApiError as e:
                if e.status < 500:
                    raise
                last_exc = e
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                last_exc = e
            await asyncio.sleep(1 + attempt * 2)
        self.fail_streak += 1
        self.last_err = str(last_exc)
        raise ApiError(503, f"upstream unavailable: {last_exc}")

    async def get(self, path: str, params: dict | None = None, ttl: float = 60, force: bool = False):
        key = path + ("?" + urlencode(sorted(params.items())) if params else "")
        t = time.monotonic()
        if not force:
            hit = self._cache.get(key)
            if hit and hit[0] > t:
                self._cache.move_to_end(key)
                return hit[1]
        fut = self._inflight.get(key)
        if fut is not None:
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        fut.add_done_callback(lambda f: f.cancelled() or f.exception())
        self._inflight[key] = fut
        try:
            data = await self._fetch(path, params)
            self._cache[key] = (time.monotonic() + ttl, data)
            self._cache.move_to_end(key)
            while len(self._cache) > self.CACHE_MAX:
                self._cache.popitem(last=False)
            fut.set_result(data)
            return data
        except BaseException as e:
            fut.set_exception(e if isinstance(e, Exception) else ApiError(499, "cancelled"))
            raise
        finally:
            self._inflight.pop(key, None)

    async def get_or_none(self, path, params=None, ttl=60, force=False):
        try:
            return await self.get(path, params, ttl, force)
        except ApiError as e:
            if e.status in (400, 404):
                return None
            raise

    # ---------- endpoints ----------
    async def active_battle(self, force=False):
        return await self.get_or_none("/api/activeClanBattle", ttl=120, force=force)

    async def battle(self, battle_id: str, force=False):
        return await self.get_or_none(f"/v1/clans/battles/{battle_id}", ttl=150, force=force)

    async def clan(self, name: str, force=False):
        return await self.get_or_none(f"/api/clan/{name}", ttl=90, force=force)

    async def clans(self, page=1, size=15, sort="Points", order="desc"):
        return await self.get("/api/clans", {"page": page, "pageSize": size, "sort": sort, "sortOrder": order}, ttl=120)

    async def boards(self, force=False):
        return await self.get("/v1/leaderboards", ttl=120, force=force)

    async def board(self, board_id: str, page=1, size=50, source: str | None = None, force=False):
        p = {"page": page, "pageSize": size}
        if source:
            p["source"] = source
        return await self.get_or_none(f"/v1/leaderboards/{board_id}", p, ttl=55, force=force)

    async def board_player(self, board_id: str, uid: int, source: str | None = None):
        return await self.get_or_none(f"/v1/leaderboards/{board_id}/players/{uid}",
                                      {"source": source} if source else None, ttl=55)

    async def releases(self, size=5):
        return await self.get("/v1/releases", {"pageSize": size}, ttl=120)

    async def release(self, version):
        return await self.get_or_none(f"/v1/releases/{version}", ttl=3600)

    async def leagues(self, page=1, size=15, sort="Points", search=None):
        p = {"page": page, "pageSize": size, "sort": sort}
        if search:
            p["search"] = search
        return await self.get("/v1/leagues", p, ttl=60)

    async def league(self, name: str):
        return await self.get_or_none(f"/v1/leagues/{name}", ttl=90)

    async def ping(self):
        return await self.get("/api/clansTotal", ttl=50)
