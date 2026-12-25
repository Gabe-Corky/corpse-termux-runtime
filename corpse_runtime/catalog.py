"""Agnostic Termux CLI auto-discovery & local model catalog (read-only, never overwrites external files)."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

HOME = Path.home()
CORPSE_DIR = HOME / ".corpse"

MODEL_DIRS = [
    Path("/storage/emulated/0/models"),
    HOME / "models",
    CORPSE_DIR / "models",
]

# Proven core set surfaced directly in the Noumenous-CORPSE left drawer.
PRIMARY_CLIS: list[dict[str, Any]] = [
    {"id": "corpse", "label": "CORPSE (Qwen3.5 + Hermes)", "candidates": ["corpse"]},
    {"id": "agy", "label": "Antigravity CLI (agy)", "candidates": ["agy"]},
    {"id": "gemini", "label": "Gemini CLI", "candidates": ["gemini", "gemini-cli"]},
]

# Additional known AI/dev CLIs placed in the vertical 3-dot overflow menu when installed.
OVERFLOW_KNOWN_CLIS: list[dict[str, Any]] = [
    {"id": "gem-art", "label": "Google Artemis (gem-art)", "candidates": ["gem-art", "google-artemis"]},
    {"id": "artemis", "label": "Artemis CLI", "candidates": ["artemis"]},
    {"id": "getartemis", "label": "GetArtemis Agent", "candidates": ["getartemis"]},
    {"id": "hermes", "label": "Hermes Agent CLI", "candidates": ["hermes"]},
    {"id": "claude", "label": "Claude CLI", "candidates": ["claude"]},
    {"id": "codex", "label": "Codex CLI", "candidates": ["codex"]},
    {"id": "aider", "label": "Aider CLI", "candidates": ["aider"]},
    {"id": "opencode", "label": "OpenCode CLI", "candidates": ["opencode"]},
    {"id": "jules", "label": "Jules CLI", "candidates": ["jules"]},
    {"id": "ollama", "label": "Ollama CLI", "candidates": ["ollama"]},
    {"id": "bash", "label": "Termux Shell (bash)", "candidates": ["bash"]},
]

# Safe extra user-installed agent/dev binaries to exclude from generic scan noise.
_SCAN_IGNORE = {
    "corpse-ui",
    "corpse-ctl",
    "corpse-ctl.sh",
    "corpse-runtime",
    "corpse-bridge",
    "corpse-bootstrap.sh",
    "corpse-supervisor.sh",
    "corpse-native",
    "corpse_torture_burnin",
    "artemis-dispatch",
    "artemis-ai",
    "google-artemis",
    "jules-bin",
    "jules-preflight",
    "adb-check",
    "chrome-adb-forward",
    "sync-projects",
}

_USER_AGENT_HINTS = (
    "cli", "agent", "bot", "gpt", "llm", "ai", "mcp", "codex", "claude",
    "gemini", "qwen", "llama", "artemis", "droid", "copilot", "cursor",
)


def extra_path_dirs() -> list[str]:
    prefix_bin = os.environ.get("PREFIX", "/data/data/com.termux/files/usr").rstrip("/") + "/bin"
    return [
        str(CORPSE_DIR / "bin"),
        str(HOME / ".local" / "bin"),
        prefix_bin,
        "/data/data/com.termux/files/usr/sbin",
    ]


def build_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PATH", "").split(":") if env.get("PATH") else []
    merged: list[str] = []
    for d in extra_path_dirs() + existing:
        if d and d not in merged:
            merged.append(d)
    env["PATH"] = ":".join(merged)
    vendor_ocl = "/data/data/com.termux/files/usr/opt/vendor/lib"
    if os.path.isdir(vendor_ocl):
        cur_ld = env.get("LD_LIBRARY_PATH", "")
        if vendor_ocl not in cur_ld:
            env["LD_LIBRARY_PATH"] = f"{vendor_ocl}:/vendor/lib64" + (f":{cur_ld}" if cur_ld else "")
    return env


def resolve_bin(name: str, env: dict[str, str] | None = None) -> str | None:
    if not name or "/" in name or ".." in name or "\x00" in name:
        return None
    use_env = build_env() if env is None else env
    path_val = use_env.get("PATH", "")
    if path_val:
        found = shutil.which(name, path=path_val)
        if found and os.path.isfile(found) and os.access(found, os.X_OK):
            return found
    if env is None:
        for d in extra_path_dirs():
            cand = os.path.join(d, name)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return None


def discover_clis(include_dynamic: bool = True, env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """
    Returns allowlisted CLIs tagged with `primary` (true for proven corpse/agy/gemini)
    and `source` ('primary' | 'overflow-known' | 'auto-detected').
    """
    use_env = env or build_env()
    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_commands: set[str] = set()

    def _add_group(group: list[dict[str, Any]], primary: bool, source: str) -> None:
        for item in group:
            cid = item["id"]
            if cid in seen_ids:
                continue
            for cand in item["candidates"]:
                path = resolve_bin(cand, use_env)
                if path:
                    seen_ids.add(cid)
                    seen_commands.add(cand)
                    out.append({
                        "id": cid,
                        "command": cand,
                        "label": item["label"],
                        "path": path,
                        "primary": primary,
                        "source": source,
                    })
                    break

    _add_group(PRIMARY_CLIS, primary=True, source="primary")
    _add_group(OVERFLOW_KNOWN_CLIS, primary=False, source="overflow-known")

    # Agnostic auto-detection in ~/.local/bin for additional AI/dev CLIs without overwriting anything.
    if include_dynamic:
        local_bin = HOME / ".local" / "bin"
        if local_bin.is_dir():
            for entry in sorted(local_bin.iterdir(), key=lambda p: p.name.lower()):
                name = entry.name
                low = name.lower()
                if (
                    name in seen_commands
                    or name in seen_ids
                    or name in _SCAN_IGNORE
                    or low.endswith(("-mcp", "-mcp-server"))
                    or name.startswith(".")
                    or ".." in name
                    or not entry.is_file()
                    or not os.access(entry, os.X_OK)
                ):
                    continue
                if any(h in low for h in _USER_AGENT_HINTS):
                    seen_ids.add(low)
                    seen_commands.add(name)
                    out.append({
                        "id": low,
                        "command": name,
                        "label": f"{name} (detected)",
                        "path": str(entry),
                        "primary": False,
                        "source": "auto-detected",
                    })
    return out


def discover_models(dirs: list[Path] | None = None) -> list[dict[str, Any]]:
    search_dirs = dirs if dirs is not None else MODEL_DIRS
    found: list[dict[str, Any]] = []
    seen_real: set[str] = set()
    for d in search_dirs:
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for p in entries:
            if not p.name.lower().endswith(".gguf"):
                continue
            try:
                real = os.path.realpath(p)
                if real in seen_real or not os.path.isfile(real):
                    continue
                seen_real.add(real)
                sz = os.path.getsize(real)
            except OSError:
                continue
            low = p.name.lower()
            quant = "Q4_0" if "q4_0" in low else ("Q4_K_M" if "q4_k_m" in low else ("Q8_0" if "q8_0" in low else "GGUF"))
            found.append({
                "id": p.stem.lower(),
                "name": p.name,
                "path": str(p),
                "sizeBytes": sz,
                "sizeGb": round(sz / (1 << 30), 2),
                "quant": quant,
                "sourceDir": str(d),
                "recommended": ("qwen3.5-4b-q4_0" in low),
            })
    found.sort(key=lambda m: (not m["recommended"], m["name"].lower()))
    return found


_MAX_DIAG_SCAN_CHARS = 16384
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
    re.IGNORECASE,
)
_URL_USERINFO_RE = re.compile(r"(?<![A-Za-z0-9+\-.])([a-zA-Z][a-zA-Z0-9+\-.]{0,15}://)[^\s/]+@", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(\bauthorization\s*[:=]\s*(?:bearer|basic|token|digest|apikey|hmac(?:-sha256)?)\s+)[^\r\n,;]+"
)
_CORPSE_HDR_RE = re.compile(
    r"(?i)(\bx-(?:corpse-sig(?:nature)?|api-key)\s*[:=]\s*)[^\s,;]+"
)
_KV_SECRET_RE = re.compile(
    r'(?i)(["\']?(?:(?<![A-Za-z0-9])(?:token|api[_-]?key|access[_-]?token|secret|password|sig(?:nature)?)|\bpat)["\']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[^\s,;}]+)'
)
_TOKEN_PREFIX_RE = re.compile(
    r"(?:\bgithub_pat_[A-Za-z0-9_]+|\bgh[pousr]_[A-Za-z0-9_]+|\bsk-(?:proj-)?[A-Za-z0-9_\-]{12,}|\bAIza[0-9A-Za-z\-_]+|\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]*)?|(?<![a-fA-F0-9])[a-fA-F0-9]{40,}(?![a-fA-F0-9]))"
)
_BEARER_BARE_RE = re.compile(r"(?i)(\bbearer\s+)\S+")

# Ordered deterministic remediation rules for failed CLI exits (zero execution, zero secret echo).
CLI_REMEDIATION_RULES: list[dict[str, Any]] = [
    {
        "id": "stop_sentinel",
        "exit_codes": [],
        "pattern": r"stop_sentinel_present|jobs/[^\s]*/stop\b|\bapproval_gate\b|\bblocked_approval\b",
        "cause": "P1.07 human-approval interlock or STOP sentinel blocked execution.",
        "hint": "Inspect ~/.cache/corpse/jobs/**/STOP and obtain an explicit human approval token before retrying (never auto-clear STOP).",
        "severity": "blocked_policy",
    },
    {
        "id": "missing_binary",
        "exit_codes": [127],
        "pattern": r"command not found|not found on path|no such file or directory[^\n]*(?:^|[\s/])bin/",
        "cause": "Executable is missing or not on PATH.",
        "hint": "Check `corpse-runtime doctor` and ensure ~/.corpse/bin, ~/.local/bin, and $PREFIX/bin are on PATH.",
        "severity": "recoverable",
    },
    {
        "id": "oom_lmkd",
        "exit_codes": [137],
        "pattern": r"out of memory|\blow_memory\b|\blmkd\b|cannot allocate memory|blocked_low_ram|blocked_unknown_ram",
        "cause": "Host RAM exhausted or Android lmkd killed the child process.",
        "hint": "Check `corpse-utcp check-ram --min-mib 4500`; stop idle workers or offload heavy builds/inference to PC/CI.",
        "severity": "resource",
    },
    {
        "id": "git_conflict_or_diverged",
        "exit_codes": [],
        "pattern": r"not possible to fast-forward|merge conflict|non-fast-forward|rejected[^\n]*fetch first",
        "cause": "Local git branch has diverged or contains merge conflicts.",
        "hint": "Run `git status` and `git fetch` to inspect divergence before merging; never force-push or discard user edits.",
        "severity": "recoverable",
    },
    {
        "id": "auth_rejected",
        "exit_codes": [],
        "pattern": r"\bhttp(?:\s+error)?\s*(?:401|403)\b|\bstatus\s*[:=]\s*(?:401|403)\b|\bunauthorized\b|invalid hmac|bad credentials|\bforbidden\b",
        "cause": "Authentication token/HMAC header missing, expired, or mismatched.",
        "hint": "Verify token file exists with chmod 0600 and serverd_v2 HMAC clock skew is within +-300s (never print token values).",
        "severity": "auth",
    },
    {
        "id": "permission_denied",
        "exit_codes": [126],
        "pattern": r"permission denied|\beacces\b|operation not permitted",
        "cause": "Missing execute/read permission or restricted Android/OS path.",
        "hint": "Check `ls -la` permissions (chmod +x for scripts, 0600 for token files); never bypass OS sandboxes.",
        "severity": "recoverable",
    },
    {
        "id": "arch_mismatch",
        "exit_codes": [],
        "pattern": r"exec format error|wrong host arch|skipped_wrong_host_arch|cannot execute binary file",
        "cause": "Binary architecture does not match host CPU (e.g., x86_64 NDK tool on aarch64).",
        "hint": "Run on a matching x86_64/WSL2/CI host or cross-compile with target-matched toolchain.",
        "severity": "environment",
    },
    {
        "id": "elf_16kb_align",
        "exit_codes": [],
        "pattern": r"\bpt_load\b|max-page-size|16\s*kb[^\n]{0,24}align|align[^\n]{0,24}16\s*kb",
        "cause": "ELF64 PT_LOAD segment is not 16 KB (0x4000) page-aligned.",
        "hint": "Relink with `-Wl,-z,max-page-size=16384` and re-check with `readelf -lW`.",
        "severity": "build",
    },
    {
        "id": "port_in_use",
        "exit_codes": [],
        "pattern": r"address already in use|\beaddrinuse\b|only one usage of each socket",
        "cause": "Target TCP/UDP loopback port is already bound by an active daemon.",
        "hint": "Inspect the owning PID before starting a duplicate (`ss -ltnp` / `corpse-ensure-servers`); do not kill unrelated services.",
        "severity": "recoverable",
    },
    {
        "id": "rate_limited",
        "exit_codes": [],
        "pattern": r"\bhttp(?:\s+error)?\s*429\b|\bstatus\s*[:=]\s*429\b|rate[-_ ]?limit|quota exceeded|too many requests",
        "cause": "Upstream API or broker backpressure rate limit reached.",
        "hint": "Back off with jitter and retry later; check broker sse_dropped_events and queue depth.",
        "severity": "transient",
    },
    {
        "id": "service_unreachable",
        "exit_codes": [124],
        "pattern": r"connection refused|\burlerror\b|\beconnrefused\b|\bunreachable\b|timed out|operation timeout|request timeout|timeout expired",
        "cause": "Target local/VPIIN endpoint is offline or timed out.",
        "hint": "Run `corpse-cluster-connect` and check `corpse-runtime status` (Hermes :8642 / broker :18085 / linkd :18086).",
        "severity": "transient",
    },
    {
        "id": "node_nvmrc_mismatch",
        "exit_codes": [],
        "pattern": r"requires the node\.js version|unsupported engine|pinned in \.nvmrc",
        "cause": "Installed Node.js version does not match the project's pinned engine/.nvmrc.",
        "hint": "Run with the pinned Node version (e.g., via nvm) or offload the build to a matching host/CI runner.",
        "severity": "environment",
    },
    {
        "id": "python_missing_module",
        "exit_codes": [],
        "pattern": r"modulenotfounderror|no module named",
        "cause": "Required Python package or editable install is missing in the active interpreter.",
        "hint": "Verify `which python3` and venv; keep `corpse-termux-runtime` stdlib-only (`pip install --no-deps --no-build-isolation -e .`).",
        "severity": "environment",
    },
]


def _coerce_diag_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _bound_scan_text(text: str) -> str:
    if len(text) <= _MAX_DIAG_SCAN_CHARS:
        return text
    half = _MAX_DIAG_SCAN_CHARS // 2
    return text[:half] + "\n...\n" + text[-half:]


_REDACT_MARKERS = ("[REDACTED_PEM]", "[REDACTED]")


def _redact_diagnostic(text: str, limit: int | None = 240) -> str:
    bounded = _bound_scan_text((text or "").strip())
    red = _PEM_BLOCK_RE.sub("[REDACTED_PEM]", bounded)
    red = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", red)
    red = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", red)
    red = _CORPSE_HDR_RE.sub(r"\1[REDACTED]", red)
    red = _KV_SECRET_RE.sub(r"\1[REDACTED]", red)
    red = _BEARER_BARE_RE.sub(r"\1[REDACTED]", red)
    red = _TOKEN_PREFIX_RE.sub("[REDACTED]", red)
    if limit is None:
        return red
    if limit <= 0:
        return ""
    if len(red) <= limit:
        return red
    tail = red[-limit:]
    cut = len(red) - limit
    # Advance past a redaction marker only when the truncation boundary truly bisects it.
    for marker in _REDACT_MARKERS:
        mlen = len(marker)
        search_from = max(0, cut - mlen + 1)
        while True:
            pos = red.find(marker, search_from, min(len(red), cut + mlen - 1))
            if pos == -1:
                break
            if pos < cut < pos + mlen:
                return red[pos + mlen :]
            search_from = pos + 1
    return tail


def diagnose_cli_failure(
    command: Any,
    returncode: Any,
    stderr_tail: Any = "",
    stdout_tail: Any = "",
    *,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Deterministic, zero-execution CLI failure diagnosis with secret-redacted context."""
    raw_cmd = _coerce_diag_text(command).strip()
    cmd_first = raw_cmd.split()[0] if raw_cmd else ""
    cmd_name = _redact_diagnostic(cmd_first, limit=120)
    if isinstance(returncode, bool) or not isinstance(returncode, int):
        return {
            "ok": False,
            "command": cmd_name,
            "resolvedPath": None,
            "exitCode": None,
            "matchedRule": "invalid_input",
            "severity": "invalid",
            "cause": "exit_code must be a strict integer (not bool/float/None).",
            "hint": "Pass the integer process returncode to diagnose_cli_failure().",
            "stderrExcerpt": _redact_diagnostic(_coerce_diag_text(stderr_tail), limit=240),
        }

    red_err_full = _redact_diagnostic(_coerce_diag_text(stderr_tail), limit=None)
    red_out_full = _redact_diagnostic(_coerce_diag_text(stdout_tail), limit=None)
    safe_err = _redact_diagnostic(red_err_full, limit=240)
    combined = f"{red_err_full}\n{red_out_full}"
    resolved = (
        resolve_bin(cmd_first, env)
        if cmd_first and "/" not in cmd_first and ".." not in cmd_first and "\x00" not in cmd_first and "=" not in cmd_first
        else None
    )

    if returncode == 0:
        return {
            "ok": True,
            "command": cmd_name,
            "resolvedPath": resolved,
            "exitCode": 0,
            "matchedRule": None,
            "severity": "ok",
            "cause": "Command exited successfully.",
            "hint": "",
            "stderrExcerpt": safe_err,
        }

    matched: dict[str, Any] | None = None
    # Pass 1: exact POSIX exit codes take priority over regex heuristics.
    for rule in CLI_REMEDIATION_RULES:
        if returncode in rule["exit_codes"]:
            matched = rule
            break
    # Pass 2: ordered specificity regex patterns against full bounded redacted text.
    if matched is None:
        for rule in CLI_REMEDIATION_RULES:
            if rule["pattern"] and re.search(rule["pattern"], combined, re.IGNORECASE):
                matched = rule
                break

    if matched is None:
        return {
            "ok": False,
            "command": cmd_name,
            "resolvedPath": resolved,
            "exitCode": returncode,
            "matchedRule": "unclassified_failure",
            "severity": "unknown",
            "cause": f"Command exited with code {returncode} without a known remediation signature.",
            "hint": "Inspect redacted stderr, check `corpse-runtime doctor`, and verify repo/service health.",
            "stderrExcerpt": safe_err,
        }

    return {
        "ok": False,
        "command": cmd_name,
        "resolvedPath": resolved,
        "exitCode": returncode,
        "matchedRule": matched["id"],
        "severity": matched["severity"],
        "cause": matched["cause"],
        "hint": matched["hint"],
        "stderrExcerpt": safe_err,
    }
