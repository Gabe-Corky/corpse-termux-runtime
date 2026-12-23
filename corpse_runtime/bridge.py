"""Loopback-only HTTP + RFC-6455 WebSocket PTY bridge backed by Termux tmux hypervisor."""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import (
    DEFAULT_BRIDGE_PORT,
    DEFAULT_HERMES_PORT,
    DEFAULT_INTERNAL_LLAMA_PORT,
    DEFAULT_TMUX_SOCKET,
    PROTOCOL_VERSION,
)
from .catalog import HOME, CORPSE_DIR, build_env, discover_clis, discover_models, resolve_bin
from .ws_pty import make_accept_key, stream_pty_websocket, token_matches

RUN_DIR = CORPSE_DIR / "run"
TOKEN_FILE = RUN_DIR / "bridge.token"
TERM_ASSET_DIR = CORPSE_DIR / "terminal"
TMUX_SOCKET = os.environ.get("CORPSE_TMUX_SOCKET", DEFAULT_TMUX_SOCKET)
BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = int(os.environ.get("CORPSE_BRIDGE_PORT", str(DEFAULT_BRIDGE_PORT)))
DEFAULT_BROKER_PORT = int(os.environ.get("CORPSE_BROKER_PORT", "18085"))
HERMES_URL = f"http://127.0.0.1:{DEFAULT_HERMES_PORT}/v1"
INTERNAL_LLAMA_URL = f"http://127.0.0.1:{DEFAULT_INTERNAL_LLAMA_PORT}/v1"
BROKER_URL = os.environ.get("CORPSE_BROKER_URL", f"http://127.0.0.1:{DEFAULT_BROKER_PORT}").rstrip("/")
MAX_BODY_BYTES = 1_048_576
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
ALLOWED_SPECIAL_KEYS = {"Enter", "Escape", "Tab", "BSpace", "C-c", "C-d", "C-z", "Up", "Down", "Left", "Right"}


def ensure_token(token_file: Path = TOKEN_FILE) -> str:
    """Loads or generates a 0600 random per-install pairing token (never prints value)."""
    env_tok = os.environ.get("CORPSE_BRIDGE_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_file.parent.mkdir(parents=True, exist_ok=True)
    if token_file.is_file():
        tok = token_file.read_text(encoding="utf-8").strip()
        if len(tok) >= 32:
            try:
                os.chmod(token_file, 0o600)
            except OSError:
                pass
            return tok
    tok = secrets.token_hex(32)
    fd = os.open(str(token_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(tok + "\n")
    return tok


def sanitize_session_name(raw: str, prefix: str = "corpse") -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "-", (raw or "").strip()).strip("-.")
    if not clean:
        clean = f"{prefix}-{int(time.time()) % 100000}"
    return clean[:48]


def _probe_http(url: str, timeout: float = 0.8) -> bool:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "CORPSE-Bridge"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 500
    except Exception:
        return False


def _run_tmux(*args: str, timeout: float = 5.0) -> subprocess.CompletedProcess[str]:
    tmux = resolve_bin("tmux") or "tmux"
    return subprocess.run(
        [tmux, "-L", TMUX_SOCKET, *args],
        env=build_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def list_tmux_sessions() -> list[dict[str, Any]]:
    if not resolve_bin("tmux"):
        return []
    try:
        res = _run_tmux("list-sessions", "-F", "#{session_name}\t#{session_windows}\t#{session_attached}\t#{session_created}")
    except Exception:
        return []
    if res.returncode != 0:
        return []
    sessions: list[dict[str, Any]] = []
    for ln in res.stdout.splitlines():
        parts = ln.split("\t")
        if len(parts) < 4:
            continue
        sessions.append({
            "name": parts[0],
            "windows": int(parts[1]) if parts[1].isdigit() else 1,
            "attached": parts[2] == "1",
            "created": int(parts[3]) if parts[3].isdigit() else 0,
        })
    return sessions


def _ensure_tmux_session(name: str, cmd: str | None = None, cwd: str | None = None) -> tuple[bool, str]:
    safe = sanitize_session_name(name)
    if not resolve_bin("tmux"):
        return False, "tmux not installed (run: pkg install tmux)"
    if _run_tmux("has-session", "-t", safe).returncode == 0:
        return True, safe
    args = ["new-session", "-d", "-s", safe, "-c", cwd or str(HOME)]
    if cmd:
        args.append(cmd)
    res = _run_tmux(*args)
    if res.returncode != 0:
        return False, (res.stderr or "tmux new-session failed").strip()
    return True, safe


def _allow_external_apps_enabled() -> bool:
    prop = HOME / ".termux" / "termux.properties"
    if not prop.is_file():
        return False
    for ln in prop.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = ln.strip()
        if s.startswith("#") or "=" not in s:
            continue
        k, v = [p.strip().lower() for p in s.split("=", 1)]
        if k == "allow-external-apps" and v == "true":
            return True
    return False


def _is_loopback_host(host_header: str) -> bool:
    h = (host_header or "").strip().lower()
    if not h:
        return False
    if h.startswith("[::1]"):
        rest = h[5:]
        return rest == "" or (rest.startswith(":") and rest[1:].isdigit())
    if ":" in h:
        name, port = h.rsplit(":", 1)
        return name in ("127.0.0.1", "localhost") and port.isdigit()
    return h in ("127.0.0.1", "localhost")


def _is_loopback_origin(origin: str) -> bool:
    o = (origin or "").strip().lower()
    if not o or o == "null" or o.startswith("file:"):
        return False
    parsed = urllib.parse.urlparse(o)
    return parsed.scheme in ("http", "https") and (parsed.hostname or "") in ("127.0.0.1", "localhost", "::1")


def _start_hermes_runtime(model_spec: str | None = None) -> tuple[bool, str]:
    """Starts Hermes Agent (:8642/v1) via unified lowercase `corpse api --daemon` (backing :8080 internal only)."""
    hermes_ok = _probe_http(f"http://127.0.0.1:{DEFAULT_HERMES_PORT}/health", timeout=1.0)
    llama_ok = _probe_http(f"http://127.0.0.1:{DEFAULT_INTERNAL_LLAMA_PORT}/health", timeout=1.0)
    if hermes_ok and llama_ok:
        return True, "already online"
    corpse_bin = resolve_bin("corpse")
    if not corpse_bin:
        return False, "corpse CLI not found in PATH"
    cmd = [corpse_bin, "api"]
    if model_spec:
        cmd.append(model_spec)
    cmd.extend(["--daemon"])
    res = subprocess.run(cmd, env=build_env(), capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        return False, (res.stderr or res.stdout or "failed to start Hermes Agent").strip()[-400:]
    return True, ("restarted_backing_llama" if hermes_ok and not llama_ok else "started")


def _stop_hermes_runtime() -> tuple[bool, str]:
    corpse_bin = resolve_bin("corpse")
    if not corpse_bin:
        return False, "corpse CLI not found"
    subprocess.run([corpse_bin, "stop"], env=build_env(), capture_output=True, text=True, timeout=20)
    return True, "stopped"


def _wake_cluster_node(node: str, model_spec: str | None = None) -> tuple[bool, dict[str, Any]]:
    """Wakes a narrow locus specialist node for Wake-Check-Sleep without exposing raw :8080."""
    norm = (node or "").strip().lower()
    if norm in ("1", "s25u", "s25u-primary-cli", "local", "phone"):
        ok, note = _start_hermes_runtime(model_spec)
        return ok, {
            "node": "s25u-primary-cli",
            "status": "awake" if ok else "unavailable",
            "endpointUrl": HERMES_URL,
            "note": note,
        }
    if norm in ("3", "zfold5", "zfold5-tertiary-worker"):
        # Z Fold 5 specialist is reached over forwarded loopback :18082 (internal backend)
        online = _probe_http("http://127.0.0.1:18082/health", timeout=1.0)
        if not online:
            ctl = HOME / ".corpse" / "bin" / "corpse-cluster-connect"
            if ctl.is_file():
                subprocess.run([str(ctl)], env=build_env(), capture_output=True, text=True, timeout=15)
                online = _probe_http("http://127.0.0.1:18082/health", timeout=1.0)
        return online, {
            "node": "zfold5-tertiary-worker",
            "status": "awake" if online else "offline",
            "endpointUrl": "http://127.0.0.1:18082",
            "note": "HTP0 narrow specialist ready" if online else "Z Fold 5 specialist offline",
        }
    if norm in ("2", "pc", "win-pc-hub"):
        online = _probe_http("http://127.0.0.1:18642/health", timeout=1.0)
        return online, {
            "node": "win-pc-hub",
            "status": "awake" if online else "offline",
            "endpointUrl": "http://127.0.0.1:18642/v1",
            "note": "PC Hermes :18642 ready" if online else "PC Hermes :18642 offline",
        }
    return False, {"node": norm, "status": "unknown", "note": f"unknown cluster node '{node}'"}


def _sleep_cluster_node(node: str) -> tuple[bool, dict[str, Any]]:
    """Releases specialist runtime / puts local node back to sleep."""
    norm = (node or "").strip().lower()
    if norm in ("1", "s25u", "s25u-primary-cli", "local", "phone"):
        ok, note = _stop_hermes_runtime()
        return ok, {"node": "s25u-primary-cli", "status": "sleeping" if ok else "error", "note": note}
    if norm in ("2", "pc", "win-pc-hub", "3", "zfold5", "zfold5-tertiary-worker"):
        # Remote nodes retain control-plane ownership; release local slot bookkeeping cleanly.
        return True, {"node": norm, "status": "sleeping", "note": "released specialist slot"}
    return False, {"node": norm, "status": "unknown", "note": f"unknown cluster node '{node}'"}


def create_handler(expected_token: str, require_auth: bool = True, term_dir: Path = TERM_ASSET_DIR):
    class CorpseBridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Suppress raw request logging so tokens/query strings never land in logs.
            return

        def _host_ok(self) -> bool:
            return _is_loopback_host(self.headers.get("Host", ""))

        def _auth_ok(self) -> bool:
            if not require_auth:
                return True
            provided = (self.headers.get("X-Corpse-Token") or "").strip()
            if not provided:
                auth_hdr = (self.headers.get("Authorization") or "").strip()
                if auth_hdr.lower().startswith("bearer "):
                    provided = auth_hdr[7:].strip()
            return token_matches(expected_token, provided)

        def _cors_headers(self) -> None:
            origin = self.headers.get("Origin", "")
            if _is_loopback_origin(origin):
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Corpse-Token")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _send_json(self, payload: dict[str, Any] | list[Any], status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self._cors_headers()
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any] | None:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return None
            if length < 0 or length > MAX_BODY_BYTES:
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                obj = json.loads(raw.decode("utf-8"))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

        def _handle_ws_pty(self, query: dict[str, list[str]]) -> None:
            origin = self.headers.get("Origin", "")
            if origin and not _is_loopback_origin(origin):
                self._send_json({"ok": False, "error": "Forbidden origin"}, HTTPStatus.FORBIDDEN)
                return
            ws_key = self.headers.get("Sec-WebSocket-Key", "")
            if not ws_key:
                self._send_json({"ok": False, "error": "Missing Sec-WebSocket-Key"}, HTTPStatus.BAD_REQUEST)
                return
            sess_raw = (query.get("session") or ["corpse-main"])[0]
            if not SAFE_NAME_RE.match(sess_raw):
                self._send_json({"ok": False, "error": "Invalid session name"}, HTTPStatus.BAD_REQUEST)
                return
            ok, sess = _ensure_tmux_session(sess_raw)
            if not ok:
                self._send_json({"ok": False, "error": sess}, HTTPStatus.INTERNAL_SERVER_ERROR)
                return

            header_authed = (not require_auth) or self._auth_ok()
            accept = make_accept_key(ws_key)
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n"
                "\r\n"
            ).encode("ascii")
            self.wfile.write(resp)
            self.wfile.flush()
            tmux_bin = resolve_bin("tmux") or "tmux"
            stream_pty_websocket(
                sock=self.connection,
                argv=[tmux_bin, "-L", TMUX_SOCKET, "attach-session", "-t", sess],
                env=build_env(),
                expected_token=expected_token,
                already_authed=header_authed,
            )

        def do_OPTIONS(self) -> None:
            if not self._host_ok():
                self._send_json({"ok": False, "error": "Forbidden host"}, HTTPStatus.FORBIDDEN)
                return
            self.send_response(HTTPStatus.NO_CONTENT)
            self._cors_headers()
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def do_GET(self) -> None:
            if not self._host_ok():
                self._send_json({"ok": False, "error": "Forbidden host"}, HTTPStatus.FORBIDDEN)
                return
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            query = urllib.parse.parse_qs(parsed.query)

            if path == "/ws/pty" and (self.headers.get("Upgrade") or "").lower() == "websocket":
                self._handle_ws_pty(query)
                return

            if path == "/api/system/health":
                sessions = list_tmux_sessions()
                self._send_json({
                    "ok": True,
                    "protocolVersion": PROTOCOL_VERSION,
                    "tmuxSocket": TMUX_SOCKET,
                    "tmuxOnline": bool(resolve_bin("tmux")),
                    "hermesOnline": _probe_http(f"http://127.0.0.1:{DEFAULT_HERMES_PORT}/health", 0.5),
                    "hermesUrl": HERMES_URL,
                    "llamaServerOnline": _probe_http(f"http://127.0.0.1:{DEFAULT_INTERNAL_LLAMA_PORT}/health", 0.5),
                    "brokerOnline": _probe_http(f"{BROKER_URL}/health", 0.5),
                    "brokerUrl": BROKER_URL,
                    "sessionsCount": len(sessions),
                    "authRequired": require_auth,
                })
                return

            if path.startswith("/terminal/"):
                rel = path[len("/terminal/"):] or "index.html"
                if ".." in rel or "/" in rel:
                    self._send_json({"ok": False, "error": "Invalid asset"}, HTTPStatus.BAD_REQUEST)
                    return
                target = term_dir / rel
                if not target.is_file():
                    self._send_json({"ok": False, "error": "Terminal asset missing"}, HTTPStatus.NOT_FOUND)
                    return
                raw = target.read_bytes()
                ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                return

            if not self._auth_ok():
                self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return

            if path == "/api/system/models":
                self._send_json({"ok": True, "models": discover_models()})
                return
            if path == "/api/system/clis":
                clis = discover_clis()
                self._send_json({
                    "ok": True,
                    "clis": clis,
                    "primary": [c for c in clis if c["primary"]],
                    "overflow": [c for c in clis if not c["primary"]],
                })
                return
            if path == "/api/sessions":
                self._send_json({"ok": True, "sessions": list_tmux_sessions()})
                return
            if path == "/api/sessions/log":
                sess = (query.get("session") or query.get("name") or [""])[0]
                lines = max(10, min(1000, int((query.get("lines") or ["120"])[0] or "120")))
                if not SAFE_NAME_RE.match(sess):
                    self._send_json({"ok": False, "error": "Invalid session"}, HTTPStatus.BAD_REQUEST)
                    return
                res = _run_tmux("capture-pane", "-t", sess, "-p", "-S", f"-{lines}")
                self._send_json({"ok": res.returncode == 0, "session": sess, "output": res.stdout if res.returncode == 0 else ""})
                return
            if path == "/api/bootstrap/verify":
                clis = discover_clis()
                self._send_json({
                    "ok": True,
                    "protocolVersion": PROTOCOL_VERSION,
                    "allowExternalApps": _allow_external_apps_enabled(),
                    "tmuxInstalled": bool(resolve_bin("tmux")),
                    "pythonInstalled": bool(resolve_bin("python3")),
                    "llamaServerInstalled": (CORPSE_DIR / "sdk/llama-snapdragon/llama-b13415/bin/llama-server").is_file(),
                    "hermesInstalled": bool(resolve_bin("hermes")),
                    "modelsCount": len(discover_models()),
                    "clis": [c["id"] for c in clis],
                    "tmuxSocket": TMUX_SOCKET,
                })
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            if not self._host_ok():
                self._send_json({"ok": False, "error": "Forbidden host"}, HTTPStatus.FORBIDDEN)
                return
            if not self._auth_ok():
                self._send_json({"ok": False, "error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return
            body = self._read_json()
            if body is None:
                self._send_json({"ok": False, "error": "Invalid JSON or body too large"}, HTTPStatus.BAD_REQUEST)
                return
            path = urllib.parse.urlparse(self.path).path

            if path == "/api/sessions/new":
                kind = str(body.get("kind") or "shell").lower().replace("_", "-")
                if kind == "local-ai":
                    model_path = body.get("modelPath")
                    ok_rt, note = _start_hermes_runtime(str(model_path) if model_path else None)
                    if not ok_rt:
                        self._send_json({"ok": False, "error": note}, HTTPStatus.SERVICE_UNAVAILABLE)
                        return
                    name = sanitize_session_name(str(body.get("name") or "corpse-hermes"))
                    ok_t, sess = _ensure_tmux_session(name)
                    self._send_json({
                        "ok": ok_t,
                        "session": sess if ok_t else "",
                        "kind": "local-ai",
                        "endpointUrl": HERMES_URL,
                        "modelPath": model_path,
                        "useHermes": True,
                        "error": None if ok_t else sess,
                    })
                    return
                if kind == "local-cli":
                    cli_id = str(body.get("cli") or "").strip()
                    matched = next((c for c in discover_clis() if c["id"] == cli_id or c["command"] == cli_id), None)
                    if not matched:
                        self._send_json({"ok": False, "error": f"CLI '{cli_id}' not found on PATH"}, HTTPStatus.NOT_FOUND)
                        return
                    name = sanitize_session_name(str(body.get("name") or f"cli-{matched['id']}"))
                    ok_t, sess = _ensure_tmux_session(name, cmd=matched["path"])
                    self._send_json({
                        "ok": ok_t,
                        "session": sess if ok_t else "",
                        "kind": "local-cli",
                        "cli": matched["command"],
                        "error": None if ok_t else sess,
                    })
                    return
                name = sanitize_session_name(str(body.get("name") or "corpse-shell"))
                ok_t, sess = _ensure_tmux_session(name)
                self._send_json({"ok": ok_t, "session": sess if ok_t else "", "kind": "shell", "error": None if ok_t else sess})
                return

            if path == "/api/sessions/send":
                sess = str(body.get("session") or body.get("name") or "")
                if not SAFE_NAME_RE.match(sess):
                    self._send_json({"ok": False, "error": "Invalid session"}, HTTPStatus.BAD_REQUEST)
                    return
                special = body.get("specialKey")
                if special:
                    if special not in ALLOWED_SPECIAL_KEYS:
                        self._send_json({"ok": False, "error": "Disallowed key"}, HTTPStatus.BAD_REQUEST)
                        return
                    res = _run_tmux("send-keys", "-t", sess, str(special))
                    self._send_json({"ok": res.returncode == 0})
                    return
                text = str(body.get("text") or "")
                enter = bool(body.get("enter", True))
                if text:
                    _run_tmux("send-keys", "-t", sess, "-l", text)
                if enter:
                    res = _run_tmux("send-keys", "-t", sess, "Enter")
                    self._send_json({"ok": res.returncode == 0})
                else:
                    self._send_json({"ok": True})
                return

            if path == "/api/sessions/kill":
                name = str(body.get("name") or body.get("session") or "")
                if not SAFE_NAME_RE.match(name):
                    self._send_json({"ok": False, "error": "Invalid session"}, HTTPStatus.BAD_REQUEST)
                    return
                res = _run_tmux("kill-session", "-t", name)
                self._send_json({"ok": res.returncode == 0})
                return

            if path == "/api/system/start-runtime":
                # Sole local AI backend is Hermes Agent (:8642/v1); backing :8080 stays internal.
                model_path = body.get("modelPath")
                ok_rt, note = _start_hermes_runtime(str(model_path) if model_path else None)
                self._send_json({"ok": ok_rt, "endpointUrl": HERMES_URL, "useHermes": True, "note": note}, 200 if ok_rt else 503)
                return

            if path == "/api/system/stop-runtime":
                ok_s, note = _stop_hermes_runtime()
                self._send_json({"ok": ok_s, "note": note})
                return

            if path == "/api/system/node-wake":
                node = str(body.get("node") or "s25u").strip()
                if not SAFE_NAME_RE.match(node):
                    self._send_json({"ok": False, "error": "Invalid node identifier"}, HTTPStatus.BAD_REQUEST)
                    return
                t0 = time.monotonic()
                model_path = body.get("modelPath")
                ok_w, info = _wake_cluster_node(node, str(model_path) if model_path else None)
                wall_ms = round((time.monotonic() - t0) * 1000.0, 2)
                self._send_json({"ok": ok_w, "wallMs": wall_ms, **info}, 200 if ok_w else 503)
                return

            if path == "/api/system/node-sleep":
                node = str(body.get("node") or "s25u").strip()
                if not SAFE_NAME_RE.match(node):
                    self._send_json({"ok": False, "error": "Invalid node identifier"}, HTTPStatus.BAD_REQUEST)
                    return
                t0 = time.monotonic()
                ok_s, info = _sleep_cluster_node(node)
                wall_ms = round((time.monotonic() - t0) * 1000.0, 2)
                self._send_json({"ok": ok_s, "wallMs": wall_ms, **info}, 200 if ok_s else 400)
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)

    return CorpseBridgeHandler


def main() -> int:
    token = ensure_token()
    server = ThreadingHTTPServer((BRIDGE_HOST, BRIDGE_PORT), create_handler(token))
    server.daemon_threads = True

    def _stop(_sig: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    print(f"[corpse-bridge] listening on http://{BRIDGE_HOST}:{BRIDGE_PORT} (protocol={PROTOCOL_VERSION}, auth=token)", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
