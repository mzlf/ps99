"""Outbound-only Discord gateway client: receives INTERACTION_CREATE, answers via REST callback.
No public URL, tunnel or open port needed. Connects only while this node is ACTIVE (avoids duplicate
replies when two nodes share one token). Intents = 0, so Discord sends nothing but interactions."""
from __future__ import annotations

import asyncio
import logging
import random

import aiohttp

from .util import jdumps, jloads

log = logging.getLogger("ps99.gateway")
URL = "wss://gateway.discord.gg/?v=10&encoding=json"


class Gateway:
    def __init__(self, app):
        self.app = app
        self.seq = None
        self.session_id = None
        self.resume_url = None
        self.connected = False

    async def run(self):
        s = aiohttp.ClientSession()
        fails = 0
        try:
            while True:
                if not self.app.cluster.active:
                    await asyncio.sleep(5)
                    continue
                try:
                    await self._conn(s)
                    fails = 0
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    fails += 1
                    log.warning("gateway error: %s", e)
                self.connected = False
                await asyncio.sleep(min(60, 2 ** min(fails, 6)))
        finally:
            await s.close()

    async def _conn(self, s: aiohttp.ClientSession):
        cfg = self.app.cfg
        url = (self.resume_url + "/?v=10&encoding=json") if (self.session_id and self.resume_url) else URL
        async with s.ws_connect(url, proxy=cfg.proxy or None, max_msg_size=0, heartbeat=None) as ws:
            hello = await ws.receive_json(loads=jloads, timeout=20)
            interval = hello["d"]["heartbeat_interval"] / 1000
            acked = True

            async def beat():
                nonlocal acked
                await asyncio.sleep(interval * random.random())
                while True:
                    if not acked:          # missed ack => zombie connection, force reconnect
                        await ws.close(code=4000)
                        return
                    acked = False
                    await ws.send_str(jdumps({"op": 1, "d": self.seq}))
                    await asyncio.sleep(interval)

            hb = asyncio.create_task(beat())
            try:
                if self.session_id:
                    await ws.send_str(jdumps({"op": 6, "d": {"token": cfg.bot_token, "session_id": self.session_id, "seq": self.seq}}))
                else:
                    await ws.send_str(jdumps({"op": 2, "d": {"token": cfg.bot_token, "intents": 0,
                                                             "properties": {"os": "linux", "browser": "ps99", "device": "ps99"}}}))
                while True:
                    if not self.app.cluster.active:
                        log.info("node went standby, leaving gateway")
                        return
                    try:
                        msg = await ws.receive(timeout=5)
                    except asyncio.TimeoutError:
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            code = ws.close_code
                            if code in (4004, 4010, 4011, 4012, 4013, 4014):
                                raise RuntimeError(f"fatal gateway close {code} (bad token / intents?)")
                            return
                        continue
                    p = jloads(msg.data)
                    op = p["op"]
                    if op == 11:
                        acked = True
                    elif op == 1:
                        await ws.send_str(jdumps({"op": 1, "d": self.seq}))
                    elif op == 7:
                        return
                    elif op == 9:
                        if not p.get("d"):
                            self.session_id = None
                            self.seq = None
                        await asyncio.sleep(random.uniform(1, 5))
                        return
                    elif op == 0:
                        self.seq = p["s"]
                        t = p["t"]
                        if t == "READY":
                            self.session_id = p["d"]["session_id"]
                            self.resume_url = p["d"].get("resume_gateway_url")
                            self.connected = True
                            log.info("gateway ready as %s", p["d"]["user"].get("username"))
                        elif t == "RESUMED":
                            self.connected = True
                        elif t == "INTERACTION_CREATE":
                            self.app._spawn(self._interaction(p["d"]))
            finally:
                hb.cancel()

    async def _interaction(self, d: dict):
        try:
            resp = await self.app.process(d)
            if resp is not None:
                await self.app.rest.callback(d["id"], d["token"], resp)
        except Exception:  # noqa: BLE001
            log.exception("interaction failed")
