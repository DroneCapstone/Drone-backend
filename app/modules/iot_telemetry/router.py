"""IoT telemetry: Pi trên drone gửi pin + GPS thật (đọc từ Pixhawk qua MAVLink), Admin xem trực tiếp.

- POST /iot/drones/{drone_id}/telemetry       : Pi gửi bản tin, xác thực bằng header X-Device-Key.
- GET  /admin/iot/drones                       : danh sách drone có thiết bị IoT + bản tin mới nhất.
- GET  /admin/iot/drones/{drone_id}            : bản tin mới nhất của một drone.
- GET  /admin/iot/drones/{drone_id}/history    : lịch sử rút gọn (biểu đồ pin, vệt GPS).

Khoá thiết bị đặt trong biến môi trường IOT_DEVICE_KEYS, dạng "DRONE_ID=key[,DRONE_ID2=key2]".
"""
import hmac
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.db import get_async_db
from app.modules.fleet.models import Drone
from app.modules.iot_telemetry.models import DroneIotHistory, DroneIotLatest
from app.shared.dependencies import CurrentUser, RoleChecker
from app.shared.roles import UserRole

router = APIRouter(tags=["IoT Telemetry"])
allow_admin = RoleChecker([UserRole.ADMIN])

ONLINE_TIMEOUT_S = 10.0
HISTORY_INTERVAL_S = 10.0
_last_history_at: dict[str, datetime] = {}


def _load_device_keys_raw() -> str:
    # pydantic-settings đọc .env nhưng không export vào os.environ => tự đọc .env khi biến môi trường trống.
    raw = os.getenv("IOT_DEVICE_KEYS", "")
    if not raw:
        try:
            from dotenv import dotenv_values
            raw = dotenv_values(".env").get("IOT_DEVICE_KEYS") or ""
        except Exception:
            raw = ""
    return raw


_DEVICE_KEYS_RAW = _load_device_keys_raw()


def _device_keys() -> dict[str, str]:
    keys: dict[str, str] = {}
    for part in _DEVICE_KEYS_RAW.split(","):
        if "=" in part:
            drone_id, key = part.split("=", 1)
            if drone_id.strip() and key.strip():
                keys[drone_id.strip()] = key.strip()
    return keys


# ==================== SCHEMAS ====================
class BatteryIn(BaseModel):
    voltage_v: Optional[float] = Field(None, ge=0, le=100)
    current_a: Optional[float] = Field(None, ge=-500, le=500)
    remaining_pct: Optional[int] = Field(None, ge=0, le=100)
    consumed_mah: Optional[float] = Field(None, ge=0)
    cell_voltages_v: Optional[list[float]] = Field(None, max_length=14)
    temperature_c: Optional[float] = Field(None, ge=-50, le=150)


class GpsIn(BaseModel):
    fix_type: Optional[int] = Field(None, ge=0, le=8)
    satellites: Optional[int] = Field(None, ge=0, le=255)
    hdop: Optional[float] = Field(None, ge=0)
    latitude: Optional[float] = Field(None, ge=-90, le=90)
    longitude: Optional[float] = Field(None, ge=-180, le=180)
    altitude_msl_m: Optional[float] = None
    relative_altitude_m: Optional[float] = None
    ground_speed_ms: Optional[float] = Field(None, ge=0)
    heading_deg: Optional[float] = Field(None, ge=0, le=360)


class AutopilotIn(BaseModel):
    armed: Optional[bool] = None
    system_status: Optional[int] = None
    flight_mode: Optional[int] = None
    sysid: Optional[int] = None
    heartbeat_age_s: Optional[float] = None


class TelemetryIn(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=100)
    sent_at: Optional[datetime] = None
    battery: BatteryIn = BatteryIn()
    gps: GpsIn = GpsIn()
    autopilot: AutopilotIn = AutopilotIn()


def _serialize(latest: DroneIotLatest | None, drone: Drone | None, now: datetime) -> dict:
    data: dict = {
        "drone_id": drone.id if drone else (latest.drone_id if latest else None),
        "drone_name": drone.name if drone else None,
        "drone_model": drone.model if drone else None,
        "serial_number": drone.serial_number if drone else None,
        "drone_status": (drone.status.value if hasattr(drone.status, "value") else drone.status) if drone else None,
        "current_hub_id": drone.current_hub_id if drone else None,
        "online": False,
        "last_seen_s": None,
        "telemetry": None,
    }
    if latest is None:
        return data
    received = latest.received_at if latest.received_at.tzinfo else latest.received_at.replace(tzinfo=timezone.utc)
    age = max(0.0, (now - received).total_seconds())
    data["online"] = age <= ONLINE_TIMEOUT_S
    data["last_seen_s"] = round(age, 1)
    data["telemetry"] = {
        "device_id": latest.device_id,
        "received_at": received.isoformat(),
        "sent_at": latest.sent_at.isoformat() if latest.sent_at else None,
        "battery": {
            "voltage_v": latest.battery_voltage_v,
            "current_a": latest.battery_current_a,
            "remaining_pct": latest.battery_remaining_pct,
            "consumed_mah": latest.battery_consumed_mah,
            "cell_voltages_v": latest.battery_cell_voltages_v,
            "temperature_c": latest.battery_temperature_c,
        },
        "gps": {
            "fix_type": latest.gps_fix_type,
            "satellites": latest.gps_satellites,
            "hdop": latest.gps_hdop,
            "latitude": latest.latitude,
            "longitude": latest.longitude,
            "altitude_msl_m": latest.altitude_msl_m,
            "relative_altitude_m": latest.relative_altitude_m,
            "ground_speed_ms": latest.ground_speed_ms,
            "heading_deg": latest.heading_deg,
        },
        "autopilot": {
            "armed": latest.armed,
            "system_status": latest.system_status,
            "flight_mode": latest.flight_mode,
            "sysid": latest.autopilot_sysid,
            "heartbeat_age_s": latest.heartbeat_age_s,
        },
    }
    return data


# ==================== INGEST (Pi -> backend) ====================
@router.post("/iot/drones/{drone_id}/telemetry", summary="Pi trên drone gửi telemetry pin + GPS")
async def ingest_telemetry(
    drone_id: str,
    body: TelemetryIn,
    x_device_key: Optional[str] = Header(None, alias="X-Device-Key"),
    db: AsyncSession = Depends(get_async_db),
):
    expected = _device_keys().get(drone_id)
    if not expected or not x_device_key or not hmac.compare_digest(expected, x_device_key):
        raise HTTPException(status_code=401, detail="Invalid device key")

    drone = await db.get(Drone, drone_id)
    if drone is None:
        raise HTTPException(status_code=404, detail="Drone not found")

    now = datetime.now(timezone.utc)
    b, g, a = body.battery, body.gps, body.autopilot
    # GPS chưa fix (fix_type < 2) => toạ độ 0/0 vô nghĩa, không lưu toạ độ.
    has_fix = (g.fix_type or 0) >= 2 and g.latitude is not None and g.longitude is not None
    lat = g.latitude if has_fix else None
    lon = g.longitude if has_fix else None

    values = dict(
        drone_id=drone_id,
        device_id=body.device_id,
        received_at=now,
        sent_at=body.sent_at,
        battery_voltage_v=b.voltage_v,
        battery_current_a=b.current_a,
        battery_remaining_pct=b.remaining_pct,
        battery_consumed_mah=b.consumed_mah,
        battery_cell_voltages_v=b.cell_voltages_v,
        battery_temperature_c=b.temperature_c,
        gps_fix_type=g.fix_type,
        gps_satellites=g.satellites,
        gps_hdop=g.hdop,
        latitude=lat,
        longitude=lon,
        altitude_msl_m=g.altitude_msl_m,
        relative_altitude_m=g.relative_altitude_m,
        ground_speed_ms=g.ground_speed_ms,
        heading_deg=g.heading_deg,
        armed=a.armed,
        system_status=a.system_status,
        flight_mode=a.flight_mode,
        autopilot_sysid=a.sysid,
        heartbeat_age_s=a.heartbeat_age_s,
    )
    stmt = pg_insert(DroneIotLatest).values(**values)
    stmt = stmt.on_conflict_do_update(
        index_elements=[DroneIotLatest.drone_id],
        set_={k: v for k, v in values.items() if k != "drone_id"},
    )
    await db.execute(stmt)

    last = _last_history_at.get(drone_id)
    if last is None or (now - last).total_seconds() >= HISTORY_INTERVAL_S:
        db.add(DroneIotHistory(
            drone_id=drone_id,
            received_at=now,
            battery_voltage_v=b.voltage_v,
            battery_current_a=b.current_a,
            battery_remaining_pct=b.remaining_pct,
            gps_fix_type=g.fix_type,
            gps_satellites=g.satellites,
            latitude=lat,
            longitude=lon,
            relative_altitude_m=g.relative_altitude_m,
        ))
        _last_history_at[drone_id] = now

    # Không ghi vào bảng drones: drone IoT là drone chỉ-quan-sát, không được tham gia luồng nghiệp vụ
    # (vd worker cảnh báo pin thấp đọc drones.battery_level_pct). Pin thật chỉ nằm ở drone_iot_latest/history.
    await db.commit()
    return {"ok": True, "received_at": now.isoformat()}


# ==================== ADMIN (read) ====================
@router.get("/admin/iot/drones", summary="Danh sách drone có thiết bị IoT kèm telemetry mới nhất")
async def admin_list_iot_drones(
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    ids = set(_device_keys().keys())
    latest_rows = (await db.execute(select(DroneIotLatest))).scalars().all()
    latest_by_id = {r.drone_id: r for r in latest_rows}
    ids.update(latest_by_id.keys())
    if not ids:
        return {"items": []}
    drones = (await db.execute(select(Drone).where(Drone.id.in_(ids)).order_by(Drone.id))).scalars().all()
    now = datetime.now(timezone.utc)
    return {"items": [_serialize(latest_by_id.get(d.id), d, now) for d in drones]}


@router.get("/admin/iot/drones/{drone_id}", summary="Telemetry mới nhất của một drone")
async def admin_get_iot_drone(
    drone_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    drone = await db.get(Drone, drone_id)
    if drone is None:
        raise HTTPException(status_code=404, detail="Drone not found")
    latest = await db.get(DroneIotLatest, drone_id)
    return _serialize(latest, drone, datetime.now(timezone.utc))


@router.get("/admin/iot/drones/{drone_id}/history", summary="Lịch sử pin + GPS rút gọn")
async def admin_get_iot_history(
    drone_id: str,
    minutes: int = Query(30, ge=1, le=24 * 60),
    limit: int = Query(500, ge=1, le=5000),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    since = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    rows = (await db.execute(
        select(DroneIotHistory)
        .where(DroneIotHistory.drone_id == drone_id, DroneIotHistory.received_at >= since)
        .order_by(DroneIotHistory.received_at.desc())
        .limit(limit)
    )).scalars().all()
    rows = list(reversed(rows))
    return {
        "drone_id": drone_id,
        "items": [
            {
                "received_at": r.received_at.isoformat(),
                "battery_voltage_v": r.battery_voltage_v,
                "battery_current_a": r.battery_current_a,
                "battery_remaining_pct": r.battery_remaining_pct,
                "gps_fix_type": r.gps_fix_type,
                "gps_satellites": r.gps_satellites,
                "latitude": r.latitude,
                "longitude": r.longitude,
                "relative_altitude_m": r.relative_altitude_m,
            }
            for r in rows
        ],
    }
