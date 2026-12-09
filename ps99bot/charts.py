"""Chart specs built from the DB + a throttled runner for the renderer subprocess."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import struct
import sys
import time
from collections import OrderedDict

from . import stats
from .util import board_style, dur, INT_MAX, jdumps, now, num, trunc

log = logging.getLogger("ps99.charts")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ChartRunner:
    """One persistent worker process, restarted on demand and killed when idle."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Semaphore(1)
        self.waiting = 0
        self._idle: asyncio.TimerHandle | None = None
        self._cache: OrderedDict[str, tuple[float, bytes]] = OrderedDict()

    async def _spawn(self):
        env = dict(os.environ)
        env["MPLCONFIGDIR"] = os.path.join(os.path.abspath(self.cfg.data_dir), "mpl")
        os.makedirs(env["MPLCONFIGDIR"], exist_ok=True)
        env["PYTHONPATH"] = ROOT + os.pathsep + env.get("PYTHONPATH", "")
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = 0x00004000  # BELOW_NORMAL_PRIORITY_CLASS
        else:
            kw["preexec_fn"] = lambda: os.nice(10)
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ps99bot.chartproc", "--serve", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env, cwd=ROOT, **kw)

    def _kill(self):
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        self.proc = None

    def _arm_idle(self):
        if self._idle:
            self._idle.cancel()
        self._idle = asyncio.get_running_loop().call_later(self.cfg.chart_idle, self._kill)

    async def render(self, spec: dict, cache_key: str | None = None, ttl: int = 90) -> bytes:
        cache_key = cache_key or hashlib.sha1(jdumps(spec).encode()).hexdigest()
        if cache_key:
            hit = self._cache.get(cache_key)
            if hit and hit[0] > time.monotonic():
                return hit[1]
        if self.waiting >= 8:
            raise RuntimeError("Chart queue is full, try again in a few seconds.")
        self.waiting += 1
        try:
            async with self.lock:
                png = await self._render(spec)
        finally:
            self.waiting -= 1
        if cache_key:
            self._cache[cache_key] = (time.monotonic() + ttl, png)
            while len(self._cache) > 24:
                self._cache.popitem(last=False)
        return png

    async def _render(self, spec):
        data = jdumps(spec).encode()
        for attempt in (0, 1):
            if self.proc is None or self.proc.returncode is not None:
                await self._spawn()
            try:
                self.proc.stdin.write(struct.pack(">I", len(data)) + data)
                await self.proc.stdin.drain()
                hdr = await asyncio.wait_for(self.proc.stdout.readexactly(5), 90)
                st, n = struct.unpack(">BI", hdr)
                body = await asyncio.wait_for(self.proc.stdout.readexactly(n), 30)
            except (BrokenPipeError, ConnectionResetError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                self._kill()
                if attempt:
                    raise RuntimeError("chart renderer crashed")
                continue
            self._arm_idle()
            if st:
                raise RuntimeError("chart error: " + body.decode("utf-8", "replace"))
            return body
        raise RuntimeError("chart renderer unavailable")

    async def close(self):
        self._kill()


# ---------------------------------------------------------------- spec builders
def _t0(hours):
    return now() - int(hours) * 3600 if hours else None


def _nice_bucket(span_s: int) -> int:
    for m in (5, 10, 15, 30, 60, 120, 180, 360, 720, 1440):
        if span_s / (m * 60) <= 56:
            return m
    return 1440


def clans_race(db, b: str, title: str, n: int = 8, hours: int | None = None):
    t1, t0 = now(), _t0(hours)
    top = stats.latest_clans(db, b)[:n]
    series = []
    for clan, _ in top:
        pts = stats.downsample(stats.series(db, "clan_pts", "b=? AND clan=?", (b, clan), "pts", t0, t1))
        if pts:
            series.append({"label": clan, "x": [p[0] for p in pts], "y": [p[1] for p in pts]})
    return {"title": f"Clan points — top {len(series)}", "subtitle": title, "panels": [{"kind": "line", "series": series}]}


def clans_rate(db, b: str, title: str, n: int = 8, hours: int | None = None):
    t1 = now()
    t0 = _t0(hours)
    if t0 is None:
        first = db.one("SELECT MIN(ts) FROM clan_pts WHERE b=?", (b,))
        t0 = max(first[0] if first and first[0] else t1 - 3600, t1 - 14 * 86400)
    bucket = _nice_bucket(t1 - t0)
    step = bucket * 60
    top = stats.latest_clans(db, b)[:n]
    grid = list(range(t0 - t0 % step + step, t1 + 1, step))
    series = []
    for clan, _ in top:
        rows = stats.series(db, "clan_pts", "b=? AND clan=?", (b, clan), "pts", t0 - step, t1)
        if not rows or len(grid) < 2:
            continue
        vals, j, cur = [], 0, rows[0][1]
        for g in [t0 - t0 % step] + grid:
            while j < len(rows) and rows[j][0] <= g:
                cur = rows[j][1]
                j += 1
            vals.append(cur)
        y = [max(0, vals[i + 1] - vals[i]) * 3600 / step for i in range(len(grid))]
        series.append({"label": clan, "x": grid, "y": y, "step": False})
    return {"title": "Points per hour", "subtitle": f"{title} · {bucket}-minute buckets",
            "panels": [{"kind": "line", "ylabel": "points / hour", "series": series}]}


def _bars_players(rows, names, total=None, n=25):
    bars = []
    for uid, pts, clan in rows[:n]:
        share = f"  {pts / total * 100:.1f}%" if total else ""
        bars.append({"label": trunc(names.get(uid) or f"ID:{uid}", 18), "value": pts, "group": clan, "text": num(pts) + share})
    return bars


def clan_players(db, b: str, clan: str, title: str, contrib: dict[int, int], names: dict[int, str], hours: int | None = None):
    rows = sorted(((u, p, clan) for u, p in contrib.items() if p > 0), key=lambda r: -r[1])
    total = sum(r[1] for r in rows)
    panels = [{"kind": "hbar", "title": f"Points per player · {len(rows)} contributors · {num(total)} total",
               "bars": _bars_players(rows, names, total=total, n=20)}]
    t1, t0 = now(), _t0(hours)
    series = []
    for uid, _, _ in rows[:8]:
        pts = stats.downsample(stats.series(db, "player_pts", "b=? AND uid=?", (b, uid), "pts", t0, t1), 300)
        if len(pts) >= 2:
            series.append({"label": trunc(names.get(uid) or str(uid), 14), "x": [p[0] for p in pts], "y": [p[1] for p in pts]})
    if series:
        panels.append({"kind": "stack", "title": "Contribution over time (stacked, top 8)", "series": series})
    return {"title": f"{clan} — who brings the points", "subtitle": title, "panels": panels}


def all_players(b: str, title: str, players: list[dict], total: int | None, n: int = 25):
    bars = []
    for p in players[:n]:
        share = f"  {p['points'] / total * 100:.2f}%" if total else ""
        bars.append({"label": trunc(p["displayName"], 18), "value": p["points"], "group": p["clan"]["name"],
                     "text": f"{num(p['points'])}{share}  ·  {trunc(p['clan']['name'], 12)}"})
    return {"title": f"Top {len(bars)} players across all clans", "subtitle": f"{title} · colour = clan · share = of all clan points",
            "panels": [{"kind": "hbar", "bars": bars}]}


def _at(s, t):
    v = 0
    for ts, y in s:
        if ts > t:
            break
        v = y
    return v


def clan_compare(db, b: str, a: str, c: str, title: str, hours: int | None = None):
    t1, t0 = now(), _t0(hours)
    sa = stats.downsample(stats.series(db, "clan_pts", "b=? AND clan=?", (b, a), "pts", t0, t1))
    sc = stats.downsample(stats.series(db, "clan_pts", "b=? AND clan=?", (b, c), "pts", t0, t1))
    grid = sorted({p[0] for p in sa} | {p[0] for p in sc})
    gx = grid[:: max(1, len(grid) // 300)] or grid
    gap = [_at(sa, t) - _at(sc, t) for t in gx]
    return {"title": f"{a} vs {c}", "subtitle": title,
            "panels": [{"kind": "line", "series": [{"label": a, "x": [p[0] for p in sa], "y": [p[1] for p in sa]},
                                                   {"label": c, "x": [p[0] for p in sc], "y": [p[1] for p in sc]}]},
                       {"kind": "line", "title": f"Gap ({a} minus {c})", "series": [{"label": "gap", "x": gx, "y": gap}]}]}


def player_history(db, b: str, uid: int, name: str, title: str, hours: int | None = None):
    pts = stats.downsample(stats.series(db, "player_pts", "b=? AND uid=?", (b, uid), "pts", _t0(hours), now()))
    return {"title": f"{name} — battle points", "subtitle": title,
            "panels": [{"kind": "line", "series": [{"label": name, "x": [p[0] for p in pts], "y": [p[1] for p in pts]}]}]}


# ---- event leaderboards
def _board_conv(style: str, div: int):
    if style == "inverted":
        return (lambda v: (INT_MAX - v) / max(1, div)), True
    return (lambda v: v), False


def event_top(db, board: str, names: dict, n: int, style: str, div: int, hours: int | None = None):
    conv, inv = _board_conv(style, div)
    t1, t0 = now(), _t0(hours)
    top = db.q("SELECT uid,val FROM lb_pts p WHERE board=? AND ts=(SELECT MAX(ts) FROM lb_pts WHERE board=p.board AND uid=p.uid) "
               "ORDER BY val " + ("ASC" if inv else "DESC") + " LIMIT ?", (board, n))
    series = []
    for uid, _ in top:
        pts = stats.downsample(stats.series(db, "lb_pts", "board=? AND uid=?", (board, uid), "val", t0, t1))
        if pts:
            series.append({"label": trunc(names.get(uid) or str(uid), 16), "x": [p[0] for p in pts], "y": [conv(p[1]) for p in pts]})
    return {"title": f"{board} — top {len(series)}", "subtitle": "step = value changed between polls" + (" · seconds (unit assumed)" if inv else ""),
            "panels": [{"kind": "line", "series": series, "invert": inv, "fmt": "time" if inv else None}]}


def event_cutoffs(db, board: str, style: str, div: int, hours: int | None = None, ranks=(1, 10, 50, 100)):
    conv, inv = _board_conv(style, div)
    t1, t0 = now(), _t0(hours)
    series = []
    for r in ranks:
        pts = stats.downsample(stats.series(db, "lb_cut", "board=? AND rank=?", (board, r), "val", t0, t1))
        if pts:
            series.append({"label": f"rank {r}", "x": [p[0] for p in pts], "y": [conv(p[1]) for p in pts]})
    return {"title": f"{board} — cutoffs", "subtitle": "what it takes to hold each rank",
            "panels": [{"kind": "line", "series": series, "invert": inv, "fmt": "time" if inv else None}]}


def event_player(db, board: str, uid: int, name: str, style: str, div: int, hours: int | None = None):
    conv, inv = _board_conv(style, div)
    t1, t0 = now(), _t0(hours)
    me = stats.downsample(stats.series(db, "lb_pts", "board=? AND uid=?", (board, uid), "val", t0, t1))
    series = [{"label": name, "x": [p[0] for p in me], "y": [conv(p[1]) for p in me]}]
    for r in (10, 100):
        pts = stats.downsample(stats.series(db, "lb_cut", "board=? AND rank=?", (board, r), "val", me[0][0] if me else t0, t1))
        if pts:
            series.append({"label": f"rank {r}", "x": [p[0] for p in pts], "y": [conv(p[1]) for p in pts]})
    rk = [r for r in db.q("SELECT ts,rank FROM lb_pts WHERE board=? AND uid=? ORDER BY ts", (board, uid)) if not t0 or r[0] >= t0]
    panels = [{"kind": "line", "series": series, "invert": inv, "fmt": "time" if inv else None}]
    if len(rk) >= 2:
        panels.append({"kind": "line", "title": "Rank (lower is better)", "invert": True,
                       "series": [{"label": "rank", "x": [r[0] for r in rk], "y": [r[1] for r in rk]}]})
    return {"title": f"{name} on {board}", "subtitle": "vs the rank-10 and rank-100 cutoffs", "panels": panels}
