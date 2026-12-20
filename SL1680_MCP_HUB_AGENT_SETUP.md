# SL1680 Remote Desktop Commander (MCP Hub & Agent) 구축 정리

Ubuntu PC(`billylinux`)에 **Remote Desktop Commander Hub**를 구축하고, Synaptics Astra **SL1680** 보드에 경량 **Device Agent**를 배포한 뒤, Linux용 **Claude Desktop**에서 MCP(Model Context Protocol)로 연동·검증한 과정을 정리한 문서입니다.

> **보안 안내**: 이 문서에서는 실제 환경 변수 파일(`/etc/remote-desktop-commander/hub.env`, `agent.env`)에 저장된 토큰을 `<HUB_TOKEN>`, `<AGENT_TOKEN>`으로 마스킹했습니다. 실제 시크릿은 Git 저장소에 커밋하지 마세요.

## 1. 시스템 아키텍처

```
[Claude Desktop (billylinux)]
        │  STDIO (npx -y mcp-remote --allow-http)
        ▼
[Ubuntu Hub: rdc-hub.service]  (192.168.123.122:8765)
   ├─ Streamable HTTP MCP : http://127.0.0.1:8765/mcp/  (Bearer HUB_TOKEN)
   ├─ Web Dashboard / API : http://192.168.123.122:8765/
   └─ Agent WebSocket     : ws://192.168.123.122:8765/agent (Bearer AGENT_TOKEN)
        ▲
        │  Outbound WebSocket + Heartbeat (15s)
[SL1680 Target: rdc-agent.service] (192.168.123.130, user: debian)
   └─ 경량 Python Agent (표준 라이브러리 + websockets)

```

### 환경 요약

| 구성 요소 | 호스트 / IP | 실행 계정 | 설치 경로 | systemd 서비스 | 
| ----- | ----- | ----- | ----- | ----- | 
| **MCP Hub** | `billylinux` (`192.168.123.122`) | `billy` | `/opt/remote-desktop-commander` | `rdc-hub.service` | 
| **SL1680 Agent** | `sl1680` (`192.168.123.130`) | `debian` | `/opt/remote-desktop-commander` | `rdc-agent.service` | 
| **MCP Client** | `billylinux` (Claude Desktop) | `billy` | `~/.config/Claude/claude_desktop_config.json` | — | 

## 2. 초기 스타터 대비 주요 개선 및 SL1680 확장 사항

1. **FastAPI `lifespan` 연동 (`hub.py`)**: 마운트된 `/mcp` 하위 앱에서 `mcp.session_manager.run()`이 정상 시작되도록 부모 FastAPI 앱의 `lifespan`으로 감쌌습니다.

2. **Streamable HTTP 경로 단일화 (`hub.py`)**: `FastMCP("Remote Desktop Commander", streamable_http_path="/")`로 설정해 `/mcp/` 단일 경로로 응답(`HTTP 200 OK`)하도록 수정하고, `307 Temporary Redirect`로 인한 인증 헤더 유실을 방지했습니다.

3. **재연결 레이스 컨디션 방지 (`hub.py`)**: 에이전트가 동일 `device_id`로 빠르게 재접속할 때 이전 소켓의 정리 코드가 새 연결을 오프라인으로 덮어쓰지 않도록 큐 객체 동일성을 검증합니다.

4. **인증 헤더 전환 및 동시 명령 처리 (`agent.py`)**: `AGENT_TOKEN`을 URL 쿼리 대신 `Authorization: Bearer` 헤더로 전송하고, 명령 실행을 `asyncio.create_task`로 분리해 하트비트 및 병렬 요청 블로킹을 해소했습니다.

5. **SL1680용 경량 의존성 분리 (`requirements-agent.txt`)**: 타깃 보드에는 `websockets>=14,<17`만 설치하면 동작하도록 분리했습니다.

6. **읽기 전용 보드 진단 MCP 툴 추가**: `AGENT_ENABLE_SHELL=false` 상태에서도 안전하게 보드 상태를 점검할 수 있는 3종의 MCP 툴을 추가했습니다.

### 제공 MCP 툴 목록

| 분류 | 툴 이름 | 설명 | 
| ----- | ----- | ----- | 
| **장비·진단 (읽기 전용)** | `list_devices` | Hub에 등록된 장비 목록 및 온라인 상태 조회 | 
|  | `device_system_info` | OS, 아키텍처, Python 버전, 워크스페이스 경로 조회 | 
|  | `device_metrics` | CPU 로드, 업타임, `/proc/meminfo`, 디스크, `/sys/class/thermal` 온도, IPv4 조회 | 
|  | `device_logs` | `journalctl`(유닛/우선순위 필터) 또는 `dmesg` 최근 로그 조회 | 
|  | `device_services` | `systemctl` 서비스 목록 조회(`all` / `running` / `failed`) | 
| **워크스페이스** | `list_directory`, `read_file`, `write_file`, `search_files` | `AGENT_ROOT` 내부로 제한된 파일 탐색·읽기·쓰기·검색 | 
| **쉘 실행 (옵션)** | `run_command` | 타깃에서 `AGENT_ENABLE_SHELL=true`일 때만 허용 | 

## 3. Ubuntu Hub (`rdc-hub.service`) 구축 및 검증

### 3.1 설치 및 서비스 등록

```
# 패키지 배치
sudo mkdir -p /opt/remote-desktop-commander /etc/remote-desktop-commander
sudo cp -r ~/remote_desktop_commander/* /opt/remote-desktop-commander/
sudo chown -R billy:billy /opt/remote-desktop-commander

# 가상환경 및 의존성 설치 (mcp>=1.9,<2)
cd /opt/remote-desktop-commander
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

# 환경 변수 설정 (/etc/remote-desktop-commander/hub.env, chmod 600)
# HUB_TOKEN=<HUB_TOKEN>
# AGENT_TOKEN=<AGENT_TOKEN>
# HUB_HOST=0.0.0.0
# HUB_PORT=8765
# COMMAND_TIMEOUT=45

# FastMCP 내부 경로 "/" 지정
sudo sed -i 's/FastMCP("Remote Desktop Commander")/FastMCP("Remote Desktop Commander", streamable_http_path="\/")/' /opt/remote-desktop-commander/hub.py

# systemd 등록 및 시작
sudo cp /opt/remote-desktop-commander/deploy/rdc-hub.service /etc/systemd/system/rdc-hub.service
sudo sed -i 's/^User=.*/User=billy/; s/^Group=.*/Group=billy/' /etc/systemd/system/rdc-hub.service
sudo systemctl daemon-reload
sudo systemctl enable --now rdc-hub.service

```

### 3.2 `/mcp/` 스모크 테스트 결과

```
HUB_TOKEN=$(sudo grep '^HUB_TOKEN=' /etc/remote-desktop-commander/hub.env | cut -d= -f2-)
curl -i -X POST http://127.0.0.1:8765/mcp/ \
  -H "Authorization: Bearer $HUB_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"curl-test","version":"0.1"}}}'

```

* 기동 로그 확인: `StreamableHTTP session manager started`, `Uvicorn running on http://0.0.0.0:8765`

* 응답 확인: `HTTP/1.1 200 OK`, `mcp-session-id` 발급 및 `Remote Desktop Commander` JSON-RPC 초기화 성공

## 4. Claude Desktop (Linux) MCP 연동

Ubuntu(`billylinux`)에 설치된 Claude Desktop 설정 파일(`~/.config/Claude/claude_desktop_config.json`)에 `mcp-remote` 브리지를 등록했습니다. GUI 환경의 `PATH` 누락을 방지하기 위해 `npx` 절대 경로(`/usr/local/bin/npx`)를 사용하고, 로컬 HTTP 연결을 위해 `--allow-http`를 지정했습니다.

```
{
  "mcpServers": {
    "remote-desktop-commander": {
      "command": "/usr/local/bin/npx",
      "args": [
        "-y",
        "mcp-remote",
        "http://127.0.0.1:8765/mcp/",
        "--allow-http",
        "--header",
        "Authorization:Bearer <HUB_TOKEN>"
      ]
    }
  }
}

```

* 로그 검증 (`mcp-server-remote-desktop-commander.log`):

  * `Connected to remote server using StreamableHTTPClientTransport`

  * `Proxy established successfully between local STDIO and remote StreamableHTTPClientTransport`

  * `initialize`, `notifications/initialized`, `tools/list`, `prompts/list`, `resources/list` 모두 정상 응답 확인

## 5. SL1680 타깃 (`rdc-agent.service`) 배포

### 5.1 Ubuntu에서 파일 전송

```
AGENT_TOKEN=$(sudo grep '^AGENT_TOKEN=' /etc/remote-desktop-commander/hub.env | cut -d= -f2-)

cat << EOF > /tmp/agent.env
HUB_URL=ws://192.168.123.122:8765/agent
AGENT_TOKEN=$AGENT_TOKEN
DEVICE_ID=sl1680-target
DEVICE_NAME=Synaptics SL1680
AGENT_ROOT=/opt/remote-desktop-commander/workspace
AGENT_ENABLE_SHELL=false
EOF

scp /opt/remote-desktop-commander/agent.py \
    /opt/remote-desktop-commander/requirements-agent.txt \
    /opt/remote-desktop-commander/deploy/rdc-agent.service \
    /tmp/agent.env \
    root@192.168.123.130:~/

rm -f /tmp/agent.env

```

### 5.2 SL1680에서 서비스 등록 (`debian` 계정)

```
sudo mkdir -p /opt/remote-desktop-commander/workspace /etc/remote-desktop-commander
sudo mv ~/agent.py ~/requirements-agent.txt /opt/remote-desktop-commander/
sudo mv ~/agent.env /etc/remote-desktop-commander/agent.env
sudo chmod 600 /etc/remote-desktop-commander/agent.env
sudo chown -R debian:debian /opt/remote-desktop-commander

python3 -m venv /opt/remote-desktop-commander/.venv
/opt/remote-desktop-commander/.venv/bin/pip install -r /opt/remote-desktop-commander/requirements-agent.txt

sudo mv ~/rdc-agent.service /etc/systemd/system/rdc-agent.service
sudo sed -i 's/^User=.*/User=debian/; s/^Group=.*/Group=debian/' /etc/systemd/system/rdc-agent.service
sudo usermod -aG systemd-journal debian
sudo systemctl daemon-reload
sudo systemctl enable --now rdc-agent.service

```

* 상태 검증: `sudo systemctl is-active rdc-agent.service` → `active` 확인

## 6. 트러블슈팅 요약

| 증상 | 원인 | 해결 방법 | 
| ----- | ----- | ----- | 
| `POST /mcp` 호출 시 `307 Temporary Redirect` | `app.mount("/mcp", ...)`와 `FastMCP` 기본 경로 `/mcp` 중첩 | `FastMCP(..., streamable_http_path="/")` 설정 후 클라이언트 URL을 `/mcp/`로 통일 | 
| Claude Desktop MCP 로그 미생성 | `<HUB_TOKEN>` 미치환 및 트레이 잔류로 미재시작 | 실제 토큰과 `which npx` 절대 경로 반영 후 `pkill -f -i claude`로 완전 재시작 | 
| `scp` 스크립트 `잘못된 대체` 오류 | `${...}` 내부에 변수명 대신 IP/계정 문자열 직접 입력 | 리터럴 IP(`192.168.123.122`, `192.168.123.130`)로 스크립트 실행 | 
