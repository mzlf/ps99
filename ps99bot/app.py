"""HTTP interactions endpoint (no gateway websocket => ~1/4 of the RAM of a discord.py bot)."""
from __future__ import annotations

import asyncio
import gc
import hashlib
import logging
import signal
import time

import aiohttp
from aiohttp import web
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from . import commands
from .api import Api
from .charts import ChartRunner
from .cluster import Cluster, verify
from .collector import Collector
from .config import Config, load
from .db import DB
from .discord_rest import Rest
from .names import Names
from .notifier import Notifier
from .render import Reply, err
from .util import jdumps, jloads, now

log = logging.getLogger("ps99")
PAGINATION = {"bt", "bp", "ct", "cm", "et", "lt", "gz"}
EPHEMERAL_CMDS = {"notify", "watch", "status", "help", "link"}


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.started = now()
        self.db = DB(f"{cfg.data_dir}/ps99.db")
        self.api = Api(cfg)
        self.rest = Rest(cfg)
        self.names = Names(cfg, self.db)
        self.notifier = Notifier(cfg, self.db, self.rest)
        self.cluster = Cluster(cfg, self.db, on_change=self._role_changed)
        self.collector = Collector(cfg, self.db, self.api, self.notifier, self.cluster, self.names)
        self.charts = ChartRunner(cfg)
        self.limiter = commands.Limiter()
        self.verify_key = VerifyKey(bytes.fromhex(cfg.public_key)) if cfg.public_key else None
        self._bg: set[asyncio.Task] = set()

    # ---------- lifecycle ----------
    async def _role_changed(self, active: bool):
        if not active:
            return
        kind = "restored" if self.cfg.node_priority == 0 else "takeover"
        await self.notifier.failover(kind, self.cfg.node_name)

    async def register_commands(self):
        if not (self.cfg.auto_register and self.cfg.bot_token and self.cfg.app_id):
            return
        defs = commands.definitions()
        h = hashlib.sha1(jdumps(defs).encode()).hexdigest()
        if self.db.kget("cmd_hash") == h:
            return
        try:
            await self.rest.register_commands(defs)
            self.db.kset("cmd_hash", h)
            log.info("registered %d slash commands", len(defs))
        except Exception as e:  # noqa: BLE001
            log.error("command registration failed: %s", e)

    async def start(self):
        await self.register_commands()
        self.collector.start()
        self._cluster_task = asyncio.create_task(self.cluster.run())
        if self.cfg.self_url:
            self._spawn(self._self_ping())
            log.info("self-ping enabled -> %s/ping every %ss", self.cfg.self_url, self.cfg.self_ping_every)
        if self.cfg.gateway:
            from .gateway import Gateway
            self._gw = Gateway(self)
            self._bg.add(asyncio.create_task(self._gw.run()))

    async def stop(self):
        await self.collector.stop()
        self._cluster_task.cancel()
        for c in (self.charts, self.api, self.rest, self.names, self.cluster):
            try:
                await c.close()
            except Exception:  # noqa: BLE001
                pass
        self.db.close()

    # ---------- HTTP ----------
    def routes(self) -> web.Application:
        app = web.Application(client_max_size=256 * 1024)
        app.add_routes([web.post("/interactions", self.h_interactions), web.get("/health", self.h_health), web.get("/ping", self.h_ping),
                        web.get("/internal/export", self.h_export), web.get("/", self.h_root)])
        return app

    async def h_root(self, _):
        return web.Response(text="ps99-clan-bot ok")

    async def h_ping(self, _):
        """Tiny, dependency-free endpoint for UptimeRobot / Render health checks (GET and HEAD)."""
        return web.Response(text="pong", headers={"Cache-Control": "no-store"})

    async def _self_ping(self):
        """Backup keep-alive: hit our own public URL so free hosts that sleep on idle stay awake."""
        await asyncio.sleep(60)
        url = f"{self.cfg.self_url}/ping"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            while True:
                try:
                    async with s.get(url) as r:
                        log.debug("self-ping %s -> %s", url, r.status)
                except Exception as e:  # noqa: BLE001
                    log.warning("self-ping failed: %s", e)
                await asyncio.sleep(self.cfg.self_ping_every)

    async def h_health(self, _):
        return web.Response(body=jdumps(self.cluster.health()), content_type="application/json")

    async def h_export(self, req: web.Request):
        q = req.query_string
        if not verify(self.cfg.shared_secret, req.headers.get("X-Ts"), req.headers.get("X-Sig"), q):
            return web.Response(status=401)
        try:
            since = int(req.query.get("since", "0"))
        except ValueError:
            return web.Response(status=400)
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await resp.prepare(req)
        gen = self.cluster.export_stream_lines(since)
        loop = asyncio.get_running_loop()
        while True:
            line = await loop.run_in_executor(None, next, gen, None)
            if line is None:
                break
            await resp.write(line)
        await resp.write_eof()
        return resp

    def _verify(self, req: web.Request, body: bytes) -> bool:
        if self.cfg.allow_unsigned:
            return True
        sig, ts = req.headers.get("X-Signature-Ed25519"), req.headers.get("X-Signature-Timestamp")
        if not (sig and ts and self.verify_key):
            return False
        try:
            self.verify_key.verify(ts.encode() + body, bytes.fromhex(sig))
            return True
        except (BadSignatureError, ValueError):
            return False

    async def h_interactions(self, req: web.Request):
        body = await req.read()
        if not self._verify(req, body):
            return web.Response(status=401, text="invalid request signature")
        js = jloads(body)
        if js.get("type") == 1:
            return self._json({"type": 1})
        r = await self.process(js)
        return self._json(r) if r is not None else web.Response(status=400)

    async def process(self, js: dict) -> dict | None:
        """Interaction -> callback body. Shared by the HTTP endpoint and the gateway."""
        t = js.get("type")
        member = js.get("member") or {}
        user = member.get("user") or js.get("user") or {}
        ctx = commands.Ctx(guild=js.get("guild_id"), user=str(user.get("id", "0")),
                           perms=int(member.get("permissions", "0") or 0), channel=js.get("channel_id"))
        data = js.get("data") or {}
        if t == 4:
            try:
                return {"type": 8, "data": {"choices": commands.autocomplete(self, ctx, data)}}
            except Exception:  # noqa: BLE001
                log.exception("autocomplete")
                return {"type": 8, "data": {"choices": []}}
        if t == 2:
            coro = self._safe(commands.run_command(self, ctx, data))
            update = False
            eph = data.get("name") in EPHEMERAL_CMDS
        elif t == 3:
            cid = data.get("custom_id", "")
            coro = self._safe(commands.run_component(self, ctx, cid, data.get("values")))
            update = cid.split("|", 1)[0] in PAGINATION
            eph = False
        else:
            return None
        task = asyncio.create_task(coro)
        done, _ = await asyncio.wait({task}, timeout=2.3)
        if done:
            reply: Reply = task.result()
            if reply.file is None:
                return {"type": 7 if update else 4, "data": reply.payload(for_edit=update)}
        self._spawn(self._finish(task, js["token"]))
        defer = {"type": 6 if update else 5}
        if not update and eph:
            defer["data"] = {"flags": 64}
        return defer

    async def _safe(self, coro) -> Reply:
        try:
            return await asyncio.wait_for(coro, 60)
        except commands.ApiError as e:
            return err("The game API is not responding right now. Showing nothing is better than stale data — try again soon." if e.status >= 500 else str(e.msg or e))
        except asyncio.TimeoutError:
            return err("That took too long.")
        except Exception:  # noqa: BLE001
            log.exception("command failed")
            return err("Something went wrong running that command.")

    async def _finish(self, task: asyncio.Task, token: str):
        reply: Reply = await task
        try:
            await self.rest.edit_original(token, reply.payload(for_edit=True), reply.file)
        except Exception as e:  # noqa: BLE001
            log.warning("edit original failed: %s", e)

    def _spawn(self, coro):
        t = asyncio.create_task(coro)
        self._bg.add(t)
        t.add_done_callback(self._bg.discard)

    @staticmethod
    def _json(d: dict) -> web.Response:
        return web.Response(body=jdumps(d), content_type="application/json")


async def amain():
    cfg = load()
    logging.basicConfig(level=cfg.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not cfg.gateway and not cfg.allow_unsigned and not cfg.public_key:
        raise SystemExit("DISCORD_PUBLIC_KEY is required (Developer Portal -> General Information).")
    app = App(cfg)
    runner = web.AppRunner(app.routes(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, cfg.host, cfg.port).start()
    await app.start()
    log.info("node=%s prio=%s listening on %s:%s peers=%s", cfg.node_name, cfg.node_priority, cfg.host, cfg.port, list(cfg.peers))
    gc.collect()
    gc.freeze()                       # long-lived startup objects are never scanned again
    gc.set_threshold(50_000, 20, 20)  # far fewer GC pauses; this app creates few cycles
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, stop.set)
        except NotImplementedError:   # Windows
            signal.signal(s, lambda *_: loop.call_soon_threadsafe(stop.set))
    await stop.wait()
    log.info("shutting down")
    await runner.cleanup()
    await app.stop()


def main():
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
