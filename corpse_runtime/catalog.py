"""Agnostic Termux CLI auto-discovery & local model catalog (read-only, never overwrites external files)."""

from __future__ import annotations

import os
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
    if not name or "/" in name or ".." in name:
        return None
    use_env = env or build_env()
    found = shutil.which(name, path=use_env.get("PATH"))
    if found and os.path.isfile(found) and os.access(found, os.X_OK):
        return found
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
