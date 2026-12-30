#!/usr/bin/env python3
"""End-to-end tests for shell-integration/bus/{server.py,bus.py}."""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
BUS_DIR = ROOT / "shell-integration/bus"
sys.path.insert(0, str(BUS_DIR))

import bus as bus_mod  # noqa: E402
import server as server_mod  # noqa: E402


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class BusEndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="jim-bus-test-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.db_path = str(Path(self.tmp.name) / "bus.db")
        self.token = "test-secret-token"
        self.port = free_port()
        self.store = server_mod.BusStore(self.db_path, ttl=2.0)
        self.httpd = server_mod.ThreadingHTTPServer(
            ("127.0.0.1", self.port),
            server_mod.make_handler(self.store, prefix="/bus", token=self.token),
        )
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.port}/bus"
        self.client = bus_mod.BusClient(url=self.url, token=self.token)
        self.env = {
            **os.environ,
            "JIM_BUS_URL": self.url,
            "JIM_BUS_TOKEN": self.token,
            "HOME": self.tmp.name,
        }
        self.addCleanup(self._stop_server)

    def _stop_server(self) -> None:
        self.httpd.shutdown()
        self.store.close()
        self.httpd.server_close()

    def run_bus(self, *args: str, stdin_text: str | None = None, env_extra: dict | None = None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(BUS_DIR / "bus.py"), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
        )

    def test_auth_required(self) -> None:
        bad = bus_mod.BusClient(url=self.url, token="wrong")
        with self.assertRaises(RuntimeError) as ctx:
            bad.health()
        self.assertIn("401", str(ctx.exception))

    def test_roster_routing_mentions_and_long_poll(self) -> None:
        self.client.announce("claude-mac", name="Claude Mac", runtime="claude", host="mac")
        self.client.announce("codex-computer", name="Codex Box", runtime="codex", host="computer")
        roster = self.client.roster()
        ids = [a["id"] for a in roster["agents"]]
        self.assertEqual(sorted(ids), ["claude-mac", "codex-computer"])

        # Start long-poll waiting for codex-computer before publishing.
        seq0 = roster["seq"]
        got = {}

        def waiter():
            got["res"] = self.client.poll(since=seq0, wait=5.0, for_id="codex-computer")

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.1)

        # Publish a direct message from claude-mac -> codex-computer.
        t0 = time.monotonic()
        pub = self.client.publish(to="agent:codex-computer", sender="claude-mac", text="check build")
        t.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.5)
        self.assertEqual(len(got["res"]["messages"]), 1)
        self.assertEqual(got["res"]["messages"][0]["text"], "check build")
        self.assertEqual(got["res"]["messages"][0]["from"], "claude-mac")

        # Broadcast reaches claude-mac, and @mention on custom topic routes to claude-mac too.
        seq1 = pub["seq"]
        self.client.publish(to="topic:dev", sender="codex-computer", text="hey @claude-mac tests pass")
        poll_claude = self.client.poll(since=seq1, wait=0.1, for_id="claude-mac")
        self.assertEqual(len(poll_claude["messages"]), 1)
        self.assertIn("claude-mac", poll_claude["messages"][0]["mentions"])

        # Tombstone removes agent immediately.
        self.client.tombstone("claude-mac")
        ids2 = [a["id"] for a in self.client.roster()["agents"]]
        self.assertEqual(ids2, ["codex-computer"])

    def test_cli_send_read_wait_and_watch_feed(self) -> None:
        r = self.run_bus("status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads(r.stdout)["ok"])

        self.run_bus("announce", "--id", "agy-mac", "--name", "Antigravity", "--runtime", "agy")
        r = self.run_bus("roster", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["agents"][0]["id"], "agy-mac")

        # Start watch-feed and verify it writes feed.json with agents + new message.
        feed = Path(self.tmp.name) / "feed.json"
        watcher = subprocess.Popen(
            [sys.executable, str(BUS_DIR / "bus.py"), "watch-feed", str(feed), str(os.getpid())],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            for _ in range(40):
                if feed.is_file():
                    break
                time.sleep(0.05)
            self.assertTrue(feed.is_file())
            self.run_bus("send", "--to", "all", "--from", "claude-mac", "--text", "hello everyone")
            found = False
            for _ in range(40):
                data = json.loads(feed.read_text(encoding="utf-8"))
                if any(m["text"] == "hello everyone" for m in data.get("messages", [])):
                    found = True
                    break
                time.sleep(0.05)
            self.assertTrue(found)
        finally:
            watcher.terminate()
            watcher.wait(timeout=5)
            if watcher.stderr:
                watcher.stderr.close()

    def test_claude_channel_mcp_push(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, str(BUS_DIR / "bus.py"), "channel"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**self.env, "JIM_CHANNEL_FORCE": "1", "JIM_BUS_ID": "claude-test"},
        )
        try:
            assert proc.stdin and proc.stdout
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            proc.stdin.flush()
            init_resp = json.loads(proc.stdout.readline())
            self.assertIn("claude/channel", init_resp["result"]["capabilities"]["experimental"])

            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            proc.stdin.flush()
            time.sleep(0.25)

            # Verify claude-test announced itself on the roster.
            ids = [a["id"] for a in self.client.roster()["agents"]]
            self.assertIn("claude-test", ids)

            # Publish a message from codex -> claude-test and expect notifications/claude/channel!
            self.client.publish(to="agent:claude-test", sender="codex-box", text="ping from codex")
            notif = json.loads(proc.stdout.readline())
            self.assertEqual(notif["method"], "notifications/claude/channel")
            self.assertEqual(notif["params"]["content"], "ping from codex")
            self.assertEqual(notif["params"]["meta"]["sender"], "codex-box")

            # Call bus_send tool back to codex-box.
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "bus_send",
                            "arguments": {"to": "agent:codex-box", "text": "pong from claude"},
                        },
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            call_resp = json.loads(proc.stdout.readline())
            self.assertFalse(call_resp["result"].get("isError", False))
            hist = self.client.history(for_id="codex-box", include_self=False)
            self.assertTrue(any(m["text"] == "pong from claude" for m in hist["messages"]))
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=5)

    def test_mcp_http_and_agy_hook(self) -> None:
        # Test Streamable HTTP MCP server.
        mcp_port = free_port()
        mcp_proc = subprocess.Popen(
            [sys.executable, str(BUS_DIR / "bus.py"), "mcp", "serve", "--port", str(mcp_port), "--id", "codex-test"],
            env=self.env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            url = f"http://127.0.0.1:{mcp_port}/mcp"
            for _ in range(40):
                try:
                    req = urllib.request.Request(
                        url,
                        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        tools = json.loads(resp.read().decode())["result"]["tools"]
                        names = {t["name"] for t in tools}
                        self.assertTrue({"bus_send", "bus_roster", "bus_read", "bus_wait"}.issubset(names))
                        break
                except Exception:
                    time.sleep(0.05)
            else:
                self.fail("MCP HTTP server did not start")
        finally:
            mcp_proc.terminate()
            mcp_proc.wait(timeout=5)
            if mcp_proc.stderr:
                mcp_proc.stderr.close()

        # Test agy-hook SessionStart + PreInvocation injection.
        hook_env = {"JIM_BUS_ID": "agy-test"}
        r1 = self.run_bus(
            "agy-hook",
            stdin_text=json.dumps({"hookEventName": "SessionStart", "conversationId": "conv-1", "cwd": self.tmp.name}),
            env_extra=hook_env,
        )
        self.assertEqual(r1.returncode, 0)
        self.assertEqual(json.loads(r1.stdout), {})

        self.client.publish(to="agent:agy-test", sender="claude-mac", text="please review diff")

        # invocationNum > 0 must NOT inject.
        r_mid = self.run_bus(
            "agy-hook",
            stdin_text=json.dumps(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-1",
                    "cwd": self.tmp.name,
                    "invocationNum": 2,
                }
            ),
            env_extra=hook_env,
        )
        self.assertEqual(json.loads(r_mid.stdout), {})

        # invocationNum == 0 injects unread message once.
        r2 = self.run_bus(
            "agy-hook",
            stdin_text=json.dumps(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-1",
                    "cwd": self.tmp.name,
                    "invocationNum": 0,
                }
            ),
            env_extra=hook_env,
        )
        out2 = json.loads(r2.stdout)
        self.assertIn("injectSteps", out2)
        self.assertIn("please review diff", out2["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Next invocationNum == 0 has no new messages -> empty {}.
        r3 = self.run_bus(
            "agy-hook",
            stdin_text=json.dumps(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-1",
                    "cwd": self.tmp.name,
                    "invocationNum": 0,
                }
            ),
            env_extra=hook_env,
        )
        self.assertEqual(json.loads(r3.stdout), {})

    def test_unix_websocket_roundtrip(self) -> None:
        sock_path = str(Path(self.tmp.name) / "ws.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(sock_path)
        srv.listen(1)
        received = []

        def ws_server():
            conn, _ = srv.accept()
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                key = ""
                for line in data.decode().split("\r\n"):
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode()
                )
                # Read one masked text frame from client.
                hdr = conn.recv(2)
                length = hdr[1] & 0x7F
                mask = conn.recv(4)
                payload = conn.recv(length)
                text = bytes(b ^ mask[i & 3] for i, b in enumerate(payload)).decode()
                received.append(text)
                # Send unmasked reply frame.
                reply = b'{"method":"thread/started","params":{"thread":{"id":"thr_1"}}}'
                conn.sendall(bytes([0x81, len(reply)]) + reply)
                time.sleep(0.2)

        t = threading.Thread(target=ws_server, daemon=True)
        t.start()
        try:
            ws = bus_mod.UnixWebSocket(sock_path)
            ws.send_text('{"id":1,"method":"initialize"}')
            msgs = []
            for _ in range(20):
                batch = ws.poll_messages()
                if batch:
                    msgs.extend(batch)
                    break
            self.assertEqual(received, ['{"id":1,"method":"initialize"}'])
            self.assertEqual(len(msgs), 1)
            self.assertEqual(json.loads(msgs[0])["params"]["thread"]["id"], "thr_1")
            ws.close()
        finally:
            srv.close()

    def test_multi_for_poll_and_mcp_wake_pane(self) -> None:
        # Multi-agent `for=a,b` poll delivers messages targeting either agent.
        self.client.announce("codex-a", runtime="codex", host="mac")
        self.client.announce("codex-b", runtime="codex", host="mac")
        seq0 = self.client.health()["seq"]
        self.client.publish(to="agent:codex-b", sender="claude-mac", text="check B")
        res = self.client.poll(since=seq0, wait=0.5, for_id="codex-a,codex-b", include_self=False)
        self.assertEqual(len(res["messages"]), 1)
        self.assertEqual(res["messages"][0]["text"], "check B")

        # Fake jimc that resolves session UUID -> project 7, pane 4 and logs term send calls.
        log_file = Path(self.tmp.name) / "jimc_calls.jsonl"
        fake_jimc = Path(self.tmp.name) / "fake_jimc"
        fake_jimc.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"log = open({str(log_file)!r}, 'a')\n"
            "args = sys.argv[1:]\n"
            "log.write(json.dumps(args) + '\\n')\n"
            "log.close()\n"
            "if args[:2] == ['project', 'list']:\n"
            "    print(json.dumps({'ok': True, 'projects': [{'id': 7, 'panes': 1}]}))\n"
            "elif args[:2] == ['pane', 'list']:\n"
            "    print(json.dumps({'ok': True, 'panes': [{'id': 4, 'kind': 'terminal', 'session': 'SESS-1234'}]}))\n"
            "else:\n"
            "    print(json.dumps({'ok': True}))\n",
            encoding="utf-8",
        )
        fake_jimc.chmod(0o755)

        proc = subprocess.Popen(
            [
                sys.executable,
                str(BUS_DIR / "bus.py"),
                "mcp",
                "--runtime",
                "agy",
                "--id",
                "agy-wake-test",
                "--announce",
                "--wake-pane",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **self.env,
                "JIM_SESSION_ID": "SESS-1234",
                "JIMC_BIN": str(fake_jimc),
            },
        )
        try:
            time.sleep(0.35)
            # Send a message while agy is idle -> MCP bridge wakes pane 4 in project 7!
            self.client.publish(to="agent:agy-wake-test", sender="claude-mac", text="wake up agy")
            woke = False
            for _ in range(40):
                if log_file.is_file():
                    calls = [json.loads(l) for l in log_file.read_text().splitlines() if l.strip()]
                    send_calls = [c for c in calls if c[:2] == ["term", "send"]]
                    if len(send_calls) >= 2:
                        self.assertEqual(send_calls[0][2], "4")
                        self.assertIn("wake up agy", send_calls[0][3])
                        self.assertIn("--enter", send_calls[1])
                        woke = True
                        break
                time.sleep(0.05)
            self.assertTrue(woke, "MCP wake-pane did not inject text + Enter into Jim Coil pane")

            # Subsequent agy-hook PreInvocation must NOT double-inject the same message!
            hook = self.run_bus(
                "agy-hook",
                stdin_text=json.dumps(
                    {"hookEventName": "PreInvocation", "conversationId": "c1", "cwd": self.tmp.name, "invocationNum": 0}
                ),
                env_extra={"JIM_BUS_ID": "agy-wake-test", "JIM_SESSION_ID": "SESS-1234"},
            )
            self.assertEqual(json.loads(hook.stdout), {})
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
            proc.wait(timeout=5)

        # Plain `claude` (without --channels) inside a Jim Coil pane also wakes via pane fallback.
        log_file.unlink(missing_ok=True)
        cproc = subprocess.Popen(
            [sys.executable, str(BUS_DIR / "bus.py"), "channel"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={
                **self.env,
                "JIM_BUS_ID": "claude-plain-pane",
                "JIM_SESSION_ID": "SESS-1234",
                "JIMC_BIN": str(fake_jimc),
            },
        )
        try:
            assert cproc.stdin and cproc.stdout
            cproc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            cproc.stdin.flush()
            cproc.stdout.readline()
            cproc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            cproc.stdin.flush()
            time.sleep(0.25)
            self.client.publish(to="agent:claude-plain-pane", sender="codex-box", text="wake plain claude")
            woke_claude = False
            for _ in range(40):
                if log_file.is_file():
                    calls = [json.loads(l) for l in log_file.read_text().splitlines() if l.strip()]
                    send_calls = [c for c in calls if c[:2] == ["term", "send"]]
                    if len(send_calls) >= 2 and "wake plain claude" in send_calls[0][3]:
                        woke_claude = True
                        break
                time.sleep(0.05)
            self.assertTrue(woke_claude, "plain claude channel fallback did not wake Jim Coil pane")
        finally:
            if cproc.stdin:
                cproc.stdin.close()
            if cproc.stdout:
                cproc.stdout.close()
            if cproc.stderr:
                cproc.stderr.close()
            cproc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
