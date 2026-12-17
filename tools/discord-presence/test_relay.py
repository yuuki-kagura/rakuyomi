"""Run: python3 -m unittest tools/discord-presence/test_relay.py (Linux/macOS)."""
import base64
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import HTTPServer

sys.path.insert(0, os.path.dirname(__file__))
import relay  # noqa: E402


class FakeDiscord:
    """Accepts one IPC client, answers the handshake and records frames."""

    def __init__(self, path, reject=False, chatty=False):
        self.frames = []
        self.reject = reject
        self.chatty = chatty
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen(1)
        threading.Thread(target=self._serve, daemon=True).start()

    def _read(self, conn, n):
        buf = b""
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError
            buf += chunk
        return buf

    def _serve(self):
        conn, _ = self.server.accept()
        while True:
            try:
                op, length = struct.unpack("<II", self._read(conn, 8))
                payload = json.loads(self._read(conn, length))
            except ConnectionError:
                return
            self.frames.append((op, payload))
            if op == relay.OP_PONG:
                continue
            if op == 0:
                conn.sendall(relay.encode_frame(1, {"evt": "READY", "data": {}}))
                continue
            if self.chatty:
                # a ping and an unrelated event arrive before the real reply
                conn.sendall(relay.encode_frame(relay.OP_PING, {"n": 1}))
                conn.sendall(relay.encode_frame(1, {"evt": "ACTIVITY_JOIN", "nonce": None}))
            evt = "ERROR" if self.reject else None
            conn.sendall(relay.encode_frame(1, {"evt": evt, "nonce": payload.get("nonce"),
                                                "data": {"message": "bad activity"}}))


class RelayTest(unittest.TestCase):
    def test_build_activity(self):
        activity = relay.build_activity(
            {"manga": "Frieren", "chapter": "Ch. 42", "source": "MangaDex",
             "cover_url": "https://example.com/c.jpg"}, 100)
        self.assertEqual(activity["details"], "Reading Frieren")
        self.assertEqual(activity["state"], "Ch. 42")
        self.assertEqual(activity["assets"]["large_image"], "https://example.com/c.jpg")
        self.assertIsNone(relay.build_activity({"manga": None}, 0))
        self.assertEqual(activity["assets"]["small_image"], relay.LOGO_ASSET)
        self.assertEqual(relay.build_activity({"manga": "X", "cover_url": "http://insecure"}, 0)["assets"],
                         {"large_image": relay.LOGO_ASSET, "large_text": "Rakuyomi"})
        self.assertLessEqual(len(relay.build_activity({"manga": "x" * 500}, 0)["details"]), 128)

    def start(self, tmp, reject=False, chatty=False):
        os.environ["XDG_RUNTIME_DIR"] = tmp
        discord = FakeDiscord(os.path.join(tmp, "discord-ipc-0"), reject, chatty)
        server = HTTPServer(("127.0.0.1", 0), relay.make_handler(
            relay.Relay(relay.DiscordIpc("123"), 900), "k3y"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/presence"

        def post(body, key="k3y"):
            headers = {"Content-Type": "application/json"}
            if key:
                headers["Authorization"] = "Basic " + base64.b64encode(f"{key}:".encode()).decode()
            try:
                return urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode(), headers)).status
            except urllib.error.HTTPError as e:
                return e.code

        return discord, post

    def test_rejects_wrong_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            discord, post = self.start(tmp)
            self.assertEqual(post({"manga": "X"}, key=None), 401)
            self.assertEqual(post({"manga": "X"}, key="nope"), 401)
            self.assertEqual(discord.frames, [])

    def test_answers_ping_and_waits_for_own_reply(self):
        with tempfile.TemporaryDirectory() as tmp:
            discord, post = self.start(tmp, chatty=True)
            self.assertEqual(post({"manga": "Frieren"}), 204)
            self.assertEqual(post({"manga": None}), 204)
            self.assertIn((relay.OP_PONG, {"n": 1}), discord.frames)

    def test_failed_clear_is_retried(self):
        class FlakyIpc:
            def __init__(self):
                self.calls = []

            def set_activity(self, activity):
                self.calls.append(activity)
                if activity is None and len(self.calls) == 2:
                    raise OSError("discord went away")

        ipc = FlakyIpc()
        r = relay.Relay(ipc, 0)
        r.update({"manga": "Frieren"})
        with self.assertRaises(OSError):
            r.update({"manga": None})
        self.assertEqual(r.current_manga, "Frieren")  # still known, so the idle sweep retries
        r.update({"manga": None})
        self.assertIsNone(r.current_manga)

    def test_hung_discord_times_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["XDG_RUNTIME_DIR"] = tmp
            path = os.path.join(tmp, "discord-ipc-0")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            server.listen(1)  # accepts the connection but never answers
            self.addCleanup(server.close)
            old = relay.IPC_TIMEOUT
            relay.IPC_TIMEOUT = 0.3
            self.addCleanup(setattr, relay, "IPC_TIMEOUT", old)
            ipc = relay.DiscordIpc("123")
            started = time.monotonic()
            with self.assertRaises(OSError):  # TimeoutError is an OSError
                ipc.set_activity(None)
            self.assertLess(time.monotonic() - started, 3)
            self.assertIsNone(ipc.conn)

    def test_abandoned_worker_cannot_touch_new_connection(self):
        ipc = relay.DiscordIpc("123")
        stuck = threading.Event()
        ipc._worker = threading.Thread(target=stuck.wait, daemon=True)
        ipc._worker.start()
        self.addCleanup(stuck.set)
        with self.assertRaises(TimeoutError):  # waits for the stuck exchange instead of racing it
            ipc.set_activity(None)
        ipc._generation = 1
        ipc._connect = lambda: self.fail("an abandoned worker must not reconnect")
        with self.assertRaises(TimeoutError):
            ipc._set_activity_now(None, generation=0)

    def test_reports_discord_rejection(self):
        with tempfile.TemporaryDirectory() as tmp:
            discord, post = self.start(tmp, reject=True)
            self.assertEqual(post({"manga": "X"}), 502)

    def test_http_to_discord_ipc(self):
        with tempfile.TemporaryDirectory() as tmp:
            discord, post = self.start(tmp)
            self.assertEqual(post({"manga": "Frieren", "chapter": "Ch. 42"}), 204)
            self.assertEqual(post({"manga": None}), 204)

            self.assertEqual(discord.frames[0], (0, {"v": 1, "client_id": "123"}))
            first = discord.frames[1][1]
            self.assertEqual(first["cmd"], "SET_ACTIVITY")
            self.assertEqual(first["args"]["activity"]["details"], "Reading Frieren")
            self.assertIsNone(discord.frames[2][1]["args"]["activity"])


if __name__ == "__main__":
    unittest.main()
