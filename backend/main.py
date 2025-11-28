# backend/main.py
from datetime import datetime, timedelta
from typing import Dict, List

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from dotenv import load_dotenv
import os

load_dotenv()

HEARTBEAT_TTL = int(os.getenv("HEARTBEAT_TTL", 90))  # сек
app = FastAPI(title="Digital Monitoring Backend")

# Псевдо-БД: память процесса
screens: Dict[str, dict] = {}


class Heartbeat(BaseModel):
    screen_id: str
    hostname: str
    software_running: bool
    system_log_tail: str
    people_log_tail: str


@app.post("/api/heartbeat")
def heartbeat(hb: Heartbeat):
    now = datetime.utcnow()
    screens[hb.screen_id] = {
        "screen_id": hb.screen_id,
        "hostname": hb.hostname,
        "software_running": hb.software_running,
        "system_log_tail": hb.system_log_tail,
        "people_log_tail": hb.people_log_tail,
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
    }
