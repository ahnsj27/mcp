#!/usr/bin/env bash
set -euo pipefail

# LAN Desktop Commander — Ubuntu Hub One-Command Installer
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/ahnsj27/mcp/main/lan-desktop-commander/scripts/install-ubuntu-hub.sh | bash
#   or:
#   bash install-ubuntu-hub.sh [--server-name "Lab Ubuntu Hub"] [--mcp-key lab-ubuntu-hub] [--port 8765]

REPO_URL="${REPO_URL:-https://github.com/ahnsj27/mcp.git}"
INSTALL_DIR="/opt/lan-desktop-commander"
ENV_DIR="/etc/lan-desktop-commander"
SERVICE_NAME="lan-desktop-commander-hub"
SERVER_NAME="LAN Desktop Commander"
MCP_KEY="lan-desktop-commander"
HUB_PORT="8765"
CONFIGURE_CLAUDE="auto"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server-name) SERVER_NAME="$2"; shift 2 ;;
    --mcp-key) MCP_KEY="$2"; shift 2 ;;
    --service-name) SERVICE_NAME="$2"; shift 2 ;;
    --install-dir) INSTALL_DIR="$2"; shift 2 ;;
    --port) HUB_PORT="$2"; shift 2 ;;
    --repo) REPO_URL="$2"; shift 2 ;;
    --no-claude) CONFIGURE_CLAUDE="no"; shift ;;
    --configure-claude) CONFIGURE_CLAUDE="yes"; shift ;;
    -h|--help)
      echo "Usage: $0 [--server-name NAME] [--mcp-key KEY] [--service-name NAME] [--install-dir DIR] [--port PORT] [--repo URL] [--configure-claude|--no-claude]"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
done

if [[ $EUID -eq 0 ]]; then
  RUN_USER="${SUDO_USER:-root}"
  SUDO=""
else
  RUN_USER="$(whoami)"
  SUDO="sudo"
  sudo -v
fi
RUN_GROUP="$(id -gn "$RUN_USER")"
RUN_HOME="$(eval echo "~$RUN_USER")"

echo "==> [1/6] Checking system prerequisites (python3, venv, git, curl)..."
MISSING_PKGS=()
command -v python3 >/dev/null 2>&1 || MISSING_PKGS+=(python3)
command -v git >/dev/null 2>&1 || MISSING_PKGS+=(git)
command -v curl >/dev/null 2>&1 || MISSING_PKGS+=(curl)
if ! python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
  MISSING_PKGS+=(python3-venv)
fi
if [[ ${#MISSING_PKGS[@]} -gt 0 ]]; then
  echo "    Installing missing packages: ${MISSING_PKGS[*]}"
  $SUDO apt-get update -qq
  $SUDO apt-get install -y -qq "${MISSING_PKGS[@]}" >/dev/null
else
  echo "    All prerequisites already installed; skipping apt-get."
fi

echo "==> [2/6] Staging ${SERVER_NAME} Hub in ${INSTALL_DIR}..."
$SUDO mkdir -p "$INSTALL_DIR" "$ENV_DIR"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || true)"
LOCAL_SRC=""
if [[ -n "$SCRIPT_DIR" && -f "${SCRIPT_DIR}/../hub.py" ]]; then
  LOCAL_SRC="$(cd "${SCRIPT_DIR}/.." && pwd)"
elif [[ -f "./hub.py" && -f "./requirements.txt" ]]; then
  LOCAL_SRC="$(pwd)"
elif [[ -f "./lan-desktop-commander/hub.py" ]]; then
  LOCAL_SRC="$(pwd)/lan-desktop-commander"
fi

if [[ -n "$LOCAL_SRC" ]]; then
  echo "    Using local source: ${LOCAL_SRC}"
  $SUDO cp -r "${LOCAL_SRC}/." "${INSTALL_DIR}/"
else
  TMP_CLONE="$(mktemp -d /tmp/ldc-install-XXXXXX)"
  trap 'rm -rf "$TMP_CLONE"' EXIT
  echo "    Cloning ${REPO_URL}..."
  git clone --depth 1 "$REPO_URL" "$TMP_CLONE" >/dev/null
  $SUDO cp -r "${TMP_CLONE}/lan-desktop-commander/." "${INSTALL_DIR}/"
fi

$SUDO chown -R "${RUN_USER}:${RUN_GROUP}" "$INSTALL_DIR"

echo "==> [3/6] Creating Python virtual environment and installing dependencies..."
if [[ $EUID -eq 0 && "$RUN_USER" != "root" ]]; then
  su - "$RUN_USER" -c "python3 -m venv '${INSTALL_DIR}/.venv' && '${INSTALL_DIR}/.venv/bin/pip' install --upgrade pip -q && '${INSTALL_DIR}/.venv/bin/pip' install -r '${INSTALL_DIR}/requirements.txt' -q"
else
  python3 -m venv "${INSTALL_DIR}/.venv"
  "${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip -q
  "${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt" -q
fi

ENV_FILE="${ENV_DIR}/hub.env"
echo "==> [4/6] Configuring secrets and HUB_NAME in ${ENV_FILE}..."
if $SUDO test -f "$ENV_FILE"; then
  echo "    Existing ${ENV_FILE} found; preserving current tokens."
  if ! $SUDO grep -q '^HUB_NAME=' "$ENV_FILE"; then
    echo "HUB_NAME=${SERVER_NAME}" | $SUDO tee -a "$ENV_FILE" >/dev/null
  fi
else
  HUB_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  AGENT_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
  $SUDO tee "$ENV_FILE" >/dev/null << EOF
HUB_NAME=${SERVER_NAME}
HUB_TOKEN=${HUB_TOKEN}
AGENT_TOKEN=${AGENT_TOKEN}
HUB_HOST=0.0.0.0
HUB_PORT=${HUB_PORT}
COMMAND_TIMEOUT=45
EOF
  $SUDO chmod 600 "$ENV_FILE"
  echo "    Generated new HUB_TOKEN and AGENT_TOKEN."
fi

HUB_NAME="$($SUDO grep '^HUB_NAME=' "$ENV_FILE" | cut -d= -f2- || echo "$SERVER_NAME")"
HUB_TOKEN="$($SUDO grep '^HUB_TOKEN=' "$ENV_FILE" | cut -d= -f2-)"
AGENT_TOKEN="$($SUDO grep '^AGENT_TOKEN=' "$ENV_FILE" | cut -d= -f2-)"
HUB_PORT="$($SUDO grep '^HUB_PORT=' "$ENV_FILE" | cut -d= -f2- || echo "$HUB_PORT")"

echo "==> [5/6] Registering and starting systemd service (${SERVICE_NAME}.service)..."
$SUDO tee "/etc/systemd/system/${SERVICE_NAME}.service" >/dev/null << EOF
[Unit]
Description=${HUB_NAME} Hub (MCP + WebSocket)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${INSTALL_DIR}/.venv/bin/python ${INSTALL_DIR}/hub.py
Restart=always
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF

$SUDO systemctl daemon-reload
$SUDO systemctl enable --now "${SERVICE_NAME}.service"
$SUDO systemctl restart "${SERVICE_NAME}.service"

if command -v ufw >/dev/null 2>&1 && $SUDO ufw status 2>/dev/null | grep -q "Status: active"; then
  echo "    Opening TCP port ${HUB_PORT} in UFW..."
  $SUDO ufw allow "${HUB_PORT}/tcp" >/dev/null
fi

echo "==> [6/6] Verifying /mcp/ Streamable HTTP endpoint..."
MCP_OK=0
for _ in $(seq 1 15); do
  if curl -sS -m 2 -X POST "http://127.0.0.1:${HUB_PORT}/mcp/" \
      -H "Authorization: Bearer ${HUB_TOKEN}" \
      -H "Content-Type: application/json" \
      -H "Accept: application/json, text/event-stream" \
      -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"installer-check","version":"1.0"}}}' \
      | grep -q '"serverInfo"'; then
    MCP_OK=1
    break
  fi
  sleep 1
done

if [[ $MCP_OK -eq 1 ]]; then
  echo "    OK: http://127.0.0.1:${HUB_PORT}/mcp/ (${HUB_NAME}) initialized cleanly!"
else
  echo "    WARNING: /mcp/ check did not succeed yet. Inspect logs with:"
  echo "      sudo journalctl -u ${SERVICE_NAME}.service -n 30 --no-pager"
fi

CLAUDE_CFG="${RUN_HOME}/.config/Claude/claude_desktop_config.json"
if [[ "$CONFIGURE_CLAUDE" == "yes" || ( "$CONFIGURE_CLAUDE" == "auto" && -d "${RUN_HOME}/.config/Claude" ) ]]; then
  NPX_PATH="$(command -v npx || true)"
  if [[ -n "$NPX_PATH" ]]; then
    echo "==> Updating Claude Desktop config (${CLAUDE_CFG})..."
    python3 - << EOF
import json
from pathlib import Path
p = Path("${CLAUDE_CFG}")
p.parent.mkdir(parents=True, exist_ok=True)
data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
data.setdefault("mcpServers", {})["${MCP_KEY}"] = {
    "command": "${NPX_PATH}",
    "args": [
        "-y", "mcp-remote",
        "http://127.0.0.1:${HUB_PORT}/mcp/",
        "--allow-http",
        "--header", "Authorization:Bearer ${HUB_TOKEN}"
    ]
}
p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
EOF
    $SUDO chown "${RUN_USER}:${RUN_GROUP}" "$CLAUDE_CFG"
    echo "    Added '${MCP_KEY}' to Claude Desktop. Restart Claude Desktop to apply."
  else
    echo "    Note: npx not found; install Node.js (sudo apt install -y nodejs npm) to connect Claude Desktop."
  fi
fi

LAN_IP="$(hostname -I | awk '{print $1}')"
cat << EOF

============================================================
${HUB_NAME} Hub installed!
============================================================
Server    : ${HUB_NAME} (MCP key: ${MCP_KEY})
Dashboard : http://${LAN_IP}:${HUB_PORT}/
MCP URL   : http://127.0.0.1:${HUB_PORT}/mcp/
Env file  : ${ENV_FILE}
Service   : sudo systemctl status ${SERVICE_NAME}.service

To install an Agent on SL1680 or another Linux target, run:
  curl -fsSL https://raw.githubusercontent.com/ahnsj27/mcp/main/lan-desktop-commander/scripts/install-agent.sh | bash -s -- \\
    --hub-url ws://${LAN_IP}:${HUB_PORT}/agent \\
    --token '<AGENT_TOKEN from ${ENV_FILE}>' \\
    --device-id sl1680-target \\
    --device-name "Synaptics SL1680"
============================================================
EOF
