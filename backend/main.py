from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional
from urllib.parse import unquote

import json
import logging
import os
import re
import sqlite3

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

load_dotenv()

logger = logging.getLogger("digital_monitoring_backend")
if not logger.handlers:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

BASE_DIR = Path(__file__).resolve().parent
BACKEND_DB_PATH = Path(
    os.getenv("BACKEND_DB_PATH") or (BASE_DIR / "backend_monitoring.db")
)

HEARTBEAT_TTL = int(os.getenv("HEARTBEAT_TTL", 90))
DELETED_SCREEN_TTL = int(os.getenv("DELETED_SCREEN_TTL", 3600))

app = FastAPI(title="Digital Monitoring Backend")


def normalize_screen_id(raw_id: str) -> str:
    normalized = re.sub(r"[^\w\s-]", "", raw_id)
    normalized = re.sub(r"[\s_-]+", "_", normalized)
    normalized = normalized.lower().strip("_")
    if normalized != raw_id:
        logger.info("Normalized screen_id from '%s' to '%s'", raw_id, normalized)
    return normalized


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(
        BACKEND_DB_PATH, 
        timeout=30.0,
        check_same_thread=False,
        isolation_level=None  # автокоммит для упрощения
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db():
    """Create SQLite schema for screen state and heartbeat history."""
    try:
        with sqlite3.connect(BACKEND_DB_PATH, check_same_thread=False) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS screens (
                    screen_id TEXT PRIMARY KEY,
                    hostname TEXT NOT NULL,
                    software_running BOOLEAN NOT NULL,
                    system_log_tail TEXT,
                    people_log_tail TEXT,
                    camera_issue BOOLEAN DEFAULT 0,
                    camera_alerts TEXT,
                    camera_issue_devices TEXT,
                    hdmi_issue BOOLEAN DEFAULT 0,
                    hdmi_alerts TEXT,
                    hdmi_connectors TEXT,
                    external_ip TEXT,
                    modem_info TEXT,
                    last_heartbeat TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS heartbeat_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    screen_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    details TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deleted_screens (
                    screen_id TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_heartbeat_history_screen_id ON heartbeat_history(screen_id)"
            )
    except Exception:
        logger.exception("Failed to initialize SQLite database at %s", BACKEND_DB_PATH)
        raise


def _sanitize_camera_devices(camera_issue: bool, devices: Optional[List[str]]) -> List[str]:
    """Keep only USB as a camera device; HDMI issues are reported separately."""
    cleaned: List[str] = []
    for dev in devices or []:
        if str(dev).strip().upper() == "USB":
            cleaned.append("USB")
    if camera_issue and not cleaned:
        cleaned = ["USB"]
    return list(dict.fromkeys(cleaned))


class Heartbeat(BaseModel):
    screen_id: str
    hostname: str
    software_running: bool
    system_log_tail: str
    people_log_tail: str
    camera_issue: bool = False
    camera_alerts: Optional[List[str]] = None
    camera_issue_devices: Optional[List[str]] = None
    hdmi_issue: bool = False
    hdmi_alerts: Optional[List[str]] = None
    hdmi_connectors: Optional[List[str]] = None
    external_ip: Optional[str] = None
    modem_info: Optional[dict] = None


def _json_loads(raw: Optional[str], fallback):
    if raw in (None, ""):
        return fallback
    try:
        return json.loads(raw)
    except Exception:
        logger.exception("Failed to decode JSON from database, returning fallback")
        return fallback


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


def _cleanup_deleted_screens(conn: sqlite3.Connection, now: datetime) -> None:
    cutoff = (now - timedelta(seconds=DELETED_SCREEN_TTL)).isoformat()
    conn.execute("DELETE FROM deleted_screens WHERE deleted_at < ?", (cutoff,))


def _is_screen_deleted(conn: sqlite3.Connection, screen_id: str, now: datetime) -> bool:
    row = conn.execute(
        "SELECT deleted_at FROM deleted_screens WHERE screen_id = ?",
        (screen_id,),
    ).fetchone()
    if row is None:
        return False
    deleted_at = _parse_ts(row["deleted_at"])
    if not deleted_at:
        conn.execute("DELETE FROM deleted_screens WHERE screen_id = ?", (screen_id,))
        return False
    if (now - deleted_at) > timedelta(seconds=DELETED_SCREEN_TTL):
        conn.execute("DELETE FROM deleted_screens WHERE screen_id = ?", (screen_id,))
        return False
    return True


def _row_to_screen(row: sqlite3.Row) -> dict:
    external_ip = row["external_ip"] if "external_ip" in row.keys() else None
    modem_info_raw = row["modem_info"] if "modem_info" in row.keys() else None
    return {
        "screen_id": row["screen_id"],
        "hostname": row["hostname"],
        "software_running": bool(row["software_running"]),
        "system_log_tail": row["system_log_tail"] or "",
        "people_log_tail": row["people_log_tail"] or "",
        "camera_issue": bool(row["camera_issue"]),
        "camera_alerts": _json_loads(row["camera_alerts"], []),
        "camera_issue_devices": _json_loads(row["camera_issue_devices"], []),
        "hdmi_issue": bool(row["hdmi_issue"]),
        "hdmi_alerts": _json_loads(row["hdmi_alerts"], []),
        "hdmi_connectors": _json_loads(row["hdmi_connectors"], []),
        "external_ip": external_ip,
        "modem_info": _json_loads(modem_info_raw, {}),
        "last_heartbeat": row["last_heartbeat"],
        "updated_at": row["updated_at"],
    }


def _calculate_status(hb: Heartbeat) -> str:
    has_issue = hb.camera_issue or hb.hdmi_issue
    if has_issue:
        return "critical"
    return "active" if hb.software_running else "inactive"


@app.post("/api/heartbeat")
def heartbeat(hb: Heartbeat):
    now = datetime.utcnow()
    now_iso = now.isoformat()
    normalized_id = normalize_screen_id(hb.screen_id)
    if not normalized_id:
        raise HTTPException(400, "Invalid screen_id")
    camera_devices = _sanitize_camera_devices(hb.camera_issue, hb.camera_issue_devices)
    status_value = _calculate_status(hb)

    camera_alerts_json = json.dumps(hb.camera_alerts or [], ensure_ascii=False)
    camera_devices_json = json.dumps(camera_devices, ensure_ascii=False)
    hdmi_alerts_json = json.dumps(hb.hdmi_alerts or [], ensure_ascii=False)
    hdmi_connectors_json = json.dumps(hb.hdmi_connectors or [], ensure_ascii=False)
    modem_info_json = json.dumps(hb.modem_info or {}, ensure_ascii=False)
    history_details = {
        "screen_id": normalized_id,
        "hostname": hb.hostname,
        "software_running": hb.software_running,
        "camera_issue": hb.camera_issue,
        "camera_issue_devices": camera_devices,
        "camera_alerts": hb.camera_alerts or [],
        "hdmi_issue": hb.hdmi_issue,
        "hdmi_alerts": hb.hdmi_alerts or [],
        "hdmi_connectors": hb.hdmi_connectors or [],
        "external_ip": hb.external_ip,
        "modem_info": hb.modem_info or {},
        "status": status_value,
        "timestamp": now_iso,
    }

    try:
        with get_connection() as conn:
            _cleanup_deleted_screens(conn, now)
            # if _is_screen_deleted(conn, normalized_id, now):
            #     logger.warning(
            #         "Rejected heartbeat for deleted screen_id='%s'",
            #         normalized_id,
            #     )
            #     raise HTTPException(404, "Screen deleted")
            conn.execute(
                """
                INSERT INTO screens (
                    screen_id, hostname, software_running, system_log_tail, people_log_tail,
                    camera_issue, camera_alerts, camera_issue_devices,
                    hdmi_issue, hdmi_alerts, hdmi_connectors,
                    external_ip, modem_info,
                    last_heartbeat, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(screen_id) DO UPDATE SET
                    hostname=excluded.hostname,
                    software_running=excluded.software_running,
                    system_log_tail=excluded.system_log_tail,
                    people_log_tail=excluded.people_log_tail,
                    camera_issue=excluded.camera_issue,
                    camera_alerts=excluded.camera_alerts,
                    camera_issue_devices=excluded.camera_issue_devices,
                    hdmi_issue=excluded.hdmi_issue,
                    hdmi_alerts=excluded.hdmi_alerts,
                    hdmi_connectors=excluded.hdmi_connectors,
                    external_ip=excluded.external_ip,
                    modem_info=excluded.modem_info,
                    last_heartbeat=excluded.last_heartbeat,
                    updated_at=excluded.updated_at
                """,
                (
                    normalized_id,
                    hb.hostname,
                    hb.software_running,
                    hb.system_log_tail,
                    hb.people_log_tail,
                    hb.camera_issue,
                    camera_alerts_json,
                    camera_devices_json,
                    hb.hdmi_issue,
                    hdmi_alerts_json,
                    hdmi_connectors_json,
                    hb.external_ip,
                    modem_info_json,
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO heartbeat_history (screen_id, status, timestamp, details)
                VALUES (?, ?, ?, ?)
                """,
                (
                    normalized_id,
                    status_value,
                    now_iso,
                    json.dumps(history_details, ensure_ascii=False),
                ),
            )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Failed to persist heartbeat for %s", hb.screen_id)
        raise HTTPException(500, "Database error")

    return {"ok": True, "timestamp": now_iso}


@app.get("/api/status")
def status():
    now = datetime.utcnow()
    try:
        with get_connection() as conn:
            rows = conn.execute("SELECT * FROM screens").fetchall()
    except Exception:
        logger.exception("Failed to read screens status")
        raise HTTPException(500, "Database error")

    result = []
    for row in rows:
        screen = _row_to_screen(row)
        last_ts = _parse_ts(screen["last_heartbeat"])
        online = False
        if last_ts:
            online = (now - last_ts) < timedelta(seconds=HEARTBEAT_TTL)
        result.append(
            {
                "screen_id": screen["screen_id"],
                "hostname": screen["hostname"],
                "display_name": screen["hostname"],
                "online": online,
                "software_running": screen["software_running"],
                "camera_issue": screen.get("camera_issue", False),
                "camera_issue_devices": screen.get("camera_issue_devices", []),
                "hdmi_issue": screen.get("hdmi_issue", False),
                "hdmi_connectors": screen.get("hdmi_connectors", []),
                "external_ip": screen.get("external_ip"),
                "last_heartbeat": screen["last_heartbeat"],
            }
        )
    return result


@app.get("/api/health")
def health():
    return {"status": "ok", "timestamp": datetime.utcnow().isoformat()}


@app.get("/api/screen/{screen_id}")
def screen_detail(screen_id: str):
    decoded_screen_id = unquote(screen_id)
    normalized_id = normalize_screen_id(decoded_screen_id)
    if not normalized_id:
        raise HTTPException(400, "Invalid screen_id")
    try:
        with get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM screens WHERE screen_id = ?", (normalized_id,)
            ).fetchone()
    except Exception:
        logger.exception("Failed to read screen %s", normalized_id)
        raise HTTPException(500, "Database error")

    if row is None:
        raise HTTPException(404, "Screen not found")

    screen = _row_to_screen(row)
    now = datetime.utcnow()
    last_ts = _parse_ts(screen["last_heartbeat"])
    screen["online"] = (
        (now - last_ts) < timedelta(seconds=HEARTBEAT_TTL) if last_ts else False
    )
    return screen


@app.delete("/api/screen/{screen_id}")
def screen_delete(screen_id: str):
    decoded_screen_id = unquote(screen_id)
    normalized_id = normalize_screen_id(decoded_screen_id)
    if not normalized_id:
        raise HTTPException(400, "Invalid screen_id")
    logger.info(
        "Delete request for screen_id='%s' (decoded='%s', normalized='%s')",
        screen_id,
        decoded_screen_id,
        normalized_id,
    )

    try:
        with get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM screens WHERE screen_id = ?", (normalized_id,)
            )
            deleted_count = cur.rowcount

            conn.execute(
                "DELETE FROM heartbeat_history WHERE screen_id = ?",
                (normalized_id,),
            )
            conn.execute(
                """
                INSERT INTO deleted_screens (screen_id, deleted_at)
                VALUES (?, ?)
                ON CONFLICT(screen_id) DO UPDATE SET deleted_at=excluded.deleted_at
                """,
                (normalized_id, datetime.utcnow().isoformat()),
            )

            if deleted_count == 0:
                logger.warning(
                    "Screen '%s' was not in DB, but added to deleted list",
                    normalized_id,
                )
            else:
                logger.info("Screen '%s' deleted successfully", normalized_id)
    except Exception as e:
        logger.exception("Failed to delete screen '%s'", normalized_id)
        raise HTTPException(500, f"Database error: {str(e)}")

    return {"ok": True, "screen_id": normalized_id, "was_in_db": deleted_count > 0}


# Ensure database schema exists on import/startup.
init_db()
