"""SQLite layer: low-memory settings, delta-compressed history, peer sync spec.

History tables only get a row when a value CHANGES (step-function semantics), which
keeps both disk and the memory needed to chart/query small.
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager

from .util import jdumps, jloads, now

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT, upd INTEGER);
CREATE TABLE IF NOT EXISTS battle(id TEXT PRIMARY KEY, title TEXT, start INTEGER, finish INTEGER,
  state TEXT, total INTEGER, seen INTEGER, meta TEXT);
CREATE TABLE IF NOT EXISTS clan_pts(b TEXT, ts INTEGER, clan TEXT, pts INTEGER, place INTEGER,
  PRIMARY KEY(b, clan, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS clan_pts_ts ON clan_pts(ts);
CREATE TABLE IF NOT EXISTS player_pts(b TEXT, ts INTEGER, uid INTEGER, clan TEXT, pts INTEGER,
  PRIMARY KEY(b, uid, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS player_pts_ts ON player_pts(ts);
CREATE INDEX IF NOT EXISTS player_pts_clan ON player_pts(b, clan);
CREATE TABLE IF NOT EXISTS player(uid INTEGER PRIMARY KEY, name TEXT, uname TEXT, upd INTEGER);
CREATE INDEX IF NOT EXISTS player_name ON player(name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS clan_info(name TEXT PRIMARY KEY, upd INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS board(id TEXT PRIMARY KEY, state TEXT, ends INTEGER, codec TEXT,
  list_size INTEGER, seen INTEGER);
CREATE TABLE IF NOT EXISTS lb_pts(board TEXT, ts INTEGER, uid INTEGER, rank INTEGER, val INTEGER,
  PRIMARY KEY(board, uid, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lb_pts_ts ON lb_pts(ts);
CREATE TABLE IF NOT EXISTS lb_cut(board TEXT, ts INTEGER, rank INTEGER, val INTEGER,
  PRIMARY KEY(board, rank, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS lb_cut_ts ON lb_cut(ts);
CREATE TABLE IF NOT EXISTS lb_final(board TEXT, ends INTEGER, rank INTEGER, uid INTEGER, val INTEGER,
  cap INTEGER, PRIMARY KEY(board, ends, rank)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS release(version INTEGER PRIMARY KEY, published TEXT, imported TEXT,
  added INTEGER, changed INTEGER, summary TEXT, seen INTEGER);
CREATE TABLE IF NOT EXISTS sub(guild TEXT, kind TEXT, channel TEXT, role TEXT, upd INTEGER,
  PRIMARY KEY(guild, kind));
CREATE TABLE IF NOT EXISTS watch(guild TEXT, kind TEXT, target TEXT, extra TEXT, upd INTEGER,
  PRIMARY KEY(guild, kind, target));
CREATE TABLE IF NOT EXISTS notified(key TEXT PRIMARY KEY, ts INTEGER);
CREATE TABLE IF NOT EXISTS link(duser TEXT PRIMARY KEY, uid INTEGER, upd INTEGER);
"""

# (table, columns, timestamp column, upsert-key or None for append-only)
SYNC = (
    ("battle", ("id", "title", "start", "finish", "state", "total", "seen", "meta"), "seen", ("id",)),
    ("clan_pts", ("b", "ts", "clan", "pts", "place"), "ts", None),
    ("player_pts", ("b", "ts", "uid", "clan", "pts"), "ts", None),
    ("lb_pts", ("board", "ts", "uid", "rank", "val"), "ts", None),
    ("lb_cut", ("board", "ts", "rank", "val"), "ts", None),
    ("lb_final", ("board", "ends", "rank", "uid", "val", "cap"), "cap", None),
    ("board", ("id", "state", "ends", "codec", "list_size", "seen"), "seen", ("id",)),
    ("player", ("uid", "name", "uname", "upd"), "upd", ("uid",)),
    ("clan_info", ("name", "upd", "data"), "upd", ("name",)),
    ("release", ("version", "published", "imported", "added", "changed", "summary", "seen"), "seen", ("version",)),
    ("sub", ("guild", "kind", "channel", "role", "upd"), "upd", ("guild", "kind")),
    ("watch", ("guild", "kind", "target", "extra", "upd"), "upd", ("guild", "kind", "target")),
    ("notified", ("key", "ts"), "ts", None),
    ("link", ("duser", "uid", "upd"), "upd", ("duser",)),
)
SYNC_BY_NAME = {s[0]: s for s in SYNC}

HISTORY_TABLES = ("clan_pts", "player_pts", "lb_pts", "lb_cut")


def _insert_sql(spec) -> str:
    t, cols, tscol, key = spec
    ph = ",".join("?" * len(cols))
    if not key:
        return f"INSERT OR IGNORE INTO {t}({','.join(cols)}) VALUES({ph})"
    sets = ",".join(f"{c}=excluded.{c}" for c in cols if c not in key)
    return (f"INSERT INTO {t}({','.join(cols)}) VALUES({ph}) ON CONFLICT({','.join(key)}) "
            f"DO UPDATE SET {sets} WHERE excluded.{tscol} > {t}.{tscol}")


class DB:
    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        new = path == ":memory:" or not os.path.exists(path)
        self.c = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=30)
        if new:
            self.c.execute("PRAGMA auto_vacuum=INCREMENTAL")
        self.c.execute("PRAGMA journal_mode=WAL")
        self.c.execute("PRAGMA synchronous=NORMAL")
        self.c.execute("PRAGMA cache_size=-3000")      # ~3 MB page cache
        self.c.execute("PRAGMA mmap_size=0")
        self.c.execute("PRAGMA wal_autocheckpoint=500")
        self.c.executescript(SCHEMA)

    def reader(self) -> "DB":
        """Independent connection (for streaming exports / threads)."""
        return DB(self.path)

    # ---- basic helpers ----
    def q(self, sql, args=()):
        return self.c.execute(sql, args).fetchall()

    def one(self, sql, args=()):
        return self.c.execute(sql, args).fetchone()

    def run(self, sql, args=()):
        return self.c.execute(sql, args)

    @contextmanager
    def tx(self):
        self.c.execute("BEGIN IMMEDIATE")
        try:
            yield self.c
        except BaseException:
            self.c.execute("ROLLBACK")
            raise
        else:
            self.c.execute("COMMIT")

    def many(self, sql, rows):
        if not rows:
            return
        with self.tx():
            self.c.executemany(sql, rows)

    # ---- kv ----
    def kget(self, k, default=None):
        r = self.one("SELECT v FROM kv WHERE k=?", (k,))
        return r[0] if r else default

    def kset(self, k, v):
        self.run("INSERT INTO kv(k,v,upd) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, upd=excluded.upd",
                 (k, str(v), now()))

    # ---- players ----
    def names(self, uids) -> dict[int, str]:
        uids = list({int(u) for u in uids})
        out: dict[int, str] = {}
        for i in range(0, len(uids), 500):
            chunk = uids[i:i + 500]
            rows = self.q(f"SELECT uid,name FROM player WHERE uid IN ({','.join('?' * len(chunk))})", chunk)
            out.update({r[0]: r[1] for r in rows})
        return out

    def name(self, uid) -> str:
        return self.names([uid]).get(int(uid)) or f"ID:{uid}"

    def set_names(self, rows):
        """rows: (uid, name, uname). Only touches rows that changed."""
        t = now()
        with self.tx():
            for uid, name, uname in rows:
                if not name:
                    continue
                cur = self.c.execute("SELECT name,uname FROM player WHERE uid=?", (uid,)).fetchone()
                if cur is None:
                    self.c.execute("INSERT INTO player(uid,name,uname,upd) VALUES(?,?,?,?)", (uid, name, uname, t))
                elif cur[0] != name or (uname and cur[1] != uname):
                    self.c.execute("UPDATE player SET name=?, uname=COALESCE(?,uname), upd=? WHERE uid=?",
                                   (name, uname, t, uid))

    def find_player(self, text: str):
        """id or (case-insensitive) name/username -> uid or None."""
        text = text.strip().lstrip("@")
        if text.isdigit():
            return int(text)
        r = self.one("SELECT uid FROM player WHERE name=? COLLATE NOCASE OR uname=? COLLATE NOCASE LIMIT 1",
                     (text, text))
        if r:
            return r[0]
        r = self.one("SELECT uid FROM player WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE LIMIT 1",
                     (like_escape(text) + "%",))
        return r[0] if r else None

    # ---- sync ----
    def export_rows(self, table: str, since: int, batch: int = 2000):
        t, cols, tscol, _ = SYNC_BY_NAME[table]
        cur = self.c.execute(f"SELECT {','.join(cols)} FROM {t} WHERE {tscol} > ?", (since,))
        while True:
            rows = cur.fetchmany(batch)
            if not rows:
                return
            yield rows

    def import_rows(self, table: str, rows: list[list]) -> int:
        spec = SYNC_BY_NAME.get(table)
        if not spec or not rows:
            return 0
        self.many(_insert_sql(spec), [tuple(r) for r in rows])
        return len(rows)

    # ---- maintenance ----
    def prune(self, retention_days: int):
        cut = now() - retention_days * 86400
        with self.tx():
            for t in HISTORY_TABLES:
                self.c.execute(f"DELETE FROM {t} WHERE ts < ?", (cut,))
            self.c.execute("DELETE FROM notified WHERE ts < ?", (now() - 30 * 86400,))
        self.c.execute("PRAGMA incremental_vacuum(200)")
        self.c.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def size_bytes(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def close(self):
        try:
            self.c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            self.c.close()


def like_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


__all__ = ["DB", "SYNC", "SYNC_BY_NAME", "like_escape", "jdumps", "jloads"]
