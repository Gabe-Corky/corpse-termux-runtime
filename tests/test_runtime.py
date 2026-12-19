"""Unit & loopback integration tests for corpse-termux-runtime."""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import socket
import struct
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from corpse_runtime import DEFAULT_HERMES_PORT, PROTOCOL_VERSION
from corpse_runtime.bridge import HERMES_URL, create_handler
from corpse_runtime.catalog import discover_clis
from corpse_runtime.ctl import cmd_restore
from corpse_runtime.ws_pty import (
    OP_BIN,
    OP_CLOSE,
    OP_TEXT,
    encode_ws_frame,
    make_accept_key,
    read_ws_frame,
    stream_pty_websocket,
)
from http.server import ThreadingHTTPServer


def _client_ws_frame(payload: bytes, opcode: int = OP_TEXT) -> bytes:
    """Builds a masked client-to-server RFC-6455 frame."""
    mask = b"\x37\xfa\x21\x3d"
    hdr = bytearray([0x80 | opcode])
    n = len(payload)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126)
        hdr.extend(struct.pack("!H", n))
    else:
        hdr.append(0x80 | 127)
        hdr.extend(struct.pack("!Q", n))
    masked = bytes(payload[i] ^ mask[i & 3] for i in range(n))
    return bytes(hdr) + mask + masked


class RuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.token = "a" * 64
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), create_handler(self.token, require_auth=True))
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def _req(self, path: str, method: str = "GET", headers: dict[str, str] | None = None, body: dict | None = None):
        hdrs = headers.copy() if headers else {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=hdrs, method=method)
        return urllib.request.urlopen(req, timeout=3)

    def test_protocol_version_and_health(self) -> None:
        self.assertEqual(PROTOCOL_VERSION, 1)
        with self._req("/api/system/health") as resp:
            self.assertEqual(resp.status, 200)
            obj = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(obj["ok"])
        self.assertEqual(obj["protocolVersion"], 1)
        self.assertEqual(obj["hermesUrl"], f"http://127.0.0.1:{DEFAULT_HERMES_PORT}/v1")

    def test_auth_required_401(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._req("/api/system/clis")
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        with self.assertRaises(urllib.error.HTTPError) as ctx2:
            self._req("/api/system/clis", headers={"X-Corpse-Token": "bad-token"})
        self.assertEqual(ctx2.exception.code, 401)
        ctx2.exception.close()

        with self._req("/api/system/clis", headers={"X-Corpse-Token": self.token}) as resp:
            self.assertEqual(resp.status, 200)
            obj = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(obj["ok"])
        self.assertIn("primary", obj)
        self.assertIn("overflow", obj)

    def test_rejects_bad_host_and_null_origin_no_wildcard_cors(self) -> None:
        # Raw socket for Host spoofing
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as s:
            s.sendall(b"GET /api/system/health HTTP/1.1\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
            resp = s.recv(4096).decode("ascii", errors="replace")
        self.assertIn("403", resp.splitlines()[0])

        # Origin: null must NOT receive ACAO header and must be rejected on WS upgrade
        with self._req("/api/system/health", headers={"Origin": "null"}) as resp:
            self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        with socket.create_connection(("127.0.0.1", self.port), timeout=2) as s:
            s.sendall(
                (
                    f"GET /ws/pty?session=test HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{self.port}\r\n"
                    "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                    "Origin: null\r\n\r\n"
                ).encode("ascii")
            )
            ws_resp = s.recv(4096).decode("ascii", errors="replace")
        self.assertIn("403", ws_resp.splitlines()[0])

    def test_cli_discovery_primary_vs_overflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp)
            for name in ("corpse", "agy", "gemini", "gem-art", "artemis", "getartemis", "my-custom-ai"):
                p = fake_bin / name
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)
            fake_home = Path(tmp) / "home"
            local_bin = fake_home / ".local" / "bin"
            local_bin.mkdir(parents=True)
            dyn = local_bin / "custom-llm"
            dyn.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            dyn.chmod(0o755)

            with (
                mock.patch("corpse_runtime.catalog.HOME", fake_home),
                mock.patch("corpse_runtime.catalog.extra_path_dirs", return_value=[str(fake_bin)]),
            ):
                clis = discover_clis(include_dynamic=True, env={"PATH": str(fake_bin)})
            primary_ids = [c["id"] for c in clis if c["primary"]]
            overflow_ids = [c["id"] for c in clis if not c["primary"]]
            self.assertEqual(set(primary_ids), {"corpse", "agy", "gemini"})
            self.assertIn("gem-art", overflow_ids)
            self.assertIn("artemis", overflow_ids)
            self.assertIn("getartemis", overflow_ids)
            self.assertIn("custom-llm", overflow_ids)

    def test_start_runtime_locked_to_hermes(self) -> None:
        with mock.patch("corpse_runtime.bridge._start_hermes_runtime", return_value=(True, "started")) as m_start:
            with self._req(
                "/api/system/start-runtime",
                method="POST",
                headers={"X-Corpse-Token": self.token},
                body={"useHermes": False, "modelPath": "/models/Qwen3.5-4B-Q4_0.gguf"},
            ) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(obj["ok"])
        self.assertTrue(obj["useHermes"])
        self.assertEqual(obj["endpointUrl"], HERMES_URL)
        m_start.assert_called_once_with("/models/Qwen3.5-4B-Q4_0.gguf")

    def test_underscore_and_name_aliases_compat(self) -> None:
        with (
            mock.patch("corpse_runtime.bridge._start_hermes_runtime", return_value=(True, "started")),
            mock.patch("corpse_runtime.bridge._ensure_tmux_session", return_value=(True, "ai-test")),
            mock.patch("corpse_runtime.bridge._run_tmux") as m_tmux,
        ):
            m_tmux.return_value = mock.Mock(returncode=0, stdout="ok\n", stderr="")
            with self._req(
                "/api/sessions/new",
                method="POST",
                headers={"X-Corpse-Token": self.token},
                body={"kind": "local_ai", "modelPath": "/models/Qwen3.5-4B-Q4_0.gguf"},
            ) as resp:
                obj = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(obj["ok"])
            self.assertEqual(obj["endpointUrl"], HERMES_URL)
            with self._req(
                "/api/sessions/send",
                method="POST",
                headers={"X-Corpse-Token": self.token},
                body={"name": "ai-test", "text": "echo hi", "enter": True},
            ) as resp:
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])
            with self._req(
                "/api/sessions/log?name=ai-test&lines=40",
                headers={"X-Corpse-Token": self.token},
            ) as resp:
                self.assertTrue(json.loads(resp.read().decode("utf-8"))["ok"])

    def test_ws_frame_helpers_and_accept_key(self) -> None:
        # RFC 6455 §1.3 test vector
        self.assertEqual(
            make_accept_key("dGhlIHNhbXBsZSBub25jZQ=="),
            "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=",
        )
        raw = encode_ws_frame(b"hello", OP_TEXT)
        self.assertEqual(raw[:2], b"\x81\x05")
        self.assertEqual(raw[2:], b"hello")

    def test_stream_pty_websocket_auth_echo_and_resize(self) -> None:
        s_client, s_server = socket.socketpair()
        try:
            t = threading.Thread(
                target=stream_pty_websocket,
                kwargs={
                    "sock": s_server,
                    "argv": [sys.executable, "-u", "-c", "import sys; print('PTY_READY', flush=True); print(sys.stdin.readline().strip(), flush=True)"],
                    "env": os.environ.copy(),
                    "expected_token": self.token,
                    "already_authed": False,
                },
                daemon=True,
            )
            t.start()
            s_client.settimeout(4.0)
            # First frame must be auth JSON.
            s_client.sendall(_client_ws_frame(json.dumps({"type": "auth", "token": self.token}).encode("utf-8")))
            ready = read_ws_frame(s_client)
            self.assertIsNotNone(ready)
            self.assertEqual(ready[0], OP_TEXT)
            self.assertEqual(json.loads(ready[1].decode("utf-8"))["type"], "ready")

            # Send resize frame + input line.
            s_client.sendall(_client_ws_frame(json.dumps({"type": "resize", "cols": 100, "rows": 32}).encode("utf-8")))
            s_client.sendall(_client_ws_frame(json.dumps({"type": "input", "data": "PING_OK\n"}).encode("utf-8")))

            collected = b""
            for _ in range(12):
                fr = read_ws_frame(s_client)
                if not fr:
                    break
                op, data = fr
                if op == OP_BIN:
                    collected += data
                    if b"PING_OK" in collected and b"PTY_READY" in collected:
                        break
            self.assertIn(b"PTY_READY", collected)
            self.assertIn(b"PING_OK", collected)
            s_client.sendall(_client_ws_frame(b"", OP_CLOSE))
            t.join(timeout=3)
        finally:
            s_client.close()
            s_server.close()

    def test_stream_pty_websocket_rejects_bad_token(self) -> None:
        s_client, s_server = socket.socketpair()
        try:
            t = threading.Thread(
                target=stream_pty_websocket,
                kwargs={
                    "sock": s_server,
                    "argv": [sys.executable, "-c", "print('SHOULD_NOT_RUN')"],
                    "env": os.environ.copy(),
                    "expected_token": self.token,
                    "already_authed": False,
                },
                daemon=True,
            )
            t.start()
            s_client.settimeout(3.0)
            s_client.sendall(_client_ws_frame(json.dumps({"type": "auth", "token": "wrong"}).encode("utf-8")))
            fr = read_ws_frame(s_client)
            self.assertIsNotNone(fr)
            self.assertEqual(json.loads(fr[1].decode("utf-8"))["error"], "unauthorized")
            t.join(timeout=3)
        finally:
            s_client.close()
            s_server.close()

    def test_restore_refuses_path_traversal_and_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            arc1 = Path(tmp) / "evil_dotdot.tar.gz"
            with tarfile.open(arc1, "w:gz") as tf:
                data = b"nope"
                ti = tarfile.TarInfo("../escape.txt")
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            self.assertEqual(cmd_restore(str(arc1)), 1)

            arc2 = Path(tmp) / "evil_sym.tar.gz"
            with tarfile.open(arc2, "w:gz") as tf:
                ti = tarfile.TarInfo("link")
                ti.type = tarfile.SYMTYPE
                ti.linkname = "/etc/passwd"
                tf.addfile(ti)
            self.assertEqual(cmd_restore(str(arc2)), 1)


if __name__ == "__main__":
    unittest.main()
