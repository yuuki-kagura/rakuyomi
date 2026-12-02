#!/usr/bin/env python3
"""Show what you read in Rakuyomi as your Discord status.

E-readers cannot run Discord, so Rakuyomi sends "now reading" updates over
Wi-Fi to this script, which runs on a computer with the Discord desktop app
open and forwards them to Discord's local Rich Presence (IPC) interface.

Usage:
    python3 relay.py

It prints an address like http://KEY@192.168.1.20:6473. Put that whole
address in Rakuyomi: Settings > Discord status relay. The KEY stops other
devices on your network from changing your status.
Only the Python standard library is needed.
"""

import argparse
import base64
import hmac
import json
import os
import secrets
import socket
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

OP_HANDSHAKE, OP_FRAME, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 3, 4
MAX_BODY = 16 * 1024
MAX_TEXT = 128  # Discord rejects activity strings longer than this
# public ID of the "Rakuyomi" Discord application; its "logo" art asset is logo.png
DEFAULT_CLIENT_ID = "1577624881481383936"
LOGO_ASSET = "logo"
IPC_TIMEOUT = 5
KEY_FILE = Path.home() / ".rakuyomi-discord-relay-key"


def ipc_paths():
    if sys.platform == "win32":
        return [rf"\\?\pipe\discord-ipc-{i}" for i in range(10)]
    bases = [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")] + ["/tmp"]
    # regular, flatpak and snap installs of Discord put the socket in different places
    subdirs = ["", "app/com.discordapp.Discord", ".flatpak/com.discordapp.Discord/xdg-run", "snap.discord"]
    return [
        os.path.join(base, sub, f"discord-ipc-{i}")
        for base in dict.fromkeys(b for b in bases if b)
        for sub in subdirs
        for i in range(10)
    ]


def encode_frame(op, payload):
    data = json.dumps(payload).encode()
    return struct.pack("<II", op, len(data)) + data


def clip(value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    return value if len(value) <= MAX_TEXT else value[: MAX_TEXT - 1] + "\u2026"


def build_activity(presence, started_at):
    """Turns a Rakuyomi presence update into a Discord activity, or None to clear."""
    manga = clip(presence.get("manga"))
    if manga is None:
        return None
    activity = {"details": clip("Reading " + manga), "timestamps": {"start": started_at}}
    chapter = clip(presence.get("chapter"))
    if chapter:
        activity["state"] = chapter
    source = clip(presence.get("source"))
    cover = presence.get("cover_url")
    if isinstance(cover, str) and cover.startswith("https://") and len(cover) <= 256:
        activity["assets"] = {"large_image": cover, "large_text": manga,
                              "small_image": LOGO_ASSET, "small_text": source or "Rakuyomi"}
    else:
        activity["assets"] = {"large_image": LOGO_ASSET, "large_text": source or "Rakuyomi"}
    return activity


class DiscordRejected(Exception):
    pass


class DiscordIpc:
    def __init__(self, client_id):
        self.client_id = client_id
        self.conn = None
        self._worker = None
        self._generation = 0

    def _connect(self):
        for path in ipc_paths():
            try:
                if sys.platform == "win32":
                    conn = open(path, "r+b", buffering=0)
                else:
                    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    conn.settimeout(IPC_TIMEOUT)
                    conn.connect(path)
            except OSError:
                continue
            self.conn = conn
            self._send(OP_HANDSHAKE, {"v": 1, "client_id": self.client_id})
            op, reply = self._recv()
            if op == OP_CLOSE or reply.get("evt") == "ERROR":
                self.close()
                raise RuntimeError(f"Discord refused the connection: {reply}")
            return
        raise RuntimeError("Discord desktop app not found. Is it running on this computer?")

    def _send(self, op, payload):
        frame = encode_frame(op, payload)
        if sys.platform == "win32":
            self.conn.write(frame)
        else:
            self.conn.sendall(frame)

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.conn.read(n - len(buf)) if sys.platform == "win32" else self.conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Discord closed the connection")
            buf += chunk
        return buf

    def _recv(self):
        """Reads the next frame, answering Discord's pings on the way."""
        while True:
            op, length = struct.unpack("<II", self._read(8))
            payload = json.loads(self._read(length) or b"{}")
            if op == OP_PING:
                self._send(OP_PONG, payload)
                continue
            return op, payload

    def set_activity(self, activity):
        """Sets the activity, giving up after IPC_TIMEOUT on every platform.

        Windows named pipes cannot time out a read, so the exchange runs in a
        worker thread; if Discord hangs, the stuck connection is abandoned and
        the next update opens a fresh one.
        """
        if self._worker is not None and self._worker.is_alive():
            # an abandoned exchange is still stuck; never share the connection with it
            raise TimeoutError("Discord is still not answering")
        result = {}
        generation = self._generation

        def run():
            try:
                self._set_activity_now(activity, generation)
            except BaseException as e:  # handed to the caller below
                result["error"] = e

        worker = self._worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(IPC_TIMEOUT * 2 + 1)  # covers the one reconnect attempt
        if worker.is_alive():
            self._generation += 1  # tells the stuck worker not to reconnect
            stuck, self.conn = self.conn, None
            if stuck is not None:
                try:
                    stuck.close()
                except OSError:
                    pass
            raise TimeoutError("Discord did not answer in time")
        if "error" in result:
            raise result["error"]

    def _set_activity_now(self, activity, generation=None):
        # one reconnect attempt covers Discord being restarted while we run
        for attempt in (1, 2):
            if generation is not None and generation != self._generation:
                raise TimeoutError("abandoned after a timeout")
            try:
                if self.conn is None:
                    self._connect()
                nonce = str(uuid.uuid4())
                self._send(OP_FRAME, {
                    "cmd": "SET_ACTIVITY",
                    "args": {"pid": os.getpid(), "activity": activity},
                    "nonce": nonce,
                })
                # one deadline for the whole exchange, not per read, so a chatty Discord cannot stall us
                deadline = time.monotonic() + IPC_TIMEOUT
                while True:
                    op, reply = self._recv()
                    if op == OP_CLOSE:
                        raise ConnectionError(f"Discord closed the connection: {reply}")
                    if reply.get("nonce") == nonce:
                        break
                    if time.monotonic() > deadline:
                        raise TimeoutError("no reply from Discord")
                if reply.get("evt") == "ERROR":
                    raise DiscordRejected(f"Discord rejected the status: {reply.get('data', reply)}")
                return
            except (OSError, ConnectionError, struct.error, ValueError):
                self.close()
                if attempt == 2:
                    raise

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except OSError:
                pass
        self.conn = None


class Relay:
    def __init__(self, ipc, idle_seconds):
        self.ipc = ipc
        self.idle_seconds = idle_seconds
        self.lock = threading.Lock()
        self.current_manga = None
        self.started_at = 0
        self.last_update = 0.0

    def update(self, presence):
        with self.lock:
            manga = presence.get("manga")
            started_at = self.started_at if manga == self.current_manga else int(time.time())
            activity = build_activity(presence, started_at)
            self.ipc.set_activity(activity)
            # only remember what Discord actually accepted, so a failed clear is retried
            self.current_manga, self.started_at = manga, started_at
            self.last_update = time.monotonic()
            print(f"status: {activity['details'] + ' / ' + activity.get('state', '') if activity else 'cleared'}")

    def clear_when_idle(self):
        # the e-reader may sleep or lose Wi-Fi without saying goodbye
        while True:
            time.sleep(30)
            with self.lock:
                idle = time.monotonic() - self.last_update > self.idle_seconds
                if self.current_manga is not None and idle:
                    try:
                        self.ipc.set_activity(None)
                        self.current_manga = None
                        print("status: cleared (idle)")
                    except Exception as e:
                        print(f"could not clear status, will retry: {e}")


def key_matches(header, key):
    """Checks an `Authorization: Basic` header whose username is the relay key."""
    if not header or not header.startswith("Basic "):
        return False
    try:
        username = base64.b64decode(header[6:], validate=True).decode().split(":", 1)[0]
    except (ValueError, UnicodeDecodeError):
        return False
    return hmac.compare_digest(username.encode(), key.encode())


def make_handler(relay, key):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10  # a client that stops sending mid-request is dropped

        def do_POST(self):
            if self.path != "/presence":
                return self._reply(404, "not found")
            if not key_matches(self.headers.get("Authorization"), key):
                return self._reply(401, "wrong or missing relay key")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                return self._reply(413, "body too large or empty")
            try:
                presence = json.loads(self.rfile.read(length))
                if not isinstance(presence, dict):
                    raise ValueError("expected a JSON object")
            except ValueError as e:
                return self._reply(400, f"bad JSON: {e}")
            try:
                relay.update(presence)
            except Exception as e:
                print(f"error: {e}")
                return self._reply(502, str(e))
            self._reply(204, "")

        def do_GET(self):
            self._reply(200, "Rakuyomi Discord relay is running")

        def _reply(self, code, text):
            body = text.encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


def load_key(path):
    """Returns the saved relay key, creating one on first run."""
    try:
        key = path.read_text().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_urlsafe(16)
    path.write_text(key)
    path.chmod(0o600)
    return key


def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("10.255.255.255", 1))  # no packet is sent; picks the LAN interface
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--client-id", default=os.environ.get("RAKUYOMI_DISCORD_CLIENT_ID", DEFAULT_CLIENT_ID),
                        help="Discord application ID (default: the official Rakuyomi app)")
    parser.add_argument("--host", default="0.0.0.0", help="address to listen on (default: all)")
    parser.add_argument("--port", type=int, default=6473)
    parser.add_argument("--idle-minutes", type=float, default=15,
                        help="clear the status after this long without updates")
    parser.add_argument("--key", default=os.environ.get("RAKUYOMI_DISCORD_RELAY_KEY"),
                        help=f"relay key (default: generated once and kept in {KEY_FILE})")
    args = parser.parse_args()
    key = args.key or load_key(KEY_FILE)
    relay = Relay(DiscordIpc(args.client_id), args.idle_minutes * 60)
    threading.Thread(target=relay.clear_when_idle, daemon=True).start()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(relay, key))
    print(f"Relay running. In Rakuyomi set Discord status relay to: http://{key}@{lan_ip()}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            relay.ipc.set_activity(None)
        except Exception:
            pass


if __name__ == "__main__":
    main()
