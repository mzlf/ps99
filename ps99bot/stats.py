"""Analytics over the delta-compressed history tables."""
from __future__ import annotations

from .util import now


def latest_clans(db, b: str) -> list[tuple[str, int]]:
    """Latest known points per clan, best first."""
    rows = db.q(
        "SELECT clan, pts FROM clan_pts c WHERE b=? AND ts=("
        "SELECT MAX(ts) FROM clan_pts WHERE b=c.b AND clan=c.clan) ORDER BY pts DESC", (b,))
    return [(r[0], r[1]) for r in rows]


def rate(db, table: str, where: str, args: tuple, val: str, cur: int, window: int, t: int | None = None):
    """Points/hour over the last `window` seconds (or since first observation).

    Returns None if there is not enough history (<2 min)."""
    t = t or now()
    row = db.one(f"SELECT ts,{val} FROM {table} WHERE {where} AND ts<=? ORDER BY ts DESC LIMIT 1",
                 (*args, t - window))
    if row is None:
        row = db.one(f"SELECT ts,{val} FROM {table} WHERE {where} ORDER BY ts ASC LIMIT 1", args)
        if row is None:
            return None
    dt = t - row[0]
    if dt < 120:
        return None
    return max(0, cur - row[1]) / dt * 3600.0


def clan_rate(db, b, clan, cur, window=3600):
    return rate(db, "clan_pts", "b=? AND clan=?", (b, clan), "pts", cur, window)


def player_rate(db, b, uid, cur, window=3600):
    return rate(db, "player_pts", "b=? AND uid=?", (b, uid), "pts", cur, window)


def board_rate(db, board, uid, cur, window=3600):
    return rate(db, "lb_pts", "board=? AND uid=?", (board, uid), "val", cur, window)


def cut_rate(db, board, rank, cur, window=3600):
    return rate(db, "lb_cut", "board=? AND rank=?", (board, rank), "val", cur, window)


def series(db, table: str, where: str, args: tuple, val: str, t0: int | None = None, t1: int | None = None):
    """Step series [(ts, value)], padded to t0 (value at that time) and t1 (last value)."""
    t1 = t1 or now()
    rows = db.q(f"SELECT ts,{val} FROM {table} WHERE {where} ORDER BY ts", args)
    if not rows:
        return []
    pts = [(r[0], r[1]) for r in rows]
    if t0 is not None:
        before = [p for p in pts if p[0] <= t0]
        pts = [p for p in pts if p[0] > t0]
        if before:
            pts.insert(0, (t0, before[-1][1]))
    if pts and pts[-1][0] < t1:
        pts.append((t1, pts[-1][1]))
    return pts


def downsample(pts: list[tuple[int, float]], n: int = 400):
    if len(pts) <= n:
        return pts
    step = len(pts) / n
    out = [pts[int(i * step)] for i in range(n)]
    if out[-1] != pts[-1]:
        out.append(pts[-1])
    return out


def eta_to_overtake(gap: float, my_rate: float | None, their_rate: float | None):
    """Seconds until we pass the clan ahead (gap>0), or None if we're not closing in."""
    if my_rate is None or their_rate is None:
        return None
    closing = my_rate - their_rate
    if closing <= 0:
        return None
    return gap / closing * 3600.0


def projection(cur: int, r: float | None, remaining: float | None):
    if r is None or remaining is None or remaining <= 0:
        return None
    return cur + r * remaining / 3600.0
