"""Turns detected changes into Discord messages for subscribed channels."""
from __future__ import annotations

import logging

from . import stats
from .render import BLUE, GOLD, GREEN, GREY, PURPLE, RED, embed
from .util import dts, full, icon_url, medal, now, num, table, trunc, dur

log = logging.getLogger("ps99.notify")

KINDS = {
    "battle_start": "Clan battle started",
    "battle_ending": "Clan battle ending soon (1h / 10m)",
    "battle_end": "Clan battle finished + final results",
    "clan_rank": "Watched clan overtakes / gets overtaken",
    "event_start": "Event leaderboard started",
    "event_ending": "Event leaderboard ending soon",
    "event_end": "Event leaderboard final standings",
    "player_rank": "Watched player rank changes",
    "release": "Game update published (new/changed items)",
    "restart": "Update => servers restarting heads-up",
    "maintenance": "API outage / recovery + node failover",
}


class Notifier:
    def __init__(self, cfg, db, rest):
        self.cfg, self.db, self.rest = cfg, db, rest
        self.sent = 0

    # ---------- core ----------
    def targets(self, kind: str, guild: str | None = None):
        sql = "SELECT guild,channel,role FROM sub WHERE kind=? AND channel!=''"
        args = [kind]
        if guild:
            sql += " AND guild=?"
            args.append(guild)
        return self.db.q(sql, args)

    def seen(self, key: str) -> bool:
        return self.db.one("SELECT 1 FROM notified WHERE key=?", (key,)) is not None

    def mark(self, key: str):
        self.db.run("INSERT OR IGNORE INTO notified(key,ts) VALUES(?,?)", (key, now()))

    async def send(self, kind: str, emb: dict, key: str | None = None, event_ts: int | None = None,
                   max_age: int = 6 * 3600, guild: str | None = None, ping: bool = True) -> int:
        """Send once per `key`. Events older than max_age (e.g. found on first start) are recorded silently."""
        if key:
            if self.seen(key):
                return 0
            self.mark(key)
            if event_ts and now() - event_ts > max_age:
                return 0
        n = 0
        for g, channel, role in self.targets(kind, guild):
            payload = {"embeds": [emb], "allowed_mentions": {"parse": [], "roles": [role] if role else []}}
            if ping and role:
                payload["content"] = f"<@&{role}>"
            try:
                await self.rest.post_message(channel, payload)
                n += 1
            except Exception as e:  # noqa: BLE001
                log.warning("send to %s failed: %s", channel, e)
        if self.cfg.default_webhook and guild is None:
            try:
                await self.rest.post_webhook(self.cfg.default_webhook, {"embeds": [emb], "allowed_mentions": {"parse": []}})
                n += 1
            except Exception as e:  # noqa: BLE001
                log.warning("default webhook failed: %s", e)
        self.sent += n
        return n

    # ---------- clan battles ----------
    async def battle_tick_events(self, bid: str, meta: dict, prev_state: str | None, bd: dict):
        state, start, finish = meta["state"], meta.get("startTime"), meta.get("finishTime")
        title = meta.get("title") or bid
        t = now()
        if state == "live":
            await self.send("battle_start", embed(
                f"⚔️ {title} has started!", f"Ends {dts(finish)} • duration {dur(meta.get('durationSeconds'))}\n"
                f"Use `/battle status` to follow it.", GOLD), key=f"bstart:{bid}", event_ts=start)
            if finish:
                left = finish - t
                if 0 < left <= 3600:
                    top = self._top_text(bd, 5)
                    await self.send("battle_ending", embed(f"⏰ 1 hour left in {title}", top, RED),
                                    key=f"b1h:{bid}", event_ts=finish - 3600, max_age=3600)
                if 0 < left <= 600:
                    await self.send("battle_ending", embed(f"🚨 10 minutes left in {title}", self._top_text(bd, 5), RED),
                                    key=f"b10m:{bid}", event_ts=finish - 600, max_age=600)
        elif state == "past":
            players = bd.get("topPlayers", [])[:5]
            names = "\n".join(f"`{p['rank']}.` **{trunc(p['displayName'], 20)}** — {num(p['points'])} "
                              f"({trunc(p['clan']['name'], 12)})" for p in players) or "—"
            e = embed(f"🏁 {title} is over", self._top_text(bd, 10), GOLD,
                      fields=[("Top players", names, 0),
                              ("Totals", f"{full(bd['stats']['totalClanPoints'])} pts • "
                                         f"{bd['stats']['participatingClans']} clans", 0)])
            await self.send("battle_end", e, key=f"bend:{bid}", event_ts=finish, max_age=12 * 3600)

    def _top_text(self, bd, n):
        rows = [[c["rank"], trunc(c["name"], 14), num(c["points"]), medal(c.get("medal"))] for c in bd["topClans"][:n]]
        return table(["#", "clan", "points", ""], rows, "rlrl")

    async def clan_overtakes(self, bid: str, old_rank: dict, new_rank: dict, pts: dict):
        """old/new_rank: clan -> rank. Notify per watching guild."""
        watches = self.db.q("SELECT guild,target FROM watch WHERE kind='clan'")
        by_rank = {r: c for c, r in new_rank.items()}
        t = now()
        for guild, clan in watches:
            o, n = old_rank.get(clan), new_rank.get(clan)
            if o is None or n is None or o == n:
                continue
            key = f"crank:{guild}:{bid}:{clan}:{n}:{t // 900}"
            if n < o:
                passed = [by_rank.get(r) for r in range(n + 1, o + 1) if by_rank.get(r)]
                txt = f"**{clan}** climbed **#{o} → #{n}**, passing {', '.join(f'**{p}**' for p in passed)}."
                color = GREEN
            else:
                passers = [by_rank.get(r) for r in range(o, n) if by_rank.get(r)]
                txt = f"**{clan}** dropped **#{o} → #{n}**, overtaken by {', '.join(f'**{p}**' for p in passers)}."
                color = RED
            e = embed("📈 Clan rank change" if n < o else "📉 Clan rank change", txt, color,
                      fields=[("Points", full(pts.get(clan)), 1)])
            await self.send("clan_rank", e, key=key, guild=guild)

    # ---------- event leaderboards ----------
    async def board_started(self, b: dict):
        ends = b.get("scoringEndsAt")
        e = embed(f"🏆 Event leaderboard started: {b['id']}", f"Scoring ends {dts(ends)}\n`/event top board:{b['id']}`", BLUE)
        await self.send("event_start", e, key=f"estart:{b['id']}:{ends}", event_ts=now(), max_age=3 * 3600)

    async def board_ending(self, b: dict, top_rows: str, window: str):
        e = embed(f"⏰ {b['id']} ends {dts(b['scoringEndsAt'])}", top_rows, RED)
        await self.send("event_ending", e, key=f"eend{window}:{b['id']}:{b['scoringEndsAt']}", event_ts=b["scoringEndsAt"] - 1,
                        max_age=3600)

    async def board_final(self, b: dict, text: str, ends: int):
        e = embed(f"🏁 {b['id']} — final standings", text, GOLD)
        await self.send("event_end", e, key=f"efinal:{b['id']}:{ends}", event_ts=ends, max_age=12 * 3600)

    async def player_rank_change(self, guild: str, board: str, uid: int, name: str, old: int | None, new: int, val_txt: str):
        key = f"prank:{guild}:{board}:{uid}:{now() // 900}"
        up = old is None or new < old
        e = embed(f"{'⬆️' if up else '⬇️'} {name} on {board}",
                  f"Rank **{('#' + str(old)) if old else 'unranked'} → #{new}** ({val_txt})", GREEN if up else RED)
        await self.send("player_rank", e, key=key, guild=guild)

    # ---------- updates / health ----------
    async def release(self, r: dict, summary: dict):
        v = r["version"]
        fields = []
        for coll, d in sorted(summary.get("c", {}).items(), key=lambda kv: -(len(kv[1].get("a", [])) + len(kv[1].get("ch", [])))):
            a, ch = d.get("a", []), d.get("ch", [])
            txt = ""
            if a:
                txt += "**New:** " + ", ".join(a[:8]) + (f" +{d.get('na', len(a)) - 8} more" if d.get("na", len(a)) > 8 else "")
            if ch:
                txt += ("\n" if txt else "") + "**Changed:** " + ", ".join(ch[:6]) + (f" +{d.get('nc', len(ch)) - 6} more" if d.get("nc", len(ch)) > 6 else "")
            if txt:
                fields.append((f"{coll} (+{d.get('na', len(a))} / ~{d.get('nc', len(ch))})", txt, 0))
            if len(fields) >= 8:
                break
        pub = r.get("publishedAt") or r.get("importedAt")
        e = embed(f"🆕 PS99 update v{v}", f"{full(r.get('added', 0))} items added, {full(r.get('changed', 0))} changed."
                  if (r.get("added") or r.get("changed")) else "A new game version was published (no item data changed).",
                  PURPLE, fields=fields, footer="Item data from biggamesapi.io releases feed", thumb=summary.get("icon"), ts=pub)
        await self.send("release", e, key=f"rel:{v}", event_ts=_iso(pub), max_age=6 * 3600)
        await self.send("restart", embed("🔄 Update published — expect server restarts",
                                         f"Version **v{v}** just went live. Roblox rolls servers over to new versions, so "
                                         f"you may be asked to rejoin/teleport within a few minutes.", GOLD),
                        key=f"restart:{v}", event_ts=_iso(pub), max_age=3600)

    async def api_down(self, err: str):
        await self.send("maintenance", embed("🔧 Pet Simulator 99 API unreachable",
                                             f"Several requests in a row failed (`{trunc(err, 120)}`). "
                                             f"This often means game maintenance or an update in progress.", RED),
                        key=f"apidown:{now() // 1800}")

    async def api_up(self):
        await self.send("maintenance", embed("✅ API is back", "Data collection resumed.", GREEN), key=f"apiup:{now() // 600}")

    async def failover(self, kind: str, node: str):
        if kind == "takeover":
            e = embed("🛟 Fallback node active", f"Primary went offline — **{node}** took over collection and notifications.", GOLD)
        else:
            e = embed("🏠 Primary is back", f"**{node}** resumed collection; the fallback is standing by.", GREEN)
        await self.send("maintenance", e, key=f"failover:{kind}:{now() // 600}")


def _iso(s: str | None) -> int | None:
    if not s:
        return None
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None
