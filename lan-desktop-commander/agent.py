import asyncio
import json
import os
import platform
import re
import shutil
import stat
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
ALLOW_GPIO_WRITE = os.environ.get("AGENT_ENABLE_GPIO_WRITE", "false").lower() == "true"
MAX_BYTES = 1_000_000
WORKSPACE.mkdir(parents=True, exist_ok=True)

UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}$")
PRIORITY_RE = re.compile(
    r"^([0-7]|emerg|alert|crit|err|warning|notice|info|debug)$"
)
VIDEO_DEV_RE = re.compile(r"^/dev/video[0-9]{1,3}$")
GPIO_CHIP_RE = re.compile(r"^(gpiochip)?[0-9]{1,3}$")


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


def node_access_info(path: Path) -> dict:
    info = {
        "path": str(path),
        "readable": os.access(path, os.R_OK),
        "writable": os.access(path, os.W_OK),
    }
    try:
        st = path.stat()
        info["mode"] = stat.filemode(st.st_mode)
    except OSError:
        pass
    return info


def read_meminfo() -> dict:
    mem: dict[str, int | float] = {}
    meminfo_path = Path("/proc/meminfo")
    if not meminfo_path.exists():
        return mem
    for line in meminfo_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].endswith(":"):
            key = parts[0][:-1]
            if key in {
                "MemTotal",
                "MemFree",
                "MemAvailable",
                "Buffers",
                "Cached",
                "SwapTotal",
                "SwapFree",
            }:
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


def collect_sl1680_npu_status() -> dict:
    dev_nodes = [node_access_info(p) for p in sorted(Path("/dev").glob("synap*"))]
    cli_tools = {
        name: shutil.which(name)
        for name in ("synap_cli", "synap_cli_ic", "synap_cli_od", "synap_cli_ip")
    }
    models = []
    for base in (Path("/usr/share/synap/models"), Path("/opt/synap/models"), WORKSPACE):
        if base.exists():
            for m in sorted(base.rglob("*.synap")):
                models.append(str(m))
                if len(models) >= 50:
                    break
    devfreq = []
    devfreq_root = Path("/sys/class/devfreq")
    if devfreq_root.exists():
        for entry in sorted(devfreq_root.iterdir()):
            cur = entry / "cur_freq"
            if cur.exists():
                try:
                    devfreq.append(
                        {
                            "device": entry.name,
                            "cur_freq_hz": int(cur.read_text(encoding="utf-8").strip()),
                        }
                    )
                except Exception:
                    pass
    return {
        "synap_devices": dev_nodes,
        "cli_tools": cli_tools,
        "synap_models": models,
        "devfreq": devfreq,
        "thermals": read_thermals(),
    }


def safe_synap_model_path(value: str) -> Path:
    raw = str(value).strip()
    if not raw:
        raise ValueError("model_path is required")
    p = (WORKSPACE / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    allowed_roots = (
        Path("/usr/share/synap/models").resolve(),
        Path("/opt/synap/models").resolve(),
        WORKSPACE,
    )
    allowed = False
    for root in allowed_roots:
        try:
            p.relative_to(root)
            allowed = True
            break
        except ValueError:
            continue
    if not allowed:
        raise PermissionError(
            "Model path must be inside /usr/share/synap/models, /opt/synap/models, or AGENT_ROOT"
        )
    if p.suffix.lower() != ".synap":
        raise ValueError("Model file must have a .synap extension")
    if not p.is_file():
        raise FileNotFoundError(f"Model file not found: {p}")
    return p


def run_sl1680_npu_benchmark(a: dict) -> dict:
    if not shutil.which("synap_cli"):
        raise RuntimeError("synap_cli is not installed on this target")
    model = safe_synap_model_path(a["model_path"])
    repeat = max(1, min(int(a.get("repeat", 10)), 200))
    random_input = bool(a.get("random_input", True))

    cmd = ["synap_cli", "-m", str(model), "-r", str(repeat)]
    if random_input:
        cmd.append("--random")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0 and random_input and "unrecognized" in (proc.stderr + proc.stdout).lower():
        cmd = ["synap_cli", "-m", str(model), "-r", str(repeat)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)

    return {
        "command": " ".join(cmd),
        "model": str(model),
        "repeat": repeat,
        "return_code": proc.returncode,
        "stdout": proc.stdout[-15000:],
        "stderr": proc.stderr[-4000:],
    }


def run_sl1680_npu_infer(a: dict) -> dict:
    task = str(a.get("task", "classify")).strip().lower()
    binary_map = {
        "classify": "synap_cli_ic",
        "detect": "synap_cli_od",
        "raw": "synap_cli",
    }
    if task not in binary_map:
        raise ValueError("task must be 'classify', 'detect', or 'raw'")
    binary = binary_map[task]
    if not shutil.which(binary):
        raise RuntimeError(f"{binary} is not installed on this target")

    model = safe_synap_model_path(a["model_path"])
    inp = safe_path(a["input_path"])
    if not inp.is_file():
        raise FileNotFoundError(f"Input file not found in workspace: {inp}")

    cmd = [binary, "-m", str(model), str(inp)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    return {
        "task": task,
        "binary": binary,
        "model": str(model),
        "input": str(inp.relative_to(WORKSPACE)),
        "return_code": proc.returncode,
        "stdout": proc.stdout[-15000:],
        "stderr": proc.stderr[-4000:],
    }


def collect_sl1680_camera_list() -> dict:
    video_devices = []
    v4l_root = Path("/sys/class/video4linux")
    if v4l_root.exists():
        for entry in sorted(v4l_root.glob("video*")):
            name_file = entry / "name"
            dev_path = Path("/dev") / entry.name
            item = node_access_info(dev_path) if dev_path.exists() else {"path": str(dev_path)}
            item["name"] = (
                name_file.read_text(encoding="utf-8", errors="replace").strip()
                if name_file.exists()
                else ""
            )
            video_devices.append(item)

    media_nodes = [node_access_info(p) for p in sorted(Path("/dev").glob("media*"))]
    tools = {
        name: shutil.which(name)
        for name in ("v4l2-ctl", "media-ctl", "ffmpeg", "gst-launch-1.0")
    }
    v4l2_summary = ""
    if tools["v4l2-ctl"]:
        proc = subprocess.run(
            ["v4l2-ctl", "--list-devices"], capture_output=True, text=True, timeout=10
        )
        v4l2_summary = (proc.stdout or proc.stderr)[-8000:]
    return {
        "video_devices": video_devices,
        "media_devices": media_nodes,
        "tools": tools,
        "v4l2_list_devices": v4l2_summary,
    }


def run_sl1680_camera_capture(a: dict) -> dict:
    device = str(a.get("device", "/dev/video0")).strip()
    if not VIDEO_DEV_RE.match(device):
        raise ValueError("Invalid video device path; expected /dev/video<N>")
    if not Path(device).exists():
        raise FileNotFoundError(f"Video device not found: {device}")

    width = max(64, min(int(a.get("width", 640)), 3840))
    height = max(64, min(int(a.get("height", 480)), 2160))
    out_path = safe_path(a.get("output_path", "captures/frame.jpg"))
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if shutil.which("ffmpeg"):
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "video4linux2",
            "-video_size",
            f"{width}x{height}",
            "-i",
            device,
            "-frames:v",
            "1",
            str(out_path),
        ]
        backend = "ffmpeg"
    elif shutil.which("gst-launch-1.0"):
        cmd = [
            "gst-launch-1.0",
            "-q",
            "v4l2src",
            f"device={device}",
            "num-buffers=1",
            "!",
            f"video/x-raw,width={width},height={height}",
            "!",
            "jpegenc",
            "!",
            "filesink",
            f"location={out_path}",
        ]
        backend = "gst-launch-1.0"
    elif shutil.which("v4l2-ctl"):
        cmd = [
            "v4l2-ctl",
            f"--device={device}",
            f"--set-fmt-video=width={width},height={height},pixelformat=MJPG",
            "--stream-mmap",
            "--stream-count=1",
            f"--stream-to={out_path}",
        ]
        backend = "v4l2-ctl"
    else:
        raise RuntimeError("No capture tool found (need ffmpeg, gst-launch-1.0, or v4l2-ctl)")

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError(
            f"Capture failed via {backend} (rc={proc.returncode}): {proc.stderr[-1000:]}"
        )
    return {
        "backend": backend,
        "device": device,
        "resolution": f"{width}x{height}",
        "saved_path": str(out_path.relative_to(WORKSPACE)),
        "size_bytes": out_path.stat().st_size,
    }


def normalize_gpio_chip(chip: str) -> str:
    chip = str(chip).strip()
    if not GPIO_CHIP_RE.match(chip):
        raise ValueError("Invalid GPIO chip; expected e.g. 'gpiochip0' or '0'")
    return chip if chip.startswith("gpiochip") else f"gpiochip{chip}"


def is_libgpiod_v2(binary: str) -> bool:
    try:
        proc = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=5)
        out = (proc.stdout + proc.stderr).lower()
        return "v2." in out or " 2." in out
    except Exception:
        return False


def collect_sl1680_gpio_info(a: dict) -> dict:
    chips = [node_access_info(p) for p in sorted(Path("/dev").glob("gpiochip*"))]
    tools = {
        name: shutil.which(name)
        for name in ("gpiodetect", "gpioinfo", "gpioget", "gpioset")
    }
    detect_out = ""
    if tools["gpiodetect"]:
        proc = subprocess.run(["gpiodetect"], capture_output=True, text=True, timeout=10)
        detect_out = (proc.stdout or proc.stderr)[-8000:]

    chip_arg = str(a.get("chip", "")).strip()
    chip_info = ""
    if chip_arg:
        chip_name = normalize_gpio_chip(chip_arg)
        if not tools["gpioinfo"]:
            raise RuntimeError("gpioinfo is not installed on this target")
        cmd = (
            ["gpioinfo", "-c", chip_name]
            if is_libgpiod_v2("gpioinfo")
            else ["gpioinfo", chip_name]
        )
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        chip_info = (proc.stdout or proc.stderr)[-15000:]

    return {
        "gpio_write_enabled": ALLOW_GPIO_WRITE,
        "chips": chips,
        "tools": tools,
        "gpiodetect": detect_out,
        "gpioinfo": chip_info or None,
    }


def run_sl1680_gpio_read(a: dict) -> dict:
    if not shutil.which("gpioget"):
        raise RuntimeError("gpioget (libgpiod) is not installed on this target")
    chip_name = normalize_gpio_chip(a["chip"])
    line = int(a["line"])
    if not (0 <= line <= 512):
        raise ValueError("GPIO line must be between 0 and 512")

    v2 = is_libgpiod_v2("gpioget")
    cmd = (
        ["gpioget", "--numeric", "-c", chip_name, str(line)]
        if v2
        else ["gpioget", chip_name, str(line)]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(f"gpioget failed: {proc.stderr.strip()}")
    raw = proc.stdout.strip()
    return {
        "chip": chip_name,
        "line": line,
        "value": int(raw) if raw in {"0", "1"} else raw,
        "libgpiod_v2": v2,
    }


def run_sl1680_gpio_write(a: dict) -> dict:
    if not ALLOW_GPIO_WRITE:
        raise PermissionError(
            "GPIO write is disabled. Set AGENT_ENABLE_GPIO_WRITE=true in agent.env to enable."
        )
    if not shutil.which("gpioset"):
        raise RuntimeError("gpioset (libgpiod) is not installed on this target")
    chip_name = normalize_gpio_chip(a["chip"])
    line = int(a["line"])
    value = int(a["value"])
    if not (0 <= line <= 512):
        raise ValueError("GPIO line must be between 0 and 512")
    if value not in (0, 1):
        raise ValueError("GPIO value must be 0 or 1")

    v2 = is_libgpiod_v2("gpioset")
    cmd = (
        ["gpioset", "-t0", "-c", chip_name, f"{line}={value}"]
        if v2
        else ["gpioset", chip_name, f"{line}={value}"]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(f"gpioset failed: {proc.stderr.strip()}")
    return {
        "chip": chip_name,
        "line": line,
        "value": value,
        "libgpiod_v2": v2,
        "ok": True,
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
            "gpio_write_enabled": ALLOW_GPIO_WRITE,
        }
    if op == "board_metrics":
        return collect_board_metrics()
    if op == "board_logs":
        return collect_board_logs(a)
    if op == "board_services":
        return collect_board_services(a)
    if op == "sl1680_npu_status":
        return collect_sl1680_npu_status()
    if op == "sl1680_npu_benchmark":
        return run_sl1680_npu_benchmark(a)
    if op == "sl1680_npu_infer":
        return run_sl1680_npu_infer(a)
    if op == "sl1680_camera_list":
        return collect_sl1680_camera_list()
    if op == "sl1680_camera_capture":
        return run_sl1680_camera_capture(a)
    if op == "sl1680_gpio_info":
        return collect_sl1680_gpio_info(a)
    if op == "sl1680_gpio_read":
        return run_sl1680_gpio_read(a)
    if op == "sl1680_gpio_write":
        return run_sl1680_gpio_write(a)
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
