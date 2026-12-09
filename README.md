# PS99 Clan & Leaderboard Bot

Discord bot (HTTP interactions, no gateway) for Pet Simulator 99: clan battles, per-player contributions,
event leaderboards, graphs, notifications, and laptop → free-host failover.

## 0. Easiest: local only, no tunnel (GATEWAY=1)
Set `GATEWAY=1` in `.env` (plus app id + bot token), **clear the Interactions Endpoint URL** in the Developer Portal, invite the bot
(scopes `bot` + `applications.commands`), run `python main.py`. The bot connects out to Discord; nothing inbound, no Cloudflare.
If Discord needs a proxy on your network, set `PROXY=http://127.0.0.1:<port>`. Sections 2-3 (tunnel/Worker/failover) are only for HTTP mode.
Failover in this mode: only the active node connects to the gateway, but nodes must reach each other's `/health`, which a laptop behind NAT can't offer —
so use gateway mode as a single node.

## 1. First run (5 min)
1. Discord Developer Portal → New Application → copy **Application ID** and **Public Key**, Bot tab → **Token**.
2. `pip install -r requirements.txt`, copy `.env.example` → `.env`, fill the three Discord values.
3. **Verify the API shapes on your machine:** `python scripts/check_api.py` (must end with `ALL FIELDS PRESENT`).
4. `python main.py` — slash commands register themselves. Invite the bot: OAuth2 URL with scopes `applications.commands bot`, permission *Send Messages + Embed Links*.
5. Discord needs a public HTTPS URL for *Interactions Endpoint URL* → step 2 below.

## 2. Make the laptop reachable (free): Cloudflare Tunnel
`cloudflared tunnel --url http://localhost:8080` (quick test) or a named tunnel with your domain.
Same URL goes in `PEERS` of the fallback node.

## 3. Failover architecture
```
Discord ──► Cloudflare Worker (free, always on) ──► laptop (prio 0)   ← normal
             verifies signature, answers PING     └► fallback (prio 1) ← when laptop /health fails
```
* Both nodes run the **same code**. Only the *active* node polls the API and sends notifications:
  a node is active unless a better-priority peer answered `/health` within `FAILOVER_AFTER` seconds.
  No double notifications; when the laptop returns, it takes over again and the fallback stands by.
* Nodes pull each other's history every `SYNC_EVERY` s (HMAC-signed `/internal/export`, idempotent), so the laptop back-fills
  what the fallback collected while it was off, and the fallback is never cold.
* Worker `cron` pings the fallback each minute **only while the primary is down**, so sleep-on-idle hosts stay awake.
* If every node is down the Worker still answers Discord (PING + a friendly "offline" reply).

Deploy the Worker: `cd worker && npx wrangler deploy` after editing `wrangler.toml` (`NODES`, `DISCORD_PUBLIC_KEY`).
Then set the Worker URL as **Interactions Endpoint URL** in the Developer Portal.

Fallback host options (free-tier terms change often — check before relying on them): Oracle Cloud Always Free VM,
Google Cloud e2-micro, or a free container host (Render/Koyeb/Hugging Face Spaces — use the `Dockerfile`; disk is
ephemeral there, which is fine because history re-syncs from the laptop). Fallback `.env`: `NODE_NAME=vps NODE_PRIORITY=1 PEERS=<laptop tunnel URL>`
and the same `SHARED_SECRET`; laptop `PEERS=<fallback URL>`.

## 4. Commands
| | |
|---|---|
| `/battle status · top · clan · players · player · compare · history` | live war: pace/h, gaps, ETA to overtake, projected final, contributors, share, top-3 concentration, members with 0 pts |
| `/clan info · top · members` | profile, medals, diamonds, roster with join date and battle points |
| `/event list · top · player · cutoffs` | event boards: pace, neighbours, rank 1/10/50/100 cutoffs with projected final |
| `/graph clans · pace · clan-players · all-players · compare · player · event-top · event-cutoffs · event-player` | PNG charts (also buttons under results) |
| `/league top · info` · `/releases latest · list` | leagues, game updates |
| `/notify set/remove/list/test` · `/watch clan/player/list/remove` | per-server alerts |
| `/status` | node role, API health, freshness, RAM |

Notifications: battle start / 1h / 10m / final results, clan overtakes (watched), event start / ending / final standings,
watched-player rank moves, game update (new + changed items), "servers will restart" heads-up on every update,
API outage/recovery, node failover.

## 5. Why it is light
* No gateway/websocket library (~43 MB idle RSS measured). Charts render in a **separate process** that exists only while drawing
  (+~70 MB) and is killed after `CHART_IDLE` s; results cached 2 min. One renderer, queue capped.
* History stores **only changed values** (step functions), WAL SQLite with a 3 MB cache, pruned after `RETENTION_DAYS`.
* Adaptive polling: 3 min in a war (1 min near the end), 15 min between wars; event boards 5 min (2 min last hour);
  clan rosters are polled only for the top `TRACK_TOP_CLANS` + watched clans. Self-limited to `API_RPM`, with response cache + request coalescing.
* Slash commands answer from the local DB/cache first; Discord deferral kicks in if upstream is slow.

## Known limits
* Pace, graphs, projections exist only from when the bot first saw a battle/board — the game API has no time series. Run it before a war starts.
* Per-player data for a clan needs that clan to be tracked (top N by default, or `/watch clan`); otherwise only the top-200 battle players are known.
* Speedrun boards are shown as seconds assuming `(2147483647 − value)/1000`; the unit is unverified — adjust `SPEEDRUN_DIVISOR`. "Race" boards show raw encoded values.
* `/battle compare` ETAs and "projected final" are linear extrapolations, labelled as estimates.

Tests: `python -m tests.test_smoke` and `python -m tests.test_http` (fake upstream, no network needed).

## Quick UX guide (v2)

- Every ranking is a rendered image card; charts have direct end labels.
- `board` is optional: event commands default to the live event. `/lb` = live event top, `/war` = current clan battle.
- `/link set player:<name/id> [clan:<name>]` once; then `/battle player`, `/battle clan`, `/event player` default to you.
- `/graph ... range:` picks the window (1h–7d or whole); the select menu under a chart changes it in place.
- Set `TZ_OFFSET=3` in `.env` for Moscow time on chart axes.
- Update by replacing the whole folder (including `assets/fonts`) and restarting.
