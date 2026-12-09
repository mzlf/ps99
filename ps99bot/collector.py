"""Adaptive pollers. Runs only while this node is ACTIVE (see cluster.py)."""
from __future__ import annotations

import asyncio
import logging
import random
import time

from . import stats
from .api import Api, ApiError
from .util import jdumps, jloads, now, num, table, trunc

log = logging.getLogger("ps99.collect")
CUTOFF_RANKS = (1, 2, 3, 5, 10, 25, 50, 100)


def parse_clan(js: dict, battle_id: str):
    """Defensive parse of /api/clan/{name}: roster, battle contributions, summary info."""
    members = [[m.get("UserID"), m.get("PermissionLevel", 0), m.get("JoinTime", 0)]
               for m in (js.get("Members") or []) if m.get("UserID")]
    contrib: dict[int, int] = {}
    battles = js.get("Battles")
    entry = battles.get(battle_id) if isinstance(battles, dict) else None
    lists = []
    if isinstance(entry, dict):
        lists.append(entry.get("PointContributions") or [])
    cb = (js.get("Contribution") or {}).get("Battle") if isinstance(js.get("Contribution"), dict) else None
    if not lists and isinstance(cb, list):
        lists.append(cb)
    for lst in lists:
        for e in lst:
            if isinstance(e, dict) and e.get("UserID") is not None:
                contrib[int(e["UserID"])] = contrib.get(int(e["UserID"]), 0) + int(e.get("Points") or 0)
    info = {
        "owner": js.get("Owner"), "level": js.get("GuildLevel"), "desc": js.get("Desc"), "cap": js.get("MemberCapacity"),
        "ocap": js.get("OfficerCapacity"), "icon": js.get("Icon"), "country": js.get("CountryCode"),
        "created": js.get("Created"), "gold": js.get("GoldMedals", 0), "silver": js.get("SilverMedals", 0),
        "bronze": js.get("BronzeMedals", 0), "diamonds": js.get("DepositedDiamonds"),
        "kick": js.get("LastKickTimestamp"), "members": members,
    }
    return info, contrib


class Collector:
    def __init__(self, cfg, db, api: Api, notifier, cluster, names):
        self.cfg, self.db, self.api = cfg, db, api
        self.notifier, self.cluster, self.names = notifier, cluster, names
        self._clan_last: dict[str, dict[str, int]] = {}
        self._pp_last: dict[str, dict[int, int]] = {}
        self._lb_last: dict[str, dict[int, int]] = {}
        self._cut_last: dict[str, dict[int, int]] = {}
        self._rank_last: dict[str, dict[str, int]] = {}
        self._board_due: dict[str, float] = {}
        self._player_rank: dict[tuple, int] = {}
        self._roster_hash: dict[str, int] = {}
        self._api_down_sent = False
        self.last_battle_tick = 0
        self.last_board_tick = 0
        self.tasks: list[asyncio.Task] = []

    # ---------- scheduling ----------
    def start(self):
        for name, fn in (("battle", self.battle_tick), ("boards", self.boards_tick), ("releases", self.releases_tick),
                         ("health", self.health_tick), ("maint", self.maint_tick)):
            self.tasks.append(asyncio.create_task(self._loop(name, fn)))
        self.tasks.append(asyncio.create_task(self._names_loop()))

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _loop(self, name, fn):
        await asyncio.sleep(random.uniform(1, 8))
        while True:
            delay = 20
            if self.cluster.active:
                try:
                    delay = await fn()
                except asyncio.CancelledError:
                    raise
                except ApiError as e:
                    log.warning("%s tick: %s", name, e)
                    delay = 60
                except Exception:  # noqa: BLE001
                    log.exception("%s tick failed", name)
                    delay = 90
            await asyncio.sleep(delay)

    async def _names_loop(self):
        while True:
            try:
                d = await self.names.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                d = 60
            await asyncio.sleep(d)

    # ---------- lazy "last value" caches (hydrated from history) ----------
    def _clans_last(self, b):
        if b not in self._clan_last:
            self._clan_last[b] = dict(stats.latest_clans(self.db, b))
        return self._clan_last[b]

    def _pps_last(self, b):
        if b not in self._pp_last:
            rows = self.db.q("SELECT uid,pts FROM player_pts p WHERE b=? AND ts=("
                             "SELECT MAX(ts) FROM player_pts WHERE b=p.b AND uid=p.uid)", (b,))
            self._pp_last[b] = {r[0]: r[1] for r in rows}
        return self._pp_last[b]

    def _lbs_last(self, board):
        if board not in self._lb_last:
            rows = self.db.q("SELECT uid,val FROM lb_pts p WHERE board=? AND ts=("
                             "SELECT MAX(ts) FROM lb_pts WHERE board=p.board AND uid=p.uid)", (board,))
            self._lb_last[board] = {r[0]: r[1] for r in rows}
        return self._lb_last[board]

    def _cuts_last(self, board):
        if board not in self._cut_last:
            rows = self.db.q("SELECT rank,val FROM lb_cut c WHERE board=? AND ts=("
                             "SELECT MAX(ts) FROM lb_cut WHERE board=c.board AND rank=c.rank)", (board,))
            self._cut_last[board] = {r[0]: r[1] for r in rows}
        return self._cut_last[board]

    # ---------- clan battles ----------
    async def battle_tick(self) -> int:
        ab = await self.api.active_battle(force=True)
        bid = ab and ab.get("configName")
        if not bid:
            return 900
        bd = await self.api.battle(bid, force=True)
        if not bd:
            return 600
        meta, st = bd["meta"], bd["stats"]
        ts = now()
        prev = self.db.one("SELECT state FROM battle WHERE id=?", (bid,))
        self.db.run(
            "INSERT INTO battle(id,title,start,finish,state,total,seen,meta) VALUES(?,?,?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET title=excluded.title,start=excluded.start,finish=excluded.finish,"
            "state=excluded.state,total=excluded.total,seen=excluded.seen,meta=excluded.meta",
            (bid, meta.get("title") or bid, meta.get("startTime"), meta.get("finishTime"), meta["state"],
             st.get("totalClanPoints"), ts, jdumps({k: meta.get(k) for k in ("durationSeconds", "hasGoals", "tieredRewards")})))

        pts = self._write_clans(bid, bd["topClans"], ts)
        self._write_players(bid, bd.get("topPlayers", []), ts)
        await self.notifier.battle_tick_events(bid, meta, prev[0] if prev else None, bd)

        live = meta["state"] == "live"
        final_done = self.db.kget(f"bfinal:{bid}")
        if live or (meta["state"] == "past" and not final_done):
            await self._tracked_clans(bid, bd, ts)
            if meta["state"] == "past":
                self.db.kset(f"bfinal:{bid}", 1)
        self.last_battle_tick = ts

        if live:
            left = (meta.get("finishTime") or ts + 99999) - ts
            return max(60, min(self.cfg.battle_poll, left)) if left < 900 else self.cfg.battle_poll
        if meta["state"] == "upcoming":
            until = (meta.get("startTime") or ts + 600) - ts
            return int(max(60, min(600, until)))
        return 900

    def _write_clans(self, b, top, ts):
        last = self._clans_last(b)
        rows, pts = [], {}
        for c in top:
            pts[c["name"]] = c["points"]
            if last.get(c["name"]) != c["points"]:
                rows.append((b, ts, c["name"], c["points"], c["rank"]))
                last[c["name"]] = c["points"]
        self.db.many("INSERT OR IGNORE INTO clan_pts(b,ts,clan,pts,place) VALUES(?,?,?,?,?)", rows)
        new_rank = {c["name"]: c["rank"] for c in top}
        old_rank = self._rank_last.get(b)
        self._rank_last[b] = new_rank
        if old_rank:
            asyncio.get_running_loop().create_task(self._safe(self.notifier.clan_overtakes(b, old_rank, new_rank, pts)))
        return pts

    @staticmethod
    async def _safe(coro):
        try:
            await coro
        except Exception:  # noqa: BLE001
            log.exception("background notify failed")

    def _write_players(self, b, top, ts):
        last = self._pps_last(b)
        rows, names = [], []
        for p in top:
            uid = int(p["userId"])
            names.append((uid, p.get("displayName") if p.get("displayName") != str(uid) else None, None))
            if last.get(uid) != p["points"]:
                rows.append((b, ts, uid, p["clan"]["name"], p["points"]))
                last[uid] = p["points"]
        self.db.set_names(names)
        self.db.many("INSERT OR IGNORE INTO player_pts(b,ts,uid,clan,pts) VALUES(?,?,?,?,?)", rows)

    def tracked(self, bd: dict) -> list[str]:
        out = [c["name"] for c in bd["topClans"][: self.cfg.track_top_clans]]
        out += list(self.cfg.track_clans)
        out += [r[0] for r in self.db.q("SELECT DISTINCT target FROM watch WHERE kind='clan'")]
        seen, uniq = set(), []
        for c in out:
            if c.lower() not in seen:
                seen.add(c.lower())
                uniq.append(c)
        return uniq

    async def _tracked_clans(self, b, bd, ts):
        canon = {c["name"].lower(): c["name"] for c in bd["topClans"]}
        for name in self.tracked(bd):
            name = canon.get(name.lower(), name)
            js = await self.api.clan(name, force=True)
            if not js:
                continue
            info, contrib = parse_clan(js, b)
            h = hash(tuple(map(tuple, info["members"])))
            self.db.run("INSERT INTO clan_info(name,upd,data) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET "
                        "upd=excluded.upd,data=excluded.data", (name, ts, jdumps(info)))
            self._roster_hash[name] = h
            last = self._pps_last(b)
            rows = []
            for uid, p in contrib.items():
                if last.get(uid) != p:
                    rows.append((b, ts, uid, name, p))
                    last[uid] = p
            self.db.many("INSERT OR IGNORE INTO player_pts(b,ts,uid,clan,pts) VALUES(?,?,?,?,?)", rows)
            self.names.want(list(contrib) + [m[0] for m in info["members"]] + ([info["owner"]] if info["owner"] else []))

    # ---------- event leaderboards ----------
    async def boards_tick(self) -> int:
        data = await self.api.boards(force=True)
        lst = data["leaderboards"]
        ts = now()
        prev = {r[0]: r[1] for r in self.db.q("SELECT id,state FROM board")}
        rows = [(b["id"], b["state"], b.get("scoringEndsAt"), b.get("codec"), b.get("listSize"), ts) for b in lst]
        with self.db.tx():
            self.db.c.executemany(
                "INSERT INTO board(id,state,ends,codec,list_size,seen) VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "state=excluded.state,ends=excluded.ends,codec=excluded.codec,list_size=excluded.list_size,seen=excluded.seen", rows)
        mono = time.monotonic()
        next_due = 600.0
        for b in lst:
            bid, state, ends = b["id"], b["state"], b.get("scoringEndsAt")
            is_event = ends is not None
            if is_event and state == "live" and prev.get(bid) not in (None, "live"):
                await self.notifier.board_started(b)
            elif is_event and state == "live" and bid not in prev:
                await self.notifier.board_started(b)
            if state == "final" and is_event:
                await self._capture_final(b)
            poll = (state in ("live", "ended") and is_event) or (bid in self.cfg.track_boards and state in ("live", "ended"))
            if not poll:
                continue
            left = (ends - ts) if ends else None
            interval = 120 if (left is not None and 0 < left < 3600) else self.cfg.board_poll
            if not is_event:
                interval = max(interval, 1800)
            if self._board_due.get(bid, 0) <= mono:
                await self._poll_board(b, ts, left)
                self._board_due[bid] = mono + interval
            next_due = min(next_due, max(30.0, self._board_due.get(bid, mono) - mono))
        self.last_board_tick = ts
        return int(max(60, min(next_due, self.cfg.board_poll)))

    async def _poll_board(self, b: dict, ts: int, left):
        bid = b["id"]
        d = await self.api.board(bid, 1, 100, "live", force=True)
        if not d or not d.get("entries"):
            return
        entries = d["entries"]
        last = self._lbs_last(bid)
        rows, names = [], []
        for e in entries:
            uid = e.get("UserID")
            if uid is None:
                continue
            nm = e.get("DisplayName") or e.get("Name")
            names.append((uid, nm if nm and nm != str(uid) else None, e.get("Name")))
            if last.get(uid) != e["Value"]:
                rows.append((bid, ts, uid, e["Rank"], e["Value"]))
                last[uid] = e["Value"]
        self.db.set_names(names)
        self.db.many("INSERT OR IGNORE INTO lb_pts(board,ts,uid,rank,val) VALUES(?,?,?,?,?)", rows)
        cl = self._cuts_last(bid)
        crow = []
        for r in CUTOFF_RANKS:
            if len(entries) >= r and cl.get(r) != entries[r - 1]["Value"]:
                crow.append((bid, ts, r, entries[r - 1]["Value"]))
                cl[r] = entries[r - 1]["Value"]
        self.db.many("INSERT OR IGNORE INTO lb_cut(board,ts,rank,val) VALUES(?,?,?,?)", crow)
        await self._player_watch(b, entries)
        if left is not None and 0 < left <= 3600 and b.get("scoringEndsAt"):
            txt = table(["#", "player", "value"], [[e["Rank"], trunc(e.get("DisplayName") or e.get("UserID"), 16), num(e["Value"])]
                                                 for e in entries[:5]], "rlr")
            await self.notifier.board_ending(b, txt, "1h")

    async def _player_watch(self, b, entries):
        bid = b["id"]
        by_uid = {e["UserID"]: e for e in entries if e.get("UserID") is not None}
        watches = self.db.q("SELECT guild,target,extra FROM watch WHERE kind='player'")
        for guild, target, extra in watches:
            if extra not in ("", "*", None, bid):
                continue
            uid = int(target)
            e = by_uid.get(uid)
            if not e:
                continue
            key = (guild, bid, uid)
            old = self._player_rank.get(key)
            new = e["Rank"]
            self._player_rank[key] = new
            if old is None or old == new:
                continue
            crossed = any((old > t >= new) or (new > t >= old) for t in (10, 100))
            if abs(old - new) >= 3 or crossed:
                style = "plain"
                await self.notifier.player_rank_change(guild, bid, uid, self.db.name(uid), old, new, num(e["Value"]))

    async def _capture_final(self, b: dict):
        bid, ends = b["id"], b["scoringEndsAt"]
        key = f"lbfinal:{bid}:{ends}"
        if self.db.kget(key):
            return
        d = await self.api.board(bid, 1, 100, "final", force=True)
        if not d or not d.get("entries"):
            return
        ts = now()
        ents = d["entries"]
        self.db.set_names([(e["UserID"], e.get("DisplayName"), e.get("Name")) for e in ents if e.get("UserID") is not None])
        self.db.many("INSERT OR IGNORE INTO lb_final(board,ends,rank,uid,val,cap) VALUES(?,?,?,?,?,?)",
                     [(bid, ends, e["Rank"], e["UserID"], e["Value"], ts) for e in ents if e.get("UserID") is not None])
        self.db.kset(key, 1)
        txt = table(["#", "player", "value"], [[e["Rank"], trunc(e.get("DisplayName") or e.get("UserID"), 16), num(e["Value"])]
                                             for e in ents[:10]], "rlr")
        await self.notifier.board_final(b, txt, ends)

    # ---------- releases / updates ----------
    async def releases_tick(self) -> int:
        d = await self.api.releases(5)
        rel = d.get("releases", [])
        last = int(self.db.kget("last_release", 0) or 0)
        newest = last
        for r in sorted(rel, key=lambda x: x["version"]):
            v = r["version"]
            if v <= last:
                continue
            detail = await self.api.release(v) if (r.get("added") or r.get("changed")) else None
            summary = self._compact_release(detail)
            self.db.run("INSERT OR REPLACE INTO release(version,published,imported,added,changed,summary,seen) VALUES(?,?,?,?,?,?,?)",
                        (v, r.get("publishedAt"), r.get("importedAt"), r.get("added", 0), r.get("changed", 0),
                         jdumps(summary), now()))
            await self.notifier.release(r, summary)
            newest = max(newest, v)
        if newest != last:
            self.db.kset("last_release", newest)
        return self.cfg.release_poll

    @staticmethod
    def _compact_release(detail) -> dict:
        out: dict = {"c": {}}
        if not detail:
            return out
        for coll, d in (detail.get("collections") or {}).items():
            a = [i.get("displayName") or i["configName"] for i in d.get("added", [])]
            ch = [i.get("displayName") or i["configName"] for i in d.get("changed", [])]
            out["c"][coll] = {"a": a[:12], "ch": ch[:8], "na": len(a), "nc": len(ch)}
            if "icon" not in out:
                for i in d.get("added", []):
                    if i.get("icon"):
                        out["icon"] = i["icon"]
                        break
        return out

    # ---------- health / maintenance ----------
    async def health_tick(self) -> int:
        try:
            await self.api.ping()
            if self._api_down_sent:
                self._api_down_sent = False
                await self.notifier.api_up()
        except ApiError:
            pass
        if self.api.fail_streak >= 3 and not self._api_down_sent:
            self._api_down_sent = True
            await self.notifier.api_down(self.api.last_err)
        return 60

    async def maint_tick(self) -> int:
        await asyncio.to_thread(self._prune)
        return 6 * 3600

    def _prune(self):
        db = self.db.reader()
        try:
            db.prune(self.cfg.retention_days)
        finally:
            db.c.close()
