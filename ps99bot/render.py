"""Reply container + embed/component builders."""
from __future__ import annotations

from dataclasses import dataclass, field

GOLD, BLUE, GREEN, RED, GREY, PURPLE = 0xF5B93F, 0x338CED, 0x0AAC23, 0xDC3C3D, 0x6B7280, 0x9887EF


@dataclass
class Reply:
    content: str | None = None
    embeds: list = field(default_factory=list)
    components: list | None = None
    file: tuple[str, bytes] | None = None   # (filename, png bytes)
    ephemeral: bool = False
    update: bool = False                    # component click: edit the message in place

    def payload(self, for_edit: bool = False) -> dict:
        d: dict = {"embeds": self.embeds, "allowed_mentions": {"parse": []}}
        if self.content is not None:
            d["content"] = self.content
        if self.components is not None:
            d["components"] = self.components
        if self.ephemeral and not for_edit:
            d["flags"] = 64
        return d


def embed(title: str | None = None, desc: str | None = None, color: int = BLUE, fields=None,
          footer: str | None = None, thumb: str | None = None, image: str | None = None, ts: str | None = None):
    e: dict = {"color": color}
    if title:
        e["title"] = title[:256]
    if desc:
        e["description"] = desc[:4000]
    if fields:
        e["fields"] = [{"name": n[:256], "value": (v or "—")[:1024], "inline": bool(i)} for n, v, i in fields][:25]
    if footer:
        e["footer"] = {"text": footer[:2048]}
    if thumb:
        e["thumbnail"] = {"url": thumb}
    if image:
        e["image"] = {"url": image}
    if ts:
        e["timestamp"] = ts
    return e


def button(label: str, cid: str, style: int = 2, disabled: bool = False, emoji: str | None = None):
    b = {"type": 2, "style": style, "label": label[:80], "custom_id": cid[:100], "disabled": disabled}
    if emoji:
        b["emoji"] = {"name": emoji}
    return b


def row(*buttons):
    return {"type": 1, "components": [b for b in buttons if b]}


def pager(prefix: str, page: int, pages: int, extra: str = ""):
    """Prev/next buttons. custom_id = '<prefix>|<page>|<extra>'."""
    if pages <= 1:
        return None
    return row(
        button("◀", f"{prefix}|{page - 1}|{extra}", disabled=page <= 1),
        button(f"{page}/{pages}", f"{prefix}|{page}|{extra}", disabled=True),
        button("▶", f"{prefix}|{page + 1}|{extra}", disabled=page >= pages),
    )


def err(msg: str) -> Reply:
    return Reply(embeds=[embed("⚠️ " + msg[:200], color=RED)], ephemeral=True)
