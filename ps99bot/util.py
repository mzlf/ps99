"""Small formatting helpers shared by commands, notifications and charts."""
from __future__ import annotations

import time

try:  # orjson is ~5x faster and lighter than json, but stay optional
    import orjson

    def jdumps(o) -> str:
        return orjson.dumps(o).decode()

    jloads = orjson.loads
except ImportError:  # pragma: no cover
    import json

    def jdumps(o) -> str:
        return json.dumps(o, separators=(",", ":"))

    jloads = json.loads


def now() -> int:
    return int(time.time())


_SUFFIX = ((1e15, "Q"), (1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K"))


def num(n) -> str:
    """1234567 -> 1.23M"""
    if n is None:
        return "—"
    n = float(n)
    a = abs(n)
    for div, s in _SUFFIX:
        if a >= div:
            return f"{n / div:.2f}".rstrip("0").rstrip(".") + s
    return f"{int(n):,}" if n == int(n) else f"{n:,.1f}"


def full(n) -> str:
    return "—" if n is None else f"{int(n):,}"


def dur(sec: float | None) -> str:
    if sec is None:
        return "—"
    sec = int(max(0, sec))
    d, r = divmod(sec, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m"
    return f"{s}s"


def dts(t, style: str = "R") -> str:
    return "—" if not t else f"<t:{int(t)}:{style}>"


def trunc(s: str, n: int) -> str:
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def pct(x: float | None, digits: int = 1) -> str:
    return "—" if x is None else f"{x * 100:.{digits}f}%"


MEDALS = {"gold": "🥇", "silver": "🥈", "bronze": "🥉", "good": "✅"}


def medal(m) -> str:
    return MEDALS.get(m or "", "")


def table(headers: list[str], rows: list[list], aligns: str | None = None) -> str:
    """Monospace table inside a code block. aligns: string of 'l'/'r' per column."""
    cols = len(headers)
    aligns = aligns or "l" * cols
    cells = [[str(c) for c in r] for r in rows]
    widths = [max(len(headers[i]), *(len(r[i]) for r in cells)) if cells else len(headers[i]) for i in range(cols)]

    def fmt(r):
        out = []
        for i, c in enumerate(r):
            out.append(c.rjust(widths[i]) if aligns[i] == "r" else c.ljust(widths[i]))
        return " ".join(out).rstrip()

    lines = [fmt(headers)] + [fmt(r) for r in cells]
    return "```\n" + "\n".join(lines) + "\n```"


def asset_id(icon: str | None) -> str | None:
    if not icon:
        return None
    return icon.replace("rbxassetid://", "") if icon.startswith("rbxassetid://") else None


def icon_url(base: str, icon: str | None) -> str | None:
    a = asset_id(icon)
    return f"{base}/image/{a}" if a else None


INVERTED_MIN = 2_000_000_000  # speedrun boards store (INT_MAX - time)
INT_MAX = 2_147_483_647


def board_style(board_id: str, codec: str | None, sample: int | None = None) -> str:
    """'plain' | 'inverted' (speedrun, lower time = better) | 'race' (encoded, shown raw)."""
    if codec and codec.startswith("Race"):
        return "race"
    if "speedrun" in board_id.lower() or (sample is not None and sample > INVERTED_MIN):
        return "inverted"
    return "plain"


def board_value(style: str, v: int | None, divisor: int = 1000) -> str:
    if v is None:
        return "—"
    if style == "inverted":
        t = (INT_MAX - v) / max(1, divisor)
        return f"{t:,.2f}s"
    if style == "race":
        return f"{v:,}*"
    return num(v)
