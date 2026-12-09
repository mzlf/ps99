"""Image renderer. Runs in a SEPARATE process so memory only exists while images are being drawn;
the parent kills it after CHART_IDLE seconds without work.

Two spec types:
  {"type": "card",  ...}  -> table cards (Pillow only, light)
  {"panels": [...]}       -> matplotlib charts (imported lazily)

Protocol (stdin/stdout, binary): request >I length + JSON; response >B status (0 ok/1 err) + >I length + PNG/err text.
Palette = validated dark categorical set (fixed order, never cycled; >8 -> "Other" grey).
"""
from __future__ import annotations

import io
import json
import os
import struct
import sys
from functools import lru_cache

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONTS = os.path.join(ROOT, "assets", "fonts")

SURFACE, CARD2, TILE = "#191919", "#1f1f1f", "#232323"
INK, INK2, MUTED = "#efefef", "#b4b4b4", "#8a8a8a"
GRID, AXIS, LINE = "#2c2c2c", "#474747", "#2e2e2e"
CAT = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"]
OTHER = "#7a7a7a"
GOLD, SILVER, BRONZE = "#f5b93f", "#c3c8d0", "#cd7f32"
POS, NEG = "#3ecf5a", "#eb6263"
TONES = {"pos": POS, "neg": NEG, "muted": MUTED, "gold": GOLD, None: INK}


def mix(fg: str, a: float, bg: str = SURFACE) -> str:
    f = [int(fg[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(bg[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(round(x * a + y * (1 - a)) for x, y in zip(f, b))


def _col(i):
    return CAT[i] if i < len(CAT) else OTHER


def _fmt_num(v, _pos=None):
    a = abs(v)
    for div, s in ((1e15, "Q"), (1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if a >= div:
            return f"{v / div:.3g}{s}"
    return f"{v:.3g}"


# ============================================================ card (Pillow)
@lru_cache(maxsize=32)
def _font(weight: str, size: int):
    from PIL import ImageFont
    name = {"r": "Inter-Regular.otf", "s": "Inter-SemiBold.otf", "b": "Inter-Bold.otf"}[weight]
    try:
        return ImageFont.truetype(os.path.join(FONTS, name), size)
    except OSError:
        import matplotlib
        return ImageFont.truetype(os.path.join(os.path.dirname(matplotlib.__file__), "mpl-data", "fonts", "ttf",
                                               "DejaVuSans-Bold.ttf" if weight != "r" else "DejaVuSans.ttf"), size)


def _fit(d, text, font, maxw):
    text = str(text)
    if d.textlength(text, font=font) <= maxw:
        return text
    while len(text) > 1 and d.textlength(text + "…", font=font) > maxw:
        text = text[:-1]
    return text + "…"


def render_card(spec: dict) -> bytes:
    from PIL import Image, ImageChops, ImageDraw

    S, PAD = 2, 32
    sections = spec.get("sections", [])
    accent = spec.get("accent", GOLD)
    sec_w = [sum(c["w"] for c in sc["cols"]) for sc in sections]
    W = max(sec_w + [spec.get("min_w", 700)]) + 2 * PAD
    stats = spec.get("stats", [])
    notes = spec.get("notes") or ([spec["note"]] if spec.get("note") else [])

    # ---- height
    HEAD = 78 if spec.get("subtitle") else 56
    TILE_H = 88
    y = PAD + HEAD + (TILE_H + 26 if stats else 8)
    sec_layout = []
    for sc in sections:
        two = any(r.get(c["k"] + "_sub") for r in sc["rows"] for c in sc["cols"] if c.get("t") == "text")
        rh = 56 if two else 46
        sec_layout.append((y, rh))
        y += (44 if sc.get("title") else 4) + 30 + rh * len(sc["rows"]) + 22
    note_h = (22 * len(notes) + 24) if notes else 0
    notes_top = y
    y += note_h + (12 if notes else 0)
    foot_top = y
    H = y + 52

    img = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    R = 24 * S
    d.rounded_rectangle((0, 0, W * S - 1, H * S - 1), radius=R, fill=SURFACE, outline="#2a2a2a", width=S)
    # soft accent glow at the top, clipped to the card's rounded corners
    gh = 240 * S
    glow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    ar, ag, ab = (int(accent[i:i + 2], 16) for i in (1, 3, 5))
    for yy in range(0, gh, 2):
        gd.line((0, yy, W * S, yy), fill=(ar, ag, ab, int(46 * (1 - yy / gh) ** 2)), width=2)
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, W * S - 1, H * S - 1), radius=R, fill=255)
    glow.putalpha(ImageChops.multiply(glow.getchannel("A"), mask))
    img.alpha_composite(glow)
    d = ImageDraw.Draw(img)

    def T(x, yy, s, w="r", size=14, fill=INK, anchor="lm"):
        d.text((x * S, yy * S), str(s), font=_font(w, size * S), fill=fill, anchor=anchor)

    def tl(s, w, size):
        return d.textlength(str(s), font=_font(w, size * S)) / S

    # ---- header
    d.rounded_rectangle((PAD * S, (PAD + 2) * S, (PAD + 6) * S, (PAD + 36) * S), radius=3 * S, fill=accent)
    badge_w = 0
    if spec.get("badge"):
        txt, color = spec["badge"]
        bw = tl(txt, "b", 13) + 42
        badge_w = bw + 16
        bx0 = W - PAD - bw
        d.rounded_rectangle((bx0 * S, (PAD + 6) * S, (bx0 + bw) * S, (PAD + 34) * S), radius=14 * S, fill=mix(color, 0.16), outline=mix(color, 0.7), width=S)
        d.ellipse(((bx0 + 14) * S, (PAD + 16) * S, (bx0 + 22) * S, (PAD + 24) * S), fill=color)
        T(bx0 + 30, PAD + 20, txt, "b", 13, color)
    T(PAD + 20, PAD + 19, _fit(d, spec["title"], _font("b", 28 * S), (W - 2 * PAD - 20 - badge_w) * S), "b", 28)
    if spec.get("subtitle"):
        T(PAD + 20, PAD + 56, _fit(d, spec["subtitle"], _font("r", 14 * S), (W - 2 * PAD - 20) * S), "r", 14, MUTED)
    y = PAD + HEAD

    # ---- KPI tiles (first one is the hero)
    if stats:
        n, gap = len(stats), 12
        tw = (W - 2 * PAD - gap * (n - 1)) / n
        for i, st in enumerate(stats):
            x0 = PAD + i * (tw + gap)
            hero = i == 0
            d.rounded_rectangle((x0 * S, y * S, (x0 + tw) * S, (y + TILE_H) * S), radius=16 * S,
                                fill=mix(accent, 0.12, TILE) if hero else TILE, outline=mix(accent, 0.5) if hero else LINE, width=S)
            T(x0 + 18, y + 25, st[0].upper(), "s", 11, mix(accent, 0.85, INK2) if hero else MUTED)
            fs = next((z for z in (28, 24, 21, 18) if tl(st[1], "b", z) <= tw - 32), 18)  # shrink to fit
            T(x0 + 18, y + 58, _fit(d, st[1], _font("b", fs * S), (tw - 32) * S), "b", fs, TONES.get(st[2] if len(st) > 2 else None, INK))
        y += TILE_H + 26
    else:
        y += 8

    # ---- sections
    for sc, w_sum, (top, rh) in zip(sections, sec_w, sec_layout):
        y = top
        cols = sc["cols"]
        widths = [c["w"] for c in cols]
        extra = (W - 2 * PAD) - w_sum
        if extra > 0:  # stretch the first text column so the table fills the card
            for i, c in enumerate(cols):
                if c.get("t") == "text":
                    widths[i] += extra
                    break
        if sc.get("title"):
            T(PAD, y + 20, sc["title"], "s", 17)
            y += 44
        else:
            y += 4
        x = PAD
        for c, cw in zip(cols, widths):
            al = c.get("a", "l")
            T({"l": x + 12, "r": x + cw - 12, "c": x + cw / 2}[al], y + 12, c["h"].upper(), "s", 11, MUTED, {"l": "lm", "r": "rm", "c": "mm"}[al])
            x += cw
        y += 30
        n_rows = len(sc["rows"])
        for ri, r in enumerate(sc["rows"]):
            cy = y + rh / 2
            rx0, rx1 = PAD, W - PAD
            # value bar = tinted fill behind the whole row
            for c in cols:
                if c.get("t") == "bar":
                    frac = max(0.0, min(1.0, float(r.get(c["k"] + "_f", 0) or 0)))
                    if frac > 0:
                        fx = rx0 + (rx1 - rx0) * (0.38 + 0.62 * frac)  # floor so short bars never cut through the name
                        d.rounded_rectangle((rx0 * S, (y + 2) * S, fx * S, (y + rh - 2) * S), radius=12 * S,
                                            fill=mix(r.get("color") or accent, 0.20 if ri == 0 else 0.11))
                    break
            if r.get("hl"):
                d.rounded_rectangle((rx0 * S, (y + 2) * S, rx1 * S, (y + rh - 2) * S), radius=12 * S, fill=None, outline=accent, width=2 * S)
            elif ri < n_rows - 1 and not any(c.get("t") == "bar" for c in cols):
                d.line(((rx0 + 12) * S, (y + rh) * S, (rx1 - 12) * S, (y + rh) * S), fill="#242424", width=S)
            x = PAD
            for c, cw in zip(cols, widths):
                k, t, al = c["k"], c.get("t", "num"), c.get("a", "l")
                v = r.get(k, "")
                tone = None
                if isinstance(v, (list, tuple)):
                    v, tone = v[0], v[1]
                if t == "rank":
                    rk = r.get("rank_n")
                    if sc.get("medals", True) and rk in (1, 2, 3):
                        mc = (GOLD, SILVER, BRONZE)[rk - 1]
                        d.ellipse(((x + cw / 2 - 15) * S, (cy - 15) * S, (x + cw / 2 + 15) * S, (cy + 15) * S), fill=mc)
                        T(x + cw / 2, cy, v, "b", 15, "#1a1a1a", "mm")
                    else:
                        T(x + cw / 2, cy, v, "s", 15, MUTED, "mm")
                elif t == "text":
                    tx = x + 12
                    if r.get("dot"):
                        d.ellipse((tx * S, (cy - 6) * S, (tx + 12) * S, (cy + 6) * S), fill=r["dot"])
                        tx += 22
                    sub = r.get(k + "_sub")
                    txt = _fit(d, v, _font("s", 17 * S), (x + cw - 8 - tx) * S)
                    T(tx, cy - (9 if sub else 0), txt, "s", 17, INK)
                    if sub:
                        T(tx, cy + 12, _fit(d, sub, _font("r", 12 * S), (x + cw - 8 - tx) * S), "r", 12, MUTED)
                elif t == "bar":
                    T(x + cw - 12, cy, v, "b", 17, INK, "rm")
                elif tone in ("pos", "neg") and v not in ("", "—"):  # chip
                    col = TONES[tone]
                    txt = _fit(d, v, _font("s", 14 * S), (cw - 16) * S)
                    chw = tl(txt, "s", 14) + 20
                    cx1 = {"l": x + 12 + chw, "r": x + cw - 8, "c": x + cw / 2 + chw / 2}[al]
                    d.rounded_rectangle(((cx1 - chw) * S, (cy - 13) * S, cx1 * S, (cy + 13) * S), radius=13 * S, fill=mix(col, 0.16, SURFACE))
                    T(cx1 - chw / 2, cy, txt, "s", 14, col, "mm")
                else:
                    fill = TONES.get(tone, INK) if t != "muted" else MUTED
                    wgt = "s" if t == "num" else "r"
                    ax_ = {"l": x + 12, "r": x + cw - 12, "c": x + cw / 2}[al]
                    T(ax_, cy, _fit(d, v, _font(wgt, 15 * S), (cw - 20) * S), wgt, 15, fill, {"l": "lm", "r": "rm", "c": "mm"}[al])
                x += cw
            y += rh

    # ---- notes callout
    if notes:
        d.rounded_rectangle((PAD * S, notes_top * S, (W - PAD) * S, (notes_top + note_h) * S), radius=14 * S, fill=TILE, outline=LINE, width=S)
        d.rounded_rectangle(((PAD + 12) * S, (notes_top + 12) * S, (PAD + 15) * S, (notes_top + note_h - 12) * S), radius=2 * S, fill=mix(accent, 0.8))
        for ni, nt in enumerate(notes):
            T(PAD + 28, notes_top + 12 + 11 + 22 * ni, _fit(d, nt, _font("r", 13 * S), (W - 2 * PAD - 44) * S), "r", 13, INK2)

    # ---- footer
    d.line((PAD * S, (foot_top + 8) * S, (W - PAD) * S, (foot_top + 8) * S), fill=LINE, width=S)
    T(PAD, foot_top + 32, spec.get("footer", ""), "r", 12, MUTED)
    d.ellipse(((W - PAD - 104) * S, (foot_top + 27) * S, (W - PAD - 96) * S, (foot_top + 35) * S), fill=accent)
    T(W - PAD, foot_top + 32, "PS99 tracker", "s", 12, "#6a6a6a", "rm")
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


# ============================================================ charts (matplotlib)
def _spread(fracs: list[float], gap: float):
    """Push label positions apart (axes fraction) so they never overlap; keeps order."""
    n = len(fracs)
    order = sorted(range(n), key=lambda i: fracs[i])
    pos = [fracs[i] for i in order]
    for i in range(1, n):
        pos[i] = max(pos[i], pos[i - 1] + gap)
    over = pos[-1] - 0.98 if n else 0
    if over > 0:
        pos = [p - over for p in pos]
        for i in range(n - 2, -1, -1):
            pos[i] = min(pos[i], pos[i + 1] - gap)
    out = [0.0] * n
    for p, i in zip(pos, order):
        out[i] = p
    return out


def render_chart(spec: dict) -> bytes:
    import glob

    import matplotlib

    matplotlib.use("Agg")
    from datetime import datetime, timezone

    import matplotlib.dates as mdates
    from matplotlib import font_manager as fm
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.ticker import FuncFormatter

    for f in glob.glob(os.path.join(FONTS, "*.otf")):
        fm.fontManager.addfont(f)
    matplotlib.rcParams["font.family"] = ["Inter", "DejaVu Sans"]

    panels = spec["panels"]
    W = 10.0
    top_h, foot_h = 1.05, 0.35
    heights, lefts, rights, bottoms, tops = [], [], [], [], []
    for p in panels:
        if p["kind"] == "hbar":
            heights.append(max(1.4, 0.33 * len(p["bars"]) + 0.2))
            lefts.append(1.75), rights.append(0.35), bottoms.append(0.5)
        else:
            heights.append(3.1)
            lefts.append(0.95), rights.append(2.15), bottoms.append(0.65)
        tops.append(0.55 if p.get("title") else 0.2)
    H = top_h + foot_h + sum(h + b + t for h, b, t in zip(heights, bottoms, tops))
    fig = Figure(figsize=(W, H), dpi=110, facecolor=SURFACE)
    FigureCanvasAgg(fig)
    fig.patches.append(matplotlib.patches.FancyBboxPatch((0.003, 0.003), 0.994, 0.994, boxstyle="round,pad=0,rounding_size=0.02",
                                                         transform=fig.transFigure, facecolor=SURFACE, edgecolor="#2a2a2a", linewidth=1.2, zorder=-10))
    fig.text(0.03, 1 - 0.32 / H, spec["title"], color=INK, fontsize=16, fontweight="bold", va="center", ha="left")
    if spec.get("subtitle"):
        fig.text(0.03, 1 - 0.68 / H, spec["subtitle"], color=MUTED, fontsize=9.5, va="center", ha="left")
    if spec.get("footer"):
        fig.text(0.97, 1 - 0.32 / H, spec["footer"], color=MUTED, fontsize=8.5, ha="right", va="center")

    y_in = H - top_h
    for p, h, l, r, b, t in zip(panels, heights, lefts, rights, bottoms, tops):
        y_in -= t
        ax = fig.add_axes([l / W, (y_in - h) / H, (W - l - r) / W, h / H])
        y_in -= h + b
        ax.set_facecolor(SURFACE)
        for s in ("top", "right", "left"):
            ax.spines[s].set_visible(False)
        ax.spines["bottom"].set_color(AXIS)
        ax.tick_params(colors=MUTED, labelsize=8.5, length=0)
        if p.get("title"):
            ax.set_title(p["title"], color=INK, fontsize=10.5, fontweight="semibold", loc="left", pad=10)
        kind = p["kind"]
        yfmt = FuncFormatter(lambda v, _: f"{v:g}s") if p.get("fmt") == "time" else FuncFormatter(_fmt_num)

        if kind == "hbar":
            bars = p["bars"]
            groups: dict = {}
            for bb in bars:
                g = bb.get("group")
                if g is not None and g not in groups:
                    groups[g] = len(groups)
            ys = list(range(len(bars)))[::-1]
            mx = max([bb["value"] for bb in bars] + [1])
            ax.barh(ys, [mx] * len(bars), color="#222222", height=0.62)
            ax.barh(ys, [bb["value"] for bb in bars], color=[_col(groups[bb["group"]]) if bb.get("group") is not None else CAT[0] for bb in bars], height=0.62)
            ax.set_xlim(0, mx * 1.0)
            ax.set_ylim(-0.6, len(bars) - 0.4)
            ax.set_yticks([])
            ax.set_xticks([])
            ax.spines["bottom"].set_visible(False)
            for y_, bb in zip(ys, bars):
                ax.text(-0.012, y_, bb["label"], color=INK, fontsize=9.5, fontweight="semibold", ha="right", va="center", transform=ax.get_yaxis_transform())
                ax.text(1.012, y_, bb.get("text") or _fmt_num(bb["value"]), color=INK, fontsize=9, ha="left", va="center", transform=ax.get_yaxis_transform())
            continue

        series = p["series"]
        inv = bool(p.get("invert"))
        tz = spec.get("tz", 0) * 3600

        def xs_of(s):
            return [datetime.fromtimestamp(t_ + tz, tz=timezone.utc) for t_ in s["x"]]

        if kind == "stack":
            allx = sorted({t_ for s in series for t_ in s["x"]})
            xs = [datetime.fromtimestamp(t_ + tz, tz=timezone.utc) for t_ in allx]
            ys = []
            for s in series:
                m, j, cur, out = list(zip(s["x"], s["y"])), 0, 0, []
                for t_ in allx:
                    while j < len(m) and m[j][0] <= t_:
                        cur = m[j][1]
                        j += 1
                    out.append(cur)
                ys.append(out)
            ax.stackplot(xs, *ys, colors=[_col(i) for i in range(len(series))], edgecolors=SURFACE, linewidth=0.7, step="post", alpha=0.96)
            tot = max(sum(c[-1] for c in ys), 1)
            ax.set_ylim(0, tot * 1.04)
            ends, acc = [], 0
            for i, c in enumerate(ys):
                ends.append((acc + c[-1] / 2, i, c[-1]))
                acc += c[-1]
            lo, hi = 0, tot * 1.04
            fr = _spread([(e[0] - lo) / (hi - lo) for e in ends], 0.075)
            for (yc, i, v), f in zip(ends, fr):
                ax.plot([1.016], [f], marker="s", markersize=6, color=_col(i), transform=ax.transAxes, clip_on=False, linestyle="none")
                ax.annotate(f"{series[i]['label']}  {_fmt_num(v)}", xy=(1.0, (yc - lo) / (hi - lo)), xycoords=ax.transAxes, xytext=(1.03, f), textcoords=ax.transAxes,
                            color=INK, fontsize=8.8, va="center", annotation_clip=False,
                            arrowprops=dict(arrowstyle="-", color=_col(i), lw=0.8, alpha=0.7, shrinkA=0, shrinkB=0))
            xs_all = xs
        else:
            vals = [v for s in series for v in s["y"]]
            if not vals:
                continue
            lo_, hi_ = min(vals), max(vals)
            if p.get("ymin") is not None:
                lo_ = min(lo_, p["ymin"])
            elif not inv and lo_ >= 0 and (hi_ - lo_) > 0.6 * hi_:
                lo_ = 0                                   # honest zero baseline unless the data is tightly clustered
            span = (hi_ - lo_) or max(abs(hi_), 1) * 0.1
            lo, hi = lo_ - span * 0.06, hi_ + span * 0.08
            if not inv and lo_ == 0:
                lo = 0
            ax.set_ylim((hi, lo) if inv else (lo, hi))
            if lo < 0 < hi:
                ax.axhline(0, color=AXIS, linewidth=0.9, zorder=1)
            for i, s in enumerate(series):
                xs = xs_of(s)
                col = _col(i)
                ax.plot(xs, s["y"], color=col, linewidth=2.2, drawstyle="steps-post" if s.get("step", True) else "default", solid_capstyle="round", zorder=3)
                if len(series) == 1 and not inv:
                    ax.fill_between(xs, s["y"], lo, color=col, alpha=0.10, step="post" if s.get("step", True) else None, linewidth=0, zorder=2)
                if xs:
                    ax.plot([xs[-1]], [s["y"][-1]], marker="o", markersize=6.5, color=col, markeredgecolor=SURFACE, markeredgewidth=1.6, zorder=4)
            ends = [(s["y"][-1], i) for i, s in enumerate(series) if s["y"]]
            fr0 = [((y_ - lo) / (hi - lo)) for y_, _ in ends]
            fr = _spread(fr0, 0.072)
            for (y_, i), f0, f in zip(ends, fr0, fr):
                col = _col(i)
                v_txt = (f"{y_:,.2f}s" if p.get("fmt") == "time" else _fmt_num(y_))
                ax.plot([1.018], [f], marker="s", markersize=6, color=col, transform=ax.transAxes, clip_on=False, linestyle="none")
                ax.annotate(f"{series[i]['label']}  {v_txt}", xy=(xs_of(series[i])[-1], y_), xycoords="data", xytext=(1.032, f), textcoords=ax.transAxes,
                            color=INK, fontsize=8.8, va="center", annotation_clip=False,
                            arrowprops=dict(arrowstyle="-", color=col, lw=0.8, alpha=0.65, shrinkA=0, shrinkB=3))
            xs_all = None
        ax.yaxis.set_major_formatter(yfmt)
        ax.yaxis.grid(True, color=GRID, linewidth=0.7)
        ax.set_axisbelow(True)
        loc = mdates.AutoDateLocator(minticks=3, maxticks=7)
        ax.xaxis.set_major_locator(loc)
        ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc, show_offset=True))
        ax.margins(x=0.0)
        if p.get("ylabel"):
            ax.set_ylabel(p["ylabel"], color=MUTED, fontsize=9)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=SURFACE, dpi=110)
    return buf.getvalue()


def render(spec: dict) -> bytes:
    return render_card(spec) if spec.get("type") == "card" else render_chart(spec)


def serve():
    os.environ.setdefault("MPLBACKEND", "Agg")
    rin, rout = sys.stdin.buffer, sys.stdout.buffer
    while True:
        hdr = rin.read(4)
        if len(hdr) < 4:
            return
        n = struct.unpack(">I", hdr)[0]
        spec = json.loads(rin.read(n))
        try:
            png, st = render(spec), 0
        except Exception as e:  # noqa: BLE001
            import traceback
            png, st = (f"{type(e).__name__}: {e}\n" + traceback.format_exc()[-600:]).encode(), 1
        rout.write(struct.pack(">BI", st, len(png)) + png)
        rout.flush()


if __name__ == "__main__":
    if "--serve" in sys.argv:
        serve()
    else:  # debugging: python -m ps99bot.chartproc spec.json out.png
        open(sys.argv[2], "wb").write(render(json.load(open(sys.argv[1]))))
