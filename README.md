# corpse-termux-runtime

Play-friendly Termux companion runtime for **`Noumenous-CORPSE` (`com.noumenous.corpse`)**.

- **Pure Python stdlib** (zero external pip dependencies, zero C compilation on Termux).
- **Loopback-only (`127.0.0.1`)** HTTP + **RFC-6455 WebSocket PTY** (`/ws/pty`) attached to `tmux` (`-L corpse`).
- **Hermes-only local AI**: routes local AI exclusively through Hermes Agent (`http://127.0.0.1:8642/v1`); internal `llama-server` (`:8080`) is never exposed directly.
- **Agnostic CLI auto-detection**: surfaces proven primary CLIs (`corpse`, `agy`, `gemini`) and places any other installed CLIs (`gem-art`, `artemis`, `getartemis`, `hermes`, `claude`, `codex`, `bash`, etc.) into the overflow menu without overwriting external apps' files.
- **MIT `xterm.js` manifest verification**: pinned SHA-256 hashes in `runtime-manifest.json` (`@xterm/xterm@6.0.0`, `@xterm/addon-fit@0.11.0`).
- **One-tap pairing**: `corpse://pair` deep link with `0600` per-install token (never printed to stdout or logs).

## Quick Install (Human)
```bash
bash install.sh
corpse-runtime start --daemon
corpse-runtime pair
```

## AI CLI Setup
Read [AGENT_SETUP.md](AGENT_SETUP.md) and [runtime-manifest.json](runtime-manifest.json).
