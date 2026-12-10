from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, cast, String, and_, func
from datetime import datetime, timezone
from typing import Optional
from pydantic import BaseModel
from app.core.timezone import get_vn_naive_datetime

from app.database.db import get_async_db
from app.shared.dependencies import RoleChecker, CurrentUser, get_current_user
from app.shared.roles import UserRole
from app.modules.missions.models import (
    Mission,
    HandlingStatus,
    MissionStatus,
    Order,
    OrderStatus,
    PaymentStatus,
)
from app.modules.missions.schemas import OrderProofImageCreate, build_order_proof_image_entry
from app.shared.image_storage import normalize_and_store_image
from app.modules.system.models import Hub
from app.modules.fleet.models import Drone, Battery, batteries_status
from app.modules.auth.models import User
from sqlalchemy.orm import aliased as _sa_aliased
OriginHub = _sa_aliased(Hub, flat=True)

# Bảng tra cứu mặc định (khớp 100% với 3 loại Drone và 3 loại Pin thực tế trong Database)
DRONE_BATTERY_COMPATIBILITY = {
    "DJI Matrice 100": ["DJI TB48D"],
    "Aurelia X6 Pro": ["Aurelia UltraPower 12S"],
    "DJI FlyCart 15 Heavy": ["DJI DB2000"],
}


async def get_compatible_battery_models(db: AsyncSession, drone_model: Optional[str]) -> list[str]:
    """Truy vấn trực tiếp từ Database để lấy danh sách dòng pin (battery_model) tương thích với model của Drone."""
    if not drone_model:
        return []
    stmt = (
        select(Battery.battery_model)
        .join(Drone, Battery.drone_id == Drone.id)
        .where(
            and_(
                Drone.model == drone_model,
                Battery.battery_model.is_not(None)
            )
        )
        .distinct()
    )
    res = await db.execute(stmt)
    db_models = [r for r in res.scalars().all() if r]
    if db_models:
        return db_models
    return DRONE_BATTERY_COMPATIBILITY.get(drone_model, [drone_model])


class PrepareBatteryRequest(BaseModel):
    battery_id: Optional[str] = None


router = APIRouter()

missions_router = APIRouter(
    prefix="/technician/missions",
    tags=["Missions"]
)

deliveries_router = APIRouter(
    prefix="/technician/deliveries",
    tags=["Missions"]
)

allow_technician = RoleChecker([UserRole.TECHNICIAN, UserRole.ADMIN])
allow_admin_or_operator = RoleChecker([UserRole.OPERATOR, UserRole.ADMIN])


@missions_router.get("/")
def get_technician_missions():
    return {"message": "This is technician endpoint for missions"}


async def get_mission_by_order_id(db: AsyncSession, orderId: str):
    clean_id = (orderId or "").strip()
    # orderId could be a mission ID or an order ID. We check both, prioritizing latest mission (loại trừ mission đã CANCELLED).
    result = await db.execute(
        select(Mission)
        .where(
            ((Mission.order_id == clean_id) | (Mission.id == clean_id)),
            Mission.status != MissionStatus.CANCELLED,
        )
        .order_by(Mission.id.desc())
    )
    mission = result.scalars().first()
    if not mission:
        from sqlalchemy import func
        result = await db.execute(
            select(Mission)
            .where(
                (
                    (func.upper(func.trim(Mission.order_id)) == clean_id.upper())
                    | (func.upper(func.trim(Mission.id)) == clean_id.upper())
                ),
                Mission.status != MissionStatus.CANCELLED,
            )
            .order_by(Mission.id.desc())
        )
        mission = result.scalars().first()
    if not mission and clean_id:
        # Hỗ trợ tìm Mission theo đơn gộp phụ (lưu trong checkpoints_json -> bundled_orders)
        from app.modules.missions.bundle_service import extract_mission_bundle_info
        cand_res = await db.execute(
            select(Mission)
            .where(
                Mission.status != MissionStatus.CANCELLED,
                cast(Mission.checkpoints_json, String).ilike(f'%"{clean_id}"%'),
            )
            .order_by(Mission.id.desc())
            .limit(10)
        )
        clean_upper = clean_id.upper()
        for cand_m in cand_res.scalars().all():
            b_ids = [str(x).strip().upper() for x in (extract_mission_bundle_info(cand_m).get("bundled_order_ids") or [])]
            if clean_upper in b_ids:
                mission = cand_m
                break
    if not mission:
        raise HTTPException(status_code=404, detail="Mission not found")
    return mission


from app.modules.missions.schemas import MissionResponse


@deliveries_router.get("/outbound")
async def get_outbound_deliveries(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Lấy danh sách kiện hàng chờ gửi đi tại origin hub.
    Flow mới: query từ Order (payment_status=PAID), không cần có Mission.
    Hiển thị từ lúc KH thanh toán xong cho đến khi drone cất cánh, kèm đầy đủ thông tin Drone & Pin.
    Lưu ý (Issue #1 & #2):
    - Trường `id` luôn trả về `order_id` để FE gọi `/outbound/{orderId}/receive` không bị lỗi 404.
    - Khi đơn hàng chưa được Technician xác nhận nhận tại Hub (`order_status != AT_HUB`),
      không trả về thông tin Mission/Drone/Pin (tránh hiển thị mission/drone khi đơn còn AWAITING_DROP_OFF).
    """
    import traceback
    try:
        query = (
            select(
                Order.id.label("order_id"),
                Order.status.label("order_status"),
                Order.payment_status.label("payment_status"),
                Order.origin_hub_id.label("origin_hub_id"),
                Order.origin_received_at.label("origin_received_at"),
                Order.package_label,
                Order.package_type,
                Order.payload_kg,
                Order.delivery_mode,
                Order.created_at,
                Order.receiver_phone,
                Order.proof_images_json.label("proof_images_json"),
                Hub.name.label("destination_hub_name"),
                Mission.id.label("mission_id"),
                Mission.status.label("mission_status"),
                Mission.handling_status.label("handling_status"),
                Mission.checkpoints_json.label("mission_checkpoints_json"),
                Drone.id.label("drone_id"),
                Drone.name.label("drone_name"),
                Drone.model.label("drone_model"),
                Battery.id.label("battery_id"),
                Battery.serial_number.label("battery_serial"),
                Battery.battery_model.label("battery_model"),
            )
            .outerjoin(Hub, Order.destination_hub_id == Hub.id)
            .outerjoin(
                Mission,
                and_(
                    Mission.order_id == Order.id,
                    Mission.status.in_([
                        MissionStatus.SCHEDULED,
                        MissionStatus.FLYING,
                    ])
                )
            )
            .outerjoin(Drone, Mission.drone_id == Drone.id)
            .outerjoin(Battery, Mission.battery_id == Battery.id)
            .where(
                Order.payment_status == PaymentStatus.PAID,
                Order.status.in_([
                    OrderStatus.PENDING,
                    OrderStatus.AWAITING_DROP_OFF,
                    OrderStatus.AT_HUB,
                ])
            )
        )

        if user.hub_id and str(user.hub_id).isdigit():
            query = query.where(Order.origin_hub_id == int(user.hub_id))

        result = await db.execute(query.order_by(Order.created_at.desc(), Mission.id.desc()))
        rows = result.all()

        # Map các đơn gộp phụ đang AT_HUB tới đúng Mission/Drone/Pin của chuyến bay gộp
        from types import SimpleNamespace as _SNS
        from app.modules.missions.models import MissionLeg, MissionLegStatus
        from app.modules.missions.bundle_service import extract_mission_bundle_info

        secondary_bundle_map: dict[str, dict] = {}
        bundled_active_res = await db.execute(
            select(
                Mission.id.label("mission_id"),
                Mission.order_id.label("primary_order_id"),
                Mission.status.label("mission_status"),
                Mission.handling_status.label("handling_status"),
                Mission.checkpoints_json.label("checkpoints_json"),
                Drone.id.label("drone_id"),
                Drone.name.label("drone_name"),
                Drone.model.label("drone_model"),
                Battery.id.label("battery_id"),
                Battery.serial_number.label("battery_serial"),
                Battery.battery_model.label("battery_model"),
            )
            .outerjoin(Drone, Mission.drone_id == Drone.id)
            .outerjoin(Battery, Mission.battery_id == Battery.id)
            .where(
                Mission.status.in_([MissionStatus.SCHEDULED, MissionStatus.FLYING]),
                cast(Mission.checkpoints_json, String).ilike('%"bundled_orders"%'),
            )
            .order_by(Mission.id.desc())
        )
        bundled_rows = bundled_active_res.all()
        bundled_mids = list(dict.fromkeys(brow.mission_id for brow in bundled_rows if brow.mission_id))
        bundled_legs_by_mid: dict[str, list[MissionLeg]] = {}
        if bundled_mids:
            bl_res = await db.execute(
                select(MissionLeg)
                .where(MissionLeg.mission_id.in_(bundled_mids))
                .order_by(MissionLeg.mission_id, MissionLeg.sequence_no)
            )
            for lg in bl_res.scalars().all():
                bundled_legs_by_mid.setdefault(lg.mission_id, []).append(lg)

        for brow in bundled_rows:
            b_meta = extract_mission_bundle_info(
                _SNS(order_id=brow.primary_order_id, checkpoints_json=brow.checkpoints_json)
            )
            m_legs = bundled_legs_by_mid.get(brow.mission_id, [])
            for sec_oid in b_meta.get("secondary_order_ids") or []:
                if sec_oid not in secondary_bundle_map:
                    secondary_bundle_map[sec_oid] = {
                        "mission_id": brow.mission_id,
                        "mission_status": brow.mission_status,
                        "handling_status": brow.handling_status,
                        "drone_id": brow.drone_id,
                        "drone_name": brow.drone_name,
                        "drone_model": brow.drone_model,
                        "battery_id": brow.battery_id,
                        "battery_serial": brow.battery_serial,
                        "battery_model": brow.battery_model,
                        "bundle_info": b_meta,
                        "legs": m_legs,
                    }

        seen_orders = set()
        items = []
        for row in rows:
            if row.order_id in seen_orders:
                continue
            seen_orders.add(row.order_id)

            order_status_val = row.order_status.value if hasattr(row.order_status, "value") else row.order_status
            is_at_hub = (row.order_status == OrderStatus.AT_HUB) or (str(order_status_val) == OrderStatus.AT_HUB.value)

            # Nếu đơn là đơn gộp phụ (chưa có mission.order_id trùng trực tiếp), ghép thông tin mission/drone từ chuyến bay gộp
            sec_ctx = secondary_bundle_map.get(row.order_id) if (is_at_hub and not row.mission_id) else None
            eff_mission_id = row.mission_id if row.mission_id else (sec_ctx["mission_id"] if sec_ctx else None)
            eff_m_status = row.mission_status if row.mission_id else (sec_ctx["mission_status"] if sec_ctx else None)
            eff_h_status = row.handling_status if row.mission_id else (sec_ctx["handling_status"] if sec_ctx else None)
            eff_drone_id = row.drone_id if row.mission_id else (sec_ctx["drone_id"] if sec_ctx else None)
            eff_drone_name = row.drone_name if row.mission_id else (sec_ctx["drone_name"] if sec_ctx else None)
            eff_drone_model = row.drone_model if row.mission_id else (sec_ctx["drone_model"] if sec_ctx else None)
            eff_bat_id = row.battery_id if row.mission_id else (sec_ctx["battery_id"] if sec_ctx else None)
            eff_bat_serial = row.battery_serial if row.mission_id else (sec_ctx["battery_serial"] if sec_ctx else None)
            eff_bat_model = row.battery_model if row.mission_id else (sec_ctx["battery_model"] if sec_ctx else None)

            # Bảo vệ luồng Relay Hub: với đơn gộp phụ tại Relay Hub, nếu chặng bay tới Relay Hub đó
            # CHƯA được Technician bấm Confirm Relay Arrival (leg.status != COMPLETED),
            # giữ handling_status = INCOMING và chưa trả battery_id chặng cũ để FE không nhảy sớm sang chờ Dispatch.
            if sec_ctx and row.origin_hub_id:
                incoming_to_relay = [
                    lg for lg in (sec_ctx.get("legs") or [])
                    if lg.to_hub_id == row.origin_hub_id
                ]
                if incoming_to_relay and not any(lg.status == MissionLegStatus.COMPLETED for lg in incoming_to_relay):
                    eff_h_status = HandlingStatus.INCOMING
                    eff_bat_id = None
                    eff_bat_serial = None
                    eff_bat_model = None

            if sec_ctx:
                b_info = sec_ctx["bundle_info"]
                is_secondary_bundled = True
            elif row.mission_id:
                b_info = extract_mission_bundle_info(
                    _SNS(order_id=row.order_id, checkpoints_json=row.mission_checkpoints_json)
                )
                is_secondary_bundled = False
            else:
                b_info = {"is_bundled": False, "bundled_order_ids": [row.order_id], "order_count": 1}
                is_secondary_bundled = False

            # Issue #2: Chỉ hiển thị thông tin Mission & Drone khi đơn hàng đã AT_HUB
            m_status_val = (
                eff_m_status.value if hasattr(eff_m_status, "value") else eff_m_status
            ) if is_at_hub else None
            h_status_val = (
                eff_h_status.value if hasattr(eff_h_status, "value") else eff_h_status
            ) if is_at_hub else None

            items.append({
                "id": row.order_id,
                "order_id": row.order_id,
                "order_code": row.order_id,
                "order_status": order_status_val,
                "origin_hub_id": row.origin_hub_id,
                "origin_received_at": row.origin_received_at.isoformat() if row.origin_received_at else None,
                "package_label": row.package_label,
                "package_type": row.package_type,
                "payload_kg": row.payload_kg,
                "delivery_mode": row.delivery_mode.value if hasattr(row.delivery_mode, "value") else row.delivery_mode,
                "destination_hub": row.destination_hub_name,
                "receiver_phone": row.receiver_phone,
                "mission_id": eff_mission_id if is_at_hub else None,
                "mission_code": eff_mission_id if is_at_hub else None,
                "mission_status": m_status_val,
                "status": m_status_val,
                "handling_status": h_status_val,
                "drone_id": eff_drone_id if is_at_hub else None,
                "drone": eff_drone_name if is_at_hub else None,
                "drone_model": eff_drone_model if is_at_hub else None,
                "battery_id": eff_bat_id if is_at_hub else None,
                "battery": eff_bat_serial if is_at_hub else None,
                "battery_model": eff_bat_model if is_at_hub else None,
                "is_bundled": b_info["is_bundled"] if is_at_hub else False,
                "is_secondary_bundled_order": is_secondary_bundled if is_at_hub else False,
                "bundled_order_ids": b_info["bundled_order_ids"] if is_at_hub else [row.order_id],
                "total_orders_count": b_info["order_count"] if is_at_hub else 1,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "order_proof_images": row.proof_images_json or [],
            })

        return items
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500, content={"error": str(e), "trace": traceback.format_exc()})


@deliveries_router.post("/outbound/{orderId}/receive")
async def receive_outbound_delivery(
    orderId: str,
    body: Optional[OrderProofImageCreate] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Xác nhận KH đã mang hàng đến hub gửi.
    Flow mới: update Order.status = AT_HUB, không cần có Mission.
    Hỗ trợ tìm kiếm linh hoạt theo order_id (hoặc mission_id nếu FE truyền nhầm id cũ).
    """
    from sqlalchemy import func

    clean_id = (orderId or "").strip()
    if not clean_id:
        raise HTTPException(status_code=400, detail="orderId is required")

    # 1. Tìm Order theo order_id (chính xác hoặc không phân biệt hoa thường/khoảng trắng)
    order_result = await db.execute(select(Order).where(Order.id == clean_id))
    order = order_result.scalar_one_or_none()

    if not order:
        order_result = await db.execute(
            select(Order).where(func.upper(func.trim(Order.id)) == clean_id.upper())
        )
        order = order_result.scalars().first()

    # 2. Fallback: Nếu FE truyền mission_id (ví dụ từ cache cũ trả về id = mission_id), suy ngược ra Order
    if not order:
        mission_res = await db.execute(
            select(Mission).where(
                (Mission.id == clean_id)
                | (func.upper(func.trim(Mission.id)) == clean_id.upper())
                | (func.upper(func.trim(Mission.order_id)) == clean_id.upper())
            ).order_by(Mission.id.desc())
        )
        linked_mission = mission_res.scalars().first()
        if linked_mission and linked_mission.order_id:
            order_result = await db.execute(
                select(Order).where(
                    (Order.id == linked_mission.order_id)
                    | (func.upper(func.trim(Order.id)) == linked_mission.order_id.strip().upper())
                )
            )
            order = order_result.scalars().first()

    if not order:
        raise HTTPException(status_code=404, detail=f"Order '{clean_id}' not found")

    # 3. Kiểm tra điều kiện Hub của Technician (nếu Technician được gán hub_id cụ thể)
    if user.hub_id and str(user.hub_id).isdigit() and order.origin_hub_id:
        if int(user.hub_id) != int(order.origin_hub_id):
            raise HTTPException(
                status_code=403,
                detail=f"Order {order.id} belongs to origin Hub #{order.origin_hub_id}, not Technician's Hub #{user.hub_id}."
            )

    if order.payment_status != PaymentStatus.PAID:
        raise HTTPException(status_code=400, detail="Order has not been paid")

    now = get_vn_naive_datetime()

    # Nếu đơn đã ở trạng thái AT_HUB rồi thì xử lý idempotent (không báo lỗi)
    if order.status == OrderStatus.AT_HUB:
        if not order.origin_received_at:
            order.origin_received_at = now
        if not order.origin_received_by:
            order.origin_received_by = str(user.id)
        order.updated_at = now
        await db.commit()
        return {
            "message": "Package already received at Hub",
            "order_id": order.id,
            "order_status": OrderStatus.AT_HUB.value,
            "origin_received_at": order.origin_received_at.isoformat() if order.origin_received_at else None,
        }

    if order.status not in [OrderStatus.PENDING, OrderStatus.AWAITING_DROP_OFF]:
        raise HTTPException(
            status_code=400,
            detail=f"Order is in status '{order.status.value}' and cannot be received at hub"
        )

    # Issue #2: Nếu có bất kỳ Mission nào bị tạo sớm (seed/legacy) khi đơn còn PENDING/AWAITING_DROP_OFF,
    # hủy mission tạo sớm đó và giải phóng drone/pin để Operator tạo mission chính thức sau khi AT_HUB.
    premature_missions_res = await db.execute(
        select(Mission).where(
            Mission.order_id == order.id,
            Mission.status == MissionStatus.SCHEDULED
        )
    )
    for pm in premature_missions_res.scalars().all():
        pm.status = MissionStatus.CANCELLED
        pm.handling_status = None

    order.status = OrderStatus.AT_HUB
    order.origin_received_at = now
    order.origin_received_by = str(user.id)
    order.updated_at = now

    # ── Mục 8: Log hình ảnh minh chứng PACKAGE_RECEIVED_AT_ORIGIN_HUB ────────
    if body and body.proof_image_url:
        proof_entry = build_order_proof_image_entry(
            stage="PACKAGE_RECEIVED_AT_ORIGIN_HUB",
            checklist=body.checklist,
            proof_image_url=body.proof_image_url,
            hub_id=order.origin_hub_id,
            mission_id=None,  # Chưa có mission lúc receive
            drone_id=None,
            note=body.note,
            technician_id=str(user.id),
            recorded_at=now,
        )
        
        # Thêm vào mảng proof_images_json của order (re-assign để SQLAlchemy luôn đánh dấu dirty)
        order.proof_images_json = list(order.proof_images_json or []) + [proof_entry]
        
        # Ghi log vào activity_logs với resource_type="order"
        try:
            from app.modules.system.models import ActivityLog
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="RECORD_PROOF_IMAGE",
                resource_type="order",
                resource_id=order.id,
                description=f"Recorded proof image at PACKAGE_RECEIVED_AT_ORIGIN_HUB stage",
                status="success",
                details_json={
                    "stage": "PACKAGE_RECEIVED_AT_ORIGIN_HUB",
                    "hub_id": order.origin_hub_id,
                    "has_image": bool(body.proof_image_url),
                    "checklist_items": len(body.checklist) if body.checklist else 0,
                },
                created_at=now,
            ))
        except Exception as e:
            print(f"[ACTIVITY LOG ERROR] Failed to log proof image: {e}")

    # ── Gửi Notification báo Customer & Operators: Trạm đã nhận kiện hàng ─────
    try:
        from app.modules.system.models import Notification as _Notif, NotificationType as _NT
        from app.modules.auth.models import ROLE_NAME_TO_ID as _ROLE_MAP
        from app.shared.roles import UserRole as _Role
        from app.core.timezone import get_vn_datetime as _get_vn_dt

        origin_hub = await db.get(Hub, order.origin_hub_id) if order.origin_hub_id else None
        hub_label = origin_hub.name if origin_hub else f"Hub #{order.origin_hub_id}"
        vn_now = _get_vn_dt()
        time_str = now.strftime("%H:%M:%S %d/%m/%Y")

        if order.customer_id:
            ref_cust = f"PACKAGE_RECEIVED_{order.id}"
            ex_cust = (await db.execute(
                select(_Notif.id).where(_Notif.reference_id == ref_cust).limit(1)
            )).scalar_one_or_none()
            if not ex_cust:
                db.add(_Notif(
                    user_id=str(order.customer_id),
                    title=f"Package Received #{order.id} at {hub_label}",
                    message=(
                        f"A technician at {hub_label} has received the package for order #{order.id} at {time_str}. "
                        f"Your order is now awaiting flight scheduling by an Operator."
                    ),
                    notifications_type=_NT.MISSION_STATUS,
                    reference_id=ref_cust,
                    created_at=vn_now,
                ))

        _op_role_id = _ROLE_MAP.get(_Role.OPERATOR)
        if _op_role_id:
            _ops = (await db.execute(select(User.id).where(User.role_id == _op_role_id))).scalars().all()
            for _op_id in _ops:
                db.add(_Notif(
                    user_id=_op_id,
                    title=f"Package Ready at Hub — Order #{order.id}",
                    message=(
                        f"Order #{order.id} was received by a Technician at {hub_label} at {time_str}. "
                        f"Ready for Mission Planning."
                    ),
                    notifications_type=_NT.MISSION_STATUS,
                    reference_id=f"OP_PACKAGE_RECEIVED_{order.id}",
                    created_at=vn_now,
                ))
    except Exception as _e:
        print(f"[NOTIFY RECEIVE ERROR] {_e}")

    await db.commit()
    return {
        "message": "Package received at Hub",
        "order_id": order.id,
        "order_status": OrderStatus.AT_HUB.value,
        "origin_received_at": order.origin_received_at.isoformat() if order.origin_received_at else None,
    }


@deliveries_router.post("/outbound/{orderId}/prepare-battery", summary="Install Battery for Flight Preparation")
async def prepare_battery_for_delivery(
    orderId: str,
    body: Optional[PrepareBatteryRequest] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Confirm that the Technician has selected and installed a Battery on the drone for flight preparation.
    Allowed only after the package has been received at the Hub (order.status = AT_HUB) and a Mission exists.

    Behavior:
    - If `battery_id` is provided in the request body: validates the specified battery.
    - If `battery_id` is omitted: prefers the battery pre-assigned to the Mission, or falls back to
      auto-selecting a compatible 100%-charged battery at the Hub.
    """
    from sqlalchemy import func
    clean_id = (orderId or "").strip()

    # 1. Kiểm tra Order và trạng thái nhận hàng tại Hub (theo flow mới của main)
    order_result = await db.execute(
        select(Order).where(
            (Order.id == clean_id) | (func.upper(func.trim(Order.id)) == clean_id.upper())
        )
    )
    order = order_result.scalars().first()

    if order:
        if order.status != OrderStatus.AT_HUB:
            raise HTTPException(
                status_code=400,
                detail="Package has not been received at the hub yet (AT_HUB required first)"
            )
        mission_result = await db.execute(
            select(Mission).where(
                Mission.order_id == order.id,
                Mission.status == MissionStatus.SCHEDULED
            ).order_by(Mission.id.desc()).limit(1)
        )
        mission = mission_result.scalars().first()
        if not mission:
            # Fallback tìm theo order_id nếu mission có status active khác SCHEDULED
            mission_fallback = await db.execute(
                select(Mission).where(
                    Mission.order_id == order.id,
                    Mission.status == MissionStatus.FLYING
                ).order_by(Mission.id.desc()).limit(1)
            )
            mission = mission_fallback.scalars().first()
        if not mission:
            raise HTTPException(
                status_code=400,
                detail="No mission has been created yet. An Operator must create a mission first."
            )
    else:
        # Hỗ trợ trường hợp truyền trực tiếp mission_id
        mission = await get_mission_by_order_id(db, clean_id)
        if mission.order_id:
            parent_order = await db.get(Order, mission.order_id)
            if parent_order and parent_order.status != OrderStatus.AT_HUB:
                raise HTTPException(
                    status_code=400,
                    detail="Package has not been received at the hub yet (AT_HUB required first)"
                )
        if mission.handling_status not in [None, HandlingStatus.AT_HUB, HandlingStatus.READY]:
            raise HTTPException(
                status_code=400,
                detail="Package must be in 'At hub' handling status before preparing the battery."
            )

    # 2. Validate chuyến bay đã có Drone được phân công
    if not mission.drone_id:
        raise HTTPException(
            status_code=400,
            detail="Mission does not have an assigned Drone yet. Please contact an Operator to assign a drone before preparing the battery."
        )

    drone = await db.get(Drone, mission.drone_id)
    if not drone:
        raise HTTPException(
            status_code=404,
            detail=f"Assigned drone (ID: {mission.drone_id}) for this mission does not exist."
        )

    hub_id = mission.origin_hub_id or (order.origin_hub_id if order else None)
    if not hub_id and user.hub_id and str(user.hub_id).isdigit():
        hub_id = int(user.hub_id)

    # Truy vấn trực tiếp từ Database để lấy dòng pin tương thích với model Drone
    compatible_battery_models = await get_compatible_battery_models(db, drone.model)

    # TRƯỜNG HỢP A: Technician chủ động chọn pin (FE truyền battery_id)
    if body and body.battery_id and str(body.battery_id).strip():
        target_battery_id = str(body.battery_id).strip()
        battery = await db.get(Battery, target_battery_id)
        if not battery:
            raise HTTPException(
                status_code=404,
                detail=f"Battery '{body.battery_id}' not found in the system."
            )

        # Validate Pin thuộc đúng Hub xuất phát
        if hub_id and battery.current_hub_id != hub_id:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {battery.id} is currently at Hub {battery.current_hub_id}, not at the order's origin hub (Hub {hub_id})."
            )

        # Validate tương thích giữa model Drone và model Pin
        if battery.battery_model and compatible_battery_models and battery.battery_model not in compatible_battery_models:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {battery.id} (Model: {battery.battery_model}) is incompatible with drone {drone.name} (Model: {drone.model}). Required battery model(s): {', '.join(compatible_battery_models)}."
            )

        # Validate trạng thái hoạt động của Pin (Active / Available / Ready)
        if battery.status != batteries_status.ACTIVE and str(battery.status).upper() not in ["ACTIVE", "AVAILABLE", "READY"]:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {battery.id} is not in a ready state (Status: {battery.status})."
            )

        # Validate mức sạc pin phải còn năng lượng
        if (battery.charge_level_pct or 0) <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {battery.id} is depleted (current charge: {battery.charge_level_pct}%). Please charge it or select another battery."
            )

        # Validate pin chưa bị gán cho Drone khác
        if battery.drone_id is not None and battery.drone_id != mission.drone_id:
            other_drone = await db.get(Drone, battery.drone_id)
            other_name = other_drone.name if other_drone else f"ID {battery.drone_id}"
            raise HTTPException(
                status_code=400,
                detail=f"Battery {battery.id} is currently installed on another drone ({other_name}). Please choose another available battery."
            )

    # TRƯỜNG HỢP B: FE không truyền battery_id -> Ưu tiên viên pin Operator đã chọn sẵn cho Mission (mission.battery_id),
    # nếu chưa có mới fallback tự động chọn 1 pin tương thích tại Hub
    else:
        battery = None
        if mission.battery_id:
            preassigned_bat = await db.get(Battery, str(mission.battery_id))
            if (
                preassigned_bat
                and (not hub_id or preassigned_bat.current_hub_id == hub_id or preassigned_bat.drone_id == mission.drone_id)
                and (not compatible_battery_models or not preassigned_bat.battery_model or preassigned_bat.battery_model in compatible_battery_models)
                and (preassigned_bat.status == batteries_status.ACTIVE or str(preassigned_bat.status).upper() in ["ACTIVE", "AVAILABLE", "READY"])
                and (preassigned_bat.drone_id is None or preassigned_bat.drone_id == mission.drone_id)
            ):
                battery = preassigned_bat

        if not battery:
            auto_bat_stmt = select(Battery).where(
                and_(
                    Battery.current_hub_id == hub_id,
                    Battery.battery_model.in_(compatible_battery_models),
                    Battery.charge_level_pct > 0,
                    Battery.status == batteries_status.ACTIVE,
                    (Battery.drone_id == mission.drone_id) | (Battery.drone_id.is_(None))
                )
            ).order_by(Battery.charge_level_pct.desc(), Battery.capacity_wh.desc())
            res_auto = await db.execute(auto_bat_stmt)
            battery = res_auto.scalars().first()
        if not battery:
            raise HTTPException(
                status_code=400,
                detail=f"No compatible available battery found at Hub {hub_id} for drone {drone.name} ({drone.model}). Please charge a battery or select another one."
            )

    # Validate pin chưa bị gán cho Mission đang hoạt động khác
    active_mission_stmt = select(Mission).where(
        and_(
            Mission.battery_id == battery.id,
            Mission.id != mission.id,
            Mission.status.in_([
                MissionStatus.SCHEDULED,
                MissionStatus.FLYING,
            ])
        )
    )
    res_active = await db.execute(active_mission_stmt)
    other_mission = res_active.scalars().first()
    if other_mission:
        raise HTTPException(
            status_code=400,
            detail=f"Battery {battery.id} is currently reserved by another active mission ({other_mission.id})."
        )

    # Nếu trước đó drone đang gắn viên pin khác, tháo viên pin cũ ra
    if mission.battery_id and mission.battery_id != battery.id:
        old_bat = await db.get(Battery, mission.battery_id)
        if old_bat and old_bat.drone_id == mission.drone_id:
            old_bat.drone_id = None

    # --- TIẾN HÀNH GÁN PIN VÀ ĐỒNG BỘ TRẠNG THÁI ---
    mission.battery_id = battery.id
    mission.handling_status = HandlingStatus.READY
    battery.drone_id = mission.drone_id
    if hub_id:
        battery.current_hub_id = hub_id

    if mission.drone_id:
        drone = await db.get(Drone, mission.drone_id)
        if drone and battery.charge_level_pct is not None:
            drone.battery_level_pct = battery.charge_level_pct

    # Đồng bộ battery_id cho chặng đầu tiên (sequence_no = 1) của MissionLeg
    from app.modules.missions.models import MissionLeg
    leg1_res = await db.execute(
        select(MissionLeg)
        .where(MissionLeg.mission_id == mission.id)
        .order_by(MissionLeg.sequence_no.asc(), MissionLeg.id.asc())
        .limit(1)
    )
    leg1 = leg1_res.scalars().first()
    if leg1:
        leg1.battery_id = battery.id

    # ── Mục 9: Log battery installation history ────────────────────────────
    if mission.battery_id:
        try:
            from app.modules.system.models import ActivityLog
            battery_pct_before = None
            # Get old battery pct if battery was swapped
            if mission.battery_id != battery.id:
                old_battery = await db.get(Battery, mission.battery_id)
                battery_pct_before = old_battery.charge_level_pct if old_battery else None
            
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="BATTERY_INSTALLED",
                resource_type="drone",
                resource_id=mission.drone_id,
                description=f"Battery {battery.id} installed on Drone {mission.drone_id} for Mission {mission.id}",
                status="success",
                details_json={
                    "stage": "BATTERY_INSTALLED_ON_DRONE",
                    "installed_battery_id": battery.id,
                    "battery_pct": battery.charge_level_pct,
                    "drone_id": mission.drone_id,
                    "mission_id": mission.id,
                    "hub_id": hub_id,
                },
                created_at=get_vn_naive_datetime(),
            ))
            
            # Also log for battery resource
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="BATTERY_INSTALLED",
                resource_type="battery",
                resource_id=battery.id,
                description=f"Battery {battery.id} installed on Drone {mission.drone_id}",
                status="success",
                details_json={
                    "stage": "BATTERY_INSTALLED_ON_DRONE",
                    "battery_id": battery.id,
                    "drone_id": mission.drone_id,
                    "mission_id": mission.id,
                    "hub_id": hub_id,
                    "charge_level_pct": battery.charge_level_pct,
                },
                created_at=get_vn_naive_datetime(),
            ))
            
            # Update battery & drone image_url (chuyển Base64 -> file tĩnh + URL ngắn 1 lần duy nhất)
            if body and getattr(body, "proof_image_url", None):
                stored_fleet_url = normalize_and_store_image(body.proof_image_url, category="fleet")
                battery.image_url = stored_fleet_url
                drone.image_url = stored_fleet_url

        except Exception as e:
            print(f"[ACTIVITY LOG ERROR] Failed to log battery installation: {e}")

    await db.commit()

    handling_status_val = mission.handling_status.value if hasattr(mission.handling_status, "value") else str(mission.handling_status)
    status_val = mission.status.value if hasattr(mission.status, "value") else str(mission.status)

    return {
        "message": "Battery prepared, ready to fly",
        "order_id": mission.order_id or clean_id,
        "mission_id": mission.id,
        "battery_id": battery.id,
        "battery_serial": battery.serial_number,
        "battery_model": battery.battery_model,
        "battery_level_pct": battery.charge_level_pct,
        "drone_id": drone.id,
        "drone_name": drone.name,
        "drone_model": drone.model,
        "handling_status": handling_status_val,
        "status": status_val,
        "mission": {
            "id": mission.id,
            "order_id": mission.order_id or clean_id,
            "battery_id": mission.battery_id,
            "drone_id": mission.drone_id,
            "handling_status": handling_status_val,
            "status": status_val,
            "origin_hub_id": mission.origin_hub_id,
            "destination_hub_id": mission.destination_hub_id
        }
    }


@deliveries_router.get("/confirmations")
async def get_confirmations(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Lấy danh sách hàng drone đã chở tới Hub đích, chờ khách tới Hub lấy.
    Hỗ trợ gộp đơn: tách mỗi đơn (đơn chính & đơn phụ) thành 1 dòng độc lập
    và giữ hiển thị từng đơn cho đến khi khách của đúng đơn đó nhận hàng.
    """
    import traceback
    try:
        from types import SimpleNamespace as _SNS
        from app.modules.missions.models import OrderStatus
        from app.modules.missions.bundle_service import extract_mission_bundle_info, get_all_hubs_cached

        query = select(
            Mission.id,
            Mission.order_id,
            Mission.id.label("mission_code"),
            cast(Mission.status, String).label("status"),
            cast(Mission.handling_status, String).label("handling_status"),
            Hub.name.label("destination_hub_name"),  # ← Hub đích (nơi khách nhận)
            OriginHub.name.label("origin_hub_name"),  # ← Hub gốc (nơi drone bay từ)
            Drone.name.label("drone_name"),
            Battery.serial_number.label("battery_serial"),
            User.full_name.label("customer_name"),
            Order.proof_images_json.label("proof_images_json"),
            Mission.checkpoints_json.label("checkpoints_json"),
        ).outerjoin(
            Hub, Mission.destination_hub_id == Hub.id  # ← Join với destination hub
        ).outerjoin(
            OriginHub, Mission.origin_hub_id == OriginHub.id  # ← Join với origin hub
        ).outerjoin(
            Drone, Mission.drone_id == Drone.id
        ).outerjoin(
            Battery, Mission.battery_id == Battery.id
        ).outerjoin(
            Order, Mission.order_id == Order.id
        ).outerjoin(
            User, (Mission.customer_id == User.id) | (Mission.customer_id == User.email)
        ).where(
            Mission.arrived_at.is_not(None),
            Mission.status.in_([MissionStatus.ARRIVAL_COMPLETED, MissionStatus.MISSION_COMPLETED]),
        )
        if user.hub_id and str(user.hub_id).isdigit():
            tech_hub_id = int(user.hub_id)
            query = query.where(
                Mission.destination_hub_id == tech_hub_id  # Chỉ hàng tới hub của technician
            )

        result = await db.execute(query.order_by(Mission.id.desc()))
        rows = result.all()

        # Gom toàn bộ order_id (cả đơn chính & đơn phụ) để batch-fetch 1 lần (tránh N+1)
        all_order_ids: set[str] = set()
        row_bundle_infos: list[tuple[Any, dict]] = []
        for row in rows:
            b_info = extract_mission_bundle_info(
                _SNS(order_id=row.order_id, checkpoints_json=row.checkpoints_json)
            )
            row_bundle_infos.append((row, b_info))
            for oid in (b_info.get("bundled_order_ids") or ([row.order_id] if row.order_id else [])):
                if oid:
                    all_order_ids.add(str(oid))

        orders_by_id: dict[str, Order] = {}
        users_by_key: dict[str, str] = {}
        hub_name_map = {h.id: h.name for h in await get_all_hubs_cached(db)}
        if all_order_ids:
            ord_res = await db.execute(select(Order).where(Order.id.in_(list(all_order_ids))))
            cust_keys: set[str] = set()
            for o in ord_res.scalars().all():
                orders_by_id[str(o.id)] = o
                if o.customer_id:
                    cust_keys.add(str(o.customer_id))
            if cust_keys:
                u_res = await db.execute(
                    select(User.id, User.email, User.full_name).where(
                        (User.id.in_(list(cust_keys))) | (User.email.in_(list(cust_keys)))
                    )
                )
                for uid, uemail, ufull in u_res.all():
                    if uid and ufull:
                        users_by_key[str(uid)] = ufull
                    if uemail and ufull:
                        users_by_key[str(uemail)] = ufull

        items = []
        for row, b_info in row_bundle_infos:
            order_ids_for_row = b_info.get("bundled_order_ids") or ([row.order_id] if row.order_id else [])
            for oid in order_ids_for_row:
                oid_str = str(oid)
                ord_obj = orders_by_id.get(oid_str)
                # Chỉ hiển thị các đơn CHƯA được khách nhận hàng
                if ord_obj is not None:
                    if ord_obj.destination_received_at is not None or ord_obj.status == OrderStatus.DELIVERED_TO_CUSTOMER:
                        continue
                elif row.status == MissionStatus.MISSION_COMPLETED.value:
                    continue

                is_secondary = bool(row.order_id and oid_str != str(row.order_id))
                ord_origin_name = (
                    hub_name_map.get(ord_obj.origin_hub_id)
                    if (ord_obj and ord_obj.origin_hub_id)
                    else row.origin_hub_name
                )
                ord_customer_name = (
                    users_by_key.get(str(ord_obj.customer_id))
                    if (ord_obj and ord_obj.customer_id and str(ord_obj.customer_id) in users_by_key)
                    else (ord_obj.receiver_name if (ord_obj and ord_obj.receiver_name) else row.customer_name)
                )
                items.append({
                    "id": f"{row.id}__{oid_str}" if is_secondary else row.id,
                    "order_id": oid_str,
                    "order_code": oid_str,
                    "is_bundled": b_info["is_bundled"],
                    "is_secondary_bundled_order": is_secondary,
                    "primary_order_id": row.order_id,
                    "bundled_order_ids": b_info["bundled_order_ids"],
                    "total_orders_count": b_info["order_count"],
                    "mission_code": row.mission_code,
                    "origin_hub": ord_origin_name,
                    "destination_hub": row.destination_hub_name,
                    "drone": row.drone_name,
                    "battery": row.battery_serial,
                    "customer_name": ord_customer_name,
                    "receiver_name": ord_obj.receiver_name if ord_obj else None,
                    "receiver_phone": ord_obj.receiver_phone if ord_obj else None,
                    "payload_kg": float(ord_obj.payload_kg) if (ord_obj and ord_obj.payload_kg is not None) else None,
                    "status": getattr(row.status, "value", row.status),
                    "handling_status": getattr(row.handling_status, "value", row.handling_status),
                    "order_proof_images": (ord_obj.proof_images_json if ord_obj else row.proof_images_json) or [],
                })
        return items
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500, content={"error": str(e), "trace": traceback.format_exc()})


@deliveries_router.post("/confirmations/{orderId}/confirm-pickup")
async def confirm_pickup(
    orderId: str,
    body: Optional[OrderProofImageCreate] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    """
    Xác nhận khách đã tới lấy hàng thành công (hỗ trợ nhận độc lập từng đơn trong chuyến gộp đơn).
    Chỉ chuyển mission sang MISSION_COMPLETED khi TẤT CẢ các đơn trong mission đã được khách nhận.
    """
    from app.modules.missions.models import Order as OrderModel, OrderStatus
    from app.modules.missions.bundle_service import extract_mission_bundle_info

    clean_req_id = (orderId or "").strip()
    mission = await get_mission_by_order_id(db, clean_req_id)

    if mission.status == MissionStatus.INCIDENT_RETURN:
        raise HTTPException(
            status_code=400,
            detail="The flight experienced an incident and the package has not been delivered to the destination hub, so customer pickup cannot be confirmed."
        )

    if mission.arrived_at is None:
        raise HTTPException(status_code=400, detail="Mission has not arrived yet")

    _pickup_bundle_info = extract_mission_bundle_info(mission)
    all_bundle_ids = _pickup_bundle_info.get("bundled_order_ids") or ([mission.order_id] if mission.order_id else [])

    # Xác định đúng đơn hàng đang được xác nhận (đơn chính hoặc đơn gộp phụ)
    target_order_id = mission.order_id
    for bid in all_bundle_ids:
        if str(bid).strip().upper() == clean_req_id.upper():
            target_order_id = str(bid).strip()
            break

    target_order = await db.get(OrderModel, target_order_id) if target_order_id else None
    if target_order:
        if target_order.destination_received_at is not None or target_order.status == OrderStatus.DELIVERED_TO_CUSTOMER:
            raise HTTPException(status_code=400, detail=f"Pickup already confirmed for order {target_order.id}")
    elif mission.status == MissionStatus.MISSION_COMPLETED:
        raise HTTPException(status_code=400, detail="Pickup already confirmed")

    now = get_vn_naive_datetime()
    if target_order:
        target_order.status = OrderStatus.DELIVERED_TO_CUSTOMER
        target_order.destination_received_at = now
        target_order.destination_received_by = user.id
        target_order.updated_at = now

        # ── Mục 8: Log hình ảnh minh chứng CUSTOMER_PICKUP_CONFIRMED cho đúng đơn này ────────
        if body and body.proof_image_url:
            proof_entry = build_order_proof_image_entry(
                stage="CUSTOMER_PICKUP_CONFIRMED",
                checklist=body.checklist,
                proof_image_url=body.proof_image_url,
                hub_id=mission.destination_hub_id,
                mission_id=mission.id,
                drone_id=mission.drone_id,
                note=body.note,
                technician_id=str(user.id),
                recorded_at=now,
            )
            target_order.proof_images_json = list(target_order.proof_images_json or []) + [proof_entry]

            try:
                from app.modules.system.models import ActivityLog
                db.add(ActivityLog(
                    user_id=str(user.id),
                    user_email=user.email,
                    role=user.role.value if user.role else None,
                    action="RECORD_PROOF_IMAGE",
                    resource_type="order",
                    resource_id=target_order.id,
                    description=f"Recorded proof image at CUSTOMER_PICKUP_CONFIRMED stage for order {target_order.id} (mission {mission.id})",
                    status="success",
                    details_json={
                        "stage": "CUSTOMER_PICKUP_CONFIRMED",
                        "mission_id": mission.id,
                        "order_id": target_order.id,
                        "hub_id": mission.destination_hub_id,
                        "has_image": bool(body.proof_image_url),
                        "checklist_items": len(body.checklist) if body.checklist else 0,
                    },
                    created_at=now,
                ))
            except Exception as e:
                print(f"[ACTIVITY LOG ERROR] Failed to log proof image for confirm-pickup: {e}")

    # Kiểm tra tất cả các đơn trong mission đã được nhận hết chưa
    other_ids = [str(bid) for bid in all_bundle_ids if str(bid) != str(target_order_id)]
    all_picked_up = True
    if other_ids:
        other_orders = (
            await db.execute(select(OrderModel).where(OrderModel.id.in_(other_ids)))
        ).scalars().all()
        for oo in other_orders:
            if oo.destination_received_at is None and oo.status != OrderStatus.DELIVERED_TO_CUSTOMER:
                all_picked_up = False
                break

    if all_picked_up:
        mission.status = MissionStatus.MISSION_COMPLETED
        mission.handling_status = None

    # Thông báo hoàn tất cho Customer của đúng đơn vừa nhận + Operator
    try:
        from app.modules.system.notifications.service import notify_customer_pickup
        await notify_customer_pickup(
            db, order=target_order, mission=mission,
            customer_message=f"Your order #{target_order_id} has been picked up by the recipient. Thank you for using DroneOptAI! You can now rate your delivery.",
            exclude_user_ids=[str(user.id)],
        )
    except Exception as e:
        print(f"[NOTIFICATION] Failed to notify customer pickup: {e}")

    await db.commit()
    await db.refresh(mission)
    return {
        "message": "Pickup confirmed successfully",
        "mission_id": mission.id,
        "order_id": target_order_id,
        "all_bundled_orders_picked_up": all_picked_up,
        "status": mission.status.value if hasattr(mission.status, "value") else str(mission.status),
        "mission": mission,
    }


from app.modules.fleet.technician.router import (
    ConfirmArrivalRequest,
    SwapBatteryRequest,
    confirm_arrival as _fleet_confirm_arrival,
    confirm_relay_arrival as _fleet_confirm_relay_arrival,
    swap_battery_at_relay as _fleet_swap_battery_at_relay,
    dispatch_drone as _fleet_dispatch_drone,
)


from app.modules.fleet.technician.router import (
    ConfirmArrivalRequest,
    SwapBatteryRequest,
    confirm_arrival as _fleet_confirm_arrival,
    confirm_relay_arrival as _fleet_confirm_relay_arrival,
    swap_battery_at_relay as _fleet_swap_battery_at_relay,
    dispatch_drone as _fleet_dispatch_drone,
)


# ── Audit Trail & Order Timeline ──────────────────────────────────────────────

@missions_router.get("/{mission_id}/audit-trail", summary="Audit Trail - Order & Mission Timeline History")
async def get_order_audit_trail(
    mission_id: str,
    user: CurrentUser = Depends(allow_admin_or_operator),  # ← Admin/Operator để audit
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch sử timeline của 1 mission/order cho audit:
    - Khi nào tạo đơn (created_at)
    - Khi nào thanh toán (paid_at)
    - Khi nào nhận tại hub (origin_received_at)
    - Khi nào dispatch (mission.departed_at)
    - Khi nào đáp hub đích (mission.arrived_at)
    - Khi nào khách confirm nhận (arrival_confirmed_at)
    - Khi nào bảo trì (work_order.resolved_at)

    Trả về dữ liệu để audit và kiểm tra tuân thủ SLA.
    """
    from app.modules.missions.models import Order as OrderModel, MissionLeg
    from app.modules.fleet.models import WorkOrder as WO
    
    mission = await db.get(Mission, mission_id)
    if not mission:
        raise HTTPException(status_code=404, detail="Mission not found")
    
    # Lấy Order
    order = None
    if mission.order_id:
        order_res = await db.execute(
            select(OrderModel).where(OrderModel.id == mission.order_id)
        )
        order = order_res.scalar_one_or_none()
    
    # Lấy Mission Legs
    legs_res = await db.execute(
        select(MissionLeg).where(MissionLeg.mission_id == mission_id).order_by(MissionLeg.sequence_no)
    )
    legs = legs_res.scalars().all()
    
    # Lấy Work Orders (maintenance)
    wo_res = await db.execute(
        select(WO).where(WO.drone_id == mission.drone_id).order_by(WO.resolved_at.desc().nullslast())
    )
    work_orders = wo_res.scalars().all()
    
    # Build timeline
    timeline = []
    
    if order:
        if order.created_at:
            timeline.append({
                "timestamp": order.created_at,
                "event": "Order Created",
                "status": order.status.value if order.status else None,
                "actor": "Customer"
            })
        
        if order.paid_at:
            timeline.append({
                "timestamp": order.paid_at,
                "event": "Payment Confirmed",
                "payment_status": order.payment_status.value if order.payment_status else None,
                "actor": "Payment System"
            })
        
        if order.origin_received_at:
            timeline.append({
                "timestamp": order.origin_received_at,
                "event": "Package Received at Origin Hub",
                "received_by": order.origin_received_by,
                "hub_id": order.origin_hub_id,
                "actor": "Technician"
            })
    
    if mission.departed_at:
        timeline.append({
            "timestamp": mission.departed_at,
            "event": "Drone Dispatched",
            "mission_status": mission.status.value if mission.status else None,
            "drone_id": mission.drone_id,
            "leg_count": len(legs),
            "actor": "Technician"
        })
    
    # Legs timeline
    for leg in legs:
        if leg.started_at:
            timeline.append({
                "timestamp": leg.started_at,
                "event": f"Leg {leg.sequence_no} Started",
                "from_hub_id": leg.from_hub_id,
                "to_hub_id": leg.to_hub_id,
                "sequence_no": leg.sequence_no,
                "actor": "Drone"
            })
        
        if leg.completed_at:
            timeline.append({
                "timestamp": leg.completed_at,
                "event": f"Leg {leg.sequence_no} Completed",
                "sequence_no": leg.sequence_no,
                "actor": "Drone"
            })
    
    if mission.arrived_at:
        timeline.append({
            "timestamp": mission.arrived_at,
            "event": "Drone Arrived at Destination Hub",
            "hub_id": mission.destination_hub_id,
            "actor": "Drone"
        })
    
    if mission.arrival_confirmed_at:
        timeline.append({
            "timestamp": mission.arrival_confirmed_at,
            "event": "Drone Delivery Confirmed at Hub",
            "confirmed_by": mission.arrival_confirmed_by,
            "actor": "Technician"
        })
    
    # Customer picked up
    if order:
        if order.destination_received_at:
            timeline.append({
                "timestamp": order.destination_received_at,
                "event": "Customer Picked Up Package",
                "received_by": order.destination_received_by,
                "actor": "Customer"
            })
    
    # Work orders
    for wo in work_orders[:5]:  # Show last 5
        if wo.resolved_at:
            timeline.append({
                "timestamp": wo.resolved_at,
                "event": "Maintenance Completed",
                "work_order_id": wo.id,
                "issue": wo.issue_description,
                "action": wo.action_taken,
                "actor": "Technician"
            })
    
    # Sort by timestamp
    timeline = sorted(timeline, key=lambda x: x.get("timestamp") or datetime.min)
    
    return {
        "mission_id": mission_id,
        "order_id": mission.order_id,
        "drone_id": mission.drone_id,
        "timeline": timeline,
        "summary": {
            "total_events": len(timeline),
            "first_event": timeline[0].get("timestamp") if timeline else None,
            "last_event": timeline[-1].get("timestamp") if timeline else None,
            "total_duration": (
                (timeline[-1].get("timestamp") - timeline[0].get("timestamp")).total_seconds() / 3600
                if timeline and len(timeline) > 1 else None
            ),  # in hours
        }
    }


@missions_router.get("/audit/sla-report", summary="SLA Report - SLA Compliance Report")
async def get_sla_report(
    start_date: str,  # "2026-10-01"
    end_date: str,    # "2026-10-31"
    user: CurrentUser = Depends(allow_admin_or_operator),  # ← Admin/Operator để audit
    db: AsyncSession = Depends(get_async_db),
):
    """
    Báo cáo audit SLA cho khoảng thời gian:
    - Tổng số đơn hàng
    - Số đơn hoàn thành đúng hạn
    - Số đơn trễ
    - Thời gian trung bình từ đơn đặt → giao thành công
    - Drone uptime %
    - Maintenance history
    """
    from datetime import datetime
    from app.modules.missions.models import Order as OrderModel
    
    try:
        start = datetime.fromisoformat(start_date)
        end = datetime.fromisoformat(end_date)
    except:
        raise HTTPException(status_code=400, detail="Invalid date format. Use YYYY-MM-DD")
    
    # Tổng hợp SLA trực tiếp trên PostgreSQL (không tải toàn bộ bảng orders về RAM)
    from sqlalchemy import case
    dur_hours = func.extract("epoch", OrderModel.destination_received_at - OrderModel.created_at) / 3600.0
    valid_dur = and_(OrderModel.created_at.isnot(None), OrderModel.destination_received_at.isnot(None))
    row = (await db.execute(
        select(
            func.count(OrderModel.id),
            func.count(case((OrderModel.destination_received_at.isnot(None), 1))),
            func.count(case((and_(valid_dur, dur_hours <= 24.0), 1))),
            func.coalesce(func.avg(case((valid_dur, dur_hours))), 0.0),
        ).where(
            and_(
                OrderModel.created_at >= start,
                OrderModel.created_at <= end,
                OrderModel.status == OrderStatus.DELIVERED_TO_HUB,
            )
        )
    )).one()

    total = int(row[0] or 0)
    completed = int(row[1] or 0)
    on_time = int(row[2] or 0)
    avg_duration = float(row[3] or 0.0)
    sla_compliance = (on_time / total * 100) if total > 0 else 0
    
    return {
        "period": f"{start_date} to {end_date}",
        "metrics": {
            "total_orders": total,
            "completed_orders": completed,
            "cancelled_orders": 0,
            "on_time_orders": on_time,
            "sla_compliance_percent": round(sla_compliance, 2),
            "avg_delivery_hours": round(avg_duration, 2),
        }
    }


@missions_router.post("/{mission_id}/confirm-arrival", summary="Confirm drone arrival at destination hub (complete mission)")
async def technician_mission_confirm_arrival(
    mission_id: str,
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(allow_technician),
    body: Optional[ConfirmArrivalRequest] = None,
    db: AsyncSession = Depends(get_async_db),
):
    return await _fleet_confirm_arrival(mission_id=mission_id, body=body, background_tasks=background_tasks, user=user, db=db)


@missions_router.post("/{mission_id}/confirm-relay-arrival", summary="Confirm drone arrival at intermediate relay hub")
async def technician_mission_confirm_relay_arrival(
    mission_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    return await _fleet_confirm_relay_arrival(mission_id=mission_id, user=user, db=db)


@missions_router.post("/{mission_id}/swap-battery", summary="Swap battery at intermediate relay hub")
async def technician_mission_swap_battery(
    mission_id: str,
    body: Optional[SwapBatteryRequest] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    return await _fleet_swap_battery_at_relay(mission_id=mission_id, body=body, user=user, db=db)


@missions_router.post("/{mission_id}/dispatch", summary="Dispatch drone for the next flight leg")
async def technician_mission_dispatch(
    mission_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    return await _fleet_dispatch_drone(mission_id=mission_id, user=user, db=db)


router.include_router(missions_router)
router.include_router(deliveries_router)