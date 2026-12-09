"""End-to-end smoke test with a fake upstream API: python -m tests.test_smoke"""
import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ps99bot import commands as C  # noqa: E402
from ps99bot.charts import ChartRunner  # noqa: E402
from ps99bot.cluster import Cluster, sign, verify  # noqa: E402
from ps99bot.collector import Collector  # noqa: E402
from ps99bot.config import load  # noqa: E402
from ps99bot.db import DB  # noqa: E402
from ps99bot.names import Names  # noqa: E402
from ps99bot.notifier import Notifier  # noqa: E402
from ps99bot.util import board_value, num  # noqa: E402

NOW = int(time.time())
STEP = {"n": 0}


def battle_data():
    k = STEP["n"]
    clans = [{"rank": i + 1, "name": f"Clan{i}", "points": 1_000_000 * (10 - i) + k * 50_000 * (i + 1), "members": 20,
              "memberCapacity": 25, "contributorCount": 15} for i in range(10)]
    clans.sort(key=lambda c: -c["points"])
    for i, c in enumerate(clans):
        c["rank"] = i + 1
    players = [{"rank": i + 1, "userId": 1000 + i, "displayName": f"P{i}", "points": 900_000 - i * 10_000 + k * 1000,
                "clan": {"name": clans[i % 10]["name"]}} for i in range(40)]
    return {"meta": {"title": "Test Battle", "state": "live", "startTime": NOW - 7200, "finishTime": NOW + 7200,
                     "durationSeconds": 14400}, "stats": {"totalClanPoints": sum(c["points"] for c in clans),
                                                           "participatingClans": 10, "totalContributors": 100},
            "topClans": clans, "topPlayers": players}


class FakeApi:
    base = "https://x"
    cfg = None
    last_ok, fail_streak, last_err, requests = NOW, 0, "", 0

    async def active_battle(self, force=False):
        return {"configName": "TestBattle"}

    async def battle(self, bid, force=False):
        return battle_data()

    async def clan(self, name, force=False):
        return {"Name": name, "Owner": 1000, "GuildLevel": 5, "MemberCapacity": 25, "Created": NOW - 99999,
                "Members": [{"UserID": 1000 + i, "PermissionLevel": 1, "JoinTime": NOW - 5000} for i in range(5)],
                "Battles": {"TestBattle": {"PointContributions": [{"UserID": 1000 + i, "Points": 100_000 * (5 - i) + STEP["n"] * 777}
                                                                  for i in range(5)]}}}

    async def boards(self, force=False):
        return {"leaderboards": [{"id": "EventX", "state": "live", "scoringEndsAt": NOW + 5000, "codec": "Plain", "listSize": 100},
                                 {"id": "Speedrun", "state": "live", "scoringEndsAt": None, "codec": "Plain", "listSize": 100}]}

    async def board(self, bid, page=1, size=50, source=None, force=False):
        ents = [{"Rank": i + 1, "UserID": 2000 + i, "Name": f"u{i}", "DisplayName": f"User{i}",
                 "Value": 5_000_000 - i * 40_000 + STEP["n"] * 9_000 * (i % 3 + 1)} for i in range(100)]
        ents.sort(key=lambda e: -e["Value"])
        for i, e in enumerate(ents):
            e["Rank"] = i + 1
        sl = ents[(page - 1) * size: page * size]
        return {"leaderboard": {"id": bid, "state": "live", "scoringEndsAt": NOW + 5000, "codec": "Plain"}, "source": "live",
                "total": 100, "entries": sl, "updatedAt": NOW}

    async def board_player(self, bid, uid, source=None):
        d = await self.board(bid, 1, 100)
        e = next((x for x in d["entries"] if x["UserID"] == uid), None)
        return e and {"leaderboard": bid, "source": "live", "entry": e}

    async def releases(self, size=5):
        return {"releases": []}

    async def release(self, v):
        return None

    async def ping(self):
        return 1

    async def get_or_none(self, *a, **k):
        return 100

    async def clans(self, *a, **k):
        return []

    last_battle = None


class FakeRest:
    def __init__(self):
        self.sent = []

    async def post_message(self, ch, payload, file=None):
        self.sent.append((ch, payload))

    async def post_webhook(self, *a, **k):
        pass


class App:
    pass


async def main():
    tmp = tempfile.mkdtemp()
    os.environ.update(DATA_DIR=tmp, DISCORD_PUBLIC_KEY="", ROBLOX_NAMES="0", TRACK_TOP_CLANS="3")
    cfg = load()
    app = App()
    app.cfg, app.db, app.api, app.rest = cfg, DB(tmp + "/t.db"), FakeApi(), FakeRest()
    app.api.cfg = cfg
    app.names = Names(cfg, app.db)
    app.notifier = Notifier(cfg, app.db, app.rest)
    app.cluster = Cluster(cfg, app.db)
    app.collector = Collector(cfg, app.db, app.api, app.notifier, app.cluster, app.names)
    app.charts = ChartRunner(cfg)
    app.limiter = C.Limiter()
    app.started = NOW
    app.db.run("INSERT INTO sub(guild,kind,channel,role,upd) VALUES('g','battle_start','c1','',0),('g','event_start','c1','',0)")
    app.db.run("INSERT INTO watch(guild,kind,target,extra,upd) VALUES('g','clan','Clan3','',0)")

    # 3 collection rounds with changing values -> history
    for k in range(3):
        STEP["n"] = k
        await app.collector.battle_tick()
        await app.collector.boards_tick()
        # fake time passing: shift history ts back so rates are computable
        for t in ("clan_pts", "player_pts", "lb_pts", "lb_cut"):
            app.db.run(f"UPDATE {t} SET ts=ts-1800")
    print("clan_pts rows", app.db.one("SELECT COUNT(*) FROM clan_pts")[0], "player_pts", app.db.one("SELECT COUNT(*) FROM player_pts")[0],
          "lb_pts", app.db.one("SELECT COUNT(*) FROM lb_pts")[0], "lb_cut", app.db.one("SELECT COUNT(*) FROM lb_cut")[0])
    print("notifications sent:", [(c, p["embeds"][0]["title"]) for c, p in app.rest.sent])
    assert app.rest.sent, "expected start notifications"

    ctx = C.Ctx("g", "u1", 0x20, "c")

    def cmd(name, sub=None, **opts):
        d = {"name": name, "options": ([{"name": sub, "type": 1, "options": [{"name": k, "value": v} for k, v in opts.items()]}] if sub else [])}
        return d

    tests = [("battle", "status", {}), ("battle", "top", {}), ("battle", "clan", {"clan": "Clan3"}), ("battle", "players", {}),
             ("battle", "players", {"clan": "Clan3"}), ("battle", "player", {"player": "1000"}), ("battle", "compare", {"clan": "Clan0", "other": "Clan1"}),
             ("battle", "history", {}), ("event", "list", {}), ("event", "top", {"board": "EventX"}), ("event", "player", {"board": "EventX", "player": "2005"}),
             ("event", "cutoffs", {"board": "EventX"}), ("notify", "list", {}), ("notify", "set", {"kind": "release", "channel": "c9"}),
             ("watch", "list", {}), ("status", None, {}), ("help", None, {})]
    for name, sub, opts in tests:
        app.limiter = C.Limiter()
        r = await C.run_command(app, ctx, cmd(name, sub, **opts))
        title = (r.embeds[0].get("title") or r.embeds[0].get("description") or "")[:70]
        bad = title.startswith("⚠️")
        print(("FAIL " if bad else "ok   ") + f"/{name} {sub or ''}", "->", title)
        assert not bad, r.embeds[0]
        import json
        assert len(json.dumps(r.embeds)) < 6000

    app.limiter = C.Limiter()
    for kind, a in [("race", {}), ("pace", {}), ("cplayers", {"clan": "Clan3"}), ("aplayers", {}), ("cmp", {"clan": "Clan0", "other": "Clan1"}),
                    ("bplayer", {"uid": 1000}), ("etop", {"board": "EventX"}), ("ecut", {"board": "EventX"}), ("eplayer", {"board": "EventX", "uid": 2005})]:
        app.limiter = C.Limiter()
        r = await C.chart_reply(app, ctx, kind, **a)
        ok = r.file is not None
        print(("ok   " if ok else "FAIL ") + f"chart {kind}", len(r.file[1]) if ok else r.embeds[0])
        assert ok
        open(f"{tmp}/{kind}.png", "wb").write(r.file[1])
    print("charts in", tmp)

    # new UX: defaults, link, shortcuts, range, select menu
    import json
    for name, sub, opts in [("event", "top", {}), ("event", "cutoffs", {}), ("event", "player", {"player": "2005"}), ("war", None, {}), ("lb", None, {}),
                            ("link", "set", {"player": "1000"}), ("link", "show", {}), ("battle", "player", {}), ("battle", "clan", {}), ("war", None, {})]:
        app.limiter = C.Limiter()
        r = await C.run_command(app, ctx, cmd(name, sub, **opts))
        t = (r.embeds[0].get("title") or r.embeds[0].get("description") or "") if r.embeds else ""
        print("ok  " if r.file or not t.startswith("⚠️") else "FAIL", f"/{name} {sub or ''}", {k: v for k, v in opts.items()}, "file" if r.file else t[:80])
        assert r.file or not t.startswith("⚠️"), r.embeds
        if r.file:
            open(f"{tmp}/cmd_{name}_{sub}.png", "wb").write(r.file[1])
    app.limiter = C.Limiter()
    r = await C.chart_reply(app, ctx, "race", range=3)
    assert r.file and r.components, "range chart needs select menu"
    app.limiter = C.Limiter()
    r = await C.run_component(app, ctx, "gz|race|", ["6"])
    assert r.update and r.file, r
    print("range select ok; images in", tmp)

    # autocomplete + components
    print("autocomplete", C.autocomplete(app, ctx, {"name": "battle", "options": [{"name": "clan", "type": 1, "options": [{"name": "clan", "value": "Cl", "focused": True}]}]})[:3])
    r = await C.run_component(app, ctx, "bt|1|TestBattle")
    assert r.update
    # sync round trip
    app2 = DB(tmp + "/t2.db")
    cl = Cluster(cfg, app.db)
    n = 0
    for line in cl.export_stream_lines(0):
        from ps99bot.util import jloads
        t, rows = jloads(line)
        n += app2.import_rows(t, rows)
    print("synced rows", n, "dst clan_pts", app2.one("SELECT COUNT(*) FROM clan_pts")[0])
    assert app2.one("SELECT COUNT(*) FROM clan_pts")[0] == app.db.one("SELECT COUNT(*) FROM clan_pts")[0]
    ts = int(time.time())
    assert verify("s", str(ts), sign("s", ts, "since=0"), "since=0") and not verify("s", str(ts), sign("s", ts, "x"), "since=0")
    print(board_value("inverted", 2147483647 - 12345, 1000), num(1234567))
    await app.charts.close()
    print("ALL OK")


asyncio.run(main())
