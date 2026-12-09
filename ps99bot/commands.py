"""Slash commands. Rankings are rendered as image cards; arguments have smart defaults
(current event, your linked player/clan); charts have a selectable time window."""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from . import charts, stats
from .api import ApiError  # noqa: F401  (re-exported for app.py)
from .chartproc import CAT
from .collector import parse_clan
from .db import like_escape
from .notifier import KINDS
from .render import BLUE, GOLD, GREEN, GREY, PURPLE, RED, Reply, button, embed, err, pager, row
from .util import (INT_MAX, board_style, board_value, dts, dur, full, icon_url, jloads, now, num, pct, table, trunc)

log = logging.getLogger("ps99.cmd")
PER = 12
POS_C, GREY_C = "#3ecf5a", "#8a8a8a"
RANGES = [("Last 1 hour", 1), ("Last 3 hours", 3), ("Last 6 hours", 6), ("Last 12 hours", 12), ("Last 24 hours", 24),
          ("Last 3 days", 72), ("Last 7 days", 168), ("Whole battle / event", 0)]
RANGE_LABEL = {h: l for l, h in RANGES}


# ============================================================ definitions
def O(name, desc, t=3, req=False, ac=False, choices=None, mn=None, mx=None, ch_types=None):
    d = {"name": name, "description": desc[:100], "type": t, "required": req}
    if ac:
        d["autocomplete"] = True
    if choices:
        d["choices"] = [{"name": c if isinstance(c, str) else c[0], "value": c if isinstance(c, str) else c[1]} for c in choices]
    if mn is not None:
        d["min_value"] = mn
    if mx is not None:
        d["max_value"] = mx
    if ch_types:
        d["channel_types"] = ch_types
    return d


def SUB(name, desc, *opts):
    opts = sorted(opts, key=lambda o: not o.get("required"))
    return {"name": name, "description": desc[:100], "type": 1, "options": list(opts)}


def CMD(name, desc, *subs, perms=None, dm=True):
    d = {"name": name, "description": desc[:100], "type": 1, "options": list(subs)}
    if perms:
        d["default_member_permissions"] = perms
    if not dm:
        d["dm_permission"] = False
    return d


BATTLE = O("battle", "Battle id (default: the current/latest one)", ac=True)
CLAN = lambda req=False, d="Clan (default: your linked player's clan)": O("clan", d, req=req, ac=True)  # noqa: E731
PAGE = O("page", "Page number", 4, mn=1, mx=500)
BOARD = O("board", "Event board (default: the current live event)", ac=True)
PLAYER = lambda req=False, d="Player name or Roblox id (default: you, see /link)": O("player", d, req=req, ac=True)  # noqa: E731
RANGE = O("range", "Time window (default: whole battle/event)", 4, choices=RANGES)
N = lambda d, lo, hi: O("n", d, 4, mn=lo, mx=hi)  # noqa: E731

DEFS = [
    CMD("battle", "Clan battle (clan war) live data",
        SUB("status", "Overview: top clans, top players, pace", BATTLE),
        SUB("top", "Full clan leaderboard", PAGE, BATTLE),
        SUB("clan", "One clan: rank, pace, projection, contributors", CLAN(), BATTLE),
        SUB("players", "Top players across ALL clans, or inside one clan", CLAN(d="Only this clan (optional)"), PAGE, BATTLE),
        SUB("player", "A player's contribution, rank and pace", PLAYER(), BATTLE),
        SUB("compare", "Head-to-head: gap, pace, ETA to overtake", CLAN(True, "First clan"), O("other", "Second clan", req=True, ac=True), BATTLE),
        SUB("history", "Past battles recorded by the bot")),
    CMD("war", "Shortcut: current clan battle overview"),
    CMD("lb", "Shortcut: current event leaderboard", BOARD, PAGE),
    CMD("clan", "Clan information (all-time)",
        SUB("info", "Clan profile: level, members, medals, diamonds", CLAN()),
        SUB("top", "All-time clan leaderboard", PAGE, O("sort", "Sort by", choices=["Points", "Members", "Created", "DepositedDiamonds"])),
        SUB("members", "Roster with join date and battle points", CLAN(), PAGE)),
    CMD("event", "Event & permanent leaderboards",
        SUB("list", "All boards with state and end time", O("all", "Include permanent/inactive boards", 5)),
        SUB("top", "Leaderboard page with pace", BOARD, PAGE),
        SUB("player", "A player's rank, neighbours, pace", BOARD, PLAYER()),
        SUB("cutoffs", "What rank 1/10/50/100 take + projected final", BOARD)),
    CMD("graph", "Charts (PNG) - change the time window with the menu under the chart",
        SUB("clans", "Top clans' points over time", BATTLE, N("How many clans (2-8)", 2, 8), RANGE),
        SUB("pace", "Points per hour per clan", BATTLE, N("How many clans (2-8)", 2, 8), RANGE),
        SUB("clan-players", "Points per player of ONE clan (+ timeline)", CLAN(), BATTLE, RANGE),
        SUB("all-players", "Top players across ALL clans", BATTLE, N("How many (5-40)", 5, 40)),
        SUB("compare", "Two clans + the gap between them", CLAN(True, "First clan"), O("other", "Second clan", req=True, ac=True), BATTLE, RANGE),
        SUB("player", "One player's battle points over time", PLAYER(), BATTLE, RANGE),
        SUB("event-top", "Top players of an event board over time", BOARD, N("How many (2-8)", 2, 8), RANGE),
        SUB("event-cutoffs", "Rank 1/10/50/100 values over time", BOARD, RANGE),
        SUB("event-player", "A player vs the cutoffs, with rank history", BOARD, PLAYER(), RANGE)),
    CMD("league", "Leagues (4-player teams)",
        SUB("top", "League leaderboard", PAGE, O("sort", "Sort by", choices=["Points", "Members", "Created"])),
        SUB("info", "One league: roster and contributions", O("name", "League name", req=True))),
    CMD("releases", "Game updates",
        SUB("latest", "Latest update: what was added/changed"),
        SUB("list", "Recent updates")),
    CMD("link", "Link your Roblox account: player/clan options then default to you",
        SUB("set", "Link yourself", O("player", "Your Roblox name or user id", req=True, ac=True)),
        SUB("show", "Show who you're linked to"),
        SUB("clear", "Unlink")),
    CMD("notify", "Notifications for this server (needs Manage Server)",
        SUB("set", "Send a notification type to a channel",
            O("kind", "What to send", req=True, choices=[("ALL types", "all")] + [(v[:100], k) for k, v in KINDS.items()]),
            O("channel", "Target channel", 7, req=True, ch_types=[0, 5]), O("role", "Role to ping (optional)", 8)),
        SUB("remove", "Stop a notification type",
            O("kind", "Which", req=True, choices=[("ALL types", "all")] + [(v[:100], k) for k, v in KINDS.items()])),
        SUB("list", "Show this server's notification setup"),
        SUB("test", "Send a test message to the configured channels"),
        perms="32", dm=False),
    CMD("watch", "Watchlists that trigger notifications (needs Manage Server)",
        SUB("clan", "Notify when this clan overtakes / is overtaken", CLAN(True, "Clan name")),
        SUB("player", "Notify on rank moves on event boards", PLAYER(True), O("board", "Only this board (default: all)", ac=True)),
        SUB("list", "Show watchlist"),
        SUB("remove", "Remove a watch", O("target", "Clan name or player id", req=True, ac=True)),
        perms="32", dm=False),
    CMD("status", "Bot health: data freshness, API, node role, memory"),
    CMD("help", "What this bot can do"),
]


def definitions() -> list[dict]:
    return DEFS


# ============================================================ plumbing
@dataclass
class Ctx:
    guild: str | None
    user: str
    perms: int
    channel: str | None


class Limiter:
    def __init__(self):
        self.b: dict[tuple, list[float]] = {}

    def allow(self, user: str, kind: str, per: float, n: int) -> bool:
        t = time.monotonic()
        k = (user, kind)
        lst = [x for x in self.b.get(k, []) if t - x < per]
        if len(lst) >= n:
            self.b[k] = lst
            return False
        lst.append(t)
        self.b[k] = lst
        if len(self.b) > 5000:
            self.b = {k: v for k, v in self.b.items() if v and t - v[-1] < per}
        return True


def flatten(data: dict):
    path, opts, focused = [data["name"]], data.get("options") or [], None
    while opts and opts[0].get("type") in (1, 2):
        path.append(opts[0]["name"])
        opts = opts[0].get("options") or []
    out = {}
    for o in opts:
        out[o["name"]] = o.get("value")
        if o.get("focused"):
            focused = o["name"]
    return " ".join(path), out, focused


def bname(app, uids) -> dict:
    uids = [int(u) for u in uids]
    names = app.db.names(uids)
    missing = [u for u in uids if u not in names]
    if missing:
        app.names.want(missing)
    return names


def nm(names, uid, w=16):
    return trunc(names.get(int(uid)) or f"ID:{uid}", w)


def tzlabel(app):
    t = app.cfg.tz_offset
    return "UTC" if t == 0 else f"UTC{t:+d}"


def clock(app, ts):
    return datetime.fromtimestamp(ts + app.cfg.tz_offset * 3600, tz=timezone.utc).strftime("%d %b %H:%M") + " " + tzlabel(app)


# ---------------------------------------------------------------- card plumbing
RANK = {"k": "rank", "h": "#", "w": 44, "t": "rank", "a": "c"}


def c_text(h, w=200):
    return {"k": "name", "h": h, "w": w, "t": "text"}


def c_bar(h, k="pts", w=170):
    return {"k": k, "h": h, "w": w, "t": "bar", "a": "r"}


def c_num(k, h, w=100):
    return {"k": k, "h": h, "w": w, "t": "num", "a": "r"}


def c_mut(k, h, w=90):
    return {"k": k, "h": h, "w": w, "t": "muted", "a": "r"}


def R(i):
    return {"rank": str(i), "rank_n": i}


def pace_cell(r):
    return [num(r) + "/h", "pos"] if r else ["—", "muted"]


def badge_for(state):
    return {"live": ("LIVE", POS_C), "upcoming": ("UPCOMING", "#f5b93f"), "past": ("ENDED", GREY_C), "ended": ("ENDED", "#d28e05"),
            "final": ("FINAL", GREY_C)}.get(state)


def palette(names_in_order):
    out = {}
    for n in names_in_order:
        if n not in out:
            out[n] = CAT[len(out)] if len(out) < len(CAT) else "#7a7a7a"
    return out


def spec_text(spec) -> str:
    parts = []
    for sc in spec.get("sections", []):
        hdr = [c["h"] for c in sc["cols"]]
        rows = [[(r.get(c["k"])[0] if isinstance(r.get(c["k"]), (list, tuple)) else r.get(c["k"], "")) for c in sc["cols"]] for r in sc["rows"]]
        parts.append((f"**{sc['title']}**\n" if sc.get("title") else "") + table(hdr, rows))
    return "\n".join(parts)[:3900]


async def card(app, spec: dict, color=GOLD, components=None, update=False) -> Reply:
    spec["type"] = "card"
    spec.setdefault("min_w", 600)
    spec.setdefault("footer", f"Updated {clock(app, now())}")
    spec.setdefault("accent", "#%06x" % color)
    try:
        png = await app.charts.render(spec)
    except RuntimeError as e:
        log.warning("card render failed: %s", e)
        return Reply(embeds=[embed(spec["title"], (spec.get("subtitle") or "") + "\n" + spec_text(spec), color)], components=components, update=update)
    return Reply(embeds=[embed(image="attachment://card.png", color=color)], file=("card.png", png), components=components, update=update)


def page_is_update(o):
    return bool(o.get("_component"))


# ---------------------------------------------------------------- defaults ("smart" arguments)
def me_uid(app, ctx):
    r = app.db.one("SELECT uid FROM link WHERE duser=?", (ctx.user,))
    return r[0] if r else None


def player_arg(app, ctx, v):
    """-> (uid, error Reply|None)"""
    if v:
        uid = app.db.find_player(str(v))
        return (uid, None) if uid is not None else (None, err(f"Don't know a player called '{v}' yet. Use their Roblox user id."))
    uid = me_uid(app, ctx)
    if uid is None:
        return None, err("Pass a player, or link yourself once with `/link set` and I'll default to you.")
    return uid, None


def clan_arg(app, ctx, v):
    if v:
        return v, None
    uid = me_uid(app, ctx)
    if uid is not None:
        r = app.db.one("SELECT clan FROM player_pts WHERE uid=? ORDER BY ts DESC LIMIT 1", (uid,))
        if r:
            return r[0], None
    return None, err("Pass a clan, or link yourself with `/link set` (I then use your clan).")


async def events(app):
    rows = app.db.q("SELECT id,state,ends,codec FROM board WHERE ends IS NOT NULL")
    if rows:
        return [{"id": r[0], "state": r[1], "ends": r[2], "codec": r[3]} for r in rows]
    data = await app.api.boards()
    return [{"id": b["id"], "state": b["state"], "ends": b.get("scoringEndsAt"), "codec": b.get("codec")}
            for b in data["leaderboards"] if b.get("scoringEndsAt")]


async def board_meta(app, board: str):
    r = app.db.one("SELECT id,state,ends,codec FROM board WHERE id=? COLLATE NOCASE", (board,))
    if r:
        return {"id": r[0], "state": r[1], "ends": r[2], "codec": r[3]}
    data = await app.api.boards()
    for b in data["leaderboards"]:
        if b["id"].lower() == board.lower():
            return {"id": b["id"], "state": b["state"], "ends": b.get("scoringEndsAt"), "codec": b.get("codec")}
    return None


async def resolve_board(app, opt):
    """-> (meta|None, extra_live_count). No argument = the live event ending soonest, else the latest finished one."""
    if opt:
        return await board_meta(app, opt), 0
    ev = await events(app)
    live = sorted((e for e in ev if e["state"] == "live"), key=lambda e: e["ends"] or 0)
    if live:
        return live[0], len(live) - 1
    rest = sorted(ev, key=lambda e: (e["state"] == "ended", e["ends"] or 0), reverse=True)
    return (rest[0] if rest else None), 0


NO_EVENT = "No event leaderboard found right now. Pass `board:` (see `/event list all:true`)."


# ---------------------------------------------------------------- shared battle lookups
async def get_battle(app, bid_opt: str | None):
    if bid_opt:
        return bid_opt, await app.api.battle(bid_opt)
    ab = await app.api.active_battle()
    bid = ab and ab.get("configName")
    if not bid:
        r = app.db.one("SELECT id FROM battle ORDER BY start DESC LIMIT 1")
        bid = r[0] if r else None
    if not bid:
        return None, None
    return bid, await app.api.battle(bid)


def find_clan(bd, name: str):
    low = name.lower()
    for c in bd["topClans"]:
        if c["name"].lower() == low:
            return c
    return None


def state_icon(s):
    return {"live": "🟢", "upcoming": "🟡", "past": "🏁"}.get(s, "⚪")


def left_of(meta):
    f = meta.get("finishTime")
    return (f - now()) if (f and meta.get("state") == "live") else None


async def clan_contrib(app, bid, bd, clan: str):
    c = find_clan(bd, clan)
    name = c["name"] if c else clan
    js = await app.api.clan(name)
    info, contrib = (parse_clan(js, bid) if js else ({}, {}))
    if not contrib:
        contrib = {int(p["userId"]): p["points"] for p in bd.get("topPlayers", []) if p["clan"]["name"].lower() == name.lower()}
    return name, contrib, info


def chart_buttons(*specs):
    return row(*[button(lbl, cid) for lbl, cid in specs])


def head_for(app, meta, bid):
    st = meta["state"]
    left = left_of(meta)
    if st == "live":
        sub = f"Ends {clock(app, meta['finishTime'])} · lasts {dur(meta.get('durationSeconds'))}"
        tile = ["Time left", dur(left), "gold"]
    elif st == "upcoming":
        sub = f"Starts {clock(app, meta['startTime'])}"
        tile = ["Starts in", dur((meta.get("startTime") or now()) - now()), "gold"]
    else:
        sub = f"Ended {clock(app, meta['finishTime'])}"
        tile = ["Ended", dur(now() - (meta.get("finishTime") or now())) + " ago", "muted"]
    return sub, tile, badge_for(st)


# ============================================================ /battle
async def battle_status(app, ctx, o):
    bid, bd = await get_battle(app, o.get("battle"))
    if not bd:
        return err("No clan battle data available right now.")
    meta, st = bd["meta"], bd["stats"]
    sub, tile, badge = head_for(app, meta, bid)
    clans = bd["topClans"][:10]
    top = clans[0]["points"] or 1
    pal = palette([c["name"] for c in bd["topClans"]])
    rows, prev = [], None
    for c in clans:
        r = stats.clan_rate(app.db, bid, c["name"], c["points"])
        rows.append({**R(c["rank"]), "name": c["name"], "name_sub": f"{c.get('members', '?')}/{c.get('memberCapacity', '?')} members",
                     "pts": num(c["points"]), "pts_f": c["points"] / top, "pace": pace_cell(r),
                     "gap": "" if prev is None else "-" + num(prev - c["points"])})
        prev = c["points"]
    prow = [{**R(p["rank"]), "name": p["displayName"], "name_sub": p["clan"]["name"], "dot": pal.get(p["clan"]["name"], "#7a7a7a"),
             "pts": num(p["points"]), "pts_f": p["points"] / (bd["topPlayers"][0]["points"] or 1), "pace": pace_cell(stats.player_rate(app.db, bid, int(p["userId"]), p["points"]))}
            for p in bd.get("topPlayers", [])[:5]]
    spec = {"title": meta.get("title") or bid, "subtitle": sub, "badge": badge,
            "stats": [["Total points", num(st["totalClanPoints"])], ["Clans", full(st["participatingClans"])],
                      ["Contributors", full(st["totalContributors"])], tile],
            "sections": [{"title": "Top clans", "cols": [RANK, c_text("Clan"), c_bar("Points"), c_num("pace", "Pace"), c_mut("gap", "Gap")], "rows": rows},
                         {"title": "Top players", "cols": [RANK, c_text("Player"), c_bar("Points"), c_num("pace", "Pace"), c_mut("gap", "")], "rows": prow}],
            "notes": ["Pace = points per hour over the last hour (from when the bot started watching)"]}
    return await card(app, spec, GOLD, [chart_buttons(("📈 Race chart", f"g|race|{bid}"), ("⚡ Pace chart", f"g|pace|{bid}"), ("👥 Player chart", f"g|aplayers|{bid}"))])


async def battle_top(app, ctx, o, page=None, bid_opt=None):
    page = int(page or o.get("page") or 1)
    bid, bd = await get_battle(app, bid_opt or o.get("battle"))
    if not bd:
        return err("No clan battle data available right now.")
    meta = bd["meta"]
    sub, _, badge = head_for(app, meta, bid)
    clans = bd["topClans"]
    pages = max(1, -(-len(clans) // PER))
    page = min(max(1, page), pages)
    top = clans[0]["points"] or 1
    rows = []
    for c in clans[(page - 1) * PER: page * PER]:
        r = stats.clan_rate(app.db, bid, c["name"], c["points"])
        above = clans[c["rank"] - 2]["points"] - c["points"] if c["rank"] > 1 else None
        rows.append({**R(c["rank"]), "name": c["name"], "name_sub": f"{c.get('members', '?')}/{c.get('memberCapacity', '?')} members",
                     "pts": num(c["points"]), "pts_f": c["points"] / top, "pace": pace_cell(r), "gap": "" if above is None else "-" + num(above)})
    spec = {"title": f"{meta.get('title') or bid} — clans", "subtitle": f"{sub} · page {page}/{pages} · {len(clans)} clans", "badge": badge,
            "sections": [{"cols": [RANK, c_text("Clan"), c_bar("Points"), c_num("pace", "Pace"), c_mut("gap", "Gap")], "rows": rows}],
            "notes": ["Gap = distance to the clan above"]}
    pg = pager("bt", page, pages, bid)
    return await card(app, spec, GOLD, [x for x in (pg, chart_buttons(("📈 Race chart", f"g|race|{bid}"))) if x], update=page_is_update(o))


async def battle_clan(app, ctx, o):
    clan_in, e = clan_arg(app, ctx, o.get("clan"))
    if e:
        return e
    bid, bd = await get_battle(app, o.get("battle"))
    if not bd:
        return err("No clan battle data available right now.")
    meta, st = bd["meta"], bd["stats"]
    sub, _, badge = head_for(app, meta, bid)
    c = find_clan(bd, clan_in)
    name, contrib, info = await clan_contrib(app, bid, bd, clan_in)
    if not c and not contrib:
        return err(f"Clan '{clan_in}' isn't in the top {len(bd['topClans'])} of this battle (and no data found).")
    names = bname(app, contrib)
    pts = c["points"] if c else sum(contrib.values())
    total = st.get("totalClanPoints") or 1
    left = left_of(meta)
    r1, r6 = stats.clan_rate(app.db, bid, name, pts, 3600), stats.clan_rate(app.db, bid, name, pts, 6 * 3600)
    proj = stats.projection(pts, r6 if r6 is not None else r1, left)
    notes = []
    if c:
        clans = bd["topClans"]
        if c["rank"] > 1:
            ahead = clans[c["rank"] - 2]
            gap = ahead["points"] - pts
            eta = stats.eta_to_overtake(gap, r1, stats.clan_rate(app.db, bid, ahead["name"], ahead["points"]))
            notes.append(f"Ahead: #{ahead['rank']} {ahead['name']} by {num(gap)}" + (f" — catch-up ETA ~{dur(eta)}" if eta else ""))
        if c["rank"] < len(clans):
            beh = clans[c["rank"]]
            notes.append(f"Behind: #{beh['rank']} {beh['name']} by {num(pts - beh['points'])}")
    srt = sorted(contrib.items(), key=lambda kv: -kv[1])
    tot_c = sum(contrib.values()) or 1
    extra = []
    if srt:
        extra.append(f"top-3 hold {pct(sum(p for _, p in srt[:3]) / tot_c, 0)}")
        extra.append(f"median {num(sorted(p for _, p in srt)[len(srt) // 2])}")
    members = len(info.get("members", [])) if info else None
    if members:
        extra.append(f"{max(0, members - len(contrib))} of {members} members scored 0")
    if extra:
        notes.append("Insights: " + " · ".join(extra))
    rows = []
    for i, (uid, p) in enumerate(srt[:12], 1):
        rows.append({**R(i), "name": nm(names, uid, 22), "pts": num(p), "pts_f": p / (srt[0][1] or 1), "share": pct(p / tot_c, 1),
                     "pace": pace_cell(stats.player_rate(app.db, bid, uid, p))})
    spec = {"title": name, "subtitle": f"{meta.get('title') or bid} · {sub}", "badge": badge,
            "stats": [["Place", f"#{c['rank']}" if c else "—"], ["Points", num(pts)], ["Pace (1h)", (num(r1) + "/h") if r1 else "—", "pos" if r1 else None],
                      ["Projected final", ("~" + num(proj)) if proj else "—", "gold" if proj else None]],
            "sections": [{"title": f"Contributors · {pct(pts / total, 1)} of all clan points", "cols": [RANK, c_text("Player"), c_bar("Points"), c_mut("share", "Share"), c_num("pace", "Pace")],
                          "rows": rows or [{"name": "No per-player data yet"}]}],
            "notes": notes}
    return await card(app, spec, GOLD, [chart_buttons(("👥 Player chart", f"g|cplayers|{bid}|{name}"), ("📈 Race chart", f"g|race|{bid}"))])


async def battle_players(app, ctx, o, page=None, bid_opt=None, clan_opt=None):
    page = int(page or o.get("page") or 1)
    clan_opt = clan_opt if clan_opt is not None else o.get("clan")
    bid, bd = await get_battle(app, bid_opt or o.get("battle"))
    if not bd:
        return err("No clan battle data available right now.")
    sub, _, badge = head_for(app, bd["meta"], bid)
    total = bd["stats"].get("totalClanPoints") or 1
    if clan_opt:
        name, contrib, _ = await clan_contrib(app, bid, bd, clan_opt)
        if not contrib:
            return err(f"No contribution data for '{clan_opt}'.")
        ranked = sorted(contrib.items(), key=lambda kv: -kv[1])
        names = bname(app, [u for u, _ in ranked])
        ctot = sum(contrib.values()) or 1
        items = [(i + 1, u, nm(names, u, 22), p, name, p / ctot) for i, (u, p) in enumerate(ranked)]
        title, shr = f"{name} — players", "share of clan"
    else:
        pl = bd.get("topPlayers", [])
        items = [(p["rank"], int(p["userId"]), p["displayName"], p["points"], p["clan"]["name"], p["points"] / total) for p in pl]
        title, shr = "Top players — all clans", "share of all"
    pages = max(1, -(-len(items) // PER))
    page = min(max(1, page), pages)
    pal = palette([i[4] for i in items])
    lead = items[0][3] or 1
    rows = []
    for rk, uid, nme, p, cl, sh in items[(page - 1) * PER: page * PER]:
        r = {**R(rk), "name": nme, "pts": num(p), "pts_f": p / lead, "share": pct(sh, 2), "pace": pace_cell(stats.player_rate(app.db, bid, uid, p))}
        if not clan_opt:
            r["name_sub"], r["dot"] = cl, pal.get(cl, "#7a7a7a")
        rows.append(r)
    spec = {"title": title, "subtitle": f"{bd['meta'].get('title') or bid} · page {page}/{pages} · {len(items)} players", "badge": badge,
            "sections": [{"cols": [RANK, c_text("Player"), c_bar("Points"), c_mut("share", "Share"), c_num("pace", "Pace")], "rows": rows}],
            "notes": [f"Share = {shr}" + (" · top 200 contributors" if not clan_opt else "")]}
    pg = pager("bp", page, pages, f"{bid}~{clan_opt or ''}")
    btn = chart_buttons(("📊 Chart", f"g|cplayers|{bid}|{clan_opt}" if clan_opt else f"g|aplayers|{bid}"))
    return await card(app, spec, BLUE, [x for x in (pg, btn) if x], update=page_is_update(o))


async def battle_player(app, ctx, o):
    uid, e = player_arg(app, ctx, o.get("player"))
    if e:
        return e
    bid, bd = await get_battle(app, o.get("battle"))
    if not bd:
        return err("No clan battle data available right now.")
    sub, _, badge = head_for(app, bd["meta"], bid)
    p = next((x for x in bd.get("topPlayers", []) if int(x["userId"]) == uid), None)
    last = app.db.one("SELECT clan,pts FROM player_pts WHERE b=? AND uid=? ORDER BY ts DESC LIMIT 1", (bid, uid))
    if not p and not last:
        return err(f"No battle data for {app.db.name(uid)} in {bid} (outside the tracked clans?).")
    pts = p["points"] if p else last[1]
    clan = p["clan"]["name"] if p else last[0]
    names = bname(app, [uid])
    r1, r6 = stats.player_rate(app.db, bid, uid, pts, 3600), stats.player_rate(app.db, bid, uid, pts, 6 * 3600)
    _, contrib, _ = await clan_contrib(app, bid, bd, clan)
    in_clan = "—"
    if contrib and uid in contrib:
        order = sorted(contrib.values(), reverse=True)
        in_clan = f"#{order.index(contrib[uid]) + 1} of {len(order)}"
    spec = {"title": nm(names, uid, 30), "subtitle": f"{clan} · {bd['meta'].get('title') or bid}", "badge": badge,
            "stats": [["Points", num(pts)], ["Overall rank", f"#{p['rank']}" if p else "—"], ["In clan", in_clan],
                      ["Pace (1h)", (num(r1) + "/h") if r1 else "—", "pos" if r1 else None]],
            "notes": [f"{pct(pts / (bd['stats'].get('totalClanPoints') or 1), 2)} of all clan points" + (f" · 6h pace {num(r6)}/h" if r6 else ""), f"Roblox id {uid}"]}
    return await card(app, spec, BLUE, [chart_buttons(("📈 History", f"g|bplayer|{bid}|{uid}"))])


async def battle_compare(app, ctx, o, bid_opt=None):
    bid, bd = await get_battle(app, bid_opt or o.get("battle"))
    if not bd:
        return err("No clan battle data available right now.")
    sub, _, badge = head_for(app, bd["meta"], bid)
    a, b = find_clan(bd, o["clan"]), find_clan(bd, o["other"])
    if not a or not b:
        return err("Both clans must be in the battle's top 100.")
    left = left_of(bd["meta"])
    ra, rb = stats.clan_rate(app.db, bid, a["name"], a["points"]), stats.clan_rate(app.db, bid, b["name"], b["points"])
    lead, trail = (a, b) if a["points"] >= b["points"] else (b, a)
    rl, rt = (ra, rb) if lead is a else (rb, ra)
    gap = lead["points"] - trail["points"]
    eta = stats.eta_to_overtake(gap, rt, rl)
    verdict = ["ETA", "not closing", "muted"]
    if eta:
        verdict = ["Overtake ETA", dur(eta), "pos" if (left and eta < left) else "neg"]
    top = max(a["points"], b["points"]) or 1
    rows = [{**R(c["rank"]), "name": c["name"], "pts": num(c["points"]), "pts_f": c["points"] / top, "pace": pace_cell(r)} for c, r in ((a, ra), (b, rb))]
    spec = {"title": f"{a['name']} vs {b['name']}", "subtitle": bd["meta"].get("title") or bid, "badge": badge,
            "stats": [["Leader", lead["name"]], ["Gap", num(gap)], ["Gap %", pct(gap / max(1, lead["points"]), 1)], verdict],
            "sections": [{"cols": [RANK, c_text("Clan"), c_bar("Points"), c_num("pace", "Pace")], "rows": rows, "medals": False}],
            "notes": ["Overtake ETA = linear extrapolation of the last hour's pace" + (" · green = before the battle ends" if left else "")]}
    return await card(app, spec, PURPLE, [chart_buttons(("📈 Compare chart", f"g|cmp|{bid}|{a['name']}|{b['name']}"))])


async def battle_history(app, ctx, o):
    rows = app.db.q("SELECT id,title,start,finish,state,total FROM battle ORDER BY start DESC LIMIT 8")
    if not rows:
        return err("No battles recorded yet — the collector needs a poll or two.")
    out = []
    for bid, title, start, finish, state, total in rows:
        top = stats.latest_clans(app.db, bid)[:3]
        podium = " · ".join(f"{'🥇🥈🥉'[i]} {c} {num(p)}" for i, (c, p) in enumerate(top)) or "—"
        out.append(f"**{title or bid}** {state_icon(state)}\n{dts(start, 'd')} → {dts(finish, 'd')} · total {num(total)}\n{podium}")
    return Reply(embeds=[embed("📜 Recorded battles", "\n\n".join(out), GOLD)])


# ============================================================ /clan
async def clan_info(app, ctx, o):
    name_in, e = clan_arg(app, ctx, o.get("clan"))
    if e:
        return e
    js = await app.api.clan(name_in)
    if not js:
        return err(f"Clan '{name_in}' not found (names are case-sensitive; use the autocomplete).")
    name = js.get("Name", name_in)
    info, _ = parse_clan(js, "")
    names = bname(app, [info["owner"]] if info["owner"] else [])
    perm_counts: dict[int, int] = {}
    for _, pl, _j in info["members"]:
        perm_counts[pl] = perm_counts.get(pl, 0) + 1
    roles = ", ".join(f"L{k}×{v}" for k, v in sorted(perm_counts.items(), reverse=True)[:5]) or "—"
    f = [("Members", f"{len(info['members'])}/{info['cap'] or '?'}", 1), ("Level", str(info["level"] or "—"), 1),
         ("Country", info["country"] or "—", 1), ("Created", dts(info["created"], "D"), 1),
         ("Owner", nm(names, info["owner"], 24) if info["owner"] else "—", 1),
         ("Medals", f"🥇{info['gold']} 🥈{info['silver']} 🥉{info['bronze']}", 1),
         ("Diamonds deposited", num(info["diamonds"]) if info["diamonds"] is not None else "—", 1),
         ("Permission levels", roles, 1), ("Last kick", dts(info["kick"]), 1)]
    bid = app.db.one("SELECT id FROM battle ORDER BY start DESC LIMIT 1")
    comps = []
    if bid:
        c = app.db.one("SELECT pts FROM clan_pts WHERE b=? AND clan=? ORDER BY ts DESC LIMIT 1", (bid[0], name))
        if c:
            f.append(("Latest battle", f"{num(c[0])} pts in {bid[0]}", 0))
        comps = [chart_buttons(("⚔️ Battle details", f"c|battle|{name}"), ("👥 Members", f"cm|1|{name}"))]
    e_ = embed(f"🛡️ {name}", (info["desc"] or "")[:300], BLUE, fields=f, thumb=icon_url(app.cfg.api_base, info["icon"]))
    return Reply(embeds=[e_], components=comps or None)


async def clan_top(app, ctx, o, page=None, sort=None):
    page = int(page or o.get("page") or 1)
    sort = sort or o.get("sort") or "Points"
    try:
        data = await app.api.clans(page, PER, sort, "desc")
    except ApiError:
        sort = "Points"
        data = await app.api.clans(page, PER, sort, "desc")
    total = await app.api.get_or_none("/api/clansTotal", ttl=600)
    lead = max([c.get("Points") or 0 for c in data] + [1])
    pal_rows = []
    for i, c in enumerate(data):
        pal_rows.append({**R((page - 1) * PER + i + 1), "name": c["Name"], "name_sub": f"{c['Members']}/{c['MemberCapacity']} members",
                         "pts": num(c["Points"]), "pts_f": (c.get("Points") or 0) / lead, "dia": num(c.get("DepositedDiamonds"))})
    pages = max(1, -(-(total or len(data)) // PER))
    spec = {"title": "All-time clans", "subtitle": f"Sorted by {sort} · page {page}/{min(pages, 500)} · {full(total)} clans",
            "sections": [{"cols": [RANK, c_text("Clan", 230), c_bar("Points"), c_num("dia", "Diamonds", 120)], "rows": pal_rows}]}
    pg = pager("ct", page, min(pages, 500), sort)
    return await card(app, spec, BLUE, [pg] if pg else None, update=page_is_update(o))


def time_ago(ts):
    return "—" if not ts else dur(now() - ts) + " ago"


async def clan_members(app, ctx, o, page=None, clan_opt=None):
    page = int(page or o.get("page") or 1)
    name_in, e = clan_arg(app, ctx, clan_opt or o.get("clan"))
    if e:
        return e
    js = await app.api.clan(name_in)
    if not js:
        return err(f"Clan '{name_in}' not found.")
    bid, bd = await get_battle(app, None)
    info, contrib = parse_clan(js, bid or "")
    if not contrib and bd:
        contrib = {int(p["userId"]): p["points"] for p in bd.get("topPlayers", []) if p["clan"]["name"].lower() == name_in.lower()}
    mem = sorted(info["members"], key=lambda m: (-contrib.get(m[0], 0), -m[1]))
    names = bname(app, [m[0] for m in mem])
    pages = max(1, -(-len(mem) // PER))
    page = min(max(1, page), pages)
    lead = max(list(contrib.values()) + [1])
    rows = []
    for i, m in enumerate(mem[(page - 1) * PER: page * PER]):
        rows.append({**R((page - 1) * PER + i + 1), "name": nm(names, m[0], 22), "pts": num(contrib.get(m[0], 0)), "pts_f": contrib.get(m[0], 0) / lead,
                     "perm": f"L{m[1]}", "joined": time_ago(m[2])})
    zero = sum(1 for m in mem if not contrib.get(m[0]))
    spec = {"title": f"{js.get('Name', name_in)} — roster", "subtitle": f"{len(mem)} members · {zero} with 0 battle points · page {page}/{pages}",
            "sections": [{"cols": [RANK, c_text("Player", 190), c_bar("Battle pts", w=150), c_mut("perm", "Perm", 60), c_mut("joined", "Joined", 110)], "rows": rows, "medals": False}]}
    pg = pager("cm", page, pages, name_in)
    return await card(app, spec, BLUE, [pg] if pg else None, update=page_is_update(o))


# ============================================================ /event
async def event_list(app, ctx, o):
    data = await app.api.boards()
    order = {"live": 0, "ended": 1, "final": 2, "inactive": 3}
    t = now()
    colors = {"live": POS_C, "ended": "#d28e05", "final": GREY_C, "inactive": "#5d5d5d"}
    rows = []
    for b in sorted(data["leaderboards"], key=lambda b: (order.get(b["state"], 9), -(b.get("scoringEndsAt") or 0))):
        if not o.get("all") and (b["state"] == "inactive" or b.get("scoringEndsAt") is None):
            continue
        end = b.get("scoringEndsAt")
        when = "—" if not end else (f"in {dur(end - t)}" if end > t else f"{dur(t - end)} ago")
        rows.append({"name": b["id"], "name_sub": b["state"], "dot": colors.get(b["state"], GREY_C), "ends": when})
    if not rows:
        return Reply(embeds=[embed("🏆 Leaderboards", "No event boards right now. Use `all: true` to list permanent boards.", GREY)])
    spec = {"title": "Event leaderboards", "subtitle": f"{sum(1 for r in rows if r['name_sub'] == 'live')} live · green = live, amber = scoring closed, grey = final",
            "sections": [{"cols": [c_text("Board", 340), c_num("ends", "Ends", 140)], "rows": rows[:25]}]}
    return await card(app, spec, BLUE)


def _board_frac(style, v, lead, div):
    if style == "inverted":
        t, lt = (INT_MAX - v) / max(1, div), (INT_MAX - lead) / max(1, div)
        return lt / t if t > 0 else 0
    return v / lead if lead else 0


async def event_top(app, ctx, o, page=None, board_opt=None):
    page = int(page or o.get("page") or 1)
    meta, others = await resolve_board(app, board_opt or o.get("board"))
    if not meta:
        return err(NO_EVENT)
    d = await app.api.board(meta["id"], page, PER)
    if not d:
        return err(f"Board '{meta['id']}' has no standings yet.")
    lb, ents = d["leaderboard"], d["entries"]
    style = board_style(lb["id"], lb.get("codec"), ents[0]["Value"] if ents else None)
    div = app.cfg.speedrun_divisor
    if page == 1 and ents:
        lead = ents[0]["Value"]
    else:
        first = await app.api.board(lb["id"], 1, 1, d["source"])
        lead = first["entries"][0]["Value"] if first and first["entries"] else (ents[0]["Value"] if ents else 1)
    rows = []
    for e_ in ents:
        uid = e_.get("UserID")
        r = stats.board_rate(app.db, lb["id"], uid, e_["Value"]) if (d["source"] == "live" and uid and style == "plain") else None
        rows.append({**R(e_["Rank"]), "name": e_.get("DisplayName") or e_.get("Name") or str(uid), "pts": board_value(style, e_["Value"], div),
                     "pts_f": _board_frac(style, e_["Value"], lead, div), "pace": pace_cell(r) if style == "plain" else ["", None]})
    pages = max(1, -(-d["total"] // PER))
    left = (lb["scoringEndsAt"] - now()) if lb.get("scoringEndsAt") else None
    tile = ["Time left", dur(left), "gold"] if left and left > 0 else ["State", lb["state"], "muted"]
    sub = f"{lb['state']} · {d['source']} data · page {page}/{pages}" + (f" · {others} other live event(s) — pick with board:" if others else "")
    notes = {"inverted": ["Speedrun board: time in seconds (unit assumed, see SPEEDRUN_DIVISOR)"], "race": ["* = encoded Race value, shown raw"]}.get(style, [])
    spec = {"title": lb["id"], "subtitle": sub, "badge": badge_for(lb["state"]), "accent": "#338ced",
            "stats": [["Leader", board_value(style, lead, div)], ["Players ranked", full(d["total"])], tile],
            "sections": [{"cols": [RANK, c_text("Player", 210), c_bar("Value", w=180), c_num("pace", "Pace", 100)], "rows": rows}], "notes": notes}
    pg = pager("et", page, pages, lb["id"])
    return await card(app, spec, BLUE, [x for x in (pg, chart_buttons(("📈 Top-8 chart", f"g|etop|{lb['id']}"), ("🎯 Cutoffs", f"g|ecut|{lb['id']}"))) if x],
                      update=page_is_update(o))


async def event_player(app, ctx, o):
    uid, e = player_arg(app, ctx, o.get("player"))
    if e:
        return e
    meta, _ = await resolve_board(app, o.get("board"))
    if not meta:
        return err(NO_EVENT)
    d = await app.api.board_player(meta["id"], uid)
    if not d:
        return err(f"{app.db.name(uid)} isn't on {meta['id']}'s visible standings (the API keeps roughly the top 10,000).")
    ent, board = d["entry"], d["leaderboard"]
    style = board_style(board, meta["codec"], ent["Value"])
    div = app.cfg.speedrun_divisor
    rank = ent["Rank"]
    win = await app.api.board(board, (rank - 1) // 5 + 1, 5, d["source"])
    wents = win["entries"] if win else [ent]
    lead = (await app.api.board(board, 1, 1, d["source"]))
    lead_v = lead["entries"][0]["Value"] if lead and lead["entries"] else ent["Value"]
    rows = []
    for x in wents:
        rows.append({**R(x["Rank"]), "name": x.get("DisplayName") or x.get("Name") or str(x.get("UserID")), "pts": board_value(style, x["Value"], div),
                     "pts_f": _board_frac(style, x["Value"], lead_v, div), "hl": x.get("UserID") == uid})
    r1 = stats.board_rate(app.db, board, uid, ent["Value"]) if style == "plain" else None
    to10 = None
    if style == "plain" and rank > 10:
        c = app.db.one("SELECT val FROM lb_cut WHERE board=? AND rank=10 ORDER BY ts DESC LIMIT 1", (board,))
        to10 = c and c[0] - ent["Value"]
    names = bname(app, [uid])
    left = (meta["ends"] - now()) if meta["ends"] else None
    spec = {"title": nm(names, uid, 30), "subtitle": f"{board} · {d['source']} data" + (f" · ends in {dur(left)}" if left and left > 0 else ""),
            "badge": badge_for(meta["state"]), "accent": "#338ced",
            "stats": [["Rank", f"#{rank}"], ["Value", board_value(style, ent["Value"], div)], ["Pace (1h)", (num(r1) + "/h") if r1 else "—", "pos" if r1 else None],
                      ["To top 10", ("+" + num(to10)) if to10 else ("in top 10" if rank <= 10 else "—"), "gold"]],
            "sections": [{"title": "Around you", "cols": [RANK, c_text("Player", 230), c_bar("Value", w=190)], "rows": rows}],
            "notes": [f"Roblox id {uid}"]}
    return await card(app, spec, BLUE, [chart_buttons(("📈 History", f"g|eplayer|{board}|{uid}"))])


async def event_cutoffs(app, ctx, o):
    meta, _ = await resolve_board(app, o.get("board"))
    if not meta:
        return err(NO_EVENT)
    d = await app.api.board(meta["id"], 1, 100, "live")
    if not d or not d["entries"]:
        return err("No live standings for that board.")
    ents = d["entries"]
    style = board_style(meta["id"], meta["codec"], ents[0]["Value"])
    div = app.cfg.speedrun_divisor
    left = (meta["ends"] - now()) if meta["ends"] else None
    lead = ents[0]["Value"]
    rows = []
    for r in (1, 3, 10, 25, 50, 100):
        if len(ents) >= r:
            e_ = ents[r - 1]
            pr = stats.cut_rate(app.db, meta["id"], r, e_["Value"]) if style == "plain" else None
            proj = stats.projection(e_["Value"], pr, left) if (pr is not None and left and left > 0) else None
            rows.append({"rank": f"#{r}", "name": e_.get("DisplayName") or e_.get("Name") or "?", "pts": board_value(style, e_["Value"], div),
                         "pts_f": _board_frac(style, e_["Value"], lead, div), "pace": pace_cell(pr) if style == "plain" else ["", None],
                         "proj": num(proj) if proj else "—"})
    spec = {"title": f"{meta['id']} — cutoffs", "subtitle": "what it takes to hold each rank right now", "badge": badge_for(meta["state"]), "accent": "#338ced",
            "stats": [["#1", board_value(style, lead, div)], ["#10", board_value(style, ents[9]["Value"], div) if len(ents) >= 10 else "—"],
                      ["#100", board_value(style, ents[99]["Value"], div) if len(ents) >= 100 else "—"], ["Time left", dur(left) if left and left > 0 else "—", "gold"]],
            "sections": [{"cols": [{"k": "rank", "h": "Rank", "w": 60, "t": "num", "a": "c"}, c_text("Held by", 170), c_bar("Value", w=170), c_num("pace", "Pace", 95), c_mut("proj", "Proj. final", 105)],
                          "rows": rows}],
            "notes": ["Projection = current pace extrapolated to the end (an estimate)"]}
    return await card(app, spec, BLUE, [chart_buttons(("📈 Cutoff chart", f"g|ecut|{meta['id']}"))])


# ============================================================ /league
async def league_top(app, ctx, o, page=None, sort=None):
    page = int(page or o.get("page") or 1)
    sort = sort or o.get("sort") or "Points"
    d = await app.api.leagues(page, PER, sort)
    lead = max([l.get("Points") or 0 for l in d["leagues"]] + [1])
    rows = [{**R((page - 1) * PER + i + 1), "name": l["Name"], "name_sub": f"{l['Members']}/{l['MemberCapacity']} members", "pts": num(l["Points"]),
             "pts_f": (l.get("Points") or 0) / lead} for i, l in enumerate(d["leagues"])]
    pages = max(1, min(-(-d["total"] // PER), 10000))
    spec = {"title": "Leagues", "subtitle": f"Sorted by {sort} · page {page}/{pages} · {full(d['total'])} leagues",
            "sections": [{"cols": [RANK, c_text("League", 260), c_bar("Points", w=190)], "rows": rows}]}
    pg = pager("lt", page, pages, sort)
    return await card(app, spec, BLUE, [pg] if pg else None, update=page_is_update(o))


async def league_info(app, ctx, o):
    d = await app.api.league(o["name"])
    if not d:
        return err("League not found.")
    contrib = d.get("PointContributions", [])[:8]
    rows = [[trunc(c["DisplayName"], 16), num(c["Points"])] for c in contrib]
    e = embed(f"🥇 {d['Name']}", f"**Points:** {full(d['Points'])} · **Level:** {d.get('Level')} · created {dts(d.get('Created'), 'D')}\n"
              f"**Owner:** {d['Owner'].get('DisplayName')} · **Members:** {len(d['Members']) + 1}/{d['MemberCapacity']}", BLUE,
              fields=[("Top contributors", table(["player", "points"], rows, "lr") if rows else "—", 0)], thumb=icon_url(app.cfg.api_base, d.get("Icon")))
    return Reply(embeds=[e])


# ============================================================ /releases
def release_embed(rw):
    v, pub, imp, added, changed, summ = rw
    s = jloads(summ) if summ else {"c": {}}
    f = []
    for coll, dd in sorted(s.get("c", {}).items(), key=lambda kv: -kv[1].get("na", 0))[:8]:
        txt = ""
        if dd.get("a"):
            txt += "**New:** " + ", ".join(dd["a"][:8]) + (f" +{dd['na'] - 8}" if dd["na"] > 8 else "")
        if dd.get("ch"):
            txt += ("\n" if txt else "") + "**Changed:** " + ", ".join(dd["ch"][:6]) + (f" +{dd['nc'] - 6}" if dd["nc"] > 6 else "")
        f.append((f"{coll} (+{dd['na']} / ~{dd['nc']})", txt or "—", 0))
    return embed(f"🆕 Update v{v}", f"{full(added)} added · {full(changed)} changed · published {pub or imp}", PURPLE, fields=f, thumb=s.get("icon"))


async def releases_latest(app, ctx, o):
    r = app.db.one("SELECT version,published,imported,added,changed,summary FROM release ORDER BY version DESC LIMIT 1")
    if not r:
        d = await app.api.releases(1)
        if not d["releases"]:
            return err("No releases found.")
        x = d["releases"][0]
        return Reply(embeds=[embed(f"🆕 Update v{x['version']}", f"{x['added']} added · {x['changed']} changed · {x.get('publishedAt')}", PURPLE)])
    return Reply(embeds=[release_embed(r)])


async def releases_list(app, ctx, o):
    d = await app.api.releases(10)
    rows = [[f"v{r['version']}", (r.get("publishedAt") or r.get("importedAt") or "")[:16].replace("T", " "), r["added"], r["changed"]] for r in d["releases"]]
    return Reply(embeds=[embed("🆕 Recent updates", table(["ver", "published (UTC)", "added", "changed"], rows, "llrr"), PURPLE)])


# ============================================================ /link
async def link_set(app, ctx, o):
    uid = app.db.find_player(o["player"])
    if uid is None:
        return err("Unknown player — use your Roblox user id (the number in your profile URL).")
    app.db.run("INSERT INTO link(duser,uid,upd) VALUES(?,?,?) ON CONFLICT(duser) DO UPDATE SET uid=excluded.uid, upd=excluded.upd", (ctx.user, uid, now()))
    app.names.want([uid])
    return Reply(embeds=[embed("🔗 Linked", f"You are **{app.db.name(uid)}** (`{uid}`). `/battle player`, `/battle clan`, `/event player`, `/graph player` "
                                         "and friends now default to you — no typing needed.", GREEN)], ephemeral=True)


async def link_show(app, ctx, o):
    uid = me_uid(app, ctx)
    return Reply(embeds=[embed("🔗 Link", f"Linked to **{app.db.name(uid)}** (`{uid}`)." if uid else "Not linked. Use `/link set`.", BLUE)], ephemeral=True)


async def link_clear(app, ctx, o):
    app.db.run("DELETE FROM link WHERE duser=?", (ctx.user,))
    return Reply(embeds=[embed("Unlinked", color=GREY)], ephemeral=True)


# ============================================================ notifications
def need_admin(ctx):
    if not ctx.guild:
        return err("Use this inside a server.")
    if not (ctx.perms & 0x28):
        return err("You need the Manage Server permission.")
    return None


async def notify_set(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    kinds = list(KINDS) if o["kind"] == "all" else [o["kind"]]
    t = now()
    for k in kinds:
        app.db.run("INSERT INTO sub(guild,kind,channel,role,upd) VALUES(?,?,?,?,?) ON CONFLICT(guild,kind) DO UPDATE SET "
                   "channel=excluded.channel, role=excluded.role, upd=excluded.upd", (ctx.guild, k, o["channel"], o.get("role") or "", t))
    return Reply(embeds=[embed("✅ Notifications set", f"{', '.join(kinds) if len(kinds) < 4 else 'all types'} → <#{o['channel']}>" + (f" (pings <@&{o['role']}>)" if o.get("role") else ""), GREEN)], ephemeral=True)


async def notify_remove(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    kinds = list(KINDS) if o["kind"] == "all" else [o["kind"]]
    for k in kinds:
        app.db.run("INSERT INTO sub(guild,kind,channel,role,upd) VALUES(?,?,'','',?) ON CONFLICT(guild,kind) DO UPDATE SET channel='', role='', upd=excluded.upd", (ctx.guild, k, now()))
    return Reply(embeds=[embed("🗑️ Removed", ", ".join(kinds) if len(kinds) < 4 else "all types", GREY)], ephemeral=True)


async def notify_list(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    rows = {r[0]: r for r in app.db.q("SELECT kind,channel,role FROM sub WHERE guild=? AND channel!=''", (ctx.guild,))}
    lines = [f"{'✅' if k in rows else '▫️'} **{k}** — {KINDS[k]}" + (f" → <#{rows[k][1]}>" + (f" <@&{rows[k][2]}>" if rows[k][2] else "") if k in rows else "") for k in KINDS]
    return Reply(embeds=[embed("🔔 Notifications", "\n".join(lines), BLUE)], ephemeral=True)


async def notify_test(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    n = 0
    for _, ch, role in app.notifier.targets("maintenance", ctx.guild):
        try:
            await app.rest.post_message(ch, {"embeds": [embed("🔔 Test notification", "If you can read this, notifications work.", GREEN)]})
            n += 1
        except Exception as e:  # noqa: BLE001
            return err(f"Couldn't post to <#{ch}>: {e}")
    return Reply(embeds=[embed(f"Sent {n} test message(s)" if n else "No `maintenance` channel configured — use /notify set", color=GREEN if n else GREY)], ephemeral=True)


async def watch_clan(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    if app.db.one("SELECT COUNT(*) FROM watch WHERE guild=?", (ctx.guild,))[0] >= 15:
        return err("Watchlist limit is 15 per server (keeps API usage low).")
    app.db.run("INSERT INTO watch(guild,kind,target,extra,upd) VALUES(?,?,?,?,?) ON CONFLICT(guild,kind,target) DO UPDATE SET upd=excluded.upd", (ctx.guild, "clan", o["clan"], "", now()))
    return Reply(embeds=[embed(f"👀 Watching clan {o['clan']}", "Enable `clan_rank` via /notify set to get overtakes. Its roster is now tracked every poll.", GREEN)], ephemeral=True)


async def watch_player(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    uid = app.db.find_player(o["player"])
    if uid is None:
        return err("Unknown player — use a Roblox user id.")
    app.db.run("INSERT INTO watch(guild,kind,target,extra,upd) VALUES(?,?,?,?,?) ON CONFLICT(guild,kind,target) DO UPDATE SET extra=excluded.extra, upd=excluded.upd", (ctx.guild, "player", str(uid), o.get("board") or "", now()))
    return Reply(embeds=[embed(f"👀 Watching {app.db.name(uid)}", "Enable `player_rank` via /notify set.", GREEN)], ephemeral=True)


async def watch_list(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    rows = app.db.q("SELECT kind,target,extra FROM watch WHERE guild=? AND kind!=''", (ctx.guild,))
    lines = [f"{'🛡️' if k == 'clan' else '🧑'} {t if k == 'clan' else app.db.name(int(t))}" + (f" · {x}" if x else "") for k, t, x in rows]
    return Reply(embeds=[embed("👀 Watchlist", "\n".join(lines) or "Empty.", BLUE)], ephemeral=True)


async def watch_remove(app, ctx, o):
    if (x := need_admin(ctx)):
        return x
    t = o["target"]
    app.db.run("DELETE FROM watch WHERE guild=? AND (target=? COLLATE NOCASE)", (ctx.guild, t))
    return Reply(embeds=[embed("Removed", t, GREY)], ephemeral=True)


# ============================================================ /status /help
def rss_mb():
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1048576
    except Exception:  # noqa: BLE001
        pass
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576
    except Exception:  # noqa: BLE001
        return None


async def status(app, ctx, o):
    t = now()
    c = app.collector
    peers = "\n".join(f"{'🟢' if t - p['ok'] <= app.cfg.failover_after else '🔴'} {p['name'] or u} (prio {p['prio']})" for u, p in app.cluster.peers.items()) or "none"
    r = rss_mb()
    gw = getattr(app, "_gw", None)
    f = [("Node", f"**{app.cfg.node_name}** (prio {app.cfg.node_priority}) — **{app.cluster.role().upper()}**" + (f" · gateway {'🟢' if gw.connected else '🔴'}" if gw else ""), 0),
         ("Peers", peers, 0),
         ("Upstream API", f"last ok {dts(app.api.last_ok)} · fail streak {app.api.fail_streak} · {app.api.requests} req since start", 0),
         ("Data freshness", f"battle {dts(c.last_battle_tick) if c.last_battle_tick else '—'} · boards {dts(c.last_board_tick) if c.last_board_tick else '—'}", 0),
         ("Resources", f"RAM {r:.0f} MB · DB {app.db.size_bytes() / 1048576:.1f} MB · uptime {dur(t - app.started)} · renderer {'warm' if app.charts.proc and app.charts.proc.returncode is None else 'idle (0 MB)'}" if r else f"DB {app.db.size_bytes() / 1048576:.1f} MB", 0),
         ("Sync", f"last {dts(app.cluster.last_sync)} · {app.cluster.synced_rows} rows pulled" if app.cluster.peers else "single node", 0)]
    return Reply(embeds=[embed("📟 Status", None, GREEN, fields=f)], ephemeral=True)


async def help_(app, ctx, o):
    e = embed("PS99 clan & leaderboard tracker", None, GOLD, fields=[
        ("⚡ Quick", "`/war` current clan battle · `/lb` current event board · `/link set` once → player/clan options default to **you**", 0),
        ("⚔️ Clan battle", "`/battle status|top|clan|players|player|compare|history`", 0),
        ("🛡️ Clans", "`/clan info|top|members`", 0),
        ("🏆 Event boards", "`/event list|top|player|cutoffs` — `board` is optional: defaults to the live event", 0),
        ("📈 Charts", "`/graph clans|pace|clan-players|all-players|compare|player|event-top|event-cutoffs|event-player` — pick a time window with `range:` or the menu under the chart", 0),
        ("🥇 / 🆕", "`/league top|info` · `/releases latest|list`", 0),
        ("🔔 Admins", "`/notify set` (battle start/end, 1h/10m, overtakes, events, game updates + restarts, outages) · `/watch clan|player`", 0),
        ("ℹ️", "History, pace and graphs start from when the bot first saw a battle/board — the game API has no time series.", 0)])
    return Reply(embeds=[e], ephemeral=True)


# ============================================================ charts
def select_row(kind: str, args: list, cur: int):
    cid = "gz|" + kind + "|" + "|".join(str(a) for a in args)
    if len(cid) > 100:
        return None
    return {"type": 1, "components": [{"type": 3, "custom_id": cid, "placeholder": "Time window",
                                       "options": [{"label": l, "value": str(h), "default": h == cur} for l, h in RANGES]}]}


async def chart_reply(app, ctx, kind: str, **a) -> Reply:
    if not app.limiter.allow(ctx.user, "chart", 60, 12):
        return err("Chart rate limit: max 12 per minute per user.")
    db = app.db
    rng = int(a.get("range") or 0)
    hours = rng or None
    upd = bool(a.get("upd"))
    if kind in ("etop", "ecut", "eplayer"):
        meta, _ = await resolve_board(app, a.get("board"))
        if not meta:
            return err(NO_EVENT)
        row_ = db.one("SELECT val FROM lb_pts WHERE board=? ORDER BY val DESC LIMIT 1", (meta["id"],))
        style = board_style(meta["id"], meta["codec"], row_[0] if row_ else None)
        div = app.cfg.speedrun_divisor
        sel_args = [meta["id"]]
        if kind == "etop":
            top = db.q("SELECT DISTINCT uid FROM lb_pts WHERE board=? LIMIT 400", (meta["id"],))
            spec = charts.event_top(db, meta["id"], bname(app, [r[0] for r in top]), int(a.get("n") or 8), style, div, hours)
        elif kind == "ecut":
            spec = charts.event_cutoffs(db, meta["id"], style, div, hours)
        else:
            uid = a["uid"]
            sel_args.append(uid)
            spec = charts.event_player(db, meta["id"], uid, bname(app, [uid]).get(uid) or str(uid), style, div, hours)
        whole = "Whole event"
    else:
        bid, bd = await get_battle(app, a.get("b"))
        if not bd:
            return err("No clan battle data available right now.")
        title = bd["meta"].get("title") or bid
        sel_args = [bid]
        if kind == "race":
            spec = charts.clans_race(db, bid, title, int(a.get("n") or 8), hours)
        elif kind == "pace":
            spec = charts.clans_rate(db, bid, title, int(a.get("n") or 8), hours)
        elif kind == "cplayers":
            name, contrib, _ = await clan_contrib(app, bid, bd, a["clan"])
            if not contrib:
                return err(f"No per-player data for '{a['clan']}'.")
            sel_args.append(name)
            spec = charts.clan_players(db, bid, name, title, contrib, bname(app, contrib), hours)
        elif kind == "aplayers":
            spec = charts.all_players(bid, title, bd.get("topPlayers", []), bd["stats"].get("totalClanPoints"), int(a.get("n") or 25))
        elif kind == "cmp":
            ca, cb = find_clan(bd, a["clan"]), find_clan(bd, a["other"])
            if not ca or not cb:
                return err("Both clans must be in the battle's top 100.")
            sel_args += [ca["name"], cb["name"]]
            spec = charts.clan_compare(db, bid, ca["name"], cb["name"], title, hours)
        elif kind == "bplayer":
            uid = a["uid"]
            sel_args.append(uid)
            spec = charts.player_history(db, bid, uid, bname(app, [uid]).get(uid) or str(uid), title, hours)
        else:
            return err("Unknown chart.")
        whole = "Whole battle"
    if all(not p.get("series") and not p.get("bars") for p in spec["panels"]) or any(
            p["kind"] not in ("hbar",) and not any(len(s["x"]) >= 1 for s in p["series"]) for p in spec["panels"][:1]):
        return err("Not enough history in that window yet — the bot records from its first poll onward. Try a longer window or wait a few minutes.")
    spec["tz"] = app.cfg.tz_offset
    spec["footer"] = tzlabel(app) + f" · {clock(app, now())}"
    if kind != "aplayers":
        spec["subtitle"] = f"{spec.get('subtitle') or ''} · {RANGE_LABEL.get(rng, whole) if rng else whole}".strip(" ·")
    try:
        png = await app.charts.render(spec)
    except RuntimeError as e:
        return err(str(e))
    comps = None if kind == "aplayers" else ([select_row(kind, sel_args, rng)] if select_row(kind, sel_args, rng) else None)
    return Reply(embeds=[embed(image="attachment://chart.png", color=BLUE)], file=("chart.png", png), components=comps, update=upd)


# ============================================================ router
HANDLERS = {
    "battle status": battle_status, "battle top": battle_top, "battle clan": battle_clan, "battle players": battle_players,
    "battle player": battle_player, "battle compare": battle_compare, "battle history": battle_history, "war": battle_status,
    "clan info": clan_info, "clan top": clan_top, "clan members": clan_members,
    "event list": event_list, "event top": event_top, "event player": event_player, "event cutoffs": event_cutoffs, "lb": event_top,
    "league top": league_top, "league info": league_info,
    "releases latest": releases_latest, "releases list": releases_list,
    "link set": link_set, "link show": link_show, "link clear": link_clear,
    "notify set": notify_set, "notify remove": notify_remove, "notify list": notify_list, "notify test": notify_test,
    "watch clan": watch_clan, "watch player": watch_player, "watch list": watch_list, "watch remove": watch_remove,
    "status": status, "help": help_,
}

GRAPH = {  # /graph <sub> -> chart kind
    "graph clans": "race", "graph pace": "pace", "graph clan-players": "cplayers", "graph all-players": "aplayers",
    "graph compare": "cmp", "graph player": "bplayer", "graph event-top": "etop", "graph event-cutoffs": "ecut", "graph event-player": "eplayer",
}


async def run_command(app, ctx: Ctx, data: dict) -> Reply:
    path, o, _ = flatten(data)
    if not app.limiter.allow(ctx.user, "cmd", 10, 8):
        return err("Slow down a little (max 8 commands / 10s).")
    if path in GRAPH:
        kind = GRAPH[path]
        a = {"b": o.get("battle"), "n": o.get("n"), "range": o.get("range"), "board": o.get("board"), "other": o.get("other")}
        if kind == "cplayers":
            a["clan"], e = clan_arg(app, ctx, o.get("clan"))
            if e:
                return e
        elif kind == "cmp":
            a["clan"] = o["clan"]
        elif kind in ("bplayer", "eplayer"):
            a["uid"], e = player_arg(app, ctx, o.get("player"))
            if e:
                return e
        return await chart_reply(app, ctx, kind, **a)
    h = HANDLERS.get(path)
    if not h:
        return err("Unknown command.")
    return await h(app, ctx, o)


async def run_component(app, ctx: Ctx, cid: str, values=None) -> Reply:
    kind, _, rest = cid.partition("|")
    if not app.limiter.allow(ctx.user, "cmd", 10, 8):
        return err("Slow down a little.")
    parts = rest.split("|")
    o = {"_component": True}
    if kind == "bt":
        return await battle_top(app, ctx, o, page=parts[0], bid_opt=parts[1])
    if kind == "bp":
        bid, _, cl = parts[1].partition("~")
        return await battle_players(app, ctx, o, page=parts[0], bid_opt=bid, clan_opt=cl or "")
    if kind == "ct":
        return await clan_top(app, ctx, o, page=parts[0], sort=parts[1])
    if kind == "cm":
        return await clan_members(app, ctx, o, page=parts[0], clan_opt=parts[1])
    if kind == "et":
        return await event_top(app, ctx, o, page=parts[0], board_opt=parts[1])
    if kind == "lt":
        return await league_top(app, ctx, o, page=parts[0], sort=parts[1])
    if kind == "c" and parts[0] == "battle":
        return await battle_clan(app, ctx, {"clan": parts[1]})
    if kind == "gz":  # time-window menu under a chart: edits that chart in place
        k, rng = parts[0], int((values or ["0"])[0])
        base = {"range": rng, "upd": True}
        if k in ("race", "pace", "aplayers"):
            return await chart_reply(app, ctx, k, b=parts[1], **base)
        if k == "cplayers":
            return await chart_reply(app, ctx, k, b=parts[1], clan=parts[2], **base)
        if k == "cmp":
            return await chart_reply(app, ctx, k, b=parts[1], clan=parts[2], other=parts[3], **base)
        if k == "bplayer":
            return await chart_reply(app, ctx, k, b=parts[1], uid=int(parts[2]), **base)
        if k in ("etop", "ecut"):
            return await chart_reply(app, ctx, k, board=parts[1], **base)
        if k == "eplayer":
            return await chart_reply(app, ctx, k, board=parts[1], uid=int(parts[2]), **base)
    if kind == "g":
        k = parts[0]
        if k in ("race", "pace", "aplayers"):
            return await chart_reply(app, ctx, k, b=parts[1])
        if k == "cplayers":
            return await chart_reply(app, ctx, k, b=parts[1], clan=parts[2])
        if k == "cmp":
            return await chart_reply(app, ctx, k, b=parts[1], clan=parts[2], other=parts[3])
        if k == "bplayer":
            return await chart_reply(app, ctx, k, b=parts[1], uid=int(parts[2]))
        if k in ("etop", "ecut"):
            return await chart_reply(app, ctx, k, board=parts[1])
        if k == "eplayer":
            return await chart_reply(app, ctx, k, board=parts[1], uid=int(parts[2]))
    return err("This button has expired.")


# ============================================================ autocomplete
def autocomplete(app, ctx: Ctx, data: dict) -> list[dict]:
    path, o, focused = flatten(data)
    val = str(o.get(focused) or "")
    like = like_escape(val) + "%"
    db = app.db
    out: list[tuple[str, str]] = []  # (label, value)
    if focused in ("clan", "other"):
        r = db.one("SELECT id FROM battle ORDER BY start DESC LIMIT 1")
        if r:
            out = [(x[0], x[0]) for x in db.q("SELECT clan FROM clan_pts WHERE b=? AND clan LIKE ? ESCAPE '\\' COLLATE NOCASE GROUP BY clan "
                                              "ORDER BY MAX(pts) DESC LIMIT 25", (r[0], like))]
        if len(out) < 25:
            seen = {v for _, v in out}
            out += [(x[0], x[0]) for x in db.q("SELECT name FROM clan_info WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE LIMIT 25", (like,)) if x[0] not in seen]
    elif focused == "board":
        t = now()
        for bid, state, ends in db.q("SELECT id,state,ends FROM board WHERE id LIKE ? ESCAPE '\\' COLLATE NOCASE "
                                     "ORDER BY (state='live') DESC, (ends IS NOT NULL) DESC, ends DESC LIMIT 25", (like,)):
            tag = state + (f" · ends in {dur(ends - t)}" if state == "live" and ends and ends > t else "")
            out.append((f"{bid} · {tag}", bid))
    elif focused == "battle":
        out = [(x[0], x[0]) for x in db.q("SELECT id FROM battle WHERE id LIKE ? ESCAPE '\\' ORDER BY start DESC LIMIT 25", (like,))]
    elif focused == "player":
        out = [(x[0], x[0]) for x in db.q("SELECT name FROM player WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE LIMIT 25", (like,))]
    elif focused == "target" and ctx.guild:
        out = [(t, t) for _, t, _ in db.q("SELECT kind,target,extra FROM watch WHERE guild=? AND kind!=''", (ctx.guild,))]
    return [{"name": lbl[:100], "value": v[:100]} for lbl, v in dict(((v, (l, v)) for l, v in out)).values()][:25]
