"""Run once on your machine: python scripts/check_api.py
Calls the live API and verifies every field the bot reads actually exists."""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ps99bot.api import Api
from ps99bot.config import load

def need(obj, path, label):
    cur = obj
    for k in path.split("."):
        if isinstance(cur, list):
            cur = cur[0] if cur else None
        if not isinstance(cur, dict) or k not in cur:
            print(f"  MISSING {label}: {path}"); return False
        cur = cur[k]
    return True

async def main():
    api, bad = Api(load()), 0
    ab = await api.active_battle(force=True); print("activeClanBattle:", ab)
    bid = ab and ab.get("configName")
    if bid:
        bd = await api.battle(bid, force=True)
        for p in ("meta.state", "meta.startTime", "meta.finishTime", "stats.totalClanPoints", "topClans.name", "topClans.points",
                  "topClans.rank", "topPlayers.userId", "topPlayers.displayName", "topPlayers.points", "topPlayers.clan.name"):
            bad += not need(bd, p, "battle")
        c = await api.clan(bd["topClans"][0]["name"], force=True)
        for p in ("Members", "Battles", "Owner", "GuildLevel"):
            bad += not need(c, p, "clan")
        b = (c.get("Battles") or {}).get(bid)
        print("  clan Battles entry keys:", list(b) if isinstance(b, dict) else b)
        if isinstance(b, dict) and not b.get("PointContributions"):
            print("  WARN no PointContributions -> per-player clan data falls back to the top-200 list"); bad += 1
    data = await api.boards(force=True)
    print("boards:", [(x["id"], x["state"]) for x in data["leaderboards"]][:8])
    live = next((x for x in data["leaderboards"] if x["state"] == "live"), data["leaderboards"][0])
    d = await api.board(live["id"], 1, 3, force=True)
    for p in ("entries.Rank", "entries.UserID", "entries.Value", "entries.DisplayName", "total", "source", "leaderboard.id"):
        bad += not need(d, p, "board")
    r = await api.releases(1)
    for p in ("releases.version", "releases.added", "releases.changed"):
        bad += not need(r, p, "releases")
    await api.close()
    print("\nALL FIELDS PRESENT" if not bad else f"\n{bad} problem(s): tell me which and I'll adjust the parsers")
asyncio.run(main())
