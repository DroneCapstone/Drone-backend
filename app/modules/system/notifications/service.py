"""
Notification service: bộ helper phát thông báo CHUẨN theo mốc vòng đời + dựng chi tiết thông báo.

Phát thông báo (không commit, caller tự commit):
    notify_origin_received(...)        Nhận hàng tại Hub gốc
    notify_relay_arrival(...)          Drone đáp Relay Hub
    notify_battery_swap(...)           Thay pin tại Relay Hub
    notify_next_leg_takeoff(...)       Cất cánh chặng tiếp theo
    notify_destination_landing(...)    Hạ cánh Hub đích
    notify_customer_pickup(...)        Khách nhận hàng
    notify_route_change(...)           Đổi route / đền bù do Thời tiết hoặc Operator
    notify_drone_status_change(...)    Đổi trạng thái Drone
    notify_work_order_completed(...)   Hoàn tất Work Order
    notify_part_replacement(...)       Thay linh kiện

Dựng chi tiết (GET /notifications/{id}):
    build_notification_detail(db, notif, user) -> dict
        = payload đã lưu + Order/Mission/Drone + ActivityLog.details_json + Mission.checkpoints_json
          + WorkOrder.inspection_items_json + telemetry thời tiết.
"""
from __future__ import annotations

import zlib
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import get_vn_datetime
from app.modules.system.models import ActivityLog, Hub, Notification, NotificationType
from app.shared.notification_payload import (
    make_payload,
    resolve_notification_context,
)

# ── Stage registry ─────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class StageSpec:
    label: str
    notif_type: NotificationType
    audience: tuple[str, ...]            # customer | operators | admins | tech_origin | tech_relay | tech_destination
    customer_visible: bool
    hub_role: Optional[str] = None       # ORIGIN | RELAY | DESTINATION
    log_stages: tuple[str, ...] = ()     # ActivityLog.details_json.stage / action tương ứng


MS, MA, SA = NotificationType.MISSION_STATUS, NotificationType.MAINTENANCE, NotificationType.SYSTEM_ALERT

STAGES: dict[str, StageSpec] = {
    "ORIGIN_RECEIVED":      StageSpec("Package received at origin hub", MS, ("customer", "operators"), True, "ORIGIN",
                                      ("PACKAGE_RECEIVED_AT_ORIGIN_HUB",)),
    "RELAY_ARRIVAL":        StageSpec("Drone arrived at relay hub", MS, ("customer", "operators", "tech_relay"), True, "RELAY",
                                      ("RELAY_ARRIVAL", "PACKAGE_ARRIVED_AT_RELAY_HUB")),
    "BATTERY_SWAP":         StageSpec("Battery swapped at relay hub", MS, ("operators", "tech_relay"), False, "RELAY",
                                      ("BATTERY_INSTALLED_ON_DRONE", "BATTERY_SWAPPED", "BATTERY_INSTALLED")),
    "NEXT_LEG_TAKEOFF":     StageSpec("Drone took off for the next leg", MS, ("customer", "operators"), True, "RELAY",
                                      ("PACKAGE_LOADED_TO_DRONE", "DISPATCH_LEG")),
    "DESTINATION_LANDING":  StageSpec("Drone landed at destination hub", MS, ("customer", "operators", "tech_destination"), True, "DESTINATION",
                                      ("PACKAGE_UNLOADED_FROM_DRONE",)),
    "CUSTOMER_PICKUP":      StageSpec("Package handed to recipient", MS, ("customer", "operators"), True, "DESTINATION",
                                      ("CUSTOMER_PICKUP_CONFIRMED", "CUSTOMER_PICKUP", "PACKAGE_HANDED_TO_RECIPIENT")),
    "ROUTE_CHANGE":         StageSpec("Flight route changed", SA, ("customer", "operators", "tech_origin", "tech_destination"), True, None,
                                      ("ROUTE_OVERRIDE", "ROUTE_CHANGE")),
    "COMPENSATION":         StageSpec("Compensation issued", NotificationType.PAYMENT, ("customer", "operators", "admins"), True, None, ()),
    "DRONE_STATUS_CHANGE":  StageSpec("Drone status changed", MA, ("operators", "admins"), False, None, ("DRONE_STATUS_CHANGED",)),
    "WORK_ORDER_COMPLETED": StageSpec("Work order completed", MA, ("operators", "admins"), False, None, ("INSPECTION_COMPLETED",)),
    "PART_REPLACEMENT":     StageSpec("Component replaced", MA, ("operators", "admins"), False, None, ("INSPECTION_COMPLETED", "PART_REPLACED")),
}

STAFF_ONLY_KEYS = ("drone_id", "battery_id", "work_order_id", "checklist")


# ── Recipients ─────────────────────────────────────────────────────────────────

async def _hub_name(db: AsyncSession, hub_id: Any) -> Optional[str]:
    if not hub_id:
        return None
    hub = await db.get(Hub, int(hub_id))
    return hub.name if hub else f"Hub #{hub_id}"


async def _technicians_at(db: AsyncSession, hub_ids: Iterable[Any]) -> list[str]:
    from app.modules.auth.models import ROLE_NAME_TO_ID, User
    from app.shared.roles import UserRole

    ids = [int(h) for h in hub_ids if h]
    role_id = ROLE_NAME_TO_ID.get(UserRole.TECHNICIAN)
    if not ids or not role_id:
        return []
    res = await db.execute(select(User.id).where(User.role_id == role_id, User.is_active == True, User.hub_id.in_(ids)))  # noqa: E712
    return [str(x) for x in res.scalars().all()]


async def resolve_audience(
    db: AsyncSession, audience: Iterable[str], *, customer_id: Optional[str], hub_ids: dict[str, Any],
) -> dict[str, str]:
    """Trả về {user_id: 'customer'|'staff'} cho các nhóm nhận."""
    from app.shared.workers import get_admin_ids, get_operator_ids

    out: dict[str, str] = {}
    aud = set(audience)
    if "operators" in aud:
        for uid in await get_operator_ids(db):
            out[str(uid)] = "staff"
    if "admins" in aud:
        for uid in await get_admin_ids(db):
            out[str(uid)] = "staff"
    tech_hubs = [hub_ids.get(k) for k in ("origin", "relay", "destination")
                 if f"tech_{k}" in aud]
    for uid in await _technicians_at(db, tech_hubs):
        out[uid] = "staff"
    if "customer" in aud and customer_id:
        out[str(customer_id)] = "customer"
    return out


# ── Core emitter ───────────────────────────────────────────────────────────────

async def notify_stage(
    db: AsyncSession,
    stage: str,
    *,
    order: Any = None,
    mission: Any = None,
    title: Optional[str] = None,
    message: Optional[str] = None,
    customer_message: Optional[str] = None,
    hub_id: Any = None,
    hub_name: Optional[str] = None,
    hub_role: Optional[str] = None,
    relay_hub_id: Any = None,
    drone_id: Any = None,
    battery_id: Optional[str] = None,
    work_order_id: Optional[int] = None,
    weather_snapshot: Optional[dict] = None,
    checklist: Optional[list] = None,
    proof_image_url: Optional[str] = None,
    note: Optional[str] = None,
    audience: Optional[Iterable[str]] = None,
    exclude_user_ids: Iterable[str] = (),
    dedup_key: Optional[str] = None,
    created_at=None,
) -> int:
    """
    Phát 1 thông báo chuẩn tới các nhóm nhận của `stage`. Customer nhận bản đã lược bỏ drone/battery/work order/checklist.
    Trả về số Notification đã tạo (bỏ qua người đã nhận cùng `dedup_key`).
    """
    spec = STAGES[stage]
    order_id = getattr(order, "id", None) or getattr(mission, "order_id", None)
    mission_id = str(mission.id) if mission is not None else None
    customer_id = getattr(order, "customer_id", None) or getattr(mission, "customer_id", None)
    drone_id = drone_id if drone_id is not None else getattr(mission, "drone_id", None)
    battery_id = battery_id or getattr(mission, "battery_id", None)
    role = hub_role or spec.hub_role

    origin_hub_id = getattr(mission, "origin_hub_id", None) or getattr(order, "origin_hub_id", None)
    dest_hub_id = getattr(mission, "destination_hub_id", None) or getattr(order, "destination_hub_id", None)
    if hub_id is None:
        hub_id = {"ORIGIN": origin_hub_id, "DESTINATION": dest_hub_id, "RELAY": relay_hub_id}.get(role)
    hub_label = hub_name or await _hub_name(db, hub_id)

    recipients = await resolve_audience(
        db, audience if audience is not None else spec.audience, customer_id=customer_id,
        hub_ids={"origin": origin_hub_id, "destination": dest_hub_id, "relay": relay_hub_id or hub_id},
    )
    for uid in exclude_user_ids:
        recipients.pop(str(uid), None)
    if not recipients:
        return 0

    ref_id = f"{stage}_{order_id or mission_id or drone_id or work_order_id}" + (f"_{dedup_key}" if dedup_key else "")
    existing = set(str(x) for x in (await db.execute(
        select(Notification.user_id).where(Notification.reference_id == ref_id, Notification.user_id.in_(list(recipients)))
    )).scalars().all())

    subject = f"Order #{order_id}" if order_id else (f"Mission #{mission_id}" if mission_id else (f"Drone #{drone_id}" if drone_id else "Event"))
    where = f" at {hub_label}" if hub_label else ""
    staff_msg = message or f"{spec.label}{where} — {subject}." + (f" {note}" if note else "")
    cust_msg = customer_message or message or f"{spec.label}{where} — {subject}." + (f" {note}" if note else "")
    now = created_at or get_vn_datetime()

    full_payload = make_payload(
        stage, stage=stage, hub_role=role, order_id=order_id, mission_id=mission_id, hub_name=hub_label,
        relay_hub_name=hub_label if role == "RELAY" else None, drone_id=drone_id, battery_id=battery_id,
        work_order_id=work_order_id, weather_evidence=weather_snapshot, checklist=checklist,
        proof_image_url=proof_image_url, note=note,
    )
    image_urls = [full_payload["proof_image_url"]] if full_payload.get("proof_image_url") else None

    count = 0
    for uid, kind in recipients.items():
        if uid in existing:
            continue
        is_customer = kind == "customer"
        if is_customer and not spec.customer_visible:
            continue
        payload = {k: v for k, v in full_payload.items() if not (is_customer and k in STAFF_ONLY_KEYS)}
        db.add(Notification(
            user_id=uid,
            title=title or f"{spec.label}{where}",
            message=cust_msg if is_customer else staff_msg,
            notifications_type=spec.notif_type,
            reference_id=ref_id,
            mission_id=mission_id,
            drone_id=None if is_customer or drone_id is None else str(drone_id),
            work_order_id=None if is_customer else work_order_id,
            image_urls=image_urls,
            payload=payload,
            created_at=now,
        ))
        count += 1
    return count


# ── Thin wrappers theo từng mốc ────────────────────────────────────────────────

async def notify_origin_received(db, *, order, mission=None, **kw) -> int:
    return await notify_stage(db, "ORIGIN_RECEIVED", order=order, mission=mission, **kw)


async def notify_relay_arrival(db, *, mission, order=None, relay_hub_id, **kw) -> int:
    return await notify_stage(db, "RELAY_ARRIVAL", order=order, mission=mission, relay_hub_id=relay_hub_id,
                              hub_id=relay_hub_id, dedup_key=str(relay_hub_id), **kw)


async def notify_battery_swap(db, *, mission, relay_hub_id, old_battery_id=None, new_battery_id=None, **kw) -> int:
    note = f"Battery {old_battery_id} → {new_battery_id}" if (old_battery_id or new_battery_id) else None
    return await notify_stage(db, "BATTERY_SWAP", mission=mission, relay_hub_id=relay_hub_id, hub_id=relay_hub_id,
                              battery_id=new_battery_id, note=note, dedup_key=f"{relay_hub_id}_{new_battery_id}", **kw)


async def notify_next_leg_takeoff(db, *, mission, leg_sequence: int, total_legs: int, from_hub_id=None, **kw) -> int:
    return await notify_stage(db, "NEXT_LEG_TAKEOFF", mission=mission, hub_id=from_hub_id, relay_hub_id=from_hub_id,
                              note=f"Leg {leg_sequence}/{total_legs}", dedup_key=str(leg_sequence), **kw)


async def notify_destination_landing(db, *, mission, order=None, **kw) -> int:
    return await notify_stage(db, "DESTINATION_LANDING", order=order, mission=mission, **kw)


async def notify_customer_pickup(db, *, order, mission=None, **kw) -> int:
    return await notify_stage(db, "CUSTOMER_PICKUP", order=order, mission=mission, **kw)


async def notify_route_change(db, *, mission, reason: str, source: str = "OPERATOR",
                              weather_snapshot: Optional[dict] = None, new_hub_name: Optional[str] = None,
                              new_eta=None, **kw) -> int:
    """
    source = "WEATHER" | "OPERATOR". Với WEATHER luôn kèm weather_snapshot (nếu không truyền sẽ lấy telemetry mới nhất).
    """
    src = source.upper()
    snapshot = weather_snapshot
    if src == "WEATHER" and not snapshot:
        from app.modules.missions.models import TelemetryLog
        from app.shared.notification_payload import weather_evidence_from_telemetry
        log = (await db.execute(
            select(TelemetryLog).where(TelemetryLog.mission_id == str(mission.id))
            .order_by(TelemetryLog.timestamp.desc()).limit(1)
        )).scalars().first()
        snapshot = weather_evidence_from_telemetry(log)
    if snapshot is not None or src == "WEATHER":
        snapshot = {**(snapshot or {}), "reason": reason}
    cause = "weather" if src == "WEATHER" else "an operator decision"
    dest = f" to {new_hub_name}" if new_hub_name else ""
    eta = f" New estimated arrival: {new_eta.strftime('%H:%M %d/%m/%Y')}." if new_eta else ""
    msg = f"Flight #{mission.id} route changed{dest} due to {cause}: {reason}.{eta}"
    return await notify_stage(
        db, "ROUTE_CHANGE", mission=mission, title=f"Flight route changed ({src.title()})", message=msg,
        weather_snapshot=snapshot, note=reason, dedup_key=f"{src}_{zlib.crc32(reason.encode('utf-8')) % 10**6}", **kw,
    )


async def notify_compensation(db, *, order, amount: float, reason: str, **kw) -> int:
    msg = f"Compensation of {int(amount):,} VND issued for order #{order.id}. Reason: {reason}."
    return await notify_stage(db, "COMPENSATION", order=order, message=msg, note=reason,
                              dedup_key=str(int(amount)), **kw)


async def notify_drone_status_change(db, *, drone_id: str, old_status: str, new_status: str,
                                     reason: Optional[str] = None, proof_image_url: Optional[str] = None,
                                     exclude_user_ids: Iterable[str] = (), **kw) -> int:
    msg = f"Drone #{drone_id} status changed: {old_status} → {new_status}." + (f" Reason: {reason}." if reason else "")
    return await notify_stage(db, "DRONE_STATUS_CHANGE", drone_id=drone_id, message=msg, note=reason,
                              proof_image_url=proof_image_url, exclude_user_ids=exclude_user_ids,
                              dedup_key=f"{old_status}_{new_status}_{get_vn_datetime():%Y%m%d%H%M%S}", **kw)


async def notify_work_order_completed(db, *, work_order, drone_id=None, checklist=None, proof_image_url=None, **kw) -> int:
    msg = f"Work order #{work_order.id} completed" + (f" for Drone #{drone_id}." if drone_id else ".")
    return await notify_stage(db, "WORK_ORDER_COMPLETED", drone_id=drone_id or work_order.drone_id,
                              battery_id=work_order.battery_id, work_order_id=work_order.id, message=msg,
                              checklist=checklist if checklist is not None else (work_order.inspection_items_json or None),
                              proof_image_url=proof_image_url, **kw)


async def notify_part_replacement(db, *, work_order, parts_note: Optional[str] = None, proof_image_url=None, **kw) -> int:
    msg = f"Component replaced under work order #{work_order.id}." + (f" {parts_note}" if parts_note else "")
    return await notify_stage(db, "PART_REPLACEMENT", drone_id=work_order.drone_id, battery_id=work_order.battery_id,
                              work_order_id=work_order.id, message=msg, note=parts_note,
                              proof_image_url=proof_image_url, **kw)


# ── Dựng chi tiết: payload + ActivityLog + Mission.checkpoints_json + WorkOrder ─

def _log_matches(log: ActivityLog, spec: Optional[StageSpec], stage: Optional[str]) -> bool:
    d = log.details_json or {}
    names = set(spec.log_stages) if spec else set()
    if stage:
        names.add(stage)
    return str(d.get("stage") or "") in names or str(log.action or "") in names


async def build_notification_detail(db: AsyncSession, notif: Notification, *, is_customer: bool, user_id: str) -> dict:
    """Trả về {order, mission, drone, evidence, details} với details đã được làm giàu từ ActivityLog/checkpoints."""
    from app.modules.missions.models import Mission

    ctx = await resolve_notification_context(db, notif, is_customer=is_customer, user_id=user_id)
    d = ctx["details"]
    stored = notif.payload or {}
    stage = stored.get("stage") or stored.get("event") or d.get("event")
    spec = STAGES.get(str(stage)) if stage else None
    d["stage"] = stage
    d["stage_label"] = spec.label if spec else None
    d["hub_role"] = stored.get("hub_role") or (spec.hub_role if spec else None)

    mission = await db.get(Mission, d["mission_id"]) if d.get("mission_id") else None

    # ── ActivityLog: tìm log đúng mốc cho order / mission / drone / battery / work order ──
    conds = []
    if d.get("order_id"):
        conds.append(and_(ActivityLog.resource_type == "order", ActivityLog.resource_id == d["order_id"]))
    if d.get("mission_id"):
        conds.append(and_(ActivityLog.resource_type == "mission", ActivityLog.resource_id == d["mission_id"]))
    if d.get("drone_id") and not is_customer:
        conds.append(and_(ActivityLog.resource_type == "drone", ActivityLog.resource_id == d["drone_id"]))
    if d.get("battery_id") and not is_customer:
        conds.append(and_(ActivityLog.resource_type == "battery", ActivityLog.resource_id == d["battery_id"]))
    matched: Optional[ActivityLog] = None
    if conds:
        logs = (await db.execute(
            select(ActivityLog).where(or_(*conds)).order_by(ActivityLog.created_at.desc()).limit(60)
        )).scalars().all()
        # Ưu tiên log gần thời điểm thông báo nhất và đúng mốc
        for log in logs:
            if _log_matches(log, spec, str(stage) if stage else None):
                if notif.mission_id and (log.details_json or {}).get("mission_id") not in (None, notif.mission_id, str(notif.mission_id)):
                    continue
                matched = log
                break
    log_details = (matched.details_json or {}) if matched else {}
    if matched:
        d["activity_log"] = {
            "id": matched.id, "action": matched.action, "description": matched.description,
            "created_at": matched.created_at.isoformat() if matched.created_at else None,
            "has_image": bool(log_details.get("has_image") or log_details.get("proof_image_url")),
        }
        if not d.get("hub_name") and log_details.get("hub_id"):
            d["hub_name"] = await _hub_name(db, log_details["hub_id"])
        if not d.get("proof_image_url"):
            d["proof_image_url"] = log_details.get("proof_image_url") or log_details.get("parts_replaced_proof_url")
        if not d.get("checklist") and not is_customer:
            d["checklist"] = log_details.get("inspection_items") or log_details.get("checklist") or d.get("checklist")
        if not d.get("battery_id") and not is_customer:
            d["battery_id"] = log_details.get("installed_battery_id") or log_details.get("battery_id")

    # ── Mission.checkpoints_json: hub theo vai trò + thông tin đổi route ───────
    if mission is not None:
        cps = [c for c in (mission.checkpoints_json or []) if isinstance(c, dict)]
        hub_cps = [c for c in cps if c.get("hub_id") and c.get("passed_at")]
        role = d.get("hub_role")
        pick = None
        if role == "ORIGIN":
            pick = next((c for c in hub_cps if c["hub_id"] == mission.origin_hub_id), None)
        elif role == "DESTINATION":
            pick = next((c for c in reversed(hub_cps) if c["hub_id"] == mission.destination_hub_id), None)
        elif role == "RELAY":
            pick = next((c for c in reversed(hub_cps) if c["hub_id"] not in (mission.origin_hub_id, mission.destination_hub_id)), None)
        if pick:
            d["hub_name"] = d.get("hub_name") or pick.get("hub_name")
            d["hub_passed_at"] = pick.get("passed_at")
        override = next((c for c in cps if c.get("selected_strategy_code") or c.get("reason_type")), None)
        if override and stage == "ROUTE_CHANGE":
            d["route_change"] = {k: override.get(k) for k in
                                 ("reason_type", "selected_strategy_code", "reason", "note") if override.get(k) is not None}
            if not d.get("weather_evidence") and isinstance(override.get("weather_snapshot"), dict):
                d["weather_evidence"] = override["weather_snapshot"]

    if not d.get("weather_evidence") and isinstance(log_details.get("weather_snapshot"), dict):
        d["weather_evidence"] = log_details["weather_snapshot"]
    d["weather_snapshot"] = d.get("weather_evidence")   # alias theo tên chuẩn mới

    if is_customer:
        for key in STAFF_ONLY_KEYS:
            d[key] = None
        d.pop("activity_log", None)
    ctx["details"] = d
    return ctx
