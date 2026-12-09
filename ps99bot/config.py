"""Environment-driven configuration (no third-party dotenv dependency)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _load_env_file(path: str = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _s(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _l(name: str) -> tuple[str, ...]:
    return tuple(x.strip() for x in os.environ.get(name, "").split(",") if x.strip())


@dataclass(frozen=True)
class Config:
    # --- Discord ---
    public_key: str
    bot_token: str
    app_id: str
    default_webhook: str          # optional: every notification also goes here
    auto_register: bool
    allow_unsigned: bool          # DEV/TEST ONLY: skip Ed25519 verification
    gateway: bool                 # outbound websocket to Discord: no public URL/tunnel needed
    proxy: str                    # optional http(s) proxy for Discord traffic only

    # --- Server / cluster ---
    host: str
    port: int
    data_dir: str
    shared_secret: str            # Worker<->node and node<->node HMAC secret
    node_name: str
    node_priority: int            # lower = preferred. laptop=0, fallback=1
    peers: tuple[str, ...]        # base URLs of the other nodes
    failover_after: int           # seconds without a healthy higher-priority peer
    sync_every: int

    # --- Upstream API ---
    api_base: str
    api_rpm: int                  # self-imposed request budget (<100/min limit)

    # --- Collection ---
    track_top_clans: int
    track_clans: tuple[str, ...]
    track_boards: tuple[str, ...]
    battle_poll: int
    board_poll: int
    release_poll: int
    retention_days: int
    roblox_names: bool

    # --- Charts / misc ---
    chart_idle: int
    speedrun_divisor: int
    log_level: str
    tz_offset: int                # hours shown on charts/cards (e.g. 3 for Moscow)

    # --- Hosting keep-alive (Render etc.) ---
    self_url: str                 # public URL to ping ourselves (Render sets RENDER_EXTERNAL_URL)
    self_ping_every: int          # seconds between self-pings


def load() -> Config:
    _load_env_file()
    return Config(
        public_key=_s("DISCORD_PUBLIC_KEY"),
        bot_token=_s("DISCORD_BOT_TOKEN"),
        app_id=_s("DISCORD_APP_ID"),
        default_webhook=_s("DEFAULT_WEBHOOK_URL"),
        auto_register=_s("AUTO_REGISTER", "1") == "1",
        allow_unsigned=_s("ALLOW_UNSIGNED", "0") == "1",
        gateway=_s("GATEWAY", "0") == "1",
        proxy=_s("PROXY"),
        host=_s("HOST", "0.0.0.0"),
        port=_i("PORT", 8080),
        data_dir=_s("DATA_DIR", "./data"),
        shared_secret=_s("SHARED_SECRET"),
        node_name=_s("NODE_NAME", "node"),
        node_priority=_i("NODE_PRIORITY", 0),
        peers=tuple(u.rstrip("/") for u in _l("PEERS")),
        failover_after=_i("FAILOVER_AFTER", 90),
        sync_every=_i("SYNC_EVERY", 300),
        api_base=_s("API_BASE", "https://ps99.biggamesapi.io").rstrip("/"),
        api_rpm=_i("API_RPM", 60),
        track_top_clans=_i("TRACK_TOP_CLANS", 10),
        track_clans=_l("TRACK_CLANS"),
        track_boards=_l("TRACK_BOARDS"),
        battle_poll=_i("BATTLE_POLL", 180),
        board_poll=_i("BOARD_POLL", 300),
        release_poll=_i("RELEASE_POLL", 300),
        retention_days=_i("RETENTION_DAYS", 120),
        roblox_names=_s("ROBLOX_NAMES", "1") == "1",
        chart_idle=_i("CHART_IDLE", 90),
        speedrun_divisor=_i("SPEEDRUN_DIVISOR", 1000),
        log_level=_s("LOG_LEVEL", "INFO").upper(),
        tz_offset=_i("TZ_OFFSET", 0),
        self_url=(_s("SELF_URL") or _s("RENDER_EXTERNAL_URL")).rstrip("/"),
        self_ping_every=_i("SELF_PING_EVERY", 600),
    )
