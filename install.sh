#!/usr/bin/env bash
# ==============================================================================
# corpse-termux-runtime idempotent installer (Termux / Android)
# Checks required packages, installs pure-Python wheel, sets single
# allow-external-apps = true, verifies MIT xterm.js SHA-256, runs doctor.
# Never overwrites other apps' CLIs or prints secrets.
# ==============================================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CORPSE_DIR="${HOME}/.corpse"
TERM_DIR="${CORPSE_DIR}/terminal"
TERMUX_PROP="${HOME}/.termux/termux.properties"
TOKEN_FILE="${CORPSE_DIR}/run/bridge.token"

echo "[1/5] Checking required Termux packages..."
if command -v pkg >/dev/null 2>&1; then
  MISSING=()
  for p in python tmux curl git; do
    if ! command -v "${p}" >/dev/null 2>&1 && ! command -v "${p}3" >/dev/null 2>&1; then
      MISSING+=("${p}")
    fi
  done
  if [ "${#MISSING[@]}" -gt 0 ]; then
    echo "Installing missing packages: ${MISSING[*]}"
    pkg install -y "${MISSING[@]}"
  fi
fi

echo "[2/5] Ensuring single allow-external-apps = true in termux.properties..."
mkdir -p "${HOME}/.termux" "${CORPSE_DIR}/run" "${CORPSE_DIR}/logs" "${TERM_DIR}"
if [ -f "${TERMUX_PROP}" ]; then
  TMP_PROP="$(mktemp)"
  grep -vE '^[[:space:]]*allow-external-apps[[:space:]]*=' "${TERMUX_PROP}" > "${TMP_PROP}" || true
  printf '\nallow-external-apps = true\n' >> "${TMP_PROP}"
  mv "${TMP_PROP}" "${TERMUX_PROP}"
else
  printf 'allow-external-apps = true\n' > "${TERMUX_PROP}"
fi
command -v termux-reload-settings >/dev/null 2>&1 && termux-reload-settings || true

echo "[3/5] Installing pure-Python corpse-termux-runtime package..."
python3 -m pip install --no-deps --no-build-isolation -e "${REPO_DIR}" >/dev/null

echo "[4/5] Verifying MIT xterm.js assets from runtime-manifest.json..."
python3 - "${REPO_DIR}/runtime-manifest.json" "${TERM_DIR}" <<'PY'
import hashlib, json, sys, urllib.request
from pathlib import Path

manifest = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
dest = Path(sys.argv[2])
dest.mkdir(parents=True, exist_ok=True)
for pkg in manifest["terminal_assets"]["packages"]:
    for fname, meta in pkg["files"].items():
        target = dest / fname
        need = True
        if target.is_file():
            got = hashlib.sha256(target.read_bytes()).hexdigest()
            if got == meta["sha256"]:
                need = False
        if need:
            try:
                raw = urllib.request.urlopen(meta["url"], timeout=15).read()
                got = hashlib.sha256(raw).hexdigest()
                if got != meta["sha256"]:
                    print(f"  [WARN] SHA-256 mismatch for {fname}, skipped")
                else:
                    target.write_bytes(raw)
                    print(f"  [OK]   verified {fname}")
            except Exception as exc:
                print(f"  [WARN] could not fetch {fname}: {exc}")
        else:
            print(f"  [OK]   already verified {fname}")
PY

echo "[5/5] Ensuring 0600 pairing token & running doctor..."
if [ ! -f "${TOKEN_FILE}" ]; then
  python3 -c "from corpse_runtime.bridge import ensure_token; ensure_token()"
fi
chmod 0600 "${TOKEN_FILE}" 2>/dev/null || true
corpse-runtime doctor
echo "Done. Run 'corpse-runtime start --daemon && corpse-runtime pair' to connect Noumenous-CORPSE."
