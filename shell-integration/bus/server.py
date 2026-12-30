#!/usr/bin/env python3
"""jim-bus HTTP server — durable SQLite message bus designed for Gatekeeper proxy.

Binds to localhost (default 127.0.0.1:7791) and serves under /bus/*.
Gatekeeper terminates TLS and enforces Bearer/passkey auth in front of it.
Long-poll waits are capped at 25s so they always complete cleanly inside
Gatekeeper's 30s upstream read timeout.
"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
import time
from urllib.parse import parse_qs, urlparse

DEFAULT_BIND = "127.0.0.1:7791"
DEFAULT_DB = str(Path.home() / ".local/share/jim-bus/bus.db")
DEFAULT_PREFIX = "/bus"
DEFAULT_TTL = 60.0
MAX_WAIT = 25.0
MAX_BODY = 1024 * 1024
MENTION_RE = re.compile(r"(?<![A-Za-z0-9_./-])@([A-Za-z0-9][A-Za-z0-9_.-]{0,63})")


def resolve_topic(to: str | None, topic: str | None, roster_ids: set[str]) -> str | None:
    if topic:
        return topic.strip() or None
    if not to:
        return None
    dest = to.strip()
    if not dest:
        return None
    if dest == "all" or dest == "@all":
        return "agent.all"
    if dest.startswith("agent:"):
        rest = dest[6:].strip()
        return f"agent.inbox.{rest}" if rest else None
    if dest.startswith("topic:"):
        rest = dest[6:].strip()
        return rest or None
    if dest.startswith("@"):
        rest = dest[1:].strip()
        return f"agent.inbox.{rest}" if rest else None
    if dest.startswith("agent.") or "." in dest:
        return dest
    if dest in roster_ids:
        return f"agent.inbox.{dest}"
    return f"agent.inbox.{dest}"


def extract_mentions(text: str, roster_rows: list[dict]) -> list[str]:
    if not text or "@" not in text:
        return []
    by_lower: dict[str, str] = {}
    for row in roster_rows:
        aid = row["id"]
        by_lower[aid.lower()] = aid
        name = (row.get("name") or "").strip()
        if name:
            by_lower.setdefault(name.lower(), aid)
    found: list[str] = []
    seen: set[str] = set()
    for match in MENTION_RE.finditer(text):
        token = match.group(1)
        target = by_lower.get(token.lower(), token)
        if target not in seen:
            seen.add(target)
            found.append(target)
    return found


class BusStore:
    def __init__(self, db_path: str, ttl: float = DEFAULT_TTL) -> None:
        self.db_path = db_path
        self.ttl = ttl
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.roster_rev = 1
        self.closed = False

        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS messages (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                topic TEXT NOT NULL,
                sender TEXT NOT NULL,
                text TEXT NOT NULL,
                data_json TEXT,
                mentions_json TEXT NOT NULL DEFAULT '[]',
                retain INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_messages_topic_seq ON messages(topic, seq);

            CREATE TABLE IF NOT EXISTS retained (
                topic TEXT PRIMARY KEY,
                seq INTEGER NOT NULL,
                ts REAL NOT NULL,
                sender TEXT NOT NULL,
                text TEXT NOT NULL,
                data_json TEXT
            );

            CREATE TABLE IF NOT EXISTS roster (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                runtime TEXT NOT NULL DEFAULT '',
                host TEXT NOT NULL DEFAULT '',
                cwd TEXT NOT NULL DEFAULT '',
                pid INTEGER NOT NULL DEFAULT 0,
                pane TEXT NOT NULL DEFAULT '',
                session TEXT NOT NULL DEFAULT '',
                last_seen REAL NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}'
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()
            self.conn.close()

    def _current_seq_locked(self) -> int:
        row = self.conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM messages").fetchone()
        return int(row["s"]) if row else 0

    def _prune_stale_locked(self, now: float) -> bool:
        cutoff = now - self.ttl
        cur = self.conn.execute("DELETE FROM roster WHERE last_seen < ?", (cutoff,))
        if cur.rowcount > 0:
            self.conn.commit()
            self.roster_rev += 1
            return True
        return False

    def _roster_locked(self, now: float, include_stale: bool = False) -> list[dict]:
        if not include_stale:
            self._prune_stale_locked(now)
        rows = self.conn.execute(
            "SELECT id, name, runtime, host, cwd, pid, pane, session, last_seen, meta_json "
            "FROM roster ORDER BY host, runtime, id"
        ).fetchall()
        out = []
        for r in rows:
            try:
                meta = json.loads(r["meta_json"] or "{}")
            except json.JSONDecodeError:
                meta = {}
            out.append(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "runtime": r["runtime"],
                    "host": r["host"],
                    "cwd": r["cwd"],
                    "pid": r["pid"],
                    "pane": r["pane"],
                    "session": r["session"],
                    "last_seen": r["last_seen"],
                    "age": max(0, int(now - r["last_seen"])),
                    "meta": meta,
                }
            )
        return out

    def _row_to_msg(self, r: sqlite3.Row) -> dict:
        data = None
        if r["data_json"] is not None:
            try:
                data = json.loads(r["data_json"])
            except json.JSONDecodeError:
                data = r["data_json"]
        try:
            mentions = json.loads(r["mentions_json"] or "[]")
        except json.JSONDecodeError:
            mentions = []
        return {
            "seq": r["seq"],
            "ts": r["ts"],
            "topic": r["topic"],
            "from": r["sender"],
            "text": r["text"],
            "data": data,
            "mentions": mentions,
            "retain": bool(r["retain"]),
        }

    def _matches(
        self,
        msg: dict,
        for_ids: set[str],
        topics: set[str],
        include_self: bool,
    ) -> bool:
        if for_ids and not include_self and msg["from"] in for_ids:
            # In multi-agent polls, skip only when the sole target is the sender itself;
            # if another watched agent is addressed, deliver it.
            if len(for_ids) == 1:
                return False
        topic = msg["topic"]
        if topics and topic in topics:
            return True
        if for_ids:
            if topic == "agent.all":
                return True
            if topic.startswith("agent.inbox."):
                target = topic[len("agent.inbox.") :]
                if target in for_ids and (include_self or target != msg["from"]):
                    return True
            mentions = msg.get("mentions") or []
            for aid in for_ids:
                if aid in mentions and (include_self or aid != msg["from"]):
                    return True
            return False
        if topics:
            return False
        return True

    def health(self) -> dict:
        now = time.time()
        with self.lock:
            roster = self._roster_locked(now)
            return {
                "ok": True,
                "seq": self._current_seq_locked(),
                "roster_rev": self.roster_rev,
                "agents": len(roster),
            }

    def roster(self, include_stale: bool = False) -> dict:
        now = time.time()
        with self.lock:
            agents = self._roster_locked(now, include_stale=include_stale)
            return {
                "ok": True,
                "seq": self._current_seq_locked(),
                "roster_rev": self.roster_rev,
                "agents": agents,
            }

    def announce(self, payload: dict) -> dict:
        aid = str(payload.get("id") or "").strip()
        if not aid:
            raise ValueError("announce requires non-empty 'id'")
        now = time.time()
        name = str(payload.get("name") or "")
        runtime = str(payload.get("runtime") or "")
        host = str(payload.get("host") or "")
        cwd = str(payload.get("cwd") or "")
        pid = int(payload.get("pid") or 0)
        pane = str(payload.get("pane") or "")
        session = str(payload.get("session") or "")
        meta_json = json.dumps(payload.get("meta") or {}, separators=(",", ":"))

        with self.cond:
            prev = self.conn.execute(
                "SELECT name, runtime, host, cwd, pid, pane, session, meta_json "
                "FROM roster WHERE id = ?",
                (aid,),
            ).fetchone()
            changed = prev is None or (
                prev["name"] != name
                or prev["runtime"] != runtime
                or prev["host"] != host
                or prev["cwd"] != cwd
                or prev["pid"] != pid
                or prev["pane"] != pane
                or prev["session"] != session
                or prev["meta_json"] != meta_json
            )
            self.conn.execute(
                """
                INSERT INTO roster (id, name, runtime, host, cwd, pid, pane, session, last_seen, meta_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name,
                    runtime=excluded.runtime,
                    host=excluded.host,
                    cwd=excluded.cwd,
                    pid=excluded.pid,
                    pane=excluded.pane,
                    session=excluded.session,
                    last_seen=excluded.last_seen,
                    meta_json=excluded.meta_json
                """,
                (aid, name, runtime, host, cwd, pid, pane, session, now, meta_json),
            )
            self.conn.commit()
            if changed:
                self.roster_rev += 1
                self.cond.notify_all()
            return {
                "ok": True,
                "id": aid,
                "changed": changed,
                "roster_rev": self.roster_rev,
                "seq": self._current_seq_locked(),
            }

    def tombstone(self, aid: str) -> dict:
        aid = aid.strip()
        if not aid:
            raise ValueError("tombstone requires non-empty 'id'")
        with self.cond:
            cur = self.conn.execute("DELETE FROM roster WHERE id = ?", (aid,))
            self.conn.commit()
            removed = cur.rowcount > 0
            if removed:
                self.roster_rev += 1
                self.cond.notify_all()
            return {"ok": True, "id": aid, "removed": removed, "roster_rev": self.roster_rev}

    def publish(self, payload: dict) -> dict:
        now = time.time()
        sender = str(payload.get("from") or payload.get("sender") or "anonymous").strip() or "anonymous"
        text = str(payload.get("text") or "")
        retain = bool(payload.get("retain", False))
        data = payload.get("data")
        data_json = None if data is None else json.dumps(data, separators=(",", ":"))

        with self.cond:
            roster_rows = self._roster_locked(now)
            roster_ids = {r["id"] for r in roster_rows}
            topic = resolve_topic(payload.get("to"), payload.get("topic"), roster_ids)
            if not topic:
                raise ValueError("publish requires 'to' or 'topic'")
            mentions = extract_mentions(text, roster_rows)
            if topic.startswith("agent.inbox."):
                target_id = topic[len("agent.inbox.") :]
                if target_id and target_id not in mentions:
                    mentions.append(target_id)
            mentions_json = json.dumps(mentions, separators=(",", ":"))

            cur = self.conn.execute(
                """
                INSERT INTO messages (ts, topic, sender, text, data_json, mentions_json, retain)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (now, topic, sender, text, data_json, mentions_json, 1 if retain else 0),
            )
            seq = int(cur.lastrowid)
            if retain:
                if text == "" and data is None:
                    self.conn.execute("DELETE FROM retained WHERE topic = ?", (topic,))
                else:
                    self.conn.execute(
                        """
                        INSERT INTO retained (topic, seq, ts, sender, text, data_json)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(topic) DO UPDATE SET
                            seq=excluded.seq, ts=excluded.ts, sender=excluded.sender,
                            text=excluded.text, data_json=excluded.data_json
                        """,
                        (topic, seq, now, sender, text, data_json),
                    )
            self.conn.commit()
            msg = {
                "seq": seq,
                "ts": now,
                "topic": topic,
                "from": sender,
                "text": text,
                "data": data,
                "mentions": mentions,
                "retain": retain,
            }
            self.cond.notify_all()
            return {"ok": True, "seq": seq, "message": msg}

    def history(
        self,
        since: int = 0,
        limit: int = 50,
        topic: str | None = None,
        for_id: str | None = None,
        topics: set[str] | None = None,
        include_self: bool = True,
    ) -> dict:
        now = time.time()
        limit = max(1, min(limit, 500))
        topic_set = set(topics or set())
        if topic:
            topic_set.add(topic)
        for_ids = {x.strip() for x in (for_id or "").split(",") if x.strip()}

        with self.lock:
            agents = self._roster_locked(now)
            if since > 0:
                rows = self.conn.execute(
                    "SELECT seq, ts, topic, sender, text, data_json, mentions_json, retain "
                    "FROM messages WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (since, limit * 4),
                ).fetchall()
            else:
                rows = list(
                    reversed(
                        self.conn.execute(
                            "SELECT seq, ts, topic, sender, text, data_json, mentions_json, retain "
                            "FROM messages ORDER BY seq DESC LIMIT ?",
                            (limit * 4,),
                        ).fetchall()
                    )
                )
            matched = []
            for r in rows:
                m = self._row_to_msg(r)
                if self._matches(m, for_ids, topic_set, include_self):
                    matched.append(m)
            if len(matched) > limit:
                matched = matched[-limit:]
            return {
                "ok": True,
                "seq": self._current_seq_locked(),
                "roster_rev": self.roster_rev,
                "messages": matched,
                "agents": agents,
            }

    def poll(
        self,
        since: int,
        wait: float = 20.0,
        for_id: str | None = None,
        topics: set[str] | None = None,
        include_self: bool = False,
        roster_rev: int | None = None,
        limit: int = 100,
    ) -> dict:
        wait = max(0.0, min(wait, MAX_WAIT))
        deadline = time.monotonic() + wait
        topic_set = set(topics or set())
        for_ids = {x.strip() for x in (for_id or "").split(",") if x.strip()}

        with self.cond:
            while True:
                if self.closed:
                    return {
                        "ok": True,
                        "seq": 0,
                        "roster_rev": self.roster_rev,
                        "messages": [],
                        "agents": [],
                    }
                now = time.time()
                agents = self._roster_locked(now)
                rows = self.conn.execute(
                    "SELECT seq, ts, topic, sender, text, data_json, mentions_json, retain "
                    "FROM messages WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                    (since, limit * 4),
                ).fetchall()
                matched = []
                for r in rows:
                    m = self._row_to_msg(r)
                    if self._matches(m, for_ids, topic_set, include_self):
                        matched.append(m)
                        if len(matched) >= limit:
                            break
                roster_changed = roster_rev is not None and self.roster_rev != roster_rev
                if matched or roster_changed or self.closed:
                    return {
                        "ok": True,
                        "seq": self._current_seq_locked(),
                        "roster_rev": self.roster_rev,
                        "messages": matched,
                        "agents": agents,
                    }
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {
                        "ok": True,
                        "seq": self._current_seq_locked(),
                        "roster_rev": self.roster_rev,
                        "messages": [],
                        "agents": agents,
                    }
                # Wake periodically so stale-roster pruning is noticed promptly.
                self.cond.wait(timeout=min(remaining, 5.0))


def make_handler(store: BusStore, prefix: str, token: str | None):
    norm_prefix = prefix.rstrip("/")

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            # Keep logs quiet unless JIM_BUS_LOG=1
            if os.environ.get("JIM_BUS_LOG") == "1":
                super().log_message(fmt, *args)

        def _send_json(self, status: int, body: dict) -> None:
            raw = (json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _check_auth(self) -> bool:
            if not token:
                return True
            auth = self.headers.get("Authorization") or ""
            if auth == f"Bearer {token}":
                return True
            self._send_json(401, {"ok": False, "error": "unauthorized"})
            return False

        def _route(self) -> tuple[str, dict[str, list[str]]]:
            parsed = urlparse(self.path)
            p = parsed.path
            if norm_prefix and p.startswith(norm_prefix):
                p = p[len(norm_prefix) :]
            if not p:
                p = "/"
            return p, parse_qs(parsed.query)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > MAX_BODY:
                raise ValueError("body too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            if not raw.strip():
                return {}
            val = json.loads(raw.decode("utf-8"))
            if not isinstance(val, dict):
                raise ValueError("JSON body must be an object")
            return val

        def do_GET(self) -> None:
            if not self._check_auth():
                return
            route, q = self._route()
            try:
                if route in ("/", "/health"):
                    self._send_json(200, store.health())
                elif route == "/roster":
                    include_stale = q.get("include_stale", ["0"])[0] in ("1", "true")
                    self._send_json(200, store.roster(include_stale=include_stale))
                elif route == "/history":
                    since = int(q.get("since", ["0"])[0])
                    limit = int(q.get("limit", ["50"])[0])
                    topic = q.get("topic", [None])[0]
                    for_id = q.get("for", [None])[0]
                    topics_raw = q.get("topics", [""])[0]
                    topics = {t.strip() for t in topics_raw.split(",") if t.strip()}
                    include_self = q.get("include_self", ["1"])[0] in ("1", "true")
                    self._send_json(
                        200,
                        store.history(
                            since=since,
                            limit=limit,
                            topic=topic,
                            for_id=for_id,
                            topics=topics,
                            include_self=include_self,
                        ),
                    )
                elif route == "/poll":
                    since = int(q.get("since", ["0"])[0])
                    wait = float(q.get("wait", ["20"])[0])
                    for_id = q.get("for", [None])[0]
                    topics_raw = q.get("topics", [""])[0]
                    topics = {t.strip() for t in topics_raw.split(",") if t.strip()}
                    include_self = q.get("include_self", ["0"])[0] in ("1", "true")
                    rrev_raw = q.get("roster_rev", [None])[0]
                    rrev = int(rrev_raw) if rrev_raw is not None else None
                    limit = int(q.get("limit", ["100"])[0])
                    self._send_json(
                        200,
                        store.poll(
                            since=since,
                            wait=wait,
                            for_id=for_id,
                            topics=topics,
                            include_self=include_self,
                            roster_rev=rrev,
                            limit=limit,
                        ),
                    )
                else:
                    self._send_json(404, {"ok": False, "error": f"not found: {route}"})
            except ValueError as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})

        def do_POST(self) -> None:
            if not self._check_auth():
                return
            route, _ = self._route()
            try:
                body = self._read_json_body()
                if route == "/announce":
                    self._send_json(200, store.announce(body))
                elif route == "/tombstone":
                    self._send_json(200, store.tombstone(str(body.get("id") or "")))
                elif route in ("/publish", "/send"):
                    self._send_json(200, store.publish(body))
                else:
                    self._send_json(404, {"ok": False, "error": f"not found: {route}"})
            except (ValueError, json.JSONDecodeError) as e:
                self._send_json(400, {"ok": False, "error": str(e)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e)})

    return Handler


def run_server(
    bind: str = DEFAULT_BIND,
    db: str = DEFAULT_DB,
    prefix: str = DEFAULT_PREFIX,
    ttl: float = DEFAULT_TTL,
    token_file: str | None = None,
) -> int:
    host, _, port_str = bind.rpartition(":")
    if not host:
        host = "127.0.0.1"
    port = int(port_str)
    token = None
    if token_file:
        token = Path(token_file).read_text(encoding="utf-8").strip()

    store = BusStore(db_path=db, ttl=ttl)
    handler = make_handler(store, prefix=prefix, token=token)
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True

    def stop(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    print(f"jim-bus server listening on http://{host}:{port}{prefix} (db={db})", file=sys.stderr, flush=True)
    try:
        httpd.serve_forever()
    finally:
        store.close()
        httpd.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="jim-bus HTTP server")
    parser.add_argument("--bind", default=os.environ.get("JIM_BUS_BIND", DEFAULT_BIND))
    parser.add_argument("--db", default=os.environ.get("JIM_BUS_DB", DEFAULT_DB))
    parser.add_argument("--prefix", default=os.environ.get("JIM_BUS_PREFIX", DEFAULT_PREFIX))
    parser.add_argument("--ttl", type=float, default=float(os.environ.get("JIM_BUS_TTL", str(DEFAULT_TTL))))
    parser.add_argument("--token-file", default=os.environ.get("JIM_BUS_TOKEN_FILE"))
    args = parser.parse_args(argv)
    return run_server(
        bind=args.bind,
        db=args.db,
        prefix=args.prefix,
        ttl=args.ttl,
        token_file=args.token_file,
    )


if __name__ == "__main__":
    raise SystemExit(main())
