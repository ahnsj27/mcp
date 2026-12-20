# Remote Desktop Commander — Ubuntu Hub + SL1680 Target

Multi-device remote control and board diagnostics starter with:
- **Remote Hub** (`hub.py`): FastAPI + WebSocket + MCP v1 (`mcp>=1.9,<2`) Streamable HTTP at `/mcp`
- **Lightweight Device Agent** (`agent.py`): Runs on Ubuntu PCs and embedded Linux targets (Synaptics Astra SL1680) using only `websockets` + Python stdlib
- **Read-only Board Diagnostics MCP Tools**: Works even when `AGENT_ENABLE_SHELL=false`
- **systemd Service Units**: Ready for unattended startup on Ubuntu Hub and SL1680 Target

## 1. Install

### On Ubuntu Hub
```bash
sudo mkdir -p /opt/remote-desktop-commander
sudo cp -r . /opt/remote-desktop-commander
cd /opt/remote-desktop-commander
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### On SL1680 Target (minimal dependencies)
Copy `agent.py`, `requirements-agent.txt`, and `deploy/rdc-agent.service` to `/opt/remote-desktop-commander`:
```bash
python3 -m venv /opt/remote-desktop-commander/.venv
/opt/remote-desktop-commander/.venv/bin/pip install -r /opt/remote-desktop-commander/requirements-agent.txt
```

## 2. Configure systemd Services

Generate two separate high-entropy secrets:
```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

### Ubuntu Hub (`rdc-hub.service`)
```bash
sudo mkdir -p /etc/remote-desktop-commander
sudo cp deploy/hub.env.example /etc/remote-desktop-commander/hub.env
sudo chmod 600 /etc/remote-desktop-commander/hub.env
# Edit hub.env: set HUB_TOKEN, AGENT_TOKEN, HUB_HOST=0.0.0.0

sudo cp deploy/rdc-hub.service /etc/systemd/system/rdc-hub.service
# Edit User=/Group= in /etc/systemd/system/rdc-hub.service to match your Ubuntu account
sudo systemctl daemon-reload
sudo systemctl enable --now rdc-hub.service
sudo systemctl status rdc-hub.service
```

### SL1680 Target (`rdc-agent.service`)
```bash
sudo mkdir -p /etc/remote-desktop-commander
sudo cp deploy/agent-sl1680.env.example /etc/remote-desktop-commander/agent.env
sudo chmod 600 /etc/remote-desktop-commander/agent.env
# Edit agent.env: set HUB_URL=ws://<UBUNTU_HUB_IP>:8765/agent and AGENT_TOKEN

sudo cp deploy/rdc-agent.service /etc/systemd/system/rdc-agent.service
# Edit User=/Group= in /etc/systemd/system/rdc-agent.service to match your SL1680 user
# Optional: allow journalctl without root:
#   sudo usermod -aG systemd-journal <your-sl1680-user>

sudo systemctl daemon-reload
sudo systemctl enable --now rdc-agent.service
sudo journalctl -u rdc-agent.service -n 50 --no-pager
```

## 3. MCP Tools

Streamable HTTP endpoint: `http://<HUB_IP>:8765/mcp` with `Authorization: Bearer <HUB_TOKEN>`.

### Device & Board Diagnostics (safe read-only; no shell required)
- `list_devices` — Connected agents and online status
- `device_system_info(device_id)` — OS, arch (`aarch64`/`x86_64`), Python version, workspace path
- `device_metrics(device_id)` — CPU load average, uptime, `/proc/meminfo`, root & workspace disk usage, `/sys/class/thermal/thermal_zone*` temperatures, IPv4 addresses
- `device_logs(device_id, source="journal", unit="", lines=100, priority="")` — `journalctl` (filtered by unit/priority) or `dmesg`
- `device_services(device_id, filter_text="", state="all")` — `systemctl` service list (`all` | `running` | `failed`)

### Workspace & Optional Shell
- `list_directory`, `read_file`, `write_file`, `search_files` (confined to `AGENT_ROOT`)
- `run_command` (requires `AGENT_ENABLE_SHELL=true` on the target)

## 4. MCP Client Connection

See `mcp-client-config.example.json` for ready-to-paste configs for:
- **VS Code** (`.vscode/mcp.json`)
- **Cursor** (`.cursor/mcp.json`)
- **Gemini CLI** (`~/.gemini/settings.json`)
- **Claude Desktop** (via `npx -y mcp-remote`)

### Quick `/mcp` Smoke Test (curl)
Verify Streamable HTTP initialization and auth before opening your IDE/client:
```bash
curl -i -X POST http://<HUB_IP>:8765/mcp \
  -H "Authorization: Bearer <HUB_TOKEN>" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl-test","version":"0.1"}}}'
```

## 5. Key Improvements Over Initial Starter
- Added FastAPI `lifespan` wrapping `mcp.session_manager.run()` so mounted `/mcp` Streamable HTTP sessions initialize cleanly.
- Fixed WebSocket reconnect race condition (old socket cleanup no longer marks a newly reconnected agent offline).
- Moved `AGENT_TOKEN` from WebSocket URL query string to `Authorization: Bearer` header (Hub remains backward-compatible with `?token=`).
- Made agent command execution concurrent (`asyncio.create_task` + send lock) so long commands do not block heartbeats or parallel tool calls.
- Fixed relative `static/` paths using `Path(__file__).resolve().parent` for reliable `systemd` execution.
- Added board diagnostics buttons and folder navigation to `static/index.html`.
