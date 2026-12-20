import asyncio
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.fastmcp import FastMCP

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

HUB_NAME = os.environ.get("HUB_NAME", "LAN Desktop Commander")
HUB_TOKEN = os.environ.get("HUB_TOKEN", "")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
HOST = os.environ.get("HUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("HUB_PORT", "8765"))
COMMAND_TIMEOUT = int(os.environ.get("COMMAND_TIMEOUT", "45"))

if len(HUB_TOKEN) < 24 or len(AGENT_TOKEN) < 24:
    raise RuntimeError(
        "Set HUB_TOKEN and AGENT_TOKEN to separate secrets of at least 24 characters."
    )

mcp = FastMCP(HUB_NAME, streamable_http_path="/")
mcp_http_app = mcp.streamable_http_app()

devices: dict[str, dict[str, Any]] = {}
pending: dict[str, asyncio.Future] = {}
lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(title=f"{HUB_NAME} Hub", lifespan=lifespan)


def valid_token(value: str | None, expected: str) -> bool:
    return bool(value) and secrets.compare_digest(value, expected)


def extract_bearer(authorization: str | None) -> str | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None
    return authorization[7:]


async def require_hub(authorization: str | None):
    if not valid_token(extract_bearer(authorization), HUB_TOKEN):
        raise HTTPException(status_code=401, detail="Unauthorized")


async def send_to_device(device_id: str, operation: str, args: dict):
    async with lock:
        device = devices.get(device_id)
        if not device or not device.get("online") or not device.get("queue"):
            raise ValueError(f"Device '{device_id}' is offline")
        queue = device["queue"]
        request_id = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        pending[request_id] = future
    try:
        await queue.put(
            {"type": "command", "id": request_id, "operation": operation, "args": args}
        )
        return await asyncio.wait_for(future, timeout=COMMAND_TIMEOUT)
    finally:
        pending.pop(request_id, None)


@app.websocket("/agent")
async def agent_socket(ws: WebSocket):
    header_token = extract_bearer(ws.headers.get("authorization"))
    query_token = ws.query_params.get("token")
    if not (
        valid_token(header_token, AGENT_TOKEN) or valid_token(query_token, AGENT_TOKEN)
    ):
        await ws.close(code=4401)
        return
    await ws.accept()
    device_id = None
    queue: asyncio.Queue = asyncio.Queue()
    sender_task = None
    try:
        hello = await asyncio.wait_for(ws.receive_json(), timeout=15)
        if hello.get("type") != "hello" or not hello.get("device_id"):
            await ws.close(code=4400)
            return
        device_id = str(hello["device_id"])[:80]
        async with lock:
            devices[device_id] = {
                "device_id": device_id,
                "name": str(hello.get("name") or device_id)[:120],
                "platform": str(hello.get("platform") or "unknown")[:80],
                "online": True,
                "last_seen": time.time(),
                "queue": queue,
            }

        async def sender():
            while True:
                message = await queue.get()
                await ws.send_json(message)

        sender_task = asyncio.create_task(sender())
        while True:
            msg = await ws.receive_json()
            if msg.get("type") == "heartbeat":
                async with lock:
                    if device_id in devices and devices[device_id].get("queue") is queue:
                        devices[device_id]["last_seen"] = time.time()
                        devices[device_id]["online"] = True
            elif msg.get("type") == "result":
                fut = pending.get(msg.get("id"))
                if fut and not fut.done():
                    if msg.get("ok"):
                        fut.set_result(msg.get("result"))
                    else:
                        fut.set_exception(
                            RuntimeError(str(msg.get("error", "Agent error")))
                        )
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    finally:
        if sender_task:
            sender_task.cancel()
        if device_id:
            async with lock:
                if device_id in devices and devices[device_id].get("queue") is queue:
                    devices[device_id]["online"] = False
                    devices[device_id]["last_seen"] = time.time()


@app.get("/")
async def dashboard():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/devices")
async def api_devices(authorization: str | None = Header(default=None)):
    await require_hub(authorization)
    async with lock:
        return [{k: v for k, v in d.items() if k != "queue"} for d in devices.values()]


@app.post("/api/command")
async def api_command(body: dict, authorization: str | None = Header(default=None)):
    await require_hub(authorization)
    try:
        result = await send_to_device(
            body["device_id"], body["operation"], body.get("args", {})
        )
        return {"ok": True, "result": result}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@mcp.tool()
async def list_devices() -> list[dict]:
    """List all device agents currently registered with this Remote Hub."""
    async with lock:
        return [{k: v for k, v in d.items() if k != "queue"} for d in devices.values()]


@mcp.tool()
async def device_system_info(device_id: str) -> dict:
    """Get operating system, architecture, and workspace details for a connected device."""
    return await send_to_device(device_id, "system_info", {})


@mcp.tool()
async def device_metrics(device_id: str) -> dict:
    """Read CPU load, uptime, memory, disk usage, thermal zones, and IP addresses from a target device (safe read-only; works without shell enabled)."""
    return await send_to_device(device_id, "board_metrics", {})


@mcp.tool()
async def device_logs(
    device_id: str,
    source: str = "journal",
    unit: str = "",
    lines: int = 100,
    priority: str = "",
) -> dict:
    """Read recent system or service logs from a target device. source='journal' (journalctl) or 'dmesg'. Optional systemd unit name and priority (0-7 or err/warning/info)."""
    return await send_to_device(
        device_id,
        "board_logs",
        {"source": source, "unit": unit, "lines": lines, "priority": priority},
    )


@mcp.tool()
async def device_services(
    device_id: str, filter_text: str = "", state: str = "all"
) -> dict:
    """List systemd services on a target device. state can be 'all', 'running', or 'failed'. Optional case-insensitive filter_text."""
    return await send_to_device(
        device_id,
        "board_services",
        {"filter_text": filter_text, "state": state},
    )


@mcp.tool()
async def sl1680_npu_status(device_id: str) -> dict:
    """Inspect SL1680 SyNAP NPU device nodes, installed CLI tools, model files, devfreq frequencies, and thermal zones (read-only)."""
    return await send_to_device(device_id, "sl1680_npu_status", {})


@mcp.tool()
async def sl1680_npu_benchmark(
    device_id: str,
    model_path: str,
    repeat: int = 10,
    random_input: bool = True,
) -> dict:
    """Run a safe SyNAP NPU benchmark via synap_cli on a .synap model located under /usr/share/synap/models, /opt/synap/models, or AGENT_ROOT."""
    return await send_to_device(
        device_id,
        "sl1680_npu_benchmark",
        {
            "model_path": model_path,
            "repeat": repeat,
            "random_input": random_input,
        },
    )


@mcp.tool()
async def sl1680_npu_infer(
    device_id: str,
    model_path: str,
    input_path: str,
    task: str = "classify",
) -> dict:
    """Run SyNAP NPU inference on an input file inside AGENT_ROOT (e.g. captures/frame.jpg). task='classify' (synap_cli_ic), 'detect' (synap_cli_od), or 'raw' (synap_cli)."""
    return await send_to_device(
        device_id,
        "sl1680_npu_infer",
        {
            "model_path": model_path,
            "input_path": input_path,
            "task": task,
        },
    )


@mcp.tool()
async def sl1680_camera_list(device_id: str) -> dict:
    """List V4L2 video capture devices (/dev/video*), media nodes, and available capture tools (v4l2-ctl, ffmpeg, gst-launch-1.0) on SL1680 (read-only)."""
    return await send_to_device(device_id, "sl1680_camera_list", {})


@mcp.tool()
async def sl1680_camera_capture(
    device_id: str,
    device: str = "/dev/video0",
    width: int = 640,
    height: int = 480,
    output_path: str = "captures/frame.jpg",
) -> dict:
    """Capture a single JPEG frame from a V4L2 camera device into the agent workspace (output_path is confined to AGENT_ROOT)."""
    return await send_to_device(
        device_id,
        "sl1680_camera_capture",
        {
            "device": device,
            "width": width,
            "height": height,
            "output_path": output_path,
        },
    )


@mcp.tool()
async def sl1680_gpio_info(device_id: str, chip: str = "") -> dict:
    """List GPIO chips (/dev/gpiochip*, gpiodetect) and optionally inspect line mappings for a specific chip (e.g. 'gpiochip0') (read-only)."""
    return await send_to_device(device_id, "sl1680_gpio_info", {"chip": chip})


@mcp.tool()
async def sl1680_gpio_read(device_id: str, chip: str, line: int) -> dict:
    """Read the logic level (0 or 1) of a GPIO line on SL1680 via libgpiod gpioget (read-only)."""
    return await send_to_device(
        device_id, "sl1680_gpio_read", {"chip": chip, "line": line}
    )


@mcp.tool()
async def sl1680_gpio_write(
    device_id: str, chip: str, line: int, value: int
) -> dict:
    """Set a GPIO line to 0 or 1 on SL1680 via libgpiod gpioset. Disabled by default; requires AGENT_ENABLE_GPIO_WRITE=true on the target agent."""
    return await send_to_device(
        device_id,
        "sl1680_gpio_write",
        {"chip": chip, "line": line, "value": value},
    )


@mcp.tool()
async def list_directory(device_id: str, path: str = ".") -> list[dict]:
    """List files and folders inside the agent's configured workspace."""
    return await send_to_device(device_id, "list_directory", {"path": path})


@mcp.tool()
async def read_file(device_id: str, path: str, max_bytes: int = 50000) -> str:
    """Read a UTF-8 text file inside the agent workspace."""
    return await send_to_device(
        device_id, "read_file", {"path": path, "max_bytes": max_bytes}
    )


@mcp.tool()
async def write_file(device_id: str, path: str, content: str) -> str:
    """Create or overwrite a UTF-8 file inside the agent workspace."""
    return await send_to_device(
        device_id, "write_file", {"path": path, "content": content}
    )


@mcp.tool()
async def search_files(
    device_id: str, query: str, path: str = ".", max_results: int = 100
) -> list[str]:
    """Search filenames recursively inside the agent workspace."""
    return await send_to_device(
        device_id,
        "search_files",
        {"query": query, "path": path, "max_results": max_results},
    )


@mcp.tool()
async def run_command(
    device_id: str, command: str, cwd: str = ".", timeout_seconds: int = 30
) -> dict:
    """Run a shell command only if shell execution was explicitly enabled on that device agent."""
    return await send_to_device(
        device_id,
        "run_command",
        {"command": command, "cwd": cwd, "timeout_seconds": timeout_seconds},
    )


class BearerAuth:
    def __init__(self, asgi_app, token: str):
        self.app = asgi_app
        self.token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = dict(scope.get("headers", []))
            supplied = headers.get(b"authorization", b"")
            expected = b"Bearer " + self.token
            if not secrets.compare_digest(supplied, expected):
                body = b'{"error":"unauthorized"}'
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


app.mount("/mcp", BearerAuth(mcp_http_app, HUB_TOKEN))
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT)
