# backend/main.py
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv
import os

load_dotenv()

HEARTBEAT_TTL = int(os.getenv("HEARTBEAT_TTL", 90))  # сек
app = FastAPI(title="Digital Monitoring Backend")

# Псевдо-БД: память процесса
screens: Dict[str, dict] = {}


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


@app.post("/api/heartbeat")
def heartbeat(hb: Heartbeat):
    now = datetime.utcnow()
    camera_devices = _sanitize_camera_devices(hb.camera_issue, hb.camera_issue_devices)
    screens[hb.screen_id] = {
        "screen_id": hb.screen_id,
        "hostname": hb.hostname,
        "software_running": hb.software_running,
        "system_log_tail": hb.system_log_tail,
        "people_log_tail": hb.people_log_tail,
        "camera_issue": hb.camera_issue,
        "camera_alerts": hb.camera_alerts or [],
        "camera_issue_devices": camera_devices,
        "hdmi_issue": hb.hdmi_issue,
        "hdmi_alerts": hb.hdmi_alerts or [],
        "hdmi_connectors": hb.hdmi_connectors or [],
        "last_heartbeat": now,
    }
    return {"ok": True, "timestamp": now}


@app.get("/api/status")
def status():
    now = datetime.utcnow()
    result = []

    for s in screens.values():
        online = (now - s["last_heartbeat"]) < timedelta(seconds=HEARTBEAT_TTL)
        result.append({
            "screen_id": s["screen_id"],
            "hostname": s["hostname"],
            "online": online,
            "software_running": s["software_running"],
            "camera_issue": s.get("camera_issue", False),
            "camera_issue_devices": s.get("camera_issue_devices", []),
            "hdmi_issue": s.get("hdmi_issue", False),
            "hdmi_connectors": s.get("hdmi_connectors", []),
            "last_heartbeat": s["last_heartbeat"],
        })

    return result


@app.get("/api/screen/{screen_id}")
def screen_detail(screen_id: str):
    if screen_id not in screens:
        raise HTTPException(404, "Screen not found")

    s = screens[screen_id]
    now = datetime.utcnow()
    online = (now - s["last_heartbeat"]) < timedelta(seconds=HEARTBEAT_TTL)

    return {
        **s,
        "online": online,
        "camera_issue": s.get("camera_issue", False),
        "camera_alerts": s.get("camera_alerts", []),
        "camera_issue_devices": s.get("camera_issue_devices", []),
        "hdmi_issue": s.get("hdmi_issue", False),
        "hdmi_alerts": s.get("hdmi_alerts", []),
        "hdmi_connectors": s.get("hdmi_connectors", []),
    }


@app.delete("/api/screen/{screen_id}")
def screen_delete(screen_id: str):
    """Remove screen from in-memory registry."""
    if screen_id not in screens:
        raise HTTPException(404, "Screen not found")
    screens.pop(screen_id, None)
    return {"ok": True, "screen_id": screen_id}
