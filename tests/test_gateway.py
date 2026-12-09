"""Gateway client vs a fake Discord gateway: python -m tests.test_gateway"""
import asyncio, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from aiohttp import web
import aiohttp

got = {"identify": None, "callback": None}

async def ws_handler(req):
    ws = web.WebSocketResponse(); await ws.prepare(req)
    await ws.send_json({"op": 10, "d": {"heartbeat_interval": 500}})
    idn = await ws.receive_json(); got["identify"] = idn
    await ws.send_json({"op": 0, "s": 1, "t": "READY", "d": {"session_id": "abc", "resume_gateway_url": "ws://x", "user": {"username": "bot"}}})
    await ws.send_json({"op": 0, "s": 2, "t": "INTERACTION_CREATE", "d": {"id": "i1", "token": "tok", "type": 2, "guild_id": "1",
                        "member": {"user": {"id": "7"}, "permissions": "0"}, "data": {"name": "help"}}})
    async for m in ws:
        if m.type == aiohttp.WSMsgType.TEXT and '"op": 1' in m.data.replace('"op":1', '"op": 1'):
            await ws.send_json({"op": 11})
    return ws

async def main():
    os.environ.update(DATA_DIR=tempfile.mkdtemp(), ROBLOX_NAMES="0", AUTO_REGISTER="0", GATEWAY="1", DISCORD_BOT_TOKEN="T", DISCORD_APP_ID="1", PEERS="")
    srv = web.Application(); srv.router.add_get("/", ws_handler)
    r = web.AppRunner(srv); await r.setup(); await web.TCPSite(r, "127.0.0.1", 18099).start()
    import ps99bot.gateway as G
    G.URL = "ws://127.0.0.1:18099/"
    from ps99bot.app import App
    from ps99bot.config import load
    app = App(load())
    async def fake_cb(iid, token, resp): got["callback"] = (iid, token, resp)
    app.rest.callback = fake_cb
    gw = G.Gateway(app); task = asyncio.create_task(gw.run())
    for _ in range(50):
        if got["callback"]: break
        await asyncio.sleep(0.1)
    task.cancel()
    print("identify:", got["identify"]["op"], got["identify"]["d"]["token"], "intents", got["identify"]["d"]["intents"])
    iid, tok, resp = got["callback"]
    print("callback:", iid, tok, resp["type"], resp["data"]["embeds"][0]["title"], "ready:", gw.connected)
    assert resp["type"] == 4 and gw.session_id == "abc"
    await r.cleanup(); print("GATEWAY OK")
asyncio.run(main())
