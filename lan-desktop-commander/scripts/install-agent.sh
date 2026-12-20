#!/usr/bin/env bash
set -euo pipefail

# LAN Desktop Commander — Lightweight Linux/SL1680/RK3566 Agent Installer
# Works even on minimal/BSP images without python3-venv or pip!
# Usage:
#   bash install-agent.sh --hub-url ws://<HUB_IP>:8765/agent --token <AGENT_TOKEN> [--device-id sl1680-target] [--device-name "Synaptics SL1680"]

REPO_URL="${REPO_URL:-https://github.com/ahnsj27/mcp.git}"
INSTALL_DIR="/opt/lan-desktop-commander"
ENV_DIR="/etc/lan-desktop-commander"
SERVICE_NAME="lan-desktop-commander-agent"
HUB_URL=""
AGENT_TOKEN=""
DEVICE_ID="$(hostname)"
DEVICE_NAME="$(hostname)"
ENABLE_SHELL="false"
ENABLE_GPIO_WRITE="false"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --hub-url) HUB_URL="$2"; shift 2 ;;
    --token) AGENT_TOKEN="$2"; shift 2 ;;
    --device-id) DEVICE_ID="$2"; shift 2 ;;
    --device-name) DEVICE_NAME="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --enable-shell) ENABLE_SHELL="true"; shift ;;
    --enable-gpio-write) ENABLE_GPIO_WRITE="true"; shift ;;
    -h|--help)
      echo "Usage: $0 --hub-url ws://<HUB_IP>:8765/agent --token <AGENT_TOKEN> [--device-id ID] [--device-name NAME] [--enable-shell] [--enable-gpio-write]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$HUB_URL" || -z "$AGENT_TOKEN" ]]; then
  echo "Error: --hub-url and --token are required." >&2
  exit 1
fi

if [[ $EUID -eq 0 ]]; then
  RUN_USER="${SUDO_USER:-root}"
  SUDO=""
else
  RUN_USER="$(whoami)"
  SUDO="sudo"
  sudo -v
fi
RUN_GROUP="$(id -gn "$RUN_USER")"

echo "==> [1/4] Staging lightweight Agent in ${INSTALL_DIR}..."
$SUDO mkdir -p "${INSTALL_DIR}/workspace" "$ENV_DIR"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
if [[ -n "$SCRIPT_DIR" && -f "${SCRIPT_DIR}/../agent.py" ]]; then
  $SUDO cp "${SCRIPT_DIR}/../agent.py" "${SCRIPT_DIR}/../requirements-agent.txt" "${INSTALL_DIR}/"
elif [[ -f "./agent.py" && -f "./requirements-agent.txt" ]]; then
  $SUDO cp "./agent.py" "./requirements-agent.txt" "${INSTALL_DIR}/"
else
  TMP_CLONE="$(mktemp -d /tmp/ldc-agent-XXXXXX)"
  trap 'rm -rf "$TMP_CLONE"' EXIT
  git clone --depth 1 "$REPO_URL" "$TMP_CLONE" >/dev/null
  $SUDO cp "${TMP_CLONE}/lan-desktop-commander/agent.py" "${TMP_CLONE}/lan-desktop-commander/requirements-agent.txt" "${INSTALL_DIR}/"
fi

$SUDO chown -R "${RUN_USER}:${RUN_GROUP}" "$INSTALL_DIR"

echo "==> [2/4] Installing websockets (venv -> pip --target -> pure-Python wheel fallback)..."
PYTHON_EXEC=""
EXTRA_ENV_LINE=""

if python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
  echo "    Using python3 -m venv..."
  $SUDO rm -rf "${INSTALL_DIR}/.venv"
  if [[ $EUID -eq 0 && "$RUN_USER" != "root" ]]; then
    su - "$RUN_USER" -c "python3 -m venv '${INSTALL_DIR}/.venv' && '${INSTALL_DIR}/.venv/bin/pip' install -r '${INSTALL_DIR}/requirements-agent.txt' -q"
  else
    python3 -m venv "${INSTALL_DIR}/.venv"
    "${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/requirements-agent.txt" -q
  fi
  PYTHON_EXEC="${INSTALL_DIR}/.venv/bin/python"
else
  echo "    python3-venv/ensurepip not available; installing into ${INSTALL_DIR}/deps..."
  $SUDO rm -rf "${INSTALL_DIR}/.venv" "${INSTALL_DIR}/deps"
  $SUDO mkdir -p "${INSTALL_DIR}/deps"
  $SUDO chown -R "${RUN_USER}:${RUN_GROUP}" "${INSTALL_DIR}/deps"
  PYTHON_EXEC="$(command -v python3)"
  EXTRA_ENV_LINE="Environment=PYTHONPATH=${INSTALL_DIR}/deps"

  if python3 -m pip --version >/dev/null 2>&1; then
    python3 -m pip install --target "${INSTALL_DIR}/deps" -r "${INSTALL_DIR}/requirements-agent.txt" -q
  else
    echo "    pip not found; downloading pure-Python websockets wheel directly via stdlib..."
    python3 - "${INSTALL_DIR}/deps" << 'PYEOF'
import io, json, sys, urllib.request, zipfile
from pathlib import Path

dest = Path(sys.argv[1])
with urllib.request.urlopen("https://pypi.org/pypi/websockets/json", timeout=20) as resp:
    meta = json.loads(resp.read().decode("utf-8"))

wheel_url = None
for version in sorted(meta["releases"].keys(), key=lambda v: [int(x) if x.isdigit() else 0 for x in v.split(".")], reverse=True):
    major = int(version.split(".")[0]) if version.split(".")[0].isdigit() else 0
    if not (14 <= major < 17):
        continue
    for f in meta["releases"][version]:
        if f.get("packagetype") == "bdist_wheel" and f["filename"].endswith("py3-none-any.whl"):
            wheel_url = f["url"]
            print(f"    Selected {f['filename']}")
            break
    if wheel_url:
        break

if not wheel_url:
    raise RuntimeError("Could not find a pure-Python websockets wheel (14<=v<17) on PyPI")

with urllib.request.urlopen(wheel_url, timeout=30) as resp:
    whl_bytes = resp.read()

with zipfile.ZipFile(io.BytesIO(whl_bytes)) as zf:
    zf.extractall(dest)
PYEOF
  fi
fi

# Verify websockets import before registering service
if [[ -n "$EXTRA_ENV_LINE" ]]; then
  PYTHONPATH="${INSTALL_DIR}/deps" "$PYTHON_EXEC" -c "import websockets; print('    websockets OK:', websockets.__version__)"
else
  "$PYTHON_EXEC" -c "import websockets; print('    websockets OK:', websockets.__version__)"
fi

echo "==> [3/4] Writing ${ENV_DIR}/agent.env..."
$SUDO tee "${ENV_DIR}/agent.env" >/dev/null << EOF
HUB_URL=${HUB_URL}
AGENT_TOKEN=${AGENT_TOKEN}
DEVICE_ID=${DEVICE_ID}
DEVICE_NAME=${DEVICE_NAME}
AGENT_ROOT=${INSTALL_DIR}/workspace
AGENT_ENABLE_SHELL=${ENABLE_SHELL}
AGENT_ENABLE_GPIO_WRITE=${ENABLE_GPIO_WRITE}
EOF
$SUDO chmod 600 "${ENV_DIR}/agent.env"

echo "==> [4/4] Registering and starting ${SERVICE_NAME}.service..."
if [[ "$RUN_USER" != "root" ]]; then
  for grp in systemd-journal video gpio; do
    getent group "$grp" >/dev/null 2>&1 && $SUDO usermod -aG "$grp" "$RUN_USER" || true
  done
fi

$SUDO tee "/etc/systemd/system/${SERVICE_NAME}.service" >/dev/null << EOF
[Unit]
Description=LAN Desktop Commander Agent (${DEVICE_ID})
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${ENV_DIR}/agent.env
${EXTRA_ENV_LINE}
ExecStart=${PYTHON_EXEC} ${INSTALL_DIR}/agent.py
Restart=always
RestartSec=5
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

$SUDO systemctl daemon-reload
$SUDO systemctl enable --now "${SERVICE_NAME}.service"
$SUDO systemctl restart "${SERVICE_NAME}.service"
$SUDO systemctl status "${SERVICE_NAME}.service" --no-pager || true
