"""Pure-Python stdlib RFC-6455 WebSocket <-> PTY bridge attached to Termux tmux sessions."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import pty
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import time
from typing import Callable

_PTY_TRAMPOLINE = (
    "import fcntl, os, sys, termios\n"
    "os.setsid()\n"
    "fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
    "os.execvpe(sys.argv[1], sys.argv[1:], os.environ)\n"
)

WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT = 0x0
OP_TEXT = 0x1
OP_BIN = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def make_accept_key(client_key: str) -> str:
    digest = hashlib.sha1((client_key.strip() + WS_MAGIC).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def encode_ws_frame(payload: bytes, opcode: int = OP_TEXT) -> bytes:
    header = bytearray([0x80 | (opcode & 0x0F)])
    n = len(payload)
    if n < 126:
        header.append(n)
    elif n < 65536:
        header.append(126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(127)
        header.extend(struct.pack("!Q", n))
    return bytes(header) + payload


def recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def read_ws_frame(sock: socket.socket, max_payload: int = 1_048_576) -> tuple[int, bytes] | None:
    hdr = recv_exact(sock, 2)
    if not hdr:
        return None
    b0, b1 = hdr[0], hdr[1]
    opcode = b0 & 0x0F
    masked = (b1 & 0x80) != 0
    length = b1 & 0x7F
    if length == 126:
        ext = recv_exact(sock, 2)
        if not ext:
            return None
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = recv_exact(sock, 8)
        if not ext:
            return None
        length = struct.unpack("!Q", ext)[0]
    if length > max_payload:
        return None
    mask = recv_exact(sock, 4) if masked else b""
    if masked and not mask:
        return None
    payload = recv_exact(sock, length) if length else b""
    if payload is None:
        return None
    if masked:
        payload = bytes(payload[i] ^ mask[i & 3] for i in range(length))
    return opcode, payload


def set_pty_size(master_fd: int, cols: int, rows: int) -> None:
    cols = max(20, min(400, int(cols)))
    rows = max(5, min(200, int(rows)))
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    try:
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
    except OSError:
        pass


def token_matches(expected: str, provided: str | None) -> bool:
    if not expected:
        return False
    if not provided:
        return False
    return hmac.compare_digest(expected.strip().encode("utf-8"), provided.strip().encode("utf-8"))


def stream_pty_websocket(
    sock: socket.socket,
    argv: list[str],
    env: dict[str, str],
    expected_token: str,
    already_authed: bool = False,
    auth_timeout_s: float = 5.0,
    on_close: Callable[[], None] | None = None,
) -> None:
    """
    Requires auth either during HTTP upgrade header (`already_authed=True`)
    or via first JSON text frame `{"type":"auth","token":"..."}` before spawning PTY.
    Streams bidirectional raw terminal bytes and JSON resize frames (`{"type":"resize","cols":C,"rows":R}`).
    """
    sock.settimeout(auth_timeout_s)
    if not already_authed:
        frame = read_ws_frame(sock)
        if not frame:
            return
        op, data = frame
        if op != OP_TEXT:
            sock.sendall(encode_ws_frame(b"", OP_CLOSE))
            return
        try:
            msg = json.loads(data.decode("utf-8"))
        except Exception:
            sock.sendall(encode_ws_frame(b"", OP_CLOSE))
            return
        if msg.get("type") != "auth" or not token_matches(expected_token, msg.get("token")):
            sock.sendall(encode_ws_frame(json.dumps({"type": "error", "error": "unauthorized"}).encode("utf-8"), OP_TEXT))
            sock.sendall(encode_ws_frame(b"", OP_CLOSE))
            return
        sock.sendall(encode_ws_frame(json.dumps({"type": "ready"}).encode("utf-8"), OP_TEXT))
    else:
        sock.sendall(encode_ws_frame(json.dumps({"type": "ready"}).encode("utf-8"), OP_TEXT))

    sock.settimeout(None)
    master_fd, slave_fd = pty.openpty()
    set_pty_size(master_fd, 80, 24)
    # Use a subprocess trampoline instead of os.fork() so Python 3.14 threaded
    # servers never trigger fork warnings/deadlocks while keeping TIOCSCTTY intact.
    proc = subprocess.Popen(
        [sys.executable, "-c", _PTY_TRAMPOLINE, *argv],
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        close_fds=True,
    )
    os.close(slave_fd)
    try:
        while True:
            rlist, _, _ = select.select([sock, master_fd], [], [], 0.25)
            if proc.poll() is not None:
                # Drain any final PTY bytes before closing WS.
                while True:
                    rr, _, _ = select.select([master_fd], [], [], 0.05)
                    if not rr:
                        break
                    try:
                        tail = os.read(master_fd, 8192)
                    except OSError:
                        break
                    if not tail:
                        break
                    sock.sendall(encode_ws_frame(tail, OP_BIN))
                break

            if master_fd in rlist:
                try:
                    data = os.read(master_fd, 8192)
                except OSError:
                    break
                if not data:
                    break
                sock.sendall(encode_ws_frame(data, OP_BIN))

            if sock in rlist:
                frame = read_ws_frame(sock)
                if not frame:
                    break
                op, payload = frame
                if op == OP_CLOSE:
                    try:
                        sock.sendall(encode_ws_frame(b"", OP_CLOSE))
                    except OSError:
                        pass
                    break
                if op == OP_PING:
                    sock.sendall(encode_ws_frame(payload, OP_PONG))
                    continue
                if op in (OP_TEXT, OP_BIN):
                    if op == OP_TEXT and payload.startswith(b"{"):
                        try:
                            ctrl = json.loads(payload.decode("utf-8"))
                            ctype = ctrl.get("type")
                            if ctype == "resize":
                                set_pty_size(master_fd, ctrl.get("cols", 80), ctrl.get("rows", 24))
                                continue
                            if ctype == "input" and isinstance(ctrl.get("data"), str):
                                os.write(master_fd, ctrl["data"].encode("utf-8"))
                                continue
                            if ctype == "ping":
                                sock.sendall(encode_ws_frame(b'{"type":"pong"}', OP_TEXT))
                                continue
                        except Exception:
                            pass
                    if payload:
                        os.write(master_fd, payload)
    except (OSError, BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGHUP)
            except OSError:
                try:
                    os.kill(proc.pid, signal.SIGHUP)
                except OSError:
                    pass
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        if on_close:
            try:
                on_close()
            except Exception:
                pass
