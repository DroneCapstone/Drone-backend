"""
Chuẩn dữ liệu chi tiết của In-App Notification (dùng chung cho cả 4 role: Customer, Operator, Technician, Admin).

Mọi thông báo sự kiện nên đính kèm `payload` (cột notifications.payload) tạo bằng `make_payload(...)`:

    event               mã sự kiện (vd: HUB_ARRIVAL, RELAY_ARRIVAL, MISSION_SCHEDULED, WEATHER_REROUTE ...)
    stage               mốc vòng đời (xem notifications/service.py: ORIGIN_RECEIVED, RELAY_ARRIVAL, BATTERY_SWAP, ...)
    hub_role            vai trò của hub_name: ORIGIN | RELAY | DESTINATION
    order_id            mã đơn hàng
    mission_id          mã chuyến bay
    hub_name            Hub nơi sự kiện xảy ra
    relay_hub_name      Relay Hub (nếu có)
    drone_id            mã drone
    battery_id          mã pin
    work_order_id       mã work order bảo trì
    weather_evidence    dict số liệu thời tiết (wind_speed_ms, wind_gust_ms, precipitation_mm, ...)
    checklist           danh sách kiểm tra [{item_name, is_completed, note}]
    proof_image_url     ảnh minh chứng chính (URL ngắn trong uploads/, KHÔNG lưu base64 vào DB)
    note                ghi chú thêm

`resolve_notification_context()` hợp nhất payload đã lưu với dữ liệu suy ra từ DB (đơn, chuyến, drone, work order,
telemetry thời tiết, ảnh minh chứng) nên các thông báo cũ chưa có payload vẫn hiển thị đủ chi tiết.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

STANDARD_KEYS = (
    "event", "stage", "hub_role", "order_id", "mission_id", "hub_name", "relay_hub_name", "drone_id", "battery_id",
    "work_order_id", "weather_evidence", "checklist", "proof_image_url", "note",
)

_ORDER_CODE_RE = re.compile(r"(ORD-\d{8}-\d+)", re.IGNORECASE)
# Chỉ Operator/Admin/Technician thấy; Customer bị ẩn
_STAFF_ONLY_KEYS = ("drone_id", "battery_id", "work_order_id", "checklist")


def make_payload(
    event: str,
    *,
    order_id: Optional[str] = None,
    mission_id: Optional[str] = None,
    hub_name: Optional[str] = None,
    relay_hub_name: Optional[str] = None,
    drone_id: Optional[Any] = None,
    battery_id: Optional[str] = None,
    work_order_id: Optional[int] = None,
    weather_evidence: Optional[dict] = None,
    checklist: Optional[list] = None,
    proof_image_url: Optional[str] = None,
    note: Optional[str] = None,
    stage: Optional[str] = None,
    hub_role: Optional[str] = None,
) -> dict:
    """Tạo payload chuẩn; bỏ các trường None. proof_image_url dạng Base64 sẽ được lưu ra đĩa và thay bằng URL ngắn."""
    if proof_image_url and proof_image_url.strip().startswith("data:image/"):
        from app.shared.image_storage import normalize_and_store_image
        proof_image_url = normalize_and_store_image(proof_image_url, category="proofs")
    raw = {
        "event": event, "stage": stage, "hub_role": hub_role, "order_id": order_id, "mission_id": mission_id, "hub_name": hub_name,
        "relay_hub_name": relay_hub_name, "drone_id": str(drone_id) if drone_id is not None else None,
        "battery_id": battery_id, "work_order_id": work_order_id, "weather_evidence": weather_evidence,
        "checklist": checklist, "proof_image_url": proof_image_url, "note": note,
    }
    return {k: v for k, v in raw.items() if v not in (None, "", [], {})}


def weather_evidence_from_telemetry(log: Any) -> Optional[dict]:
    """Trích số liệu thời tiết từ 1 dòng TelemetryLog."""
    if log is None:
        return None
    mapping = {
        "temperature_c": "weather_temperature", "humidity_pct": "weather_humidity",
        "wind_speed_ms": "weather_wind_speed", "wind_gust_ms": "weather_wind_gust",
        "wind_direction_deg": "weather_wind_direction", "precipitation_mm": "weather_precipitation",
        "pressure_hpa": "weather_pressure", "cloud_cover_pct": "weather_cloud_cover",
    }
    out = {}
    for key, attr in mapping.items():
        value = getattr(log, attr, None)
        if value is not None:
            out[key] = round(float(value), 2)
    if out and getattr(log, "timestamp", None):
        out["observed_at"] = log.timestamp.isoformat()
    return out or None


def _enum_val(v):
    return v.value if hasattr(v, "value") else v


def _iso(v):
    return v.isoformat() if v else None


async def resolve_notification_context(db: AsyncSession, notif: Any, *, is_customer: bool, user_id: str) -> dict:
    """
    Trả về {order, mission, drone, evidence, details}. `details` luôn có đủ STANDARD_KEYS (None nếu không có).
    """
    from app.modules.fleet.models import Drone, WorkOrder
    from app.modules.missions.models import Mission, MissionLeg, Order, TelemetryLog
    from app.modules.system.models import EvidencePhoto, Hub

    stored: dict = dict(notif.payload or {})

    # ── Resolve mission / order ────────────────────────────────────────────────
    mission = order = None
    mission_ref = stored.get("mission_id") or notif.mission_id
    if mission_ref:
        mission = await db.get(Mission, str(mission_ref))
        if not mission:
            order = await db.get(Order, str(mission_ref))
    order_ref = stored.get("order_id")
    if order_ref and not order:
        order = await db.get(Order, str(order_ref))
    if not order and mission and mission.order_id:
        order = await db.get(Order, mission.order_id)
    if not order and not mission:
        for text_value in (notif.reference_id, notif.title, notif.message):
            m = _ORDER_CODE_RE.search(text_value or "")
            if m:
                order = await db.get(Order, m.group(1).upper())
                if order:
                    break

    if is_customer:
        if order and str(order.customer_id) != str(user_id):
            order = None
        if mission and str(mission.customer_id) != str(user_id):
            mission = None

    hub_cache: dict = {}

    async def hub_name(hub_id):
        if not hub_id:
            return None
        if hub_id not in hub_cache:
            hub = await db.get(Hub, int(hub_id))
            hub_cache[hub_id] = hub.name if hub else f"Hub #{hub_id}"
        return hub_cache[hub_id]

    # ── Cards ──────────────────────────────────────────────────────────────────
    order_info = None
    if order:
        order_info = {
            "id": order.id, "status": _enum_val(order.status), "delivery_mode": _enum_val(order.delivery_mode),
            "package_label": order.package_label, "payload_kg": order.payload_kg,
            "origin_hub_name": await hub_name(order.origin_hub_id),
            "destination_hub_name": await hub_name(order.destination_hub_id),
            "estimated_arrival": _iso(order.estimated_window_end),
            "receiver_name": order.receiver_name, "is_aging_priority": bool(order.is_aging_priority),
        }
    mission_info = None
    if mission:
        mission_info = {
            "id": mission.id, "status": _enum_val(mission.status), "handling_status": _enum_val(mission.handling_status),
            "order_id": mission.order_id, "origin_hub_name": await hub_name(mission.origin_hub_id),
            "destination_hub_name": await hub_name(mission.destination_hub_id),
            "scheduled_time": _iso(mission.scheduled_time), "arrived_at": _iso(mission.arrived_at),
        }

    drone_id = stored.get("drone_id") or notif.drone_id or (str(mission.drone_id) if mission and mission.drone_id else None)
    drone_info = None
    if drone_id and not is_customer:
        drone = await db.get(Drone, str(drone_id))
        if drone:
            drone_info = {
                "id": drone.id, "name": drone.name, "model": drone.model, "status": _enum_val(drone.status),
                "battery_level_pct": drone.battery_level_pct, "current_hub_name": await hub_name(drone.current_hub_id),
            }

    # ── Work order (checklist + ảnh) ───────────────────────────────────────────
    work_order_id = stored.get("work_order_id") or notif.work_order_id
    work_order = await db.get(WorkOrder, int(work_order_id)) if (work_order_id and not is_customer) else None

    # ── Battery / hubs ─────────────────────────────────────────────────────────
    battery_id = stored.get("battery_id")
    relay_names: list[str] = []
    if mission:
        battery_id = battery_id or mission.battery_id
        legs = (await db.execute(
            select(MissionLeg).where(MissionLeg.mission_id == str(mission.id)).order_by(MissionLeg.sequence_no.asc())
        )).scalars().all()
        for leg in legs:
            if leg.to_hub_id and leg.to_hub_id != mission.destination_hub_id:
                name = await hub_name(leg.to_hub_id)
                if name and name not in relay_names:
                    relay_names.append(name)
    if not battery_id and work_order:
        battery_id = work_order.battery_id

    event_hub = stored.get("hub_name")
    if not event_hub:
        if mission and mission.arrived_at and mission.destination_hub_id:
            event_hub = await hub_name(mission.destination_hub_id)
        elif mission:
            event_hub = await hub_name(mission.origin_hub_id)
        elif order:
            event_hub = await hub_name(order.origin_hub_id)

    # ── Weather evidence ───────────────────────────────────────────────────────
    weather = stored.get("weather_evidence")
    is_weather_event = str(notif.reference_id or "").upper().startswith("WEATHER_") or "weather" in (notif.message or "").lower()
    if not weather and mission and is_weather_event:
        log = (await db.execute(
            select(TelemetryLog).where(TelemetryLog.mission_id == str(mission.id))
            .order_by(TelemetryLog.timestamp.desc()).limit(1)
        )).scalars().first()
        weather = weather_evidence_from_telemetry(log)

    # ── Evidence photos (3 nguồn) ──────────────────────────────────────────────
    from app.modules.evidence.router import EVIDENCE_STAGES
    evidence: list[dict] = []
    seen: set[str] = set()
    attached = list(notif.image_urls or [])
    if stored.get("proof_image_url"):
        attached.insert(0, stored["proof_image_url"])

    def add(url, stage, label, note=None, created_at=None, checklist=None):
        if not url or url in seen or not isinstance(url, str):
            return
        seen.add(url)
        evidence.append({
            "id": None, "stage": stage, "stage_label": label, "url": url, "note": note,
            "created_at": created_at, "checklist": checklist or None,
            "from_this_notification": url in attached,
        })

    conds = []
    if order:
        conds.append(EvidencePhoto.order_id == order.id)
    if mission:
        conds.append(EvidencePhoto.mission_id == str(mission.id))
    if drone_id and not is_customer:
        conds.append(EvidencePhoto.drone_id == str(drone_id))
    if work_order_id and not is_customer:
        conds.append(EvidencePhoto.work_order_id == int(work_order_id))
    if conds:
        q = select(EvidencePhoto).where(or_(*conds))
        if is_customer:
            q = q.where(EvidencePhoto.stage.in_([s for s, (_, vis, _) in EVIDENCE_STAGES.items() if vis]))
        for p in (await db.execute(q.order_by(EvidencePhoto.created_at.asc()).limit(100))).scalars().all():
            add(p.url, p.stage, EVIDENCE_STAGES.get(p.stage, (p.stage,))[0], p.note, _iso(p.created_at))

    if order:  # Order.proof_images_json (Mục 8): ảnh các mốc vòng đời của đơn
        for entry in (order.proof_images_json or []):
            if isinstance(entry, dict) and (not mission or not entry.get("mission_id") or str(entry["mission_id"]) == str(mission.id)):
                stage = str(entry.get("stage") or "ORDER_PROOF")
                add(entry.get("proof_image_url"), stage, stage.replace("_", " ").title(), entry.get("note"),
                    entry.get("recorded_at"), entry.get("checklist"))
    if work_order:
        for entry in (work_order.proof_images_json or []):
            url = entry.get("proof_image_url") if isinstance(entry, dict) else entry
            add(url, "WORK_ORDER", "Work order proof", entry.get("note") if isinstance(entry, dict) else None)
        for entry in (work_order.parts_replaced_proof_json or []):
            url = entry.get("proof_image_url") if isinstance(entry, dict) else entry
            add(url, "PART_REPLACEMENT", "Component replaced", entry.get("note") if isinstance(entry, dict) else None)
    for url in attached:
        add(url, "NOTIFICATION", "Attached to notification")

    # ── Checklist ──────────────────────────────────────────────────────────────
    checklist = stored.get("checklist")
    if not checklist and work_order and work_order.inspection_items_json:
        checklist = work_order.inspection_items_json
    if not checklist:
        checklist = next((e["checklist"] for e in reversed(evidence) if e.get("checklist") and e.get("from_this_notification")), None) \
            or next((e["checklist"] for e in reversed(evidence) if e.get("checklist")), None)

    proof_image_url = stored.get("proof_image_url") or (attached[0] if attached else None) or (evidence[-1]["url"] if evidence else None)

    details = {
        "event": stored.get("event") or (str(notif.reference_id).split("_")[0] if notif.reference_id else None),
        "order_id": order.id if order else None,
        "mission_id": str(mission.id) if mission else (str(mission_ref) if mission_ref and not order else None),
        "hub_name": event_hub,
        "relay_hub_name": stored.get("relay_hub_name") or (", ".join(relay_names) if relay_names else None),
        "drone_id": str(drone_id) if drone_id else None,
        "battery_id": battery_id,
        "work_order_id": int(work_order_id) if work_order_id else None,
        "weather_evidence": weather,
        "checklist": checklist,
        "proof_image_url": proof_image_url,
        "note": stored.get("note"),
    }
    if is_customer:
        for key in _STAFF_ONLY_KEYS:
            details[key] = None
        for item in evidence:
            item["checklist"] = None
    return {"order": order_info, "mission": mission_info, "drone": drone_info, "evidence": evidence, "details": details}
