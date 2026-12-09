"""Signed-request + failover test: python -m tests.test_http"""
import asyncio, os, sys, tempfile, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import aiohttp
from aiohttp import web
from nacl.signing import SigningKey
from ps99bot.util import jdumps, jloads

async def main():
    sk = SigningKey.generate()
    tmp = tempfile.mkdtemp()
    os.environ.update(DISCORD_PUBLIC_KEY=sk.verify_key.encode().hex(), DATA_DIR=tmp + "/a", ROBLOX_NAMES="0", SHARED_SECRET="s3cret",
                      NODE_NAME="laptop", NODE_PRIORITY="0", API_BASE="http://127.0.0.1:9", PEERS="", AUTO_REGISTER="0")
    from ps99bot.app import App
    from ps99bot.config import load
    a = App(load())
    ra = web.AppRunner(a.routes(), access_log=None); await ra.setup(); await web.TCPSite(ra, "127.0.0.1", 18081).start()
    # fallback node: priority 1, peers=laptop
    os.environ.update(DATA_DIR=tmp + "/b", NODE_NAME="vps", NODE_PRIORITY="1", PEERS="http://127.0.0.1:18081", FAILOVER_AFTER="3")
    b = App(load())
    rb = web.AppRunner(b.routes(), access_log=None); await rb.setup(); await web.TCPSite(rb, "127.0.0.1", 18082).start()

    def post(body):
        ts = str(int(time.time())); raw = jdumps(body).encode()
        return raw, {"X-Signature-Ed25519": sk.sign(ts.encode() + raw).signature.hex(), "X-Signature-Timestamp": ts, "Content-Type": "application/json"}
    async with aiohttp.ClientSession() as s:
        raw, h = post({"type": 1})
        r = await s.post("http://127.0.0.1:18081/interactions", data=raw, headers=h); print("ping", r.status, await r.text())
        h2 = dict(h); h2["X-Signature-Ed25519"] = "00" * 64
        r = await s.post("http://127.0.0.1:18081/interactions", data=raw, headers=h2); print("bad sig ->", r.status); assert r.status == 401
        cmd = {"type": 2, "token": "tok", "guild_id": "1", "member": {"user": {"id": "7"}, "permissions": "0"}, "data": {"name": "help"}}
        raw, h = post(cmd)
        r = await s.post("http://127.0.0.1:18081/interactions", data=raw, headers=h); js = jloads(await r.read())
        print("/help ->", r.status, js["type"], js["data"]["flags"], js["data"]["embeds"][0]["title"]); assert js["type"] == 4 and js["data"]["flags"] == 64
        # a command that needs the (dead) upstream API must still answer the interaction, with a friendly error
        cmd["data"] = {"name": "battle", "options": [{"name": "status", "type": 1}]}
        raw, h = post(cmd); t0 = time.time()
        r = await s.post("http://127.0.0.1:18081/interactions", data=raw, headers=h); js = jloads(await r.read())
        print("/battle status w/ dead API ->", js["type"], round(time.time() - t0, 1), "s", (js.get("data") or {}).get("embeds", [{}])[0].get("title"))
        # failover: wait for node b to observe the laptop
        for _ in range(3): await b.cluster.check_once(); await asyncio.sleep(0.3)
        print("vps role while laptop up:", b.cluster.role()); assert b.cluster.role() == "standby"
        await ra.cleanup(); await asyncio.sleep(3.5); await b.cluster.check_once()
        print("vps role after laptop down:", b.cluster.role()); assert b.cluster.role() == "active"
        a2 = web.AppRunner(a.routes(), access_log=None); await a2.setup(); await web.TCPSite(a2, "127.0.0.1", 18081).start()
        await b.cluster.check_once(); print("vps role after laptop back:", b.cluster.role()); assert b.cluster.role() == "standby"
        # signed sync export
        from ps99bot.cluster import sign
        ts = int(time.time()); a.db.run("INSERT INTO clan_pts VALUES('x',?,'C',5,1)", (ts,))
        n = await b.cluster.pull("http://127.0.0.1:18081"); print("pulled rows", n); assert n >= 1
        r = await s.get("http://127.0.0.1:18081/internal/export?since=0"); print("unsigned export ->", r.status); assert r.status == 401
        await a2.cleanup()
    await rb.cleanup(); print("HTTP OK")
asyncio.run(main())
