# AGENT_SETUP.md — Deterministic Setup Playbook for AI CLIs

Use this playbook from `agy`, `gemini`, `hermes`, or any Termux AI CLI to inspect, install, pair, or repair the `corpse-termux-runtime` companion backend for `Noumenous-CORPSE` (`com.noumenous.corpse`).

## Hard Safety Rules
1. Never overwrite other apps' files, binaries, or configs. Leave existing CLIs (`agy`, `gemini`, `artemis`, `gem-art`, `getartemis`, etc.) untouched.
2. Never print, echo, or commit contents of `~/.corpse/run/bridge.token`, `~/.hermes/.env`, `google-services.json`, or keystores.
3. Bind strictly to `127.0.0.1` (never `0.0.0.0`).
4. Hermes Agent (`http://127.0.0.1:8642/v1`) is the sole local AI endpoint; backing `llama-server` (`:8080`) is strictly internal.

## Step-by-Step Verification & Setup
1. **Read manifest:** Inspect `runtime-manifest.json` (`protocol_version: 1`, `termux_packages`, `terminal_assets`, `ports`, `cli_discovery`).
2. **Run installer (idempotent):**
   ```bash
   bash install.sh
   ```
   - Checks installed Termux packages (`python`, `tmux`, `curl`, `git`) and updates/installs only missing items.
   - Deduplicates a single `allow-external-apps = true` line in `~/.termux/termux.properties`.
   - Builds/installs the pure-Python `corpse-runtime` wheel (zero external pip deps).
   - Verifies MIT `xterm.js` + `@xterm/addon-fit` SHA-256 against `runtime-manifest.json` for optional browser/DeX UI at `http://127.0.0.1:8000/terminal/`.
   - Generates `~/.corpse/run/bridge.token` (`chmod 0600`) if missing.
   - Installs `~/.local/bin/corpse` shim only if absent (or backs up before updating a CORPSE-owned shim).
3. **Run doctor:**
   ```bash
   corpse-runtime doctor
   ```
   Checks `protocol_version`, `python`, `tmux`, `hermes`, `allow-external-apps`, token permissions (`0600`), local models in `/storage/emulated/0/models/`, and auto-detected primary (`corpse`, `gemini`, `agy`) + overflow CLIs.
4. **Start & pair with `Noumenous-CORPSE`:**
   ```bash
   corpse-runtime start --daemon
   corpse-runtime pair
   ```
   `pair` sends the `corpse://pair` deep link to `com.noumenous.corpse` without printing secret token values to stdout.
5. **Backup / Restore (before upgrades):**
   ```bash
   corpse-runtime backup ~/corpse-backup.tar.gz
   corpse-runtime restore ~/corpse-backup.tar.gz
   ```
6. **If a check fails:** Report the exact failing check from `corpse-runtime doctor` and suggest the minimal single fix (e.g., `pkg install tmux`, `termux-reload-settings`, or granting `com.termux.permission.RUN_COMMAND` in Android app settings).
