"""Pure-Python stdlib connector bridging Termux tmux CLIs & Hermes (:8642/v1) into Quest 2 Broker (:18085)."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import DEFAULT_HERMES_PORT
from .bridge import DEFAULT_BROKER_PORT, HERMES_URL, _probe_http, _run_tmux
from .catalog import CORPSE_DIR, discover_clis

DEFAULT_BROKER_URL = os.environ.get("CORPSE_BROKER_URL", f"http://127.0.0.1:{DEFAULT_BROKER_PORT}").rstrip("/")
DEFAULT_TOKEN_FILE = Path.home() / ".corpse" / "broker.token"
BRIDGED_CLI_IDS = ("agy", "gemini", "corpse", "gem-art", "rea")

TOPIC_ROOM = 10
OP_ROOM_JOIN = 96
OP_ROOM_LEAVE = 97
OP_ROOM_POST = 98


def load_broker_token(token_file: Path = DEFAULT_TOKEN_FILE) -> bytes:
    env_tok = os.environ.get("CORPSE_BROKER_TOKEN", "").strip()
    if env_tok:
        return env_tok.encode("utf-8")
    if not token_file.is_file():
        raise FileNotFoundError(f"Broker token file missing: {token_file}")
    tok = token_file.read_text(encoding="utf-8").strip()
    if len(tok) < 16:
        raise ValueError("Broker token too short (must be >= 16 chars)")
    return tok.encode("utf-8")


def sign_broker_headers(
    token: bytes,
    method: str,
    path_only: str,
    body: bytes = b"",
    now_ts: int | None = None,
) -> dict[str, str]:
    """Computes mandatory X-Corpse-Ts + X-Corpse-Sig HMAC-SHA256 headers matching corpse_brokerd."""
    ts = str(int(time.time()) if now_ts is None else int(now_ts))
    mac = hmac.new(token, digestmod=hashlib.sha256)
    mac.update(
        ts.encode("utf-8")
        + b"\n"
        + method.upper().encode("utf-8")
        + b"\n"
        + path_only.encode("utf-8")
        + b"\n"
        + body
    )
    return {"X-Corpse-Ts": ts, "X-Corpse-Sig": mac.hexdigest()}


def enforce_hermes_only_url(raw_url: str) -> str:
    """Enforces Hermes (:8642/v1) as the sole local AI endpoint (never exposes raw :8080)."""
    clean = (raw_url or "").strip()
    if not clean:
        return HERMES_URL
    parsed = urllib.parse.urlparse(clean)
    if parsed.scheme == "http" and (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1"):
        if parsed.port == 8080:
            return HERMES_URL
    return clean.rstrip("/")


class BrokerConnector:
    """Lightweight connector registering local tmux CLIs and Hermes (:8642/v1) with :18085 Shared Room."""

    def __init__(
        self,
        broker_url: str = DEFAULT_BROKER_URL,
        token: bytes | None = None,
        token_file: Path = DEFAULT_TOKEN_FILE,
        node_id: int = 1,
        node_slug: str = "s25u-primary-cli",
        hermes_url: str = HERMES_URL,
    ) -> None:
        self.broker_url = broker_url.rstrip("/")
        self._token = token
        self._token_file = token_file
        self.node_id = node_id
        self.node_slug = node_slug
        self.hermes_url = enforce_hermes_only_url(hermes_url)
        self._schema_prefix: str = ""
        self._last_pane_tail: dict[str, str] = {}

    def _get_token(self) -> bytes:
        if self._token is None:
            self._token = load_broker_token(self._token_file)
        return self._token

    def _request(
        self,
        method: str,
        path_with_query: str,
        payload: dict[str, Any] | None = None,
        signed: bool = True,
        timeout: float = 8.0,
    ) -> tuple[int, dict[str, Any]]:
        url = self.broker_url + path_with_query
        parsed = urllib.parse.urlparse(url)
        body = b""
        headers: dict[str, str] = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if signed:
            headers.update(sign_broker_headers(self._get_token(), method, parsed.path, body))
        req = urllib.request.Request(
            url,
            data=(body if method.upper() == "POST" else None),
            headers=headers,
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                err_obj = json.loads(raw)
            except Exception:
                err_obj = {"error": raw}
            return exc.code, err_obj

    def ensure_schema_prefix(self) -> str:
        if self._schema_prefix:
            return self._schema_prefix
        code, obj = self._request("GET", "/health", signed=False)
        if code == 200 and isinstance(obj.get("schema_sha256_prefix"), str):
            self._schema_prefix = obj["schema_sha256_prefix"]
        return self._schema_prefix

    def discover_local_participants(self) -> list[dict[str, Any]]:
        """Returns ParticipantIdentity dicts for local Hermes (:8642/v1) and installed tmux CLIs."""
        now_ms = int(time.time() * 1000)
        hermes_online = _probe_http(f"http://127.0.0.1:{DEFAULT_HERMES_PORT}/health", 0.5)
        participants: list[dict[str, Any]] = [
            {
                "participant_id": "hermes@s25u",
                "display_name": "Hermes Agent (S25U :8642)",
                "role": "LOCAL_NODE",
                "host_node_id": self.node_id,
                "processor_lane": "hermes_8642",
                "read_only_core_access": True,
                "ephemeral_specialist": False,
                "capabilities": ["chat", "staging", "translation"],
                "status": "online" if hermes_online else "standby",
                "last_seen_utc_ms": now_ms,
            }
        ]
        found = {c["id"]: c for c in discover_clis(include_dynamic=True)}
        for cli_id in BRIDGED_CLI_IDS:
            entry = found.get(cli_id)
            if not entry:
                continue
            participants.append({
                "participant_id": f"cli:{cli_id}@s25u",
                "display_name": entry.get("label") or cli_id,
                "role": "CLI_AGENT",
                "host_node_id": self.node_id,
                "processor_lane": f"tmux:{cli_id}",
                "read_only_core_access": True,
                "ephemeral_specialist": False,
                "capabilities": ["tmux_pty", "code_edit", "verify"],
                "status": "ready",
                "last_seen_utc_ms": now_ms,
            })
        return participants

    def register_local_participants(self, room_id: str = "main") -> list[dict[str, Any]]:
        """Publishes OP_ROOM_JOIN (96) for local Hermes & discovered CLI participants."""
        schema_prefix = self.ensure_schema_prefix()
        results: list[dict[str, Any]] = []
        for p in self.discover_local_participants():
            envelope = {
                "topic_id": TOPIC_ROOM,
                "topic": "corpse.room",
                "sender_node_id": self.node_id,
                "sender_slug": self.node_slug,
                "schema_sha256_prefix": schema_prefix,
                "payload_type": "ParticipantIdentity",
                "opcode": OP_ROOM_JOIN,
                "routing_key": f"room.{room_id}.join.{p['participant_id']}",
                "sender_participant_id": p["participant_id"],
                "payload": {**p, "room_id": room_id},
            }
            code, obj = self._request("POST", "/v1/pub", payload=envelope, signed=True)
            results.append({"participant_id": p["participant_id"], "status": code, "response": obj})
        return results

    def post_room_message(
        self,
        *,
        room_id: str,
        participant_id: str,
        text_utf8: str,
        thread_id: str = "",
        intent_tag: str = "",
        assigned_branch_id: str = "",
        blueprint_sha256_prefix: str = "",
        staging_artifact_ref: str = "",
        tokens_in: int = 0,
        tokens_out: int = 0,
        wall_ms: float = 0.0,
    ) -> tuple[int, dict[str, Any]]:
        body: dict[str, Any] = {
            "participant_id": participant_id,
            "sender_node_id": self.node_id,
            "sender_slug": self.node_slug,
            "thread_id": thread_id,
            "intent_tag": intent_tag,
            "text_utf8": text_utf8,
            "assigned_branch_id": assigned_branch_id,
            "blueprint_sha256_prefix": blueprint_sha256_prefix,
            "staging_artifact_ref": staging_artifact_ref,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "wall_ms": wall_ms,
        }
        return self._request(
            "POST",
            f"/v1/rooms/{urllib.parse.quote(room_id, safe='')}/messages",
            payload=body,
            signed=True,
        )

    def list_nodes(self) -> tuple[int, dict[str, Any]]:
        return self._request("GET", "/v1/nodes", signed=True)

    def poll_events(self, since_seq: int = 0, topic: str = "corpse.room", limit: int = 50) -> tuple[int, dict[str, Any]]:
        q = urllib.parse.urlencode({"topic": topic, "since_seq": since_seq, "limit": limit})
        return self._request("GET", f"/v1/events?{q}", signed=True)

    def bridge_hermes_turn(
        self,
        *,
        room_id: str,
        prompt: str,
        thread_id: str = "",
        participant_id: str = "hermes@s25u",
        model: str = "qwen3.5-4b-q4_0",
        hermes_api_key: str = "",
    ) -> dict[str, Any]:
        """Routes a Shared Room turn through Hermes (:8642/v1) and publishes the reply to :18085."""
        t0 = time.monotonic()
        url = self.hermes_url.rstrip("/")
        if not url.endswith("/chat/completions"):
            url = f"{url}/chat/completions" if url.endswith("/v1") else f"{url}/v1/chat/completions"
        req_body = json.dumps({
            "model": model,
            "stream": False,
            "messages": [{"role": "user", "content": prompt}],
        }).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if hermes_api_key.strip():
            headers["Authorization"] = f"Bearer {hermes_api_key.strip()}"
        req = urllib.request.Request(url, data=req_body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=60) as resp:
            obj = json.loads(resp.read().decode("utf-8", "replace"))
        wall_ms = round((time.monotonic() - t0) * 1000.0, 2)
        choice0 = (obj.get("choices") or [{}])[0]
        reply_text = ((choice0.get("message") or {}).get("content") or "").strip()
        usage = obj.get("usage") or {}
        tok_in = int(usage.get("prompt_tokens") or 0)
        tok_out = int(usage.get("completion_tokens") or 0)
        code, posted = self.post_room_message(
            room_id=room_id,
            participant_id=participant_id,
            text_utf8=reply_text or "(empty reply)",
            thread_id=thread_id,
            tokens_in=tok_in,
            tokens_out=tok_out,
            wall_ms=wall_ms,
        )
        return {
            "ok": 200 <= code < 300,
            "broker_status": code,
            "wall_ms": wall_ms,
            "tokens_in": tok_in,
            "tokens_out": tok_out,
            "reply": reply_text,
            "envelope": posted,
        }

    def sync_tmux_pane_delta(
        self,
        *,
        room_id: str,
        tmux_session: str,
        participant_id: str,
        thread_id: str = "",
        lines: int = 30,
    ) -> dict[str, Any]:
        """Captures a tmux CLI pane and forwards only new output lines into :18085 Shared Room."""
        res = _run_tmux("capture-pane", "-t", tmux_session, "-p", "-S", f"-{max(5, min(200, lines))}")
        if res.returncode != 0:
            return {"ok": False, "posted": False, "error": "tmux capture-pane failed"}
        snapshot = res.stdout.strip()
        prev = self._last_pane_tail.get(tmux_session, "")
        if not snapshot or snapshot == prev:
            return {"ok": True, "posted": False}
        delta = snapshot[len(prev):].strip() if prev and snapshot.startswith(prev) else snapshot[-1200:]
        self._last_pane_tail[tmux_session] = snapshot
        if not delta:
            return {"ok": True, "posted": False}
        code, posted = self.post_room_message(
            room_id=room_id,
            participant_id=participant_id,
            text_utf8=delta,
            thread_id=thread_id,
            intent_tag="cli_pane_delta",
        )
        return {"ok": 200 <= code < 300, "posted": True, "broker_status": code, "envelope": posted}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CORPSE Termux -> Quest 2 Broker (:18085) Proxy")
    ap.add_argument("--url", default=DEFAULT_BROKER_URL)
    ap.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    ap.add_argument("--room", default="main")
    ap.add_argument("--once", action="store_true", help="Register local Hermes & CLI participants once and exit")
    ap.add_argument("--interval", type=float, default=5.0)
    args = ap.parse_args(argv)

    conn = BrokerConnector(broker_url=args.url, token_file=args.token_file)
    res = conn.register_local_participants(room_id=args.room)
    print(json.dumps({"ok": True, "registered": len(res), "room": args.room}, indent=2))
    if args.once:
        return 0
    while True:
        time.sleep(max(1.0, args.interval))
        conn.register_local_participants(room_id=args.room)


if __name__ == "__main__":
    sys.exit(main())
