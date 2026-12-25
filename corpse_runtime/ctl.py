"""Control CLI (`corpse-runtime`): start, stop, status, doctor, pair, backup, restore."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from . import DEFAULT_BRIDGE_PORT, DEFAULT_HERMES_PORT, DEFAULT_TMUX_SOCKET, PROTOCOL_VERSION
from .catalog import CORPSE_DIR, HOME, diagnose_cli_failure, discover_clis, discover_models, resolve_bin

# Lazy POSIX-only bridge import so read-only `corpse-runtime diagnose` runs on native Windows.
try:
    from .bridge import (
        BROKER_URL,
        RUN_DIR,
        TOKEN_FILE,
        _allow_external_apps_enabled,
        _probe_http,
        ensure_token,
        list_tmux_sessions,
    )
    _BRIDGE_IMPORT_ERROR: BaseException | None = None
except ModuleNotFoundError as exc:
    if exc.name not in ("fcntl", "termios", "pty"):
        raise
    _BRIDGE_IMPORT_ERROR = exc
    BROKER_URL = "http://127.0.0.1:18085"
    RUN_DIR = CORPSE_DIR / "run"
    TOKEN_FILE = RUN_DIR / "bridge.token"

    def _allow_external_apps_enabled() -> bool:
        return False

    def _probe_http(url: str, timeout: float = 0.8) -> bool:
        return False

    def ensure_token() -> str:
        raise RuntimeError(f"bridge unavailable on this platform: {_BRIDGE_IMPORT_ERROR}")

    def list_tmux_sessions() -> list[dict[str, str]]:
        return []

BRIDGE_PID_FILE = RUN_DIR / "runtime_bridge.pid"
BRIDGE_LOG_FILE = CORPSE_DIR / "logs" / "runtime_bridge.log"
HERMES_ENV_FILE = HOME / ".hermes" / ".env"
BROKER_TOKEN_FILE = CORPSE_DIR / "broker.token"


def _read_hermes_key() -> str:
    if not HERMES_ENV_FILE.is_file():
        return ""
    for ln in HERMES_ENV_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
        if ln.startswith("API_SERVER_KEY="):
            return ln.split("=", 1)[1].strip()
    return ""


def _read_broker_token() -> str:
    if not BROKER_TOKEN_FILE.is_file():
        return ""
    try:
        tok = BROKER_TOKEN_FILE.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    return tok if len(tok) >= 16 else ""


def _bridge_up(port: int = DEFAULT_BRIDGE_PORT) -> bool:
    return _probe_http(f"http://127.0.0.1:{port}/api/system/health", timeout=0.8)


def cmd_start(args: argparse.Namespace) -> int:
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    BRIDGE_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    ensure_token()
    if _bridge_up(args.port):
        print(f"[corpse-runtime] bridge already online at http://127.0.0.1:{args.port}")
        return 0
    cmd = [sys.executable, "-m", "corpse_runtime.bridge"]
    env = os.environ.copy()
    env["CORPSE_BRIDGE_PORT"] = str(args.port)
    if args.daemon:
        with open(BRIDGE_LOG_FILE, "a", encoding="utf-8") as lf:
            proc = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
        BRIDGE_PID_FILE.write_text(str(proc.pid), encoding="utf-8")
        for _ in range(40):
            if _bridge_up(args.port):
                print(f"[corpse-runtime] bridge ready at http://127.0.0.1:{args.port} (protocol={PROTOCOL_VERSION})")
                return 0
            if proc.poll() is not None:
                log_tail = ""
                try:
                    if BRIDGE_LOG_FILE.is_file():
                        with open(BRIDGE_LOG_FILE, "rb") as rf:
                            rf.seek(0, os.SEEK_END)
                            sz = rf.tell()
                            rf.seek(max(0, sz - 4096))
                            log_tail = rf.read(4096).decode("utf-8", errors="replace")
                except OSError:
                    log_tail = ""
                diag = diagnose_cli_failure("corpse-runtime", int(proc.returncode or 1), log_tail or f"bridge exited ({proc.returncode})")
                print(f"[corpse-runtime] bridge exited ({proc.returncode}); check {BRIDGE_LOG_FILE}", file=sys.stderr)
                print(f"[corpse-runtime] hint ({diag['matchedRule']}): {diag['hint']}", file=sys.stderr)
                return 1
            time.sleep(0.15)
        diag_t = diagnose_cli_failure("corpse-runtime", 124, "timed out")
        print("[corpse-runtime] timed out waiting for bridge", file=sys.stderr)
        print(f"[corpse-runtime] hint ({diag_t['matchedRule']}): {diag_t['hint']}", file=sys.stderr)
        return 1
    os.execvpe(sys.executable, cmd, env)
    return 0


def cmd_stop() -> int:
    if BRIDGE_PID_FILE.is_file():
        try:
            pid = int(BRIDGE_PID_FILE.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            for _ in range(20):
                try:
                    os.kill(pid, 0)
                    time.sleep(0.1)
                except ProcessLookupError:
                    break
        except Exception:
            pass
        BRIDGE_PID_FILE.unlink(missing_ok=True)
    print("[corpse-runtime] bridge stopped")
    return 0


def cmd_doctor() -> int:
    clis = discover_clis()
    primary = [c["id"] for c in clis if c["primary"]]
    overflow = [c["id"] for c in clis if not c["primary"]]
    models = discover_models()
    tok_mode = oct(TOKEN_FILE.stat().st_mode & 0o777) if TOKEN_FILE.is_file() else "missing"
    checks = [
        ("python3 >= 3.11", sys.version_info >= (3, 11), f"{sys.version_info.major}.{sys.version_info.minor}"),
        ("tmux installed", bool(resolve_bin("tmux")), resolve_bin("tmux") or "pkg install tmux"),
        ("curl installed", bool(resolve_bin("curl")), resolve_bin("curl") or "pkg install curl"),
        ("allow-external-apps=true", _allow_external_apps_enabled(), "~/.termux/termux.properties"),
        ("bridge.token (0600)", tok_mode == "0o600", tok_mode),
        ("hermes installed", bool(resolve_bin("hermes")), resolve_bin("hermes") or "missing"),
        ("hermes :8642/v1", _probe_http(f"http://127.0.0.1:{DEFAULT_HERMES_PORT}/health", 0.5), "offline (lazy-started on demand)"),
        ("local GGUF models", len(models) > 0, ", ".join(m["name"] for m in models[:3]) or "none found"),
    ]
    failed = 0
    print(f"CORPSE Termux Runtime Doctor (protocol={PROTOCOL_VERSION}, tmux_socket={DEFAULT_TMUX_SOCKET})")
    for label, ok, note in checks:
        mark = "OK  " if ok else "WARN"
        if label in ("python3 >= 3.11", "tmux installed", "curl installed") and not ok:
            mark = "FAIL"
            failed += 1
        print(f"  [{mark}] {label:<28} {note}")
    print(f"  [INFO] primary CLIs:  {', '.join(primary) or 'none'}")
    print(f"  [INFO] overflow CLIs: {', '.join(overflow) or 'none'}")
    return 1 if failed else 0


def build_pair_uri(
    bridge_token: str | None = None,
    hermes_key: str | None = None,
    broker_url: str | None = None,
    broker_token: str | None = None,
) -> tuple[str, dict[str, bool]]:
    """Constructs corpse://pair deep link matching TermuxBridgeClient.parsePairingDeepLink()."""
    b_tok = ensure_token() if bridge_token is None else bridge_token.strip()
    h_key = _read_hermes_key() if hermes_key is None else hermes_key.strip()
    brk_url = (os.environ.get("CORPSE_BROKER_URL") or BROKER_URL).strip() if broker_url is None else broker_url.strip()
    brk_tok = _read_broker_token() if broker_token is None else broker_token.strip()

    params: dict[str, str] = {
        "bridge_token": b_tok,
        "protocol": str(PROTOCOL_VERSION),
    }
    if h_key:
        params["hermes_key"] = h_key
    if brk_url:
        params["broker_url"] = brk_url
    if len(brk_tok) >= 16:
        params["broker_token"] = brk_tok

    uri = "corpse://pair?" + urllib.parse.urlencode(params)
    flags = {
        "bridge_token": len(b_tok) >= 16,
        "hermes_key": bool(h_key),
        "broker_url": bool(brk_url),
        "broker_token": len(brk_tok) >= 16,
    }
    return uri, flags


def cmd_pair(args: argparse.Namespace) -> int:
    """Sends a one-time corpse://pair deep link to Noumenous-CORPSE without printing secret values."""
    uri, flags = build_pair_uri()
    if args.dry_run:
        print(
            "[corpse-runtime] pair URI ready "
            f"(bridge_token={'set' if flags['bridge_token'] else 'missing'}, "
            f"hermes_key={'set' if flags['hermes_key'] else 'missing'}, "
            f"broker_url={'set' if flags['broker_url'] else 'missing'}, "
            f"broker_token={'set' if flags['broker_token'] else 'missing'})"
        )
        return 0
    am = resolve_bin("am") or "/system/bin/am"
    if Path(am).exists():
        res = subprocess.run(
            [am, "start", "-a", "android.intent.action.VIEW", "-d", uri, "com.noumenous.corpse"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if res.returncode == 0:
            print("[corpse-runtime] pairing deep link dispatched to com.noumenous.corpse (secrets hidden)")
            return 0
    opener = resolve_bin("termux-open-url")
    if opener:
        subprocess.run([opener, uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("[corpse-runtime] pairing deep link sent via termux-open-url (secrets hidden)")
        return 0
    print("[corpse-runtime] could not launch deep link automatically (ensure Noumenous-CORPSE is installed)", file=sys.stderr)
    return 1


def cmd_backup(out_path: str) -> int:
    dest = Path(out_path).expanduser()
    dest.parent.mkdir(parents=True, exist_ok=True)
    targets = [CORPSE_DIR / "run", CORPSE_DIR / "bin", HOME / ".hermes" / "config.yaml", HOME / ".hermes" / "memories"]
    with tarfile.open(dest, "w:gz") as tf:
        for t in targets:
            if t.exists():
                tf.add(t, arcname=str(t.relative_to(HOME)))
    print(f"[corpse-runtime] backup written: {dest} (excludes GGUF weights and .env secrets)")
    return 0


def cmd_restore(in_path: str) -> int:
    src = Path(in_path).expanduser()
    if not src.is_file():
        print(f"[corpse-runtime] archive not found: {src}", file=sys.stderr)
        return 1
    with tarfile.open(src, "r:gz") as tf:
        for member in tf.getmembers():
            parts = member.name.split("/")
            if member.name.startswith("/") or ".." in parts or member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                print(f"[corpse-runtime] refused unsafe archive path: {member.name}", file=sys.stderr)
                return 1
        tf.extractall(HOME)
    print(f"[corpse-runtime] restored from {src}")
    return 0


def cmd_status() -> int:
    if _BRIDGE_IMPORT_ERROR is not None:
        print(f"bridge: unavailable on this platform ({_BRIDGE_IMPORT_ERROR})")
        print(f"hermes: unchecked (bridge unavailable)")
        print(f"tmux:   unavailable")
        return 0
    up = _bridge_up()
    sessions = list_tmux_sessions()
    print(f"bridge: {'online' if up else 'offline'} (http://127.0.0.1:{DEFAULT_BRIDGE_PORT}, protocol={PROTOCOL_VERSION})")
    print(f"hermes: {'online' if _probe_http(f'http://127.0.0.1:{DEFAULT_HERMES_PORT}/health', 0.5) else 'offline'} (http://127.0.0.1:{DEFAULT_HERMES_PORT}/v1)")
    print(f"tmux:   {len(sessions)} session(s) on socket '{DEFAULT_TMUX_SOCKET}'")
    return 0


def cmd_diagnose(args: argparse.Namespace) -> int:
    """Read-only deterministic error diagnosis & fix-suggestion output (zero secret echo)."""
    if args.stderr_stdin:
        raw_in = sys.stdin.read(131072)
        stderr_text = (raw_in[:8192] + "\n...\n" + raw_in[-8192:]) if len(raw_in) > 16384 else raw_in
    else:
        stderr_text = args.stderr
    diag = diagnose_cli_failure(
        args.command,
        args.exit_code,
        stderr_tail=stderr_text,
        stdout_tail=args.stdout,
    )
    if args.json:
        print(json.dumps(diag, indent=2, sort_keys=True))
    else:
        tag = "OK" if diag["ok"] else str(diag["matchedRule"])
        print(f"[diagnose:{tag}] cmd={diag['command']} rc={diag['exitCode']} cause={diag['cause']}")
        if diag["hint"]:
            print(f"  hint: {diag['hint']}")
    return 0 if diag["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="corpse-runtime", description="CORPSE Termux companion runtime")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_start = sub.add_parser("start", help="Start loopback bridge + WebSocket PTY server")
    p_start.add_argument("--daemon", action="store_true")
    p_start.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT)
    sub.add_parser("stop", help="Stop loopback bridge")
    sub.add_parser("status", help="Show bridge, Hermes, and tmux status")
    sub.add_parser("doctor", help="Check packages, permissions, models, and CLIs")
    p_pair = sub.add_parser("pair", help="Send one-time pairing deep link to Noumenous-CORPSE")
    p_pair.add_argument("--dry-run", action="store_true")
    p_bk = sub.add_parser("backup", help="Backup CORPSE/Hermes config without GGUF weights or .env")
    p_bk.add_argument("path")
    p_rs = sub.add_parser("restore", help="Safely restore backup archive into $HOME")
    p_rs.add_argument("path")
    p_diag = sub.add_parser("diagnose", help="Emit deterministic remediation hints for a failed CLI exit (read-only)")
    p_diag.add_argument("--cmd", dest="command", required=True, help="CLI binary name")
    p_diag.add_argument("--exit-code", type=int, required=True, help="Observed exit code")
    p_diag.add_argument("--stderr", default="", help="Optional stderr excerpt (redacted)")
    p_diag.add_argument("--stderr-stdin", action="store_true", help="Read stderr excerpt from stdin (avoids secrets on argv)")
    p_diag.add_argument("--stdout", default="", help="Optional stdout excerpt (redacted)")
    p_diag.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.cmd == "start":
        return cmd_start(args)
    if args.cmd == "stop":
        return cmd_stop()
    if args.cmd == "status":
        return cmd_status()
    if args.cmd == "doctor":
        return cmd_doctor()
    if args.cmd == "pair":
        return cmd_pair(args)
    if args.cmd == "backup":
        return cmd_backup(args.path)
    if args.cmd == "restore":
        return cmd_restore(args.path)
    if args.cmd == "diagnose":
        return cmd_diagnose(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
