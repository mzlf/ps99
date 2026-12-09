// Cloudflare Worker (free plan): the public Discord "Interactions Endpoint URL".
//  - verifies Discord's Ed25519 signature, answers PING itself (so the URL stays valid even if every node is down)
//  - forwards the untouched request (body + signature headers) to the best healthy node; the node re-verifies it
//  - NODES = ordered by preference, e.g. laptop tunnel first, fallback VPS second
//  - cron (every minute): if the primary is down, ping the fallback so sleepy free hosts stay awake
// Secrets/vars (wrangler.toml / dashboard): DISCORD_PUBLIC_KEY, NODES="https://laptop.example.com,https://fallback.example.com"

const hex = (s) => Uint8Array.from(s.match(/../g).map((h) => parseInt(h, 16)));
let keyPromise;
function getKey(env) {
  keyPromise ??= (async () => {
    for (const name of ["Ed25519", "NODE-ED25519"]) {
      try {
        return await crypto.subtle.importKey("raw", hex(env.DISCORD_PUBLIC_KEY), { name, namedCurve: name }, false, ["verify"]);
      } catch (_) { /* try next */ }
    }
    throw new Error("Ed25519 unsupported");
  })();
  return keyPromise;
}

async function verified(req, body, env) {
  const sig = req.headers.get("X-Signature-Ed25519"), ts = req.headers.get("X-Signature-Timestamp");
  if (!sig || !ts) return false;
  const msg = new Uint8Array([...new TextEncoder().encode(ts), ...new Uint8Array(body)]);
  const key = await getKey(env);
  for (const name of ["Ed25519", "NODE-ED25519"]) {
    try { return await crypto.subtle.verify(name, key, hex(sig), msg); } catch (_) { /* try next */ }
  }
  return false;
}

const nodes = (env) => env.NODES.split(",").map((s) => s.trim().replace(/\/$/, "")).filter(Boolean);
const health = new Map(); // url -> {ok, at}  (per isolate; cheap and good enough)

async function isUp(url, maxAge = 15000) {
  const h = health.get(url);
  if (h && Date.now() - h.at < maxAge) return h.ok;
  let ok = false;
  try {
    const r = await fetch(url + "/health", { signal: AbortSignal.timeout(1500) });
    ok = r.ok;
  } catch (_) { /* down */ }
  health.set(url, { ok, at: Date.now() });
  return ok;
}

const json = (o) => new Response(JSON.stringify(o), { headers: { "content-type": "application/json" } });
const OFFLINE = {
  type: 4,
  data: { flags: 64, content: "⚠️ The bot's servers are offline right now. Please try again in a minute — it recovers automatically." },
};

export default {
  async fetch(req, env, ctx) {
    if (req.method !== "POST") return new Response("ps99 router ok");
    const body = await req.arrayBuffer();
    if (!(await verified(req, body, env))) return new Response("bad signature", { status: 401 });
    if (JSON.parse(new TextDecoder().decode(body)).type === 1) return json({ type: 1 });

    const headers = {
      "content-type": "application/json",
      "X-Signature-Ed25519": req.headers.get("X-Signature-Ed25519"),
      "X-Signature-Timestamp": req.headers.get("X-Signature-Timestamp"),
    };
    // Preferred healthy node first, then the others as a last resort (health cache may be stale).
    const list = nodes(env);
    const up = [];
    for (const n of list) if (await isUp(n)) up.push(n);
    const order = [...up, ...list.filter((n) => !up.includes(n))];
    for (const n of order) {
      try {
        const r = await fetch(n + "/interactions", { method: "POST", headers, body, signal: AbortSignal.timeout(2600) });
        if (r.ok) return new Response(r.body, { headers: { "content-type": "application/json" } });
        health.set(n, { ok: false, at: Date.now() });
      } catch (_) {
        health.set(n, { ok: false, at: Date.now() });
      }
    }
    return json(OFFLINE);
  },

  // Keeps a sleeping free-tier fallback awake only while the primary is down.
  async scheduled(_evt, env) {
    const list = nodes(env);
    if (list.length < 2) return;
    if (await isUp(list[0], 0)) return;
    await Promise.allSettled(list.slice(1).map((n) => fetch(n + "/health", { signal: AbortSignal.timeout(20000) })));
  },
};
