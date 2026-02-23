import json
import logging
import os
import platform
import re
import socket
import sqlite3
import subprocess
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import requests

BASE_DIR = Path(__file__).resolve().parent
logger = logging.getLogger("monitor_agent")
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

SQLITE_DB_PATH = Path(
    os.getenv("SQLITE_DB_PATH") or (BASE_DIR / "monitor_logs.db")
)

def _normalize_screen_id(raw_id: str) -> str:
    """Normalize screen_id by removing special chars and replacing spaces with underscores."""
    normalized = re.sub(r"[^\w\s-]", "", raw_id)
    normalized = re.sub(r"[\s_-]+", "_", normalized)
    return normalized.lower().strip("_")

def _resolve_screen_id() -> str:
    env_id = os.getenv("SCREEN_ID", "").strip()
    if env_id:
        normalized = _normalize_screen_id(env_id)
        if normalized != env_id:
            logger.info("Normalized SCREEN_ID from '%s' to '%s'", env_id, normalized)
        return normalized or "screen_unknown"
    for candidate in (BASE_DIR / "screen_id.txt", BASE_DIR / ".screen_id"):
        try:
            if candidate.exists():
                value = candidate.read_text(encoding="utf-8").strip()
                if value:
                    normalized = _normalize_screen_id(value)
                    if normalized != value:
                        logger.info("Normalized screen_id from '%s' to '%s'", value, normalized)
                    return normalized or "screen_unknown"
        except Exception:
            pass
    host = socket.gethostname().strip()
    if host:
        normalized = _normalize_screen_id(host)
        if normalized != host:
            logger.info("Normalized hostname from '%s' to '%s'", host, normalized)
        return normalized or "screen_unknown"
    return "screen_unknown"

BACKEND_URL = os.getenv(
    "BACKEND_URL",
    "http://178.18.245.178:8000/api/heartbeat",
)
SCREEN_ID = _resolve_screen_id()

PROCESS_NAME = os.getenv("PROCESS_NAME", "tele2_06.py")
PROCESS_NAMES = [
    name.strip()
    for name in os.getenv("PROCESS_NAMES", PROCESS_NAME).split(",")
    if name.strip()
]
HEARTBEAT_INTERVAL = int(os.getenv("HEARTBEAT_INTERVAL", 15))
AGENT_RESTART_DELAY = int(os.getenv("AGENT_RESTART_DELAY", 5))

default_system_log = Path("/home/predator/tele2/tele2_system.log")
default_people_log = Path("/home/predator/tele2/tele2_people_stats.log")
if not default_system_log.exists():
    default_system_log = BASE_DIR / "tele2_system.log"
if not default_people_log.exists():
    default_people_log = BASE_DIR / "tele2_people_stats.log"
SYSTEM_LOG = Path(os.getenv("SYSTEM_LOG_PATH", default_system_log))
PEOPLE_LOG = Path(os.getenv("PEOPLE_LOG_PATH", default_people_log))
IS_WINDOWS = os.name == "nt"
SYSTEM_LOG_CLEAN_INTERVAL = int(os.getenv("SYSTEM_LOG_CLEAN_INTERVAL_DAYS", 5)) * 24 * 3600
SYSTEM_LOG_CLEAN_MARKER = BASE_DIR / ".system_log_clean_ts"


def get_external_ip():
    """Fetch a public IPv4 address from a set of external services."""
    services = [
        ("https://api.ipify.org?format=json", "json"),
        ("https://ifconfig.me/ip", "text"),
        ("https://icanhazip.com", "text"),
        ("https://api.my-ip.io/ip", "text"),
    ]

    for service_url, response_type in services:
        try:
            resp = requests.get(service_url, timeout=5)
            if resp.ok:
                if response_type == "json":
                    ip = resp.json().get("ip", "").strip()
                else:
                    ip = resp.text.strip()

                if re.match(r"^(\d{1,3}\.){3}\d{1,3}$", ip):
                    if not ip.startswith(("192.168.", "10.", "172.16.", "127.")):
                        logger.info("External IP detected: %s via %s", ip, service_url)
                        return ip
        except Exception as exc:
            logger.debug("Service %s failed: %s", service_url, exc)
            continue

    logger.warning("Could not determine external IP")
    return None


def get_modem_info():
    """Collect USB modem information on Linux/Ubuntu."""
    if IS_WINDOWS:
        return None

    modem_data = {}

    try:
        result = subprocess.run(
            ["lsusb"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode == 0:
            usb_devices = result.stdout
            modem_keywords = [
                "Huawei",
                "ZTE",
                "Qualcomm",
                "Sierra Wireless",
                "Ericsson",
                "Nokia",
                "Samsung",
                "LTE",
                "4G",
                "5G",
            ]
            for line in usb_devices.splitlines():
                if any(keyword.lower() in line.lower() for keyword in modem_keywords):
                    modem_data["usb_device"] = line.strip()
                    logger.info("USB modem detected: %s", line.strip())
                    break
    except Exception as exc:
        logger.debug("lsusb failed: %s", exc)

    try:
        result = subprocess.run(
            ["ip", "-o", "link", "show"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode == 0:
            interfaces = []
            for line in result.stdout.splitlines():
                if any(iface in line.lower() for iface in ("wwan", "usb", "ppp", "wlan")):
                    match = re.search(r"\d+:\s+([^:]+):", line)
                    if match:
                        iface_name = match.group(1).strip()
                        interfaces.append(iface_name)
            if interfaces:
                modem_data["network_interfaces"] = interfaces
                logger.info("Modem interfaces: %s", ", ".join(interfaces))
    except Exception as exc:
        logger.debug("ip link show failed: %s", exc)

    try:
        result = subprocess.run(
            ["ip", "route", "show", "default"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if result.returncode == 0 and result.stdout:
            match = re.search(r"dev\s+(\S+)", result.stdout)
            if match:
                default_iface = match.group(1)
                modem_data["default_interface"] = default_iface
                logger.info("Default route via: %s", default_iface)
    except Exception as exc:
        logger.debug("ip route failed: %s", exc)

    try:
        if "default_interface" in modem_data:
            iface = modem_data["default_interface"]
            result = subprocess.run(
                ["ip", "-4", "addr", "show", iface],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if result.returncode == 0:
                match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", result.stdout)
                if match:
                    local_ip = match.group(1)
                    modem_data["local_ip"] = local_ip
                    logger.info("Modem local IP: %s", local_ip)
    except Exception as exc:
        logger.debug("Failed to get interface IP: %s", exc)

    try:
        result = subprocess.run(
            ["ping", "-c", "1", "-W", "2", "8.8.8.8"],
            capture_output=True,
            timeout=3,
        )
        modem_data["internet_connected"] = (result.returncode == 0)
        logger.info("Internet connection: %s", modem_data["internet_connected"])
    except Exception as exc:
        logger.debug("Ping test failed: %s", exc)
        modem_data["internet_connected"] = False

    modem_data["os"] = platform.system()
    modem_data["os_release"] = platform.release()

    return modem_data if modem_data else None

# ИСПРАВЛЕНИЕ: Более точные паттерны для камеры
CAMERA_ALERT_PATTERNS = (
    "Camera frame read failed",
    "Failed to reinitialize camera",
    "No camera available",
    "Camera probe",
    "cannot open video device",
    "failed to grab frame",
)
CAMERA_OK_KEYWORDS = ("opened at", "Camera opened", "successfully opened")

_last_logged_problem_status: str | None = None
DEFAULT_TELEGRAM_BACKUP_TOKEN = "8516584221:AAH2874f112vpqmovnVDioFLST10UnirUwM"
DEFAULT_TELEGRAM_BACKUP_CHAT_ID = "-1003444030725"
TELEGRAM_BACKUP_TOKEN = os.getenv("TELEGRAM_BACKUP_TOKEN", DEFAULT_TELEGRAM_BACKUP_TOKEN)
TELEGRAM_BACKUP_CHAT_ID = os.getenv("TELEGRAM_BACKUP_CHAT_ID", DEFAULT_TELEGRAM_BACKUP_CHAT_ID)
HDMI_CONNECTORS_OVERRIDE = [
    c.strip() for c in os.getenv("HDMI_CONNECTOR", os.getenv("HDMI_CONNECTORS", "")).split(",") if c.strip()
]


def save_log(screen_id, status, payload):
    try:
        payload_json = json.dumps(payload, ensure_ascii=False)
    except Exception:
        logger.exception("Failed to serialize payload for %s", screen_id)
        return

    ts = datetime.now(timezone.utc).isoformat()
    try:
        with sqlite3.connect(SQLITE_DB_PATH, check_same_thread=False) as conn:
            conn.execute(
                """
                INSERT INTO logs (screen_id, status, ts, payload, source)
                VALUES (?, ?, ?, ?, 'agent')
                """,
                (screen_id, status, ts, payload_json),
            )
    except Exception:
        logger.exception("Failed to write heartbeat log for %s", screen_id)


def should_log_status(status: str) -> bool:
    global _last_logged_problem_status
    if status == "active":
        if _last_logged_problem_status is not None:
            _last_logged_problem_status = None
            return True
        return False
    if _last_logged_problem_status != status:
        _last_logged_problem_status = status
        return True
    return False


def tail_log(path: Path, max_bytes=10_000_000):
    try:
        if not path.exists():
            return ""
        data = path.read_bytes()
        if len(data) > max_bytes:
            data = data[-max_bytes:]
        return data.decode("utf-8", errors="ignore")
    except:
        return ""


def is_alive():
    """Check if the target process is actually running."""
    try:
        if IS_WINDOWS:
            # Windows implementation remains the same
            ps_patterns = [p.replace("'", "''") for p in PROCESS_NAMES]
            ps_script = (
                "$patterns = @("
                + ",".join(f"'*{p}*'" for p in ps_patterns)
                + "); "
                + "$selfPid = $PID; "
                + "Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
                + "Where-Object { "
                + "$cmd = $_.CommandLine; "
                + "$name = $_.Name; "
                + "$match = $false; "
                + "foreach ($p in $patterns) { "
                + "  if (($cmd -like $p) -or ($name -like $p)) { $match = $true; break } "
                + "} "
                + "$_.ProcessId -ne $selfPid -and $match "
                + "} | "
                + "Select-Object -First 1 -ExpandProperty ProcessId"
            )
            ps_cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                ps_script,
            ]
            r = subprocess.run(ps_cmd, capture_output=True, text=True)
            return bool(r.stdout.strip())

        # Linux - улучшенная проверка
        found_processes = []
        for pattern in PROCESS_NAMES:
            try:
                # Используем pgrep с более строгими параметрами
                r = subprocess.run(
                    ["pgrep", "-f", pattern], 
                    capture_output=True, 
                    text=True,
                    timeout=2
                )
                if r.returncode == 0 and r.stdout.strip():
                    pids = [pid.strip() for pid in r.stdout.strip().split('\n') if pid.strip()]
                    
                    # Проверяем каждый найденный PID
                    for pid in pids:
                        try:
                            # Читаем cmdline процесса для точной проверки
                            cmdline_path = f"/proc/{pid}/cmdline"
                            with open(cmdline_path, 'r') as f:
                                cmdline = f.read().replace('\x00', ' ')
                            
                            # Убеждаемся что это именно наш процесс (python + имя скрипта)
                            cmdline_lower = cmdline.lower()
                            if (
                                "python" in cmdline_lower
                                and pattern.lower() in cmdline_lower
                                and "monitor_agent" not in cmdline_lower
                            ):
                                # Проверяем что процесс не зомби
                                status_path = f"/proc/{pid}/status"
                                with open(status_path, 'r') as f:
                                    status = f.read()
                                    if 'State:\tZ' not in status:  # Z = zombie
                                        found_processes.append(pid)
                        except (FileNotFoundError, PermissionError):
                            # Процесс уже завершился или нет доступа
                            continue
            except Exception as e:
                logger.debug("Process check failed for pattern %s: %s", pattern, e)
                continue
        
        if found_processes:
            logger.debug("Found active processes: %s", found_processes)
            return True
        
        return False
    except Exception as e:
        logger.warning("Process check error: %s", e)
        return False


# ИСПРАВЛЕНИЕ: Убираем HDMI из детектора устройств камеры
def _detect_camera_device(line_lower: str):
    """Определяет только USB камеры, исключая HDMI"""
    devices = set()
    # Только USB камеры
    if "usb" in line_lower or "device 0" in line_lower:
        devices.add("USB")
    # НЕ добавляем HDMI - это отдельная подсистема
    return devices


def extract_camera_alerts(system_log_tail: str, max_lines=5):
    """
    Определения статуса камеры.
    Ищем последние ошибки камеры. Если после ВСЕХ ошибок есть успешное открытие - камера OK.
    """
    if not system_log_tail:
        return [], []
    
    lines = system_log_tail.splitlines()
    error_lines: list[str] = []
    devices: set[str] = set()
    last_error_idx = -1
    last_ok_idx = -1

    # Проходим по всем строкам и находим индексы последних ошибок и успехов
    for idx, line in enumerate(lines):
        lower = line.lower()
        
        # Проверяем успешное открытие
        if any(ok_kw.lower() in lower for ok_kw in CAMERA_OK_KEYWORDS):
            last_ok_idx = idx
        
        # Проверяем ошибки
        if any(pat.lower() in lower for pat in CAMERA_ALERT_PATTERNS):
            last_error_idx = idx
            if len(error_lines) < max_lines:
                error_lines.append(line)
                devices.update(_detect_camera_device(lower))

    # КРИТИЧЕСКАЯ ЛОГИКА: если последнее успешное открытие ПОСЛЕ последней ошибки - всё ОК
    if last_ok_idx > last_error_idx:
        return [], []
    
    # Если есть ошибки и они позже успеха - проблема
    if last_error_idx >= 0:
        return error_lines, sorted(devices) if devices else ["USB"]
    
    return [], []


def send_telegram_backup(file_path: Path) -> bool:
    if not TELEGRAM_BACKUP_TOKEN or not TELEGRAM_BACKUP_CHAT_ID:
        return False
    if not file_path.exists():
        return False
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BACKUP_TOKEN}/sendDocument"
        caption = f"{SCREEN_ID} system log backup {datetime.utcnow().isoformat()}"
        with file_path.open("rb") as fh:
            resp = requests.post(
                url,
                data={"chat_id": TELEGRAM_BACKUP_CHAT_ID, "caption": caption},
                files={"document": (file_path.name, fh)},
                timeout=30,
            )
        return resp.ok
    except Exception:
        return False


def maybe_cleanup_system_log():
    if SYSTEM_LOG_CLEAN_INTERVAL <= 0:
        return
    if not SYSTEM_LOG.exists():
        return
    now_ts = time.time()
    last_clean_ts = 0.0
    try:
        last_clean_ts = float(SYSTEM_LOG_CLEAN_MARKER.read_text(encoding="utf-8").strip())
    except Exception:
        last_clean_ts = 0.0
    if now_ts - last_clean_ts < SYSTEM_LOG_CLEAN_INTERVAL:
        return
    send_telegram_backup(SYSTEM_LOG)
    try:
        SYSTEM_LOG.write_text("", encoding="utf-8")
    except Exception:
        return
    try:
        SYSTEM_LOG_CLEAN_MARKER.write_text(str(now_ts), encoding="utf-8")
    except Exception:
        pass


def _read_sys_hdmi_states():
    states = {}
    base = Path("/sys/class/drm")
    if not base.exists():
        return states
    for status_path in base.glob("card*-HDMI-*/status"):
        try:
            raw = status_path.read_text().strip().lower()
        except Exception:
            continue
        name = status_path.parent.name
        if "-" in name:
            parts = name.split("-", 1)
            if len(parts) == 2 and parts[0].startswith("card"):
                name = parts[1]
        states[name] = raw
        if name.startswith("HDMI-A-"):
            states[name.replace("HDMI-A-", "HDMI-")] = raw
    return states


def _read_xrandr_hdmi_states():
    states = {}
    try:
        proc = subprocess.run(
            ["xrandr", "--query"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        return states
    except Exception:
        return states
    if proc.returncode != 0:
        return states
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name, state = parts[0], parts[1].lower()
        if not name.startswith("HDMI"):
            continue
        states[name] = state
    return states


def collect_hdmi_status():
    if IS_WINDOWS:
        return False, [], []

    sys_states = _read_sys_hdmi_states()
    xr_states = _read_xrandr_hdmi_states()

    connectors = HDMI_CONNECTORS_OVERRIDE or sorted(set(sys_states) | set(xr_states))
    status_lines: list[str] = []
    alerts: list[str] = []

    if not connectors:
        return True, status_lines, ["HDMI: connectors not found"]

    # Count connected HDMI ports
    connected_count = 0
    
    for name in connectors:
        sys_state = sys_states.get(name)
        xr_state = xr_states.get(name)

        if sys_state is None and name.startswith("HDMI-"):
            sys_state = sys_states.get(f"HDMI-A-{name.split('-', 1)[1]}")
        if xr_state is None and name.startswith("HDMI-A-"):
            xr_state = xr_states.get(name.replace("HDMI-A-", "HDMI-"))

        sources = []
        chosen = None
        if sys_state:
            chosen = sys_state
            sources.append("sys")
        if xr_state:
            chosen = xr_state if chosen is None else chosen
            sources.append("xrandr")

        if chosen is None:
            chosen = "unknown"
        
        status_lines.append(f"{name}: {chosen} ({'/'.join(sources) if sources else 'n/a'})")

        # Count connected ports
        if chosen == "connected":
            connected_count += 1

    # Issue only if NO HDMI ports are connected at all
    if connected_count == 0:
        alerts.append("HDMI: no connected ports")
        issue = True
    else:
        issue = False

    return issue, status_lines, alerts


def heartbeat():
    external_ip = get_external_ip()
    modem_info = get_modem_info()

    payload = {
        "screen_id": SCREEN_ID,
        "hostname": socket.gethostname(),
        "software_running": is_alive(),
        "system_log_tail": tail_log(SYSTEM_LOG),
        "people_log_tail": tail_log(PEOPLE_LOG),
        "external_ip": external_ip,
        "modem_info": modem_info,
    }
    
    camera_alerts, camera_devices = extract_camera_alerts(payload["system_log_tail"])
    payload["camera_alerts"] = camera_alerts
    payload["camera_issue_devices"] = camera_devices
    payload["camera_issue"] = bool(camera_alerts)
    
    try:
        hdmi_issue, hdmi_connectors, hdmi_alerts = collect_hdmi_status()
    except Exception as ex:
        hdmi_issue, hdmi_connectors, hdmi_alerts = True, [], [f"HDMI check failed: {ex}"]
    
    payload["hdmi_issue"] = hdmi_issue
    payload["hdmi_connectors"] = hdmi_connectors
    payload["hdmi_alerts"] = hdmi_alerts

    has_issue = payload.get("camera_issue") or payload.get("hdmi_issue")
    status = (
        "critical"
        if has_issue
        else ("active" if payload["software_running"] else "inactive")
    )

    logger.info("=" * 60)
    logger.info("Heartbeat for %s", SCREEN_ID)
    logger.info("External IP: %s", external_ip or "N/A")
    if modem_info:
        if "default_interface" in modem_info:
            logger.info("Interface: %s", modem_info["default_interface"])
        if "local_ip" in modem_info:
            logger.info("Local IP: %s", modem_info["local_ip"])
        if "internet_connected" in modem_info:
            logger.info("Internet: %s", "connected" if modem_info["internet_connected"] else "disconnected")
    logger.info("Target: %s", BACKEND_URL)
    logger.info("=" * 60)

    try:
        if payload.get("camera_issue"):
            logger.warning("Camera issue detected: %s", ", ".join(camera_alerts) or "unknown")
        if payload.get("hdmi_issue"):
            logger.warning("HDMI issue detected: %s", ", ".join(hdmi_alerts) or "unknown")

        if not check_backend_accessibility():
            logger.error("Backend not accessible, skipping heartbeat send")
        else:
            response = requests.post(BACKEND_URL, json=payload, timeout=10)
            if response.status_code == 404:
                logger.warning("Screen deleted from backend, stopping agent")
                raise SystemExit("Screen removed")
            if response.ok:
                logger.info("Heartbeat sent (HTTP %s)", response.status_code)
            else:
                logger.error("Backend error: HTTP %s", response.status_code)
                logger.error("Response: %s", response.text[:200])
    except requests.exceptions.ConnectionError as exc:
        logger.error("Cannot connect to %s", BACKEND_URL)
        logger.error("Error: %s", str(exc)[:150])
    except requests.exceptions.Timeout:
        logger.error("Backend timeout")
    except Exception as exc:
        logger.error("Error: %s: %s", type(exc).__name__, str(exc)[:150])
    
    if should_log_status(status):
        try:
            save_log(SCREEN_ID, status, payload)
        except Exception:
            pass
    
    maybe_cleanup_system_log()


def check_backend_accessibility() -> bool:
    """Check backend status before sending heartbeat."""
    try:
        status_url = BACKEND_URL.replace("/api/heartbeat", "/api/status")
        resp = requests.get(status_url, timeout=5)
        return resp.ok
    except Exception as exc:
        logger.error("Backend status check failed: %s", str(exc)[:150])
        return False


def _run_agent_loop():
    while True:
        heartbeat()
        time.sleep(HEARTBEAT_INTERVAL)


def main():
    while True:
        try:
            _run_agent_loop()
        except KeyboardInterrupt:
            raise
        except Exception:
            traceback.print_exc()
            time.sleep(AGENT_RESTART_DELAY)


def init_db():
    """Initialize local SQLite storage for agent logs."""
    try:
        with sqlite3.connect(SQLITE_DB_PATH, check_same_thread=False) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    screen_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    source TEXT DEFAULT 'agent'
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_logs_screen_id ON logs(screen_id)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_ts ON logs(ts)")
    except Exception:
        logger.exception("Failed to initialize SQLite log storage")


# Ensure the database is ready before the loop starts.
init_db()

if __name__ == "__main__":
    main()
