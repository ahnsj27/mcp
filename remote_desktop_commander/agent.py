import asyncio
import json
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

import websockets

HUB_URL = os.environ.get("HUB_URL", "ws://127.0.0.1:8765/agent")
AGENT_TOKEN = os.environ.get("AGENT_TOKEN", "")
DEVICE_ID = os.environ.get("DEVICE_ID", platform.node())
DEVICE_NAME = os.environ.get("DEVICE_NAME", DEVICE_ID)
WORKSPACE = Path(
    os.environ.get("AGENT_ROOT", str(Path.home() / "remote-workspace"))
).expanduser().resolve()
ALLOW_SHELL = os.environ.get("AGENT_ENABLE_SHELL", "false").lower() == "true"
MAX_BYTES = 1_000_000
WORKSPACE.mkdir(parents=True, exist_ok=True)

UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}$")
PRIORITY_RE = re.compile(
    r"^([0-7]|emerg|alert|crit|err|warning|notice|info|debug)$"
)


def safe_path(value: str) -> Path:
    p = (
        (WORKSPACE / value).resolve()
        if not Path(value).is_absolute()
        else Path(value).resolve()
    )
    try:
        p.relative_to(WORKSPACE)
    except ValueError:
        raise PermissionError("Path is outside the configured agent workspace")
    return p


def read_meminfo() -> dict:
    mem: dict[str, int] = {}
    meminfo_path = Path("/proc/meminfo")
    if not meminfo_path.exists():
        return mem
    for line in meminfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            key = parts[0][:-1]
            if key in {"MemTotal", "MemFree", "MemAvailable", "Buffers", "Cached", "SwapTotal", "SwapFree"}:
                try:
                    mem[f"{key}_mb"] = round(int(parts[1]) / 1024, 1)
                except ValueError:
                    pass
    if "MemTotal_mb" in mem and "MemAvailable_mb" in mem and mem["MemTotal_mb"] > 0:
        used = round(mem["MemTotal_mb"] - mem["MemAvailable_mb"], 1)
        mem["MemUsed_mb"] = used
        mem["MemUsed_pct"] = round(used / mem["MemTotal_mb"] * 100, 1)
    return mem


def read_thermals() -> list[dict]:
    zones = []
    thermal_root = Path("/sys/class/thermal")
    if not thermal_root.exists():
        return zones
    for zone in sorted(thermal_root.glob("thermal_zone*")):
        temp_file = zone / "temp"
        type_file = zone / "type"
        if not temp_file.exists():
            continue
        try:
            raw = int(temp_file.read_text(encoding="utf-8").strip())
            temp_c = round(raw / 1000.0, 1) if abs(raw) > 200 else float(raw)
            zone_type = (
                type_file.read_text(encoding="utf-8", errors="replace").strip()
                if type_file.exists()
                else zone.name
            )
            zones.append({"zone": zone.name, "type": zone_type, "temp_c": temp_c})
        except Exception:
            continue
    return zones


def read_ip_addresses() -> list[str]:
    if not shutil.which("ip"):
        return []
    try:
        proc = subprocess.run(
            ["ip", "-o", "-4", "addr", "show", "up"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        addrs = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                addrs.append(f"{parts[1]}: {parts[3]}")
        return addrs
    except Exception:
        return []


def collect_board_metrics() -> dict:
    load = list(os.getloadavg()) if hasattr(os, "getloadavg") else []
    uptime_sec = None
    uptime_path = Path("/proc/uptime")
    if uptime_path.exists():
        try:
            uptime_sec = round(float(uptime_path.read_text().split()[0]), 1)
        except Exception:
            pass

    def disk_info(target: Path) -> dict:
        usage = shutil.disk_usage(target)
        return {
            "path": str(target),
            "total_gb": round(usage.total / (1024**3), 2),
            "used_gb": round(usage.used / (1024**3), 2),
            "free_gb": round(usage.free / (1024**3), 2),
            "used_pct": round(usage.used / usage.total * 100, 1) if usage.total else 0.0,
        }

    return {
        "device_id": DEVICE_ID,
        "name": DEVICE_NAME,
        "machine": platform.machine(),
        "kernel": platform.release(),
        "cpu_count": os.cpu_count(),
        "load_avg_1m_5m_15m": [round(x, 2) for x in load],
        "uptime_seconds": uptime_sec,
        "memory": read_meminfo(),
        "disks": [disk_info(Path("/")), disk_info(WORKSPACE)],
        "thermals": read_thermals(),
        "ipv4": read_ip_addresses(),
    }


def collect_board_logs(a: dict) -> dict:
    source = str(a.get("source", "journal")).lower()
    lines = max(1, min(int(a.get("lines", 100)), 500))
    unit = str(a.get("unit", "")).strip()
    priority = str(a.get("priority", "")).strip().lower()

    if source == "journal":
        if not shutil.which("journalctl"):
            raise RuntimeError("journalctl is not available on this target")
        cmd = ["journalctl", "--no-pager", "-n", str(lines)]
        if unit:
            if not UNIT_RE.match(unit):
                raise ValueError("Invalid systemd unit name")
            cmd.extend(["-u", unit])
        if priority:
            if not PRIORITY_RE.match(priority):
                raise ValueError("Invalid journal priority")
            cmd.extend(["-p", priority])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        return {
            "source": "journal",
            "unit": unit or None,
            "priority": priority or None,
            "return_code": proc.returncode,
            "logs": proc.stdout[-30000:],
            "stderr": proc.stderr[-4000:],
        }

    if source == "dmesg":
        if not shutil.which("dmesg"):
            raise RuntimeError("dmesg is not available on this target")
        proc = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            proc = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=15)
        tail_lines = proc.stdout.splitlines()[-lines:]
        return {
            "source": "dmesg",
            "return_code": proc.returncode,
            "logs": "\n".join(tail_lines)[-30000:],
            "stderr": proc.stderr[-4000:],
        }

    raise ValueError("Unsupported log source; use 'journal' or 'dmesg'")


def collect_board_services(a: dict) -> dict:
    if not shutil.which("systemctl"):
        raise RuntimeError("systemctl is not available on this target")
    state = str(a.get("state", "all")).lower()
    filter_text = str(a.get("filter_text", "")).strip().casefold()
    cmd = ["systemctl", "list-units", "--type=service", "--no-pager", "--no-legend"]
    if state in {"running", "failed"}:
        cmd.append(f"--state={state}")
    elif state != "all":
        raise ValueError("state must be 'all', 'running', or 'failed'")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    services = []
    for raw in proc.stdout.splitlines():
        line = raw.lstrip("●* ").strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        item = {
            "unit": parts[0],
            "load": parts[1],
            "active": parts[2],
            "sub": parts[3],
            "description": parts[4] if len(parts) > 4 else "",
        }
        if not filter_text or filter_text in line.casefold():
            services.append(item)
    return {
        "state": state,
        "count": len(services),
        "services": services[:200],
        "stderr": proc.stderr[-2000:],
    }


def execute(op: str, a: dict):
    if op == "system_info":
        return {
            "device_id": DEVICE_ID,
            "name": DEVICE_NAME,
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "workspace": str(WORKSPACE),
            "shell_enabled": ALLOW_SHELL,
        }
    if op == "board_metrics":
        return collect_board_metrics()
    if op == "board_logs":
        return collect_board_logs(a)
    if op == "board_services":
        return collect_board_services(a)
    if op == "list_directory":
        p = safe_path(a.get("path", "."))
        if not p.is_dir():
            raise NotADirectoryError(str(p))
        return [
            {
                "name": x.name,
                "path": str(x.relative_to(WORKSPACE)),
                "type": "directory" if x.is_dir() else "file",
                "size": x.stat().st_size if x.is_file() else None,
            }
            for x in sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        ]
    if op == "read_file":
        p = safe_path(a["path"])
        limit = max(1, min(int(a.get("max_bytes", 50000)), MAX_BYTES))
        return p.read_bytes()[:limit].decode("utf-8", errors="replace")
    if op == "write_file":
        p = safe_path(a["path"])
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(a["content"], encoding="utf-8")
        return f"Wrote {len(a['content'])} characters to {p.relative_to(WORKSPACE)}"
    if op == "search_files":
        root = safe_path(a.get("path", "."))
        query = a["query"].casefold()
        limit = max(1, min(int(a.get("max_results", 100)), 500))
        found = []
        for current, dirs, names in os.walk(root):
            dirs[:] = [
                d for d in dirs if d not in {".git", "node_modules", "__pycache__"}
            ]
            for name in dirs + names:
                if query in name.casefold():
                    found.append(str((Path(current) / name).relative_to(WORKSPACE)))
                    if len(found) >= limit:
                        return found
        return found
    if op == "run_command":
        if not ALLOW_SHELL:
            raise PermissionError(
                "Shell is disabled. Set AGENT_ENABLE_SHELL=true to enable."
            )
        cwd = safe_path(a.get("cwd", "."))
        if not cwd.is_dir():
            raise NotADirectoryError(str(cwd))
        timeout = max(1, min(int(a.get("timeout_seconds", 30)), 120))
        proc = subprocess.run(
            a["command"],
            cwd=cwd,
            shell=True,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
        return {
            "return_code": proc.returncode,
            "stdout": proc.stdout[-20000:],
            "stderr": proc.stderr[-20000:],
        }
    raise ValueError(f"Unsupported operation: {op}")


async def main():
    if len(AGENT_TOKEN) < 24:
        raise RuntimeError("Set AGENT_TOKEN to a secret of at least 24 characters")
    headers = {"Authorization": f"Bearer {AGENT_TOKEN}"}
    while True:
        try:
            async with websockets.connect(
                HUB_URL, additional_headers=headers, ping_interval=20
            ) as ws:
                send_lock = asyncio.Lock()

                async def ws_send(payload: dict):
                    async with send_lock:
                        await ws.send(json.dumps(payload, ensure_ascii=False))

                await ws_send(
                    {
                        "type": "hello",
                        "device_id": DEVICE_ID,
                        "name": DEVICE_NAME,
                        "platform": platform.platform(),
                    }
                )

                async def heartbeat():
                    while True:
                        await asyncio.sleep(15)
                        await ws_send({"type": "heartbeat"})

                async def handle_command(msg: dict):
                    try:
                        result = await asyncio.to_thread(
                            execute, msg["operation"], msg.get("args", {})
                        )
                        response = {
                            "type": "result",
                            "id": msg["id"],
                            "ok": True,
                            "result": result,
                        }
                    except Exception as exc:
                        response = {
                            "type": "result",
                            "id": msg["id"],
                            "ok": False,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    await ws_send(response)

                hb = asyncio.create_task(heartbeat())
                tasks: set[asyncio.Task] = set()
                try:
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("type") != "command":
                            continue
                        task = asyncio.create_task(handle_command(msg))
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                finally:
                    hb.cancel()
                    for task in list(tasks):
                        task.cancel()
        except Exception as exc:
            print(f"Hub connection failed: {exc}; retrying in 5 seconds", flush=True)
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
