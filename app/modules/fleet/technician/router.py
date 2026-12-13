import asyncio
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text, cast, String, and_, or_, func

from app.core.timezone import get_vn_naive_datetime, get_vn_datetime

from app.database.db import get_async_db
from app.shared.dependencies import RoleChecker, CurrentUser
from app.shared.roles import UserRole
from app.modules.auth.models import User
from app.modules.fleet.models import (
    Drone, Battery, WorkOrder, WorkOrderStatus, batteries_status,
    MaintenanceAlert, MaintenanceSchedule, DroneStatus,
    PartCategory, PartsRequest, PartsRequestStatus, HubInventory, PartCategoryType
)
from app.modules.system.models import Hub
from app.modules.fleet.schemas import WorkOrderCreate, WorkOrderUpdate, InspectionUpdate, WorkOrderResponse
from app.modules.fleet.technician.schemas import (
    DroneProfileResponse, DroneStatusUpdate, MaintenanceHistoryItem,
    MaintenanceRecordCreate, MaintenanceRecordResponse,
    WorkOrderLogResponse, MaintenanceAlertResponse,
    MaintenanceScheduleResponse, MaintenanceScheduleCreate,
    IncomingMissionResponse, BatteryResponse, BatteryUseRequest,
    PartCategoryCreate, PartCategoryUpdate, PartCategoryResponse,
    PartsRequestCreate, PartsRequestApprove, PartsRequestReject, PartsRequestResponse,
    HubInventoryCreate, HubInventoryUpdate, HubInventoryResponse, HubInventoryDetailedResponse
)
from app.modules.missions.models import Mission, MissionStatus, HandlingStatus, Incident, IncidentStatus, Order, MissionLeg, MissionLegStatus
from app.modules.missions.schemas import OrderProofImageCreate, build_order_proof_image_entry
from app.shared.image_storage import normalize_and_store_image
from app.core.config import settings
from app.core.email import hub_info as _email_hub_info
from app.shared.notification_payload import make_payload

router = APIRouter(prefix="/technician/fleet", tags=["Fleet"])

allow_technician = RoleChecker([UserRole.TECHNICIAN, UserRole.ADMIN])
allow_admin = RoleChecker([UserRole.ADMIN])
allow_admin_or_operator = RoleChecker([UserRole.ADMIN, UserRole.OPERATOR])


from typing import Optional, List
from pydantic import BaseModel


class ConfirmArrivalRequest(BaseModel):
    has_issue: Optional[bool] = False
    has_incident: Optional[bool] = False
    issue_description: Optional[str] = None
    drone_status: Optional[str] = None
    battery_faulty: Optional[bool] = False
    package_lost: Optional[bool] = False
    proof_image_url: Optional[str] = None  # Base64 Data URL
    stage: Optional[str] = "PACKAGE_UNLOADED_FROM_DRONE"  # Mốc lịch sử hình ảnh


async def _resolve_mission(db: AsyncSession, mission_or_order_id: str) -> Mission:
    from sqlalchemy import func
    clean_id = (mission_or_order_id or "").strip()
    if not clean_id:
        raise HTTPException(status_code=400, detail="mission_id is required")

    mission = await db.get(Mission, clean_id)
    if not mission:
        res = await db.execute(
            select(Mission)
            .where(
                (Mission.id == clean_id)
                | (Mission.order_id == clean_id)
                | (func.upper(func.trim(Mission.id)) == clean_id.upper())
                | (func.upper(func.trim(Mission.order_id)) == clean_id.upper())
            )
            .order_by(Mission.id.desc())
        )
        mission = res.scalars().first()
    if not mission:
        raise HTTPException(status_code=404, detail="Mission not found")
    return mission


# ── Incoming & Confirm Arrival ───────────────────────────────────────────────

@router.get("/incoming")
async def get_incoming_drones(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    from sqlalchemy import cast, String, or_
    from app.modules.missions.models import MissionLeg, MissionLegStatus
    import traceback
    try:
        query = (
            select(
                Mission.id,
                Mission.order_id,
                Mission.origin_hub_id,
                Mission.destination_hub_id,
                cast(Mission.status, String).label("status"),
                cast(Mission.handling_status, String).label("handling_status"),
                Drone.id.label("drone_id"),
                Drone.name.label("drone_code"),
                Drone.model.label("model"),
                Drone.current_hub_id.label("drone_current_hub_id"),
                Battery.id.label("battery_id"),
                Battery.serial_number.label("battery_code"),
                Battery.charge_level_pct.label("battery_percent"),
                Mission.arrival_confirmed_at,
                Mission.checkpoints_json.label("checkpoints_json"),
            )
            .outerjoin(Drone, Mission.drone_id == Drone.id)
            .outerjoin(Battery, Mission.battery_id == Battery.id)
            .where(
                Mission.status.in_([
                    MissionStatus.FLYING,
                    MissionStatus.INCIDENT_RETURN,
                    MissionStatus.FAILED,
                    MissionStatus.ARRIVAL_COMPLETED,
                    MissionStatus.MISSION_COMPLETED,
                ]),
                Mission.handling_status.in_([
                    HandlingStatus.INCOMING,
                    HandlingStatus.AT_HUB,
                    HandlingStatus.READY,
                    HandlingStatus.CANNOT_CONTINUE,
                ])
            )
        )
        
        if user.hub_id and str(user.hub_id).isdigit():
            tech_hub_id = int(user.hub_id)
            
            # Leg đang bay tới hub này (IN_PROGRESS)
            in_progress_leg_subq = (
                select(MissionLeg.mission_id)
                .where(
                    MissionLeg.to_hub_id == tech_hub_id,
                    MissionLeg.status == MissionLegStatus.IN_PROGRESS,
                )
            )
            
            # Leg đã hoàn thành tại hub này (COMPLETED) VÀ technician vẫn ở hub (chờ swap pin hoặc dispatch)
            completed_leg_at_hub_subq = (
                select(MissionLeg.mission_id)
                .where(
                    MissionLeg.to_hub_id == tech_hub_id,
                    MissionLeg.status == MissionLegStatus.COMPLETED,
                )
            )
            
            query = query.where(
                or_(
                    # Show mission khi leg đang IN_PROGRESS tới hub này (relay hoặc final destination)
                    Mission.id.in_(in_progress_leg_subq),
                    # Show mission khi leg COMPLETED tại hub này VÀ drone vẫn AT_HUB hoặc READY (chờ swap pin hoặc dispatch)
                    and_(
                        Mission.id.in_(completed_leg_at_hub_subq),
                        Mission.handling_status.in_([HandlingStatus.AT_HUB, HandlingStatus.READY]),
                        Drone.current_hub_id == tech_hub_id,
                    ),
                )
            )
            
        query = query.order_by(Mission.scheduled_time.desc().nullslast(), Mission.id.desc())
        
        result = await db.execute(query)
        rows = result.all()
        
        # Batch-fetch toàn bộ MissionLeg cho tất cả incoming missions (diệt N+1)
        unique_m_ids = list(dict.fromkeys(row[0] for row in rows if row[0] is not None))
        legs_by_mid: dict = {}
        if unique_m_ids:
            all_legs_res = await db.execute(
                select(MissionLeg)
                .where(MissionLeg.mission_id.in_(unique_m_ids))
                .order_by(MissionLeg.mission_id, MissionLeg.sequence_no)
            )
            for lg in all_legs_res.scalars().all():
                legs_by_mid.setdefault(lg.mission_id, []).append(lg)

        response = []
        seen_ids = set()
        
        # Batch-fetch all batteries needed for next_leg display
        all_next_leg_bat_ids = set()
        legs_map_by_mid: dict[str, list] = {}
        for row in rows:
            m_id = row[0]
            if m_id in seen_ids:
                continue
            legs = legs_by_mid.get(m_id, [])
            if legs:
                for i, leg in enumerate(legs):
                    if leg.status in [MissionLegStatus.IN_PROGRESS, MissionLegStatus.COMPLETED]:
                        if i + 1 < len(legs) and legs[i + 1].battery_id:
                            all_next_leg_bat_ids.add(legs[i + 1].battery_id)
                        break
        
        # Fetch all next_leg batteries in bulk
        next_leg_bats: dict[str, Battery] = {}
        if all_next_leg_bat_ids:
            bat_res = await db.execute(
                select(Battery).where(Battery.id.in_(list(all_next_leg_bat_ids)))
            )
            for bat in bat_res.scalars().all():
                next_leg_bats[bat.id] = bat
        
        from types import SimpleNamespace as _SNS
        from app.modules.missions.bundle_service import (
            extract_mission_bundle_info,
            get_all_hubs_cached,
        )
        hub_name_map = {h.id: h.name for h in await get_all_hubs_cached(db)}

        for row in rows:
            (
                m_id,
                order_id,
                origin_hub_id,
                dest_hub_id,
                m_status,
                m_handling,
                drone_id,
                drone_code,
                model,
                drone_curr_hub_id,
                battery_id,
                battery_code,
                battery_percent,
                arrival_confirmed_at,
                checkpoints_json,
            ) = row
            if m_id in seen_ids:
                continue
            seen_ids.add(m_id)
            
            handling_val = m_handling.value if hasattr(m_handling, "value") else m_handling

            # Map về 3 trạng thái cố định cho FE
            if m_status == MissionStatus.INCIDENT_RETURN or m_handling == HandlingStatus.CANNOT_CONTINUE:
                mission_state = "Incident"
            elif m_status in (MissionStatus.ARRIVAL_COMPLETED, MissionStatus.MISSION_COMPLETED):
                mission_state = "Completed"
            elif m_status == MissionStatus.FLYING:
                mission_state = "Flying"
            else:
                mission_state = None

            # Lấy thông tin legs từ map đã batch-fetch
            legs = legs_by_mid.get(m_id, [])
            
            current_leg_info = None
            next_leg_info = None
            
            if legs:
                # Tìm leg đang active: IN_PROGRESS hoặc COMPLETED (khi technician confirm-relay-arrival)
                for i, leg in enumerate(legs):
                    if leg.status in [MissionLegStatus.IN_PROGRESS, MissionLegStatus.COMPLETED]:
                        current_leg_info = {
                            "id": leg.id,
                            "sequence_no": leg.sequence_no,
                            "from_hub_id": leg.from_hub_id,
                            "from_hub_name": hub_name_map.get(leg.from_hub_id) if leg.from_hub_id else None,
                            "to_hub_id": leg.to_hub_id,
                            "to_hub_name": hub_name_map.get(leg.to_hub_id) if leg.to_hub_id else None,
                            "battery_id": leg.battery_id,
                            "status": leg.status.value if hasattr(leg.status, "value") else leg.status,
                        }
                        # Next leg info (may have battery_id assigned during mission planning)
                        if i + 1 < len(legs):
                            next_leg = legs[i + 1]
                            next_leg_info = {
                                "id": next_leg.id,
                                "sequence_no": next_leg.sequence_no,
                                "from_hub_id": next_leg.from_hub_id,
                                "from_hub_name": hub_name_map.get(next_leg.from_hub_id) if next_leg.from_hub_id else None,
                                "to_hub_id": next_leg.to_hub_id,
                                "to_hub_name": hub_name_map.get(next_leg.to_hub_id) if next_leg.to_hub_id else None,
                                "battery_id": next_leg.battery_id,  # Use actual battery_id from leg (may be None if not planned yet)
                                "status": next_leg.status.value if hasattr(next_leg.status, "value") else next_leg.status,
                            }
                            # Add battery details if battery was pre-selected during mission planning
                            if next_leg.battery_id and next_leg.battery_id in next_leg_bats:
                                bat = next_leg_bats[next_leg.battery_id]
                                next_leg_info["battery_code"] = bat.serial_number
                                next_leg_info["battery_percent"] = bat.charge_level_pct
                        break

            effective_handling_val = handling_val if m_handling else None
            # Tại Relay Hub (có chặng kế tiếp next_leg): drone_simulator đặt DB handling_status=AT_HUB
            # ngay khi hạ cánh để mở khóa API confirm-relay-arrival, nhưng chặng đến vẫn đang IN_PROGRESS.
            # Trả về "Incoming" cho FE cho tới khi Technician bấm Confirm Relay Arrival (current_leg == COMPLETED)
            # để UI luôn đi đúng 3 bước bắt buộc: Confirm arrival -> Swap battery (Ready) -> Dispatch.
            if (
                effective_handling_val == HandlingStatus.AT_HUB.value
                and current_leg_info is not None
                and current_leg_info.get("status") == MissionLegStatus.IN_PROGRESS.value
                and next_leg_info is not None
            ):
                effective_handling_val = HandlingStatus.INCOMING.value

            bundle_info = extract_mission_bundle_info(
                _SNS(order_id=order_id, checkpoints_json=checkpoints_json)
            )
            response.append({
                "id": str(m_id),
                "mission_id": str(m_id),
                "mission_code": str(m_id),
                "order_id": order_id,
                "is_bundled": bundle_info["is_bundled"],
                "bundled_order_ids": bundle_info["bundled_order_ids"],
                "relay_pickup_map": bundle_info.get("relay_pickup_map") or {},
                "total_orders_count": bundle_info["order_count"],
                "origin_hub_id": origin_hub_id,
                "destination_hub_id": dest_hub_id,
                "drone_id": drone_id,
                "drone_code": drone_code,
                "drone_current_hub_id": drone_curr_hub_id,
                "model": model,
                "mission_state": mission_state,
                "battery_id": battery_id,
                "battery_code": battery_code,
                "battery_percent": battery_percent,
                "handling_status": effective_handling_val,
                "arrival_confirmed_at": arrival_confirmed_at.isoformat() if arrival_confirmed_at else None,
                "current_leg": current_leg_info,
                "next_leg": next_leg_info,
            })
            
        return response
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500, content={"error": str(e), "trace": traceback.format_exc()})


@router.get("/history", summary="Lịch sử các chuyến bay đã hoàn thành tiếp nhận tại Hub")
async def get_transit_history(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    from sqlalchemy import cast, String, or_, and_
    from app.modules.missions.models import MissionLeg
    from app.modules.missions.bundle_service import get_all_hubs_cached
    import traceback
    try:
        query = (
            select(
                Mission.id,
                Mission.order_id,
                Mission.origin_hub_id,
                Mission.destination_hub_id,
                Mission.arrived_at,
                Mission.end_time,
                cast(Mission.status, String).label("status"),
                cast(Mission.handling_status, String).label("handling_status"),
                Drone.id.label("drone_id"),
                Drone.name.label("drone_code"),
                Drone.model.label("model"),
                Battery.id.label("battery_id"),
                Battery.serial_number.label("battery_code"),
                Mission.battery_charge_at_arrival.label("battery_percent"),
                Mission.arrival_confirmed_at,
                Order.destination_received_at,
                Hub.name.label("origin_hub_name"),
                Order.proof_images_json.label("proof_images_json"),
                Drone.image_url.label("drone_image_url"),
                Battery.image_url.label("battery_image_url"),
            )
            .outerjoin(Drone, Mission.drone_id == Drone.id)
            .outerjoin(Battery, Mission.battery_id == Battery.id)
            .outerjoin(Order, Mission.order_id == Order.id)
            .outerjoin(Hub, Mission.origin_hub_id == Hub.id)
            .where(
                or_(
                    Mission.status.in_([
                        MissionStatus.ARRIVAL_COMPLETED,
                        MissionStatus.MISSION_COMPLETED,
                    ]),
                    and_(
                        Mission.status.in_([MissionStatus.INCIDENT_RETURN, MissionStatus.FAILED]),
                        Mission.handling_status.is_(None),
                    )
                )
            )
        )

        if user.hub_id and str(user.hub_id).isdigit():
            tech_hub_id = int(user.hub_id)
            leg_mission_ids_subq = (
                select(MissionLeg.mission_id)
                .where(
                    MissionLeg.to_hub_id == tech_hub_id
                )
            )
            query = query.where(
                or_(
                    Mission.arrival_confirmed_by == str(user.id),
                    Mission.id.in_(leg_mission_ids_subq),
                )
            )

        query = (
            query.order_by(Mission.arrived_at.desc().nullslast(), Mission.id.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await db.execute(query)).all()
        hub_name_map = {h.id: h.name for h in await get_all_hubs_cached(db)}

        response = []
        for row in rows:
            (
                m_id,
                order_id,
                origin_hub_id,
                dest_hub_id,
                arrived_at,
                end_time,
                m_status,
                m_handling,
                drone_id,
                drone_code,
                model,
                battery_id,
                battery_code,
                battery_percent,
                arrival_confirmed_at,
                destination_received_at,
                origin_hub_name,
                proof_images,
                drone_image_url,
                battery_image_url,
            ) = row

            dest_hub_name = hub_name_map.get(dest_hub_id) if dest_hub_id else None
            status_val = m_status.value if hasattr(m_status, "value") else m_status
            handling_val = m_handling.value if hasattr(m_handling, "value") else m_handling
            response.append({
                "id": str(m_id),
                "mission_id": str(m_id),
                "mission_code": str(m_id),
                "order_id": order_id,
                "origin_hub_id": origin_hub_id,
                "origin_hub_name": origin_hub_name,
                "destination_hub_id": dest_hub_id,
                "destination_hub_name": dest_hub_name,
                "arrived_at": arrived_at.isoformat() if arrived_at else None,
                "end_time": end_time.isoformat() if end_time else None,
                "drone_id": drone_id,
                "drone_code": drone_code,
                "model": model,
                "mission_state": status_val if m_status else None,
                "status": status_val if m_status else None,
                "battery_id": battery_id,
                "battery_code": battery_code,
                "battery_percent": battery_percent,
                "handling_status": handling_val if m_handling else None,
                "arrival_confirmed_at": arrival_confirmed_at.isoformat() if arrival_confirmed_at else None,
                "destination_received_at": destination_received_at.isoformat() if destination_received_at else None,
                "proof_images": proof_images,
                "drone_image_url": drone_image_url,
                "battery_image_url": battery_image_url,
            })
        return response
    except Exception as e:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=500, content={"error": str(e), "trace": traceback.format_exc()})


@router.post("/missions/{mission_id}/confirm-arrival")
async def confirm_arrival(
    mission_id: str,
    background_tasks: BackgroundTasks,
    body: Optional[ConfirmArrivalRequest] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Technician confirm drone đã đáp hub đích — kết thúc mission hoàn toàn (Issue #4).

    Request Body (all optional):
    {
      "battery_faulty": false,
      "has_incident": true,
      "has_issue": true,
      "proof_image_url": "data:image/jpeg;base64,...",
      "stage": "PACKAGE_UNLOADED_FROM_DRONE"
    }

    Actions:
    - mission.status → COMPLETED, arrived_at/end_time ghi nhận, handling_status → None (chuyển khỏi danh sách Transit sang History).
    - Tất cả MissionLeg còn lại → COMPLETED (leg cuối chưa mark).
    - Drone: được tiếp nhận và kiểm tra sơ bộ; current_hub_id = destination_hub_id;
      không có lỗi → lưu vào Hub Fleet với status Available;
      có incident hoặc phát hiện lỗi (body.has_issue / has_incident) → lưu vào Hub Fleet với status Maintenance.
    - Battery (pin trên drone): tháo khỏi drone (drone_id = None), current_hub_id = destination_hub_id
      (chuyển sang Battery Management để sạc hoặc kiểm tra nếu có vấn đề).
    - Order: status → DELIVERED_TO_HUB, gửi email thông báo.
    - Proof Images: Lưu hình ảnh minh chứng vào Order.proof_images_json (stage=PACKAGE_UNLOADED_FROM_DRONE hoặc theo body.stage).
    """
    from app.modules.missions.models import MissionLeg, MissionLegStatus, Order as OrderModel, OrderStatus, Incident, IncidentStatus
    from app.modules.fleet.models import DroneStatus, batteries_status
    from app.core.email import send_hub_arrival_email
    from app.modules.system.models import Hub as HubModel

    mission = await _resolve_mission(db, mission_id)
    pending_bg_emails: list[tuple] = []

    # Nếu mission đã xử lý hoàn tất trước đó (handling_status đã được xóa và drone đã được tiếp nhận)
    if (
        mission.status in [MissionStatus.ARRIVAL_COMPLETED, MissionStatus.MISSION_COMPLETED, MissionStatus.INCIDENT_RETURN, MissionStatus.FAILED]
        and mission.handling_status is None
        and mission.arrival_confirmed_at is not None
    ):
        raise HTTPException(status_code=400, detail="Arrival already confirmed")

    # BẮT BUỘC: Đảm bảo Drone đã thực sự hạ cánh xuống Hub trước khi cho phép Confirm
    if (
        mission.handling_status == HandlingStatus.INCOMING
        or (mission.arrived_at is None and mission.handling_status not in [HandlingStatus.AT_HUB, HandlingStatus.CANNOT_CONTINUE])
    ):
        raise HTTPException(
            status_code=400,
            detail="Drone is still in flight or returning to base (not yet landed). Please wait until the drone has fully landed at the hub before confirming!"
        )

    now = get_vn_naive_datetime()
    tech_hub_id = int(user.hub_id) if (user.hub_id and str(user.hub_id).isdigit()) else None

    # Kiểm tra có incident OPEN hoặc INVESTIGATING không, hoặc Technician báo lỗi
    incident_result = await db.execute(
        select(Incident).where(
            Incident.mission_id == mission.id,
            Incident.status.in_([IncidentStatus.OPEN, IncidentStatus.INVESTIGATING])
        ).order_by(Incident.id.desc()).limit(1)
    )
    open_incident = incident_result.scalars().first()
    has_open_incident = open_incident is not None

    has_issue_flag = False
    if body:
        if body.has_issue or body.has_incident:
            has_issue_flag = True
        if body.drone_status and str(body.drone_status).strip().lower() == "maintenance":
            has_issue_flag = True

    is_crash_flight = (mission.status == MissionStatus.FAILED)
    is_incident_flight = (
        mission.status in (MissionStatus.INCIDENT_RETURN, MissionStatus.FAILED)
        or mission.handling_status == HandlingStatus.CANNOT_CONTINUE
        or has_open_incident
        or has_issue_flag
    )

    drone = await db.get(Drone, mission.drone_id) if mission.drone_id else None

    # ── Xác định Hub tiếp nhận thực tế (receiving_hub_id) ───────────────────
    # 1. Với chuyến bay rớt/mất kết nối (DISCONNECT_CRASH -> FAILED): ưu tiên Hub của Technician vừa mang hàng/drone về xác nhận (tech_hub_id).
    # 2. Với chuyến bay sự cố quay đầu/chuyển hướng (INCIDENT_RETURN): ưu tiên vị trí thực tế drone hạ cánh (drone.current_hub_id) -> destination_hub_id -> tech_hub_id.
    # 3. Với chuyến bay bình thường: ưu tiên tech_hub_id -> destination_hub_id.
    if is_crash_flight:
        receiving_hub_id = (
            tech_hub_id
            or mission.destination_hub_id
            or (drone.current_hub_id if drone and drone.current_hub_id else None)
            or mission.origin_hub_id
        )
    elif is_incident_flight:
        receiving_hub_id = (
            (drone.current_hub_id if drone and drone.current_hub_id else None)
            or mission.destination_hub_id
            or tech_hub_id
            or mission.origin_hub_id
        )
    elif tech_hub_id is not None:
        receiving_hub_id = tech_hub_id
    else:
        receiving_hub_id = mission.destination_hub_id

    # ── 1. Cập nhật Mission (rời danh sách Transit đang hoạt động sang History) ──
    if not mission.arrived_at:
        mission.arrived_at = now       # ghi nhận thời điểm drone về hub
    if is_crash_flight:
        mission.status = MissionStatus.FAILED
    elif is_incident_flight:
        mission.status = MissionStatus.INCIDENT_RETURN
    elif mission.status != MissionStatus.MISSION_COMPLETED:
        mission.status = MissionStatus.ARRIVAL_COMPLETED
    mission.end_time = mission.end_time or now
    mission.handling_status = None     # xóa handling_status để không còn nằm trong /incoming (Transit)

    # Ghi nhận arrival_confirmed_at khi drone đáp hub (bình thường hay incident)
    mission.arrival_confirmed_at = now
    mission.arrival_confirmed_by = user.id
    
    # ── Ensure mission is tracked for update ──
    db.add(mission)

    # ── Tích lũy giờ bay thực tế vào drone.total_flight_hours ────────────────
    if drone and mission.departed_at:
        _dep = mission.departed_at.replace(tzinfo=None) if mission.departed_at.tzinfo else mission.departed_at
        _arr = now.replace(tzinfo=None) if hasattr(now, "tzinfo") and now.tzinfo else now
        _flight_secs = max(0.0, (_arr - _dep).total_seconds())
        _flight_hours = round(_flight_secs / 3600.0, 4)
        drone.total_flight_hours = round(float(drone.total_flight_hours or 0.0) + _flight_hours, 4)
    
    # Lưu battery percent lúc đáp hub & chốt snapshot pin cho chặng vừa hoàn tất
    arrival_battery_obj = None
    if mission.battery_id:
        arrival_battery_obj = await db.get(Battery, mission.battery_id)
        if arrival_battery_obj and arrival_battery_obj.charge_level_pct is not None:
            mission.battery_charge_at_arrival = arrival_battery_obj.charge_level_pct

    # ── 2. Mark tất cả MissionLeg còn lại → COMPLETED ────────────────────────
    legs_result = await db.execute(
        select(MissionLeg).where(MissionLeg.mission_id == mission.id).order_by(MissionLeg.sequence_no)
    )
    legs = legs_result.scalars().all()
    from app.modules.missions.bundle_service import upsert_leg_battery_snapshot
    for leg in legs:
        if leg.status != MissionLegStatus.COMPLETED:
            leg.status = MissionLegStatus.COMPLETED
            leg.completed_at = now
            leg_bat_snap = arrival_battery_obj
            if leg.battery_id and (not leg_bat_snap or str(leg_bat_snap.id) != str(leg.battery_id)):
                leg_bat_snap = await db.get(Battery, str(leg.battery_id))
            if leg_bat_snap and leg_bat_snap.charge_level_pct is not None:
                upsert_leg_battery_snapshot(
                    mission=mission,
                    sequence_no=leg.sequence_no or 1,
                    battery_id=leg_bat_snap.id,
                    end_charge_pct=leg_bat_snap.charge_level_pct,
                    capacity_wh=leg_bat_snap.capacity_wh,
                )

    # ── 3. Drone: tiếp nhận & kiểm tra sơ bộ → Available hoặc Maintenance ────
    if drone:
        if receiving_hub_id:
            drone.current_hub_id = receiving_hub_id

        drone.status = DroneStatus.MAINTENANCE if is_incident_flight else DroneStatus.AVAILABLE
        drone.battery_level_pct = None  # Đã tháo pin ra khỏi drone để kiểm tra/sạc

        # Đảm bảo có MaintenanceAlert ở trạng thái Pending khi drone chuyển sang Maintenance
        if drone.status == DroneStatus.MAINTENANCE:
            from app.modules.fleet.models import MaintenanceAlert
            existing_alert_res = await db.execute(
                select(MaintenanceAlert).where(
                    MaintenanceAlert.drone_id == drone.id,
                    MaintenanceAlert.work_order_id.is_(None),
                    MaintenanceAlert.status.in_(["Pending", "PENDING"])
                ).limit(1)
            )
            existing_alert = existing_alert_res.scalars().first()
            if not existing_alert:
                issue_detail = ""
                if body and body.issue_description:
                    issue_detail = f": {body.issue_description.strip()}"
                elif open_incident and open_incident.description:
                    issue_detail = f": {open_incident.description.strip()}"

                alert_title = f"Flight incident #{mission.id} — Drone #{drone.id} requires technical inspection{issue_detail[:60]}"
                
                # Build full description for UI detail panel
                description_parts = [
                    f"Mission: {mission.id}",
                    f"Order: {mission.order_id}",
                    f"Drone: {drone.id} ({drone.name})" if drone else f"Drone: {mission.drone_id}",
                ]
                
                if body and body.issue_description:
                    description_parts.append(f"Issue reported: {body.issue_description.strip()}")
                
                if open_incident:
                    description_parts.append(f"Incident: {open_incident.description}")
                    if open_incident.severity:
                        description_parts.append(f"Severity: {open_incident.severity.value}")
                
                if body and body.drone_status:
                    description_parts.append(f"Drone status: {body.drone_status}")
                
                if body and body.battery_faulty:
                    description_parts.append("Battery faulty - requires replacement")
                
                full_description = "\n".join(description_parts)
                
                new_alert = MaintenanceAlert(
                    drone_id=drone.id,
                    mission_id=str(mission.id),
                    incident_id=open_incident.id if open_incident else None,
                    source="Incident" if is_incident_flight else "Inspection",
                    title=alert_title,
                    description=full_description,
                    status="Pending",
                    created_at=now,
                )
                db.add(new_alert)

    # ── 4. Battery: tháo khỏi drone, chuyển sang Battery Management tại Hub tiếp nhận ──
    released_battery_id = mission.battery_id
    if mission.battery_id:
        battery = await db.get(Battery, mission.battery_id)
        if battery:
            battery.drone_id = None
            if receiving_hub_id:
                battery.current_hub_id = receiving_hub_id
            if body and body.battery_faulty:
                battery.status = batteries_status.REPLACED

    # Đảm bảo bất kỳ viên pin nào khác đang gắn trên drone này cũng được tháo ra đưa về Battery Management
    if mission.drone_id:
        attached_bats_res = await db.execute(
            select(Battery).where(Battery.drone_id == mission.drone_id)
        )
        for b in attached_bats_res.scalars().all():
            b.drone_id = None
            if receiving_hub_id:
                b.current_hub_id = receiving_hub_id
            if body and body.battery_faulty:
                b.status = batteries_status.REPLACED
            if not released_battery_id:
                released_battery_id = b.id

    # ── 5. Order: DELIVERED_TO_HUB (nếu bình thường hoặc sự cố đáp đúng Hub Đích) hoặc AT_HUB + replan (nếu đáp Hub khác) ──
    confirm_msg = "Arrival confirmed. Mission completed, drone returned to Hub Fleet, and battery moved to Battery Management."
    late_comp_result = None
    if is_incident_flight and receiving_hub_id:
        mission.destination_hub_id = receiving_hub_id

    try:
        if mission.order_id:
            order_result = await db.execute(
                select(OrderModel).where(OrderModel.id == mission.order_id)
            )
            order_obj = order_result.scalar_one_or_none()
            
            # ── Lưu proof image vào Order.proof_images_json (Crash Recovery) ──
            if order_obj and body and body.proof_image_url:
                proof_stage = body.stage or "PACKAGE_UNLOADED_FROM_DRONE"
                proof_entry = build_order_proof_image_entry(
                    stage=proof_stage,
                    checklist=None,
                    proof_image_url=body.proof_image_url,
                    technician_id=str(user.id),
                    hub_id=receiving_hub_id,
                    mission_id=mission.id,
                    note="Crash recovery proof image",
                )
                if order_obj.proof_images_json is None:
                    order_obj.proof_images_json = []
                order_obj.proof_images_json.append(proof_entry)
            if order_obj:
                hub = None
                hub_name = None
                if receiving_hub_id:
                    hub = await db.get(HubModel, receiving_hub_id)
                    hub_name = hub.name if hub else None

                landed_at_destination = bool(
                    receiving_hub_id
                    and order_obj.destination_hub_id
                    and int(receiving_hub_id) == int(order_obj.destination_hub_id)
                )
                is_package_lost = bool(body and getattr(body, "package_lost", False))

                if is_incident_flight and is_package_lost:
                    # Xác nhận thu hồi drone sau sự cố nhưng kiện hàng đã hư hỏng/thất lạc -> Hủy đơn + báo Admin hoàn tiền
                    order_obj.status = OrderStatus.CANCELLED
                    order_obj.cancelled_at = now
                    order_obj.replan_required_at = None
                    order_obj.updated_at = now
                    if open_incident:
                        open_incident.status = IncidentStatus.CLOSED
                    confirm_msg = (
                        "Crash recovery confirmed: package marked as lost/damaged. Order cancelled and "
                        "Operators/Admins notified for refund processing; drone placed into Maintenance."
                    )

                    from app.modules.system.models import Notification as _Notif, NotificationType as _NT
                    from app.core.timezone import get_vn_datetime as _vn_tz
                    from app.shared.workers import get_operator_and_admin_ids
                    now_tz = _vn_tz()

                    if order_obj.customer_id:
                        db.add(_Notif(
                            user_id=order_obj.customer_id,
                            title="Order Cancelled After Flight Crash — Refund Initiated",
                            message=(
                                f"Unfortunately, your package for order #{order_obj.id} was lost/damaged during an "
                                f"in-flight crash on Mission #{mission.id}. Our support team has cancelled the order and initiated refund handling."
                            ),
                            notifications_type=_NT.SYSTEM_ALERT,
                            reference_id=f"CRASH_LOST_{mission.id}",
                            mission_id=str(mission.id),
                            created_at=now_tz,
                        ))

                    for op_adm_id in await get_operator_and_admin_ids(db):
                        db.add(_Notif(
                            user_id=op_adm_id,
                            title=f"Crash Recovery: Package Lost for Order #{order_obj.id}",
                            message=(
                                f"Technician confirmed drone #{mission.drone_id} recovery at {hub_name or f'Hub #{receiving_hub_id}'}, "
                                f"but package #{order_obj.id} was lost/damaged. Order marked CANCELLED — please process PayOS refund if PAID."
                            ),
                            notifications_type=_NT.SYSTEM_ALERT,
                            reference_id=f"CRASH_LOST_{mission.id}",
                            mission_id=str(mission.id),
                            drone_id=str(mission.drone_id) if mission.drone_id else None,
                            created_at=now_tz,
                        ))

                elif is_incident_flight and not landed_at_destination:
                    # Kiện hàng hạ cánh khẩn cấp / thu hồi tại Hub khác (không phải Hub Đích) -> Bảo toàn order.origin_hub_id!
                    order_obj.status = OrderStatus.AT_HUB
                    order_obj.replan_required_at = now
                    order_obj.origin_received_at = order_obj.origin_received_at or now
                    order_obj.origin_received_by = order_obj.origin_received_by or str(user.id)
                    order_obj.updated_at = now
                    if is_crash_flight and open_incident and open_incident.status == IncidentStatus.OPEN:
                        open_incident.status = IncidentStatus.INVESTIGATING
                    confirm_msg = (
                        "Crash recovery confirmed at Hub. Package secured and ready for replanning; drone placed into Maintenance."
                        if is_crash_flight
                        else "Emergency arrival confirmed. Package secured at intermediate hub for replanning; drone placed into Maintenance."
                    )

                    # Gửi email thông báo sự cố cho cả người gửi (qua Account.email) và người nhận (nếu có email)
                    incident_detail = ""
                    if body and body.issue_description:
                        incident_detail = body.issue_description.strip()
                    elif open_incident and open_incident.description:
                        incident_detail = open_incident.description.strip()

                    sender_email_addr = None
                    if order_obj.customer_id:
                        from app.modules.auth.models import Account
                        cust_acc = await db.get(Account, str(order_obj.customer_id))
                        sender_email_addr = cust_acc.email if (cust_acc and cust_acc.email) else None

                    if sender_email_addr:
                        from app.core.email import send_incident_notification_email
                        pending_bg_emails.append((
                            send_incident_notification_email,
                            dict(
                                to_email=sender_email_addr,
                                order_id=order_obj.id,
                                incident_detail=incident_detail,
                                role="sender",
                                hub=_email_hub_info(hub),
                                frontend_url=settings.FRONTEND_URL,
                            ),
                        ))
                    if order_obj.receiver_email:
                        from app.core.email import send_incident_notification_email
                        pending_bg_emails.append((
                            send_incident_notification_email,
                            dict(
                                to_email=order_obj.receiver_email,
                                order_id=order_obj.id,
                                incident_detail=incident_detail,
                                role="receiver",
                                hub=_email_hub_info(hub),
                                frontend_url=settings.FRONTEND_URL,
                            ),
                        ))

                    from app.modules.system.models import Notification as _Notif, NotificationType as _NT
                    # Thông báo cho Customer: đơn hàng tạm hoãn do sự cố kỹ thuật và đang được sắp xếp lại
                    if order_obj.customer_id:
                        db.add(_Notif(
                            user_id=order_obj.customer_id,
                            title="Order delayed due to technical incident",
                            message=(
                                f"Order #{order_obj.id} encountered an incident in flight and is safely secured at "
                                f"{hub_name or 'a safe hub'}. A replacement flight is being arranged."
                            ),
                            notifications_type=_NT.MISSION_STATUS,
                            reference_id=f"DRONE_INCIDENT_{mission.id}",
                            mission_id=str(mission.id),
                            created_at=now,
                        ))

                    if is_crash_flight:
                        from app.shared.workers import get_operator_ids
                        for op_id in await get_operator_ids(db):
                            db.add(_Notif(
                                user_id=op_id,
                                title=f"Package Recovered at {hub_name or f'Hub #{receiving_hub_id}'} — Ready to Replan",
                                message=(
                                    f"Technician recovered Drone #{mission.drone_id} and Order #{order_obj.id} back to "
                                    f"{hub_name or f'Hub #{receiving_hub_id}'}. Order is now ready for replacement mission planning."
                                ),
                                notifications_type=_NT.MISSION_STATUS,
                                reference_id=f"RECOVERED_REPLAN_{mission.id}",
                                mission_id=str(mission.id),
                                created_at=now,
                            ))
                else:
                    # Đáp/thu hồi đúng Hub đích (bình thường HOẶC sự cố khẩn cấp tại Hub đích) -> Hoàn tất giao đơn!
                    if is_incident_flight and landed_at_destination:
                        mission.status = MissionStatus.ARRIVAL_COMPLETED
                        confirm_msg = "Arrival confirmed at destination hub. Order delivered cleanly; drone placed into Maintenance for technical inspection."
                    order_obj.status = OrderStatus.DELIVERED_TO_HUB
                    order_obj.updated_at = now

                    # Đồng bộ DELIVERED_TO_HUB cho tất cả các đơn gộp phụ (nếu mission là chuyến bay gộp đơn)
                    from app.modules.missions.bundle_service import extract_mission_bundle_info
                    _bundle_arr_info = extract_mission_bundle_info(mission)
                    _sec_arr_ids = _bundle_arr_info.get("secondary_order_ids") or []
                    if _sec_arr_ids:
                        _sec_arr_orders = (
                            await db.execute(select(OrderModel).where(OrderModel.id.in_(_sec_arr_ids)))
                        ).scalars().all()
                        for _so in _sec_arr_orders:
                            _so.status = OrderStatus.DELIVERED_TO_HUB
                            _so.updated_at = now
                            if _so.customer_id:
                                from app.modules.system.models import Notification as _BNotif, NotificationType as _BNT
                                db.add(_BNotif(
                                    user_id=_so.customer_id,
                                    title="Drone Arrived at Hub — Your Package Is Ready!",
                                    message=(
                                        f"Your bundled order #{_so.id} has been delivered by drone to "
                                        f"{hub_name or 'the destination hub'}. Please pick up your package at your earliest convenience."
                                    ),
                                    notifications_type=_BNT.MISSION_STATUS,
                                    reference_id=f"DRONE_ARRIVED_{mission.id}",
                                    mission_id=str(mission.id),
                                    created_at=now,
                                ))

                    # ── Mục 6: Kiểm tra giao trễ hạn & tính đền bù khi chọn Route khác EXPRESS ──
                    try:
                        from app.modules.missions.compensation_service import (
                            apply_late_delivery_compensation_if_applicable,
                            extract_mission_override_and_compensation,
                        )
                        orig_hub_comp = (
                            await db.get(HubModel, order_obj.origin_hub_id)
                            if order_obj.origin_hub_id else None
                        )
                        actual_arr_ts = mission.arrived_at or now
                        late_comp_result = await apply_late_delivery_compensation_if_applicable(
                            db=db,
                            mission=mission,
                            order_obj=order_obj,
                            actual_arrival_at=actual_arr_ts,
                            origin_hub=orig_hub_comp,
                            dest_hub=hub,
                        )
                        if late_comp_result and float(late_comp_result.get("total_refund_amount") or 0) > 0 and order_obj.customer_id:
                            from app.modules.auth.models import Account as _CompAcc
                            _comp_acc = await db.get(_CompAcc, str(order_obj.customer_id))
                            _comp_mail = (_comp_acc.email if _comp_acc and _comp_acc.email else None) or (order_obj.sender_email or "").strip() or None
                            if _comp_mail:
                                from app.core.email import send_refund_email as _send_comp_email
                                pending_bg_emails.append((
                                    _send_comp_email,
                                    dict(
                                        to_email=_comp_mail,
                                        order_id=order_obj.id,
                                        refund_amount=float(late_comp_result["total_refund_amount"]),
                                        refund_reason=late_comp_result.get("refund_reason") or "Late delivery compensation",
                                        refund_type="SLA_COMPENSATION",
                                        original_amount=order_obj.delivery_fee,
                                        origin_hub=_email_hub_info(orig_hub_comp),
                                        destination_hub=_email_hub_info(hub),
                                        late_minutes=late_comp_result.get("late_minutes"),
                                        reason_code="WEATHER" if str(late_comp_result.get("reason_type")).upper() == "WEATHER_SAFETY" else "OPERATOR",
                                        weather=late_comp_result.get("weather_evidence"),
                                        frontend_url=settings.FRONTEND_URL,
                                    ),
                                ))                        # Xử lý thêm cho các đơn gộp EXPRESS khác (nếu có) trong route_override
                        ro_meta = extract_mission_override_and_compensation(mission).get("route_override") or {}
                        extra_exp_ids = [
                            str(eid) for eid in (ro_meta.get("affected_express_order_ids") or [])
                            if str(eid) != str(order_obj.id)
                        ]
                        if extra_exp_ids:
                            extra_orders = list(
                                (await db.execute(select(OrderModel).where(OrderModel.id.in_(extra_exp_ids)))).scalars().all()
                            )
                            for eo in extra_orders:
                                eo_orig = (
                                    await db.get(HubModel, eo.origin_hub_id)
                                    if eo.origin_hub_id else orig_hub_comp
                                )
                                await apply_late_delivery_compensation_if_applicable(
                                    db=db,
                                    mission=mission,
                                    order_obj=eo,
                                    actual_arrival_at=actual_arr_ts,
                                    origin_hub=eo_orig,
                                    dest_hub=hub,
                                )
                    except Exception as _comp_err:
                        print(f"[ARRIVAL] Failed to evaluate late delivery compensation: {_comp_err}")

                    if order_obj.receiver_email:
                        pending_bg_emails.append((
                            send_hub_arrival_email,
                            dict(
                                to_email=order_obj.receiver_email,
                                order_id=order_obj.id,
                                hub_name=hub_name,
                                frontend_url=settings.FRONTEND_URL,
                                hub=_email_hub_info(hub),
                                arrived_at=now.strftime('%H:%M %d/%m/%Y'),
                                receiver_name=order_obj.receiver_name,
                                receiver_phone=order_obj.receiver_phone,
                            ),
                        ))

                    # ── Notify Customer: drone đã tới Hub đích ───────────────────
                    if order_obj.customer_id:
                        from app.modules.system.models import Notification as _Notif, NotificationType as _NT
                        db.add(_Notif(
                            user_id=order_obj.customer_id,
                            title=f"Order #{order_obj.id} Delivered to Destination Hub",
                            message=(
                                f"Your order #{order_obj.id} has been delivered by drone to "
                                f"{hub_name or 'the destination hub'}. "
                                f"The recipient has been notified by email to pick up the package "
                                f"(held for up to 5 days)."
                            ),
                            notifications_type=_NT.MISSION_STATUS,
                            reference_id=f"DRONE_ARRIVED_{mission.id}",
                            payload=make_payload(
                                "HUB_ARRIVAL", order_id=order_obj.id, mission_id=str(mission.id), hub_name=hub_name,
                            ),
                            mission_id=str(mission.id),
                            created_at=now,
                        ))

                    # ── Notify Technicians at receiving hub: drone arrived ─────────
                    try:
                        from app.modules.system.models import Notification as _ANotif, NotificationType as _ANT
                        from app.modules.auth.models import User as _AUser, ROLE_NAME_TO_ID as _AROLE_MAP
                        from app.shared.roles import UserRole as _ARole
                        _a_tech_role_id = _AROLE_MAP.get(_ARole.TECHNICIAN)
                        if receiving_hub_id and _a_tech_role_id:
                            _a_hub_name = hub_name or f"Hub #{receiving_hub_id}"
                            _a_tech_res = await db.execute(
                                select(_AUser.id).where(
                                    _AUser.role_id == _a_tech_role_id,
                                    _AUser.hub_id == int(receiving_hub_id),
                                )
                            )
                            for _atid in _a_tech_res.scalars().all():
                                db.add(_ANotif(
                                    user_id=_atid,
                                    title=f"Drone Arrived at {_a_hub_name} — Ready for Inspection",
                                    message=(
                                        f"Drone #{mission.drone_id} has landed at {_a_hub_name} "
                                        f"(Mission #{mission.id}). Please proceed with post-flight inspection."
                                    ),
                                    notifications_type=_ANT.MAINTENANCE,
                                    reference_id=f"DRONE_ARRIVED_TECH_{mission.id}",
                                    payload=make_payload(
                                        "HUB_ARRIVAL_INSPECTION", order_id=order_obj.id, mission_id=str(mission.id),
                                        hub_name=_a_hub_name, drone_id=mission.drone_id, battery_id=mission.battery_id,
                                        checklist=[
                                            {"item_name": "Post-flight drone inspection", "is_completed": False},
                                            {"item_name": "Check battery condition", "is_completed": False},
                                        ],
                                    ),
                                    mission_id=str(mission.id),
                                    drone_id=str(mission.drone_id) if mission.drone_id else None,
                                    created_at=now,
                                ))
                    except Exception as _ae:
                        print(f"[ARRIVAL] Failed to notify hub technicians: {_ae}")

                    # ── Notify Operators: technician confirmed the package arrived at the final hub ──
                    try:
                        from app.modules.system.models import Notification as _ONotif, NotificationType as _ONT
                        from app.shared.workers import get_operator_ids as _get_op_ids
                        _o_hub_name = hub_name or f"Hub #{receiving_hub_id}"
                        for _oid in await _get_op_ids(db):
                            db.add(_ONotif(
                                user_id=str(_oid),
                                title=f"Package arrived at {_o_hub_name} — Mission #{mission.id}",
                                message=(
                                    f"Technician confirmed arrival of order #{order_obj.id} at {_o_hub_name} "
                                    f"(Mission #{mission.id})."
                                ),
                                notifications_type=_ONT.MISSION_STATUS,
                                reference_id=f"PACKAGE_ARRIVED_OP_{mission.id}",
                                payload=make_payload(
                                    "PACKAGE_ARRIVED", order_id=order_obj.id, mission_id=str(mission.id),
                                    hub_name=_o_hub_name, drone_id=mission.drone_id, battery_id=mission.battery_id,
                                ),
                                mission_id=str(mission.id),
                                created_at=now,
                            ))
                    except Exception as _oe:
                        print(f"[ARRIVAL] Failed to notify operators: {_oe}")
    except Exception as e:
        print(f"[ORDER_CONFIRM] Lỗi cập nhật đơn hàng: {e}")

    # ── Mục 8: Log hình ảnh minh chứng PACKAGE_UNLOADED_FROM_DRONE ──────────
    if body and hasattr(body, 'proof_image_url') and body.proof_image_url and mission.order_id:
        order_obj = await db.get(OrderModel, mission.order_id)
        if order_obj:
            proof_entry = build_order_proof_image_entry(
                stage="PACKAGE_UNLOADED_FROM_DRONE",
                checklist=getattr(body, 'checklist', None),
                proof_image_url=body.proof_image_url,
                hub_id=receiving_hub_id,
                mission_id=mission.id,
                drone_id=mission.drone_id,
                note=getattr(body, 'note', None),
                technician_id=str(user.id),
                recorded_at=now,
            )
            
            # Thêm vào mảng proof_images_json của order chính và toàn bộ đơn gộp phụ (nếu có)
            order_obj.proof_images_json = list(order_obj.proof_images_json or []) + [proof_entry]
            from app.modules.missions.bundle_service import extract_mission_bundle_info as _emb_arr
            _sec_proof_arr_ids = _emb_arr(mission).get("secondary_order_ids") or []
            if _sec_proof_arr_ids:
                _sec_proof_arr_orders = (
                    await db.execute(select(OrderModel).where(OrderModel.id.in_(_sec_proof_arr_ids)))
                ).scalars().all()
                for _spao in _sec_proof_arr_orders:
                    _spao.proof_images_json = list(_spao.proof_images_json or []) + [proof_entry]
            
            # Ghi log vào activity_logs
            try:
                from app.modules.system.models import ActivityLog
                db.add(ActivityLog(
                    user_id=str(user.id),
                    user_email=user.email,
                    role=user.role.value if user.role else None,
                    action="RECORD_PROOF_IMAGE",
                    resource_type="order",
                    resource_id=order_obj.id,
                    description=f"Recorded proof image at PACKAGE_UNLOADED_FROM_DRONE stage for mission {mission.id}",
                    status="success",
                    details_json={
                        "stage": "PACKAGE_UNLOADED_FROM_DRONE",
                        "mission_id": mission.id,
                        "hub_id": receiving_hub_id,
                        "has_image": bool(body.proof_image_url),
                        "checklist_items": len(getattr(body, 'checklist', [])) if hasattr(body, 'checklist') else 0,
                    },
                    created_at=now,
                ))
            except Exception as e:
                print(f"[ACTIVITY LOG ERROR] Failed to log proof image for confirm-arrival: {e}")

    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()

    # Gửi email ở nền sau khi đã commit DB để giải phóng row locks ngay lập tức
    for email_fn, email_kwargs in pending_bg_emails:
        background_tasks.add_task(email_fn, **email_kwargs)

    return {
        "message": confirm_msg,
        "mission_id": mission.id,
        "order_id": mission.order_id,
        "mission_status": mission.status.value if hasattr(mission.status, "value") else str(mission.status),
        "handling_status": None,
        "confirmed_by": user.id,
        "arrival_confirmed_at": mission.arrival_confirmed_at.isoformat() if mission.arrival_confirmed_at else None,
        "drone_id": drone.id if drone else None,
        "drone_status": drone.status.value if drone else None,
        "hub_id": receiving_hub_id,
        "battery_released": released_battery_id,
        "legs_completed": len(legs),
        "late_delivery_compensation": late_comp_result,
    }


# ── Drone Profile ─────────────────────────────────────────────────────────────

@router.get("/drones", response_model=list[DroneProfileResponse])
async def list_drones(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """Chỉ trả về drone tại hub của technician đang đăng nhập."""
    query = (
        select(
            Drone,
            Hub.name.label("hub_name"),
            Battery.id.label("installed_battery_id"),
            Battery.serial_number.label("battery_code")
        )
        .outerjoin(Hub, Drone.current_hub_id == Hub.id)
        .outerjoin(Battery, Battery.drone_id == Drone.id)
        .order_by(Drone.id)
    )

    # Filter theo hub của technician
    if user.hub_id:
        query = query.where(Drone.current_hub_id == int(user.hub_id))

    result = await db.execute(query)
    rows = result.all()
    
    response = []
    for row in rows:
        drone, hub_name, installed_battery_id, battery_code = row
        drone_dict = drone.__dict__.copy()
        drone_dict["hub_name"] = hub_name
        drone_dict["installed_battery_id"] = installed_battery_id
        drone_dict["battery_code"] = battery_code
        response.append(drone_dict)
    
    return response


@router.get("/drones/{drone_id}", response_model=DroneProfileResponse)
async def get_drone_profile(
    drone_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    query = (
        select(
            Drone,
            Hub.name.label("hub_name"),
            Battery.id.label("installed_battery_id"),
            Battery.serial_number.label("battery_code")
        )
        .outerjoin(Hub, Drone.current_hub_id == Hub.id)
        .outerjoin(Battery, Battery.drone_id == Drone.id)
        .where(Drone.id == drone_id)
    )
    # Technician chỉ xem drone tại hub của mình
    if user.hub_id:
        query = query.where(Drone.current_hub_id == int(user.hub_id))
    result = await db.execute(query)
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Drone not found or not at your hub")
        
    drone, hub_name, installed_battery_id, battery_code = row
    drone_dict = drone.__dict__.copy()
    drone_dict["hub_name"] = hub_name
    drone_dict["installed_battery_id"] = installed_battery_id
    drone_dict["battery_code"] = battery_code
    
    # last_flight_at
    mission_res = await db.execute(
        select(Mission.arrived_at)
        .where(Mission.drone_id == drone_id, Mission.status == MissionStatus.ARRIVAL_COMPLETED)
        .order_by(Mission.arrived_at.desc())
        .limit(1)
    )
    drone_dict["last_flight_at"] = mission_res.scalar_one_or_none()
    
    # next_maintenance_at
    schedule_res = await db.execute(
        select(MaintenanceSchedule.next_inspection_at)
        .where(MaintenanceSchedule.drone_id == drone_id)
        .order_by(MaintenanceSchedule.next_inspection_at.asc())
        .limit(1)
    )
    drone_dict["next_maintenance_at"] = schedule_res.scalar_one_or_none()
    
    # last_maintenance_at
    wo_res = await db.execute(
        select(WorkOrder.completed_at)
        .where(WorkOrder.drone_id == drone_id, WorkOrder.status == WorkOrderStatus.COMPLETED)
        .order_by(WorkOrder.completed_at.desc())
        .limit(1)
    )
    drone_dict["last_maintenance_at"] = wo_res.scalar_one_or_none()
    
    return drone_dict


@router.get("/drones/{drone_id}/flight-history", response_model=list, summary="Lịch bay của drone")
async def get_drone_flight_history(
    drone_id: str,
    limit: int = 50,
    offset: int = 0,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch bay của drone (Flight History).
    
    - TECHNICIAN: chỉ xem drone tại hub của mình
    - Trả về danh sách missions, sorted by arrived_at DESC (gần nhất trước)
    - Mỗi mission có field `is_relay_mission` để phân biệt chuyến bay thường vs chuyến bay trung gian
    """
    from app.modules.missions.models import Mission, Order as OrderModel, MissionLeg
    
    # Kiểm tra drone có tại hub của technician không
    drone = await db.get(Drone, drone_id)
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    if user.hub_id and drone.current_hub_id != int(user.hub_id):
        raise HTTPException(status_code=403, detail="Drone is not at your hub")
    
    # Lấy flight history
    query = (
        select(
            Mission.id.label("mission_id"),
            Mission.status.label("mission_status"),
            Mission.start_time,
            Mission.arrived_at,
            Mission.battery_id,
            OrderModel.id.label("order_id"),
        )
        .outerjoin(OrderModel, Mission.order_id == OrderModel.id)
        .where(
            Mission.drone_id == drone_id,
            Mission.status == MissionStatus.ARRIVAL_COMPLETED
        )
        .order_by(Mission.arrived_at.desc())
        .limit(limit)
        .offset(offset)
    )
    
    result = await db.execute(query)
    rows = result.fetchall()
    # [PERF NOTE] Đếm số chặng của toàn bộ missions bằng 1 câu GROUP BY thay vì query N+1 trong vòng lặp.
    mission_ids = [r.mission_id for r in rows if r.mission_id is not None]
    legs_count_map: dict[str, int] = {}
    if mission_ids:
        lc_res = await db.execute(
            select(MissionLeg.mission_id, func.count(MissionLeg.id))
            .where(MissionLeg.mission_id.in_(mission_ids))
            .group_by(MissionLeg.mission_id)
        )
        legs_count_map = {mid: int(cnt) for mid, cnt in lc_res.all()}

    flights = []
    for row in rows:
        duration_min = None
        if row.start_time and row.arrived_at:
            duration = row.arrived_at - row.start_time
            duration_min = int(duration.total_seconds() / 60)

        legs_count = legs_count_map.get(row.mission_id, 0)
        is_relay_mission = legs_count > 1  # Nếu > 1 leg → là chuyến bay trung gian
        
        flights.append({
            "mission_id": row.mission_id,
            "order_id": row.order_id,
            "started_at": row.start_time,
            "arrived_at": row.arrived_at,
            "duration_minutes": duration_min,
            "battery_id": row.battery_id,
            "is_relay_mission": is_relay_mission,
            "legs_count": legs_count,
        })
    
    return flights


@router.get("/drones/{drone_id}/maintenance-history", response_model=list, summary="Lịch bảo trì của drone")
async def get_drone_maintenance_history(
    drone_id: str,
    limit: int = 50,
    offset: int = 0,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch bảo trì của drone (Maintenance History).
    
    - TECHNICIAN: chỉ xem drone tại hub của mình
    - Trả về danh sách work orders + maintenance records, sorted by resolved_at DESC (gần nhất trước)
    """
    # Kiểm tra drone có tại hub của technician không
    drone = await db.get(Drone, drone_id)
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    if user.hub_id and drone.current_hub_id != int(user.hub_id):
        raise HTTPException(status_code=403, detail="Drone is not at your hub")
    
    # Lấy maintenance history từ bảng work_orders đã hợp nhất
    query = (
        select(WorkOrder)
        .where(WorkOrder.drone_id == drone_id)
        .order_by(WorkOrder.resolved_at.desc().nullslast())
        .limit(limit)
        .offset(offset)
    )
    
    result = await db.execute(query)
    work_orders = result.scalars().all()
    maintenance_records = []
    for wo in work_orders:
        maintenance_records.append({
            "work_order_id": wo.id,
            "status": wo.status.value if wo.status else None,
            "issue_description": wo.issue_description,
            "action_taken": wo.action_taken,
            "resolved_at": wo.resolved_at,
            "maintenance_type": "Scheduled" if wo.scheduled_at else "Corrective",
            "record_description": wo.diagnosis or wo.issue_description,
        })
    
    return maintenance_records


@router.get("/drones/{drone_id}/battery-history", response_model=list, summary="Lịch pin của drone")
async def get_drone_battery_history(
    drone_id: str,
    limit: int = 50,
    offset: int = 0,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch pin của drone (Battery History).
    
    - TECHNICIAN: chỉ xem drone tại hub của mình
    - Trả về danh sách BatteryHistoryEntry từ activity_logs
    """
    # Kiểm tra drone có tại hub của technician không
    drone = await db.get(Drone, drone_id)
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    if user.hub_id and drone.current_hub_id != int(user.hub_id):
        raise HTTPException(status_code=403, detail="Drone is not at your hub")
    
    # Lấy battery history từ activity_logs (resource_type=drone, action=BATTERY_INSTALLED_ON_DRONE hoặc BATTERY_SWAPPED)
    from app.modules.system.models import ActivityLog
    query = (
        select(ActivityLog)
        .where(
            ActivityLog.resource_type == "drone",
            ActivityLog.resource_id == drone_id,
            ActivityLog.action.in_(["BATTERY_INSTALLED_ON_DRONE", "BATTERY_SWAPPED"])
        )
        .order_by(ActivityLog.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    
    result = await db.execute(query)
    logs = result.scalars().all()
    
    battery_history = []
    for log in logs:
        entry = {
            "id": log.id,
            "stage": log.action,
            "action": "install" if log.action == "BATTERY_INSTALLED_ON_DRONE" else "swap",
            "details": log.details_json,
            "recorded_at": log.created_at,
            "technician_id": log.details_json.get("technician_id") if log.details_json else None,
        }
        battery_history.append(entry)
    
    return battery_history


@router.patch("/drones/{drone_id}/status", response_model=DroneProfileResponse)
async def update_drone_status(
    drone_id: str,
    body: DroneStatusUpdate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    drone = await db.get(Drone, drone_id)
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    from app.modules.iot_telemetry.protection import ensure_drone_not_observation_only
    await ensure_drone_not_observation_only(db, drone.id)
    
    # Nếu cố gắng update status từ MAINTENANCE thành AVAILABLE → kiểm tra có alert pending không
    if drone.status == DroneStatus.MAINTENANCE and body.status == DroneStatus.AVAILABLE:
        pending_alerts_result = await db.execute(
            select(MaintenanceAlert).where(
                MaintenanceAlert.drone_id == drone_id,
                MaintenanceAlert.work_order_id == None,  # alert chưa được xử lý (chưa có work order)
                MaintenanceAlert.status == "Pending"
            ).limit(1)
        )
        if pending_alerts_result.scalars().first():
            raise HTTPException(
                status_code=400,
                detail="Cannot set drone status to Available while there is an unresolved Pending Maintenance Alert. Please resolve the alert first."
            )
    
    # ── Mục 9: Log drone status change ───────────────────────────────────
    old_status = drone.status
    now = get_vn_naive_datetime()
    
    if old_status != body.status:
        try:
            from app.modules.system.models import ActivityLog
            
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="DRONE_STATUS_CHANGED",
                resource_type="drone",
                resource_id=drone_id,
                description=f"Drone {drone_id} status changed from {old_status.value if hasattr(old_status, 'value') else str(old_status)} to {body.status.value if hasattr(body.status, 'value') else str(body.status)}",
                status="success",
                details_json={
                    "stage": "DRONE_STATUS_CHANGED",
                    "old_status": old_status.value if hasattr(old_status, "value") else str(old_status),
                    "new_status": body.status.value if hasattr(body.status, "value") else str(body.status),
                    "reason": getattr(body, 'reason', None),
                    "drone_id": drone_id,
                    "technician_id": str(user.id),
                },
                created_at=now,
            ))
        except Exception as e:
            print(f"[ACTIVITY LOG ERROR] Failed to log drone status change: {e}")
    
    try:
        from app.modules.system.notifications.service import notify_drone_status_change
        await notify_drone_status_change(
            db, drone_id=drone_id,
            old_status=old_status.value if hasattr(old_status, 'value') else str(old_status),
            new_status=body.status.value if hasattr(body.status, 'value') else str(body.status),
            reason=getattr(body, 'reason', None), exclude_user_ids=[str(user.id)],
        )
    except Exception as e:
        print(f'[NOTIFICATION] Failed to notify drone status change: {e}')
    drone.status = body.status
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    return drone


def get_estimated_charging_minutes(current_charge: int, cycle_duration_min: int = 15) -> int:
    if current_charge is None or current_charge >= 100: 
        return 0
    cycles = 0
    charge = float(current_charge)
    while charge < 99.0:
        if charge < 80:
            charge += 40
        else:
            charge += 0.5 * (100 - charge)
        cycles += 1
    return cycles * cycle_duration_min


@router.get("/batteries", response_model=list[BatteryResponse])
async def get_hub_batteries(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    if not user.hub_id:
        return []
    
    hub_id = int(user.hub_id) if str(user.hub_id).isdigit() else user.hub_id
    
    result = await db.execute(
        select(Battery).where(Battery.current_hub_id == hub_id).order_by(Battery.id)
    )
    batteries = result.scalars().all()

    # Import helper tính vòng đời & trạng thái khả dụng pin (on-the-fly, không lưu DB)
    from app.modules.fleet.models import compute_battery_lifecycle, compute_battery_available_status

    response = []
    for b in batteries:
        avail_status = compute_battery_available_status(b)
        avail_str = avail_status.value if hasattr(avail_status, "value") else str(avail_status)
        mins = get_estimated_charging_minutes(b.charge_level_pct) if avail_str == "Charging" else 0
        lifecycle_status, days_until_expiry = compute_battery_lifecycle(b)
        response.append({
            "id": b.id,
            "serial_number": b.serial_number,
            "battery_model": b.battery_model,
            "capacity_wh": b.capacity_wh,
            "status": b.status,
            "drone_id": b.drone_id,
            "current_hub_id": b.current_hub_id,
            "charge_level_pct": b.charge_level_pct,
            "create_at": b.create_at,
            "update_at": b.update_at,
            "last_charged_at": b.last_charged_at,
            "estimated_minutes_remaining": mins,
            "available_status": avail_str,
            "lifecycle_status": lifecycle_status.value if hasattr(lifecycle_status, "value") else str(lifecycle_status),
            "days_until_expiry": days_until_expiry,
        })
    return response


@router.post("/batteries/{battery_id}/use")
async def use_battery_for_mission(
    battery_id: str,
    body: BatteryUseRequest,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    battery = await db.get(Battery, str(battery_id))
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")
        
    mission = await db.get(Mission, body.mission_id)
    if not mission:
        raise HTTPException(status_code=404, detail="Mission not found")
        
    mission.battery_id = battery.id
    battery.status = batteries_status.ACTIVE
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    
    return {"message": "Battery assigned successfully"}


@router.post("/batteries/{battery_id}/mark-charged")
async def mark_battery_charged(
    battery_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Đánh dấu một viên pin đã sạc đầy (100%).
    GHI CHÚ: Mặc dù hệ thống đã có Worker tự động sạc pin theo thời gian (background job), 
    API này vẫn được giữ lại để đóng vai trò "Manual Override" (Ghi đè thủ công) phục vụ:
    1. Xử lý ngoại lệ ngoài đời thực (cảm biến IoT hỏng, Technician nhập pin mới kho vào).
    2. Sạc nhanh (Fast Charge) khẩn cấp.
    3. Phục vụ việc Demo đồ án nhánh chóng (không cần chờ chu kỳ Cronjob tự sạc).
    """
    battery = await db.get(Battery, battery_id)
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")
        
    # Tùy chọn: có thể kiểm tra xem pin có đúng ở hub của technician không
    # if user.hub_id and str(battery.current_hub_id) != str(user.hub_id):
    #     raise HTTPException(status_code=403, detail="Battery is not at your hub")
        
    battery.charge_level_pct = 100
    battery.last_charged_at = get_vn_naive_datetime()
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    
    return {
        "message": "Battery marked as 100% charged",
        "battery": {
            "id": battery.id,
            "serial_number": battery.serial_number,
            "charge_level_pct": battery.charge_level_pct,
            "current_hub_id": battery.current_hub_id,
            "last_charged_at": battery.last_charged_at.isoformat() if battery.last_charged_at else None,
        }
    }


@router.get("/batteries/{battery_id}/history", response_model=list, summary="Lịch pin")
async def get_battery_history(
    battery_id: str,
    limit: int = 50,
    offset: int = 0,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch tải/dỡ/kiểm tra của pin (Battery History).
    
    - Trả về danh sách BatteryHistoryEntry từ activity_logs
    - Bao gồm: install, remove, swap, inspection actions
    """
    battery = await db.get(Battery, battery_id)
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")
    
    # Lấy battery history từ activity_logs (resource_type=battery, action=BATTERY_INSTALLED_ON_DRONE hoặc BATTERY_SWAPPED)
    from app.modules.system.models import ActivityLog
    query = (
        select(ActivityLog)
        .where(
            ActivityLog.resource_type == "battery",
            ActivityLog.resource_id == battery_id,
            ActivityLog.action.in_(["BATTERY_INSTALLED_ON_DRONE", "BATTERY_SWAPPED", "BATTERY_CHARGED"])
        )
        .order_by(ActivityLog.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    
    result = await db.execute(query)
    logs = result.scalars().all()
    
    battery_history = []
    for log in logs:
        entry = {
            "id": log.id,
            "action": log.action,
            "details": log.details_json,
            "recorded_at": log.created_at,
            "technician_id": log.details_json.get("technician_id") if log.details_json else None,
            "drone_id": log.details_json.get("drone_id") if log.details_json else None,
        }
        battery_history.append(entry)
    
    return battery_history


# ── Maintenance Records ───────────────────────────────────────────────────────

@router.get("/maintenance-records/{drone_id}", response_model=list[MaintenanceRecordResponse])
async def get_maintenance_records(
    drone_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    result = await db.execute(
        select(WorkOrder)
        .where(
            WorkOrder.drone_id == drone_id,
            (WorkOrder.diagnosis.isnot(None)) | (WorkOrder.action_taken.isnot(None))
        )
        .order_by(WorkOrder.id.desc())
    )
    work_orders = result.scalars().all()
    response = []
    for wo in work_orders:
        response.append(MaintenanceRecordResponse(
            id=wo.id,
            work_order_id=wo.id,
            drone_id=wo.drone_id,
            performed_by=wo.technician_id,
            title=wo.title,
            diagnosis=wo.diagnosis,
            corrective_action=wo.action_taken,
            resulting_drone_status=wo.resulting_drone_status,
            created_at=wo.started_at or wo.scheduled_at,
            completed_at=wo.record_completed_at or wo.resolved_at or wo.completed_at,
            inspection_items=wo.inspection_items_json or [],
        ))
    return response


@router.post("/maintenance-records", response_model=MaintenanceRecordResponse, status_code=201)
async def create_maintenance_record(
    body: MaintenanceRecordCreate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    wo = await db.get(WorkOrder, body.work_order_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")

    now = get_vn_naive_datetime()
    wo.diagnosis = body.diagnosis
    wo.action_taken = body.corrective_action or wo.action_taken
    wo.resulting_drone_status = body.resulting_drone_status
    wo.record_completed_at = now
    if body.title:
        wo.title = body.title

    items = []
    for idx, item in enumerate(body.inspection_items or [], 1):
        items.append({
            "id": idx,
            "item_name": item.item_name,
            "is_completed": item.is_completed,
            "checked_at": now.isoformat() if item.is_completed else None,
        })
    wo.inspection_items_json = items

    await db.commit()
    await db.refresh(wo)

    return MaintenanceRecordResponse(
        id=wo.id,
        work_order_id=wo.id,
        drone_id=wo.drone_id,
        performed_by=user.id,
        title=wo.title,
        diagnosis=wo.diagnosis,
        corrective_action=wo.action_taken,
        resulting_drone_status=wo.resulting_drone_status,
        created_at=now,
        completed_at=wo.record_completed_at,
        inspection_items=items,
    )


# ── Work Order Logs ───────────────────────────────────────────────────────────

@router.get("/work-orders/{work_order_id}/logs", response_model=list[WorkOrderLogResponse])
async def get_work_order_logs(
    work_order_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    wo = await db.get(WorkOrder, work_order_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")
    logs = list(reversed(wo.status_logs_json or []))
    # Thêm diagnosis vào logs
    return {
        "diagnosis": wo.diagnosis,
        "status_logs": logs
    }


@router.get("/work-orders/{work_order_id}/proof-images", response_model=dict, summary="Lịch ảnh minh chứng công việc")
async def get_work_order_proof_images(
    work_order_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy tất cả ảnh minh chứng và lịch trạng thái của một Work Order.
    
    Trả về:
    - proof_images: Danh sách ảnh minh chứng (before/after/during/parts_replaced/incident_recovery)
    - parts_replaced_images: Danh sách ảnh minh chứng thay thế linh kiện
    - inspection_items: Danh sách items kiểm tra
    - status_logs: Danh sách thay đổi trạng thái
    """
    wo = await db.get(WorkOrder, work_order_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")
    
    return {
        "work_order_id": wo.id,
        "drone_id": wo.drone_id,
        "status": wo.status.value if wo.status else None,
        "diagnosis": wo.diagnosis,  # ← Thêm diagnosis
        "proof_images": list(reversed(wo.proof_images_json or [])),
        "parts_replaced_images": list(reversed(wo.parts_replaced_proof_json or [])),
        "inspection_items": wo.inspection_items_json or [],
        "status_logs": list(reversed(wo.status_logs_json or [])),
        "created_at": wo.created_at,
        "resolved_at": wo.resolved_at,
    }


# ── Maintenance Schedules ─────────────────────────────────────────────────────

@router.get("/maintenance-schedules", response_model=list[MaintenanceScheduleResponse])
async def list_maintenance_schedules(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    result = await db.execute(select(MaintenanceSchedule).order_by(MaintenanceSchedule.next_inspection_at))
    return result.scalars().all()


@router.get("/maintenance-schedules/drone/{drone_id}", response_model=list[MaintenanceScheduleResponse])
async def get_drone_maintenance_schedules(
    drone_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    result = await db.execute(
        select(MaintenanceSchedule)
        .where(MaintenanceSchedule.drone_id == drone_id)
        .order_by(MaintenanceSchedule.next_inspection_at)
    )
    return result.scalars().all()


@router.post("/maintenance-schedules", response_model=MaintenanceScheduleResponse, status_code=201)
async def create_maintenance_schedule(
    body: MaintenanceScheduleCreate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    now = get_vn_naive_datetime()
    next_inspection = now + timedelta(days=body.interval_days) if body.interval_days else None
    schedule = MaintenanceSchedule(
        drone_id=body.drone_id,
        maintenance_type=body.maintenance_type,
        interval_days=body.interval_days,
        interval_flight_hours=body.interval_flight_hours,
        next_inspection_at=next_inspection,
        status="active",
        created_at=now,
    )
    db.add(schedule)
    await db.commit()
    await db.refresh(schedule)
    return schedule


# ── Maintenance Alerts ────────────────────────────────────────────────────────

@router.get("/maintenance-alerts", response_model=list[MaintenanceAlertResponse])
async def list_maintenance_alerts(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """Chỉ trả alert mới nhất chưa được xử lý của mỗi drone tại hub của technician."""
    from sqlalchemy import func, desc
    from sqlalchemy.orm import aliased
    
    # Subquery: lấy alert_id mới nhất của mỗi drone (chưa có work order)
    latest_alert_subq = (
        select(func.max(MaintenanceAlert.id).label("max_id"))
        .where(MaintenanceAlert.work_order_id == None)
        .group_by(MaintenanceAlert.drone_id)
        .alias("latest_alerts")
    )
    
    _closed_statuses = ["Dismissed", "DISMISSED", "Resolved", "RESOLVED"]
    query = (
        select(MaintenanceAlert)
        .outerjoin(Drone, MaintenanceAlert.drone_id == Drone.id)
        .where(
            MaintenanceAlert.work_order_id == None,
            or_(MaintenanceAlert.status.is_(None), MaintenanceAlert.status.notin_(_closed_statuses)),
            MaintenanceAlert.id.in_(
                select(func.max(MaintenanceAlert.id))
                .where(
                    MaintenanceAlert.work_order_id == None,
                    or_(MaintenanceAlert.status.is_(None), MaintenanceAlert.status.notin_(_closed_statuses)),
                )
                .group_by(MaintenanceAlert.drone_id)
            ),
            Drone.status.in_([DroneStatus.MAINTENANCE, DroneStatus.AVAILABLE])  # ← Hiện cả 2
        )
        .order_by(MaintenanceAlert.id.desc())
    )
    
    # TECHNICIAN chỉ thấy alert của drone tại hub mình
    if user.hub_id and str(user.hub_id).isdigit():
        query = query.where(Drone.current_hub_id == int(user.hub_id))
    
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/maintenance-alerts/history", response_model=list[MaintenanceAlertResponse])
async def list_maintenance_alerts_history(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """Trả alerts đã được xử lý (đã có work order hoặc đã Dismissed) tại hub của technician."""
    query = (
        select(MaintenanceAlert)
        .outerjoin(Drone, MaintenanceAlert.drone_id == Drone.id)
        .where(or_(
            MaintenanceAlert.work_order_id != None,
            MaintenanceAlert.status.in_(["Dismissed", "DISMISSED"]),
        ))
        .order_by(MaintenanceAlert.id.desc())
    )
    
    # TECHNICIAN chỉ thấy alert của drone tại hub mình
    if user.hub_id and str(user.hub_id).isdigit():
        query = query.where(Drone.current_hub_id == int(user.hub_id))
    
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/maintenance-alerts/{alert_id}", response_model=MaintenanceAlertResponse)
async def get_maintenance_alert(
    alert_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    alert = await db.get(MaintenanceAlert, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    return alert


@router.patch("/maintenance-alerts/{alert_id}/acknowledge", response_model=MaintenanceAlertResponse)
async def acknowledge_alert(
    alert_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    **Acknowledge một MaintenanceAlert.**

    Technician xác nhận đã nhận và đang xử lý alert này.
    - Chuyển status từ `Pending` → `Acknowledged`.
    - Lưu `acknowledged_by` (user.id) và `acknowledged_at` (now).
    - Không thể acknowledge alert đã `Handled` hoặc đã được người khác acknowledge.
    - Idempotent: nếu cùng user acknowledge lại thì trả về alert hiện tại (không lỗi).
    """
    alert = await db.get(MaintenanceAlert, alert_id)
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")

    if alert.status == "Handled":
        raise HTTPException(status_code=400, detail="Alert has already been handled and cannot be acknowledged.")

    # Idempotent: nếu cùng user acknowledge lại thì trả về luôn
    if alert.status == "Acknowledged" and alert.acknowledged_by == user.id:
        return alert

    # Người khác đã acknowledge rồi
    if alert.status == "Acknowledged" and alert.acknowledged_by and alert.acknowledged_by != user.id:
        raise HTTPException(
            status_code=409,
            detail=f"This alert has already been acknowledged by another technician (ID: {alert.acknowledged_by})."
        )

    now = get_vn_naive_datetime()
    alert.status = "Acknowledged"
    alert.acknowledged_by = user.id
    alert.acknowledged_at = now

    await db.commit()
    await db.refresh(alert)
    return alert


# ── Work Order CRUD ───────────────────────────────────────────────────────────

@router.get("/hub-inventory", response_model=list[HubInventoryDetailedResponse])
async def get_hub_inventory_for_work_order(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """Lấy danh sách linh kiện trong kho của hub để technician chọn khi làm work order."""
    if not user.hub_id or not str(user.hub_id).isdigit():
        raise HTTPException(status_code=400, detail="Invalid Hub ID")
    
    query = (
        select(HubInventory)
        .where(HubInventory.hub_id == int(user.hub_id))
        .order_by(HubInventory.id)
    )
    
    result = await db.execute(query)
    hub_inventories = result.scalars().all()
    
    # [PERF NOTE] Nạp toàn bộ PartCategory trong 1 query IN (...), cấm await db.get(PartCategory, ...) trong vòng lặp.
    cat_ids = {hi.part_category_id for hi in hub_inventories if hi.part_category_id is not None}
    part_cats_map: dict[int, PartCategory] = {}
    if cat_ids:
        cats_res = await db.execute(select(PartCategory).where(PartCategory.id.in_(cat_ids)))
        part_cats_map = {pc.id: pc for pc in cats_res.scalars().all()}

    # Map sang HubInventoryDetailedResponse (include thông tin PartCategory)
    response = []
    for hi in hub_inventories:
        part_cat = part_cats_map.get(hi.part_category_id)
        response.append({
            "id": hi.id,
            "hub_id": hi.hub_id,
            "part_category": part_cat.__dict__ if part_cat else None,
            "quantity": hi.quantity,
            "min_stock_threshold": hi.min_stock_threshold,
            "is_low_stock": hi.quantity < hi.min_stock_threshold,
            "updated_at": hi.updated_at,
        })
    
    return response


@router.get("/work-orders", response_model=list[WorkOrderResponse])
async def list_work_orders(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    query = (
        select(
            WorkOrder,
            Drone.name.label("drone_code"),
            Drone.model.label("model"),
            User.full_name.label("assigned_technician_name")
        )
        .outerjoin(Drone, WorkOrder.drone_id == Drone.id)
        .outerjoin(User, cast(WorkOrder.technician_id, String) == User.id)
        .order_by(WorkOrder.id.desc())
    )
    
    # Filter: chỉ work orders của drone tại hub của technician
    if user.hub_id:
        query = query.where(Drone.current_hub_id == int(user.hub_id))
    
    result = await db.execute(query)
    rows = result.all()
    
    response = []
    for row in rows:
        wo, drone_code, model, assigned_technician_name = row
        wo_dict = wo.__dict__.copy()
        wo_dict["drone_code"] = drone_code
        wo_dict["model"] = model
        wo_dict["assigned_technician_name"] = assigned_technician_name
        response.append(wo_dict)
    
    return response


@router.get("/work-orders/{work_order_id}", response_model=WorkOrderResponse)
async def get_work_order(
    work_order_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    query = (
        select(
            WorkOrder,
            Drone.name.label("drone_code"),
            Drone.model.label("model"),
            User.full_name.label("assigned_technician_name")
        )
        .outerjoin(Drone, WorkOrder.drone_id == Drone.id)
        .outerjoin(User, cast(WorkOrder.technician_id, String) == User.id)
        .where(WorkOrder.id == work_order_id)
    )
    
    # Filter: chỉ work orders của drone tại hub của technician
    if user.hub_id:
        query = query.where(Drone.current_hub_id == int(user.hub_id))
    
    result = await db.execute(query)
    row = result.first()
    
    if not row:
        raise HTTPException(status_code=404, detail="Work order not found or not at your hub")
        
    wo, drone_code, model, assigned_technician_name = row
    wo_dict = wo.__dict__.copy()
    wo_dict["drone_code"] = drone_code
    wo_dict["model"] = model
    wo_dict["assigned_technician_name"] = assigned_technician_name
    
    return wo_dict


@router.post("/work-orders", response_model=WorkOrderResponse, status_code=201)
async def create_work_order(
    body: WorkOrderCreate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    from app.core.timezone import get_vn_naive_datetime
    
    wo = WorkOrder(
        drone_id=body.drone_id,
        battery_id=body.battery_id,
        technician_id=user.id,
        issue_description=body.issue_description,
        status=WorkOrderStatus.PENDING,
        created_at=get_vn_naive_datetime(),
    )
    db.add(wo)
    await db.flush()  # lấy wo.id trước khi commit

    # Cập nhật drone sang MAINTENANCE khi tạo work order (drone đi bảo trì)
    if body.drone_id:
        drone = await db.get(Drone, body.drone_id)
        if drone:
            drone.status = DroneStatus.MAINTENANCE
    
    # Cập nhật battery: set work_order_id để tracking pin đang dùng
    if body.battery_id:
        battery = await db.get(Battery, body.battery_id)
        if battery:
            battery.work_order_id = wo.id

    # Nếu tạo từ một alert → gắn work_order_id vào alert, chuyển alert sang history
    if body.alert_id:
        alert = await db.get(MaintenanceAlert, body.alert_id)
        if alert:
            alert.work_order_id = wo.id
    else:
        # Nếu không có alert_id, tự động tìm alert pending của drone này để gắn vào
        if body.drone_id:
            alert_res = await db.execute(
                select(MaintenanceAlert)
                .where(
                    MaintenanceAlert.drone_id == body.drone_id,
                    MaintenanceAlert.work_order_id == None,
                    MaintenanceAlert.status.in_(["Pending", "PENDING", "Acknowledged"])
                )
                .order_by(MaintenanceAlert.id.desc())
                .limit(1)
            )
            alert = alert_res.scalar_one_or_none()
            if alert:
                alert.work_order_id = wo.id

    # [PERF NOTE] Nạp HubInventory theo lô IN (...), tránh N+1 query theo từng linh kiện khi đóng work order.
    if body.parts_replaced:
        part_cat_ids = {
            item.get("part_category_id")
            for item in body.parts_replaced
            if item.get("part_category_id") is not None
        }
        inv_by_cat: dict[int, HubInventory] = {}
        if part_cat_ids:
            hub_inv_res = await db.execute(
                select(HubInventory).where(
                    HubInventory.hub_id == int(user.hub_id),
                    HubInventory.part_category_id.in_(part_cat_ids),
                )
            )
            inv_by_cat = {inv.part_category_id: inv for inv in hub_inv_res.scalars().all()}

        for part_item in body.parts_replaced:
            part_category_id = part_item.get("part_category_id")
            quantity = part_item.get("quantity", 1)
            if part_category_id:
                hub_inv = inv_by_cat.get(part_category_id)
                if hub_inv:
                    hub_inv.quantity = max(0, hub_inv.quantity - quantity)
    
    # Lưu parts_replaced vào work order (nếu cột tồn tại trong model)
    if hasattr(wo, 'parts_replaced_json'):
        wo.parts_replaced_json = body.parts_replaced or []

    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    return wo


@router.put("/work-orders/{work_order_id}", response_model=WorkOrderResponse)
async def update_work_order(
    work_order_id: int,
    body: WorkOrderUpdate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    wo = await db.get(WorkOrder, work_order_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")
    if body.issue_description is not None:
        wo.issue_description = body.issue_description
    if body.action_taken is not None:
        wo.action_taken = body.action_taken
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    return wo


@router.delete("/work-orders/{work_order_id}", status_code=204)
async def delete_work_order(
    work_order_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    wo = await db.get(WorkOrder, work_order_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")

    # Không xóa work order đang In Progress
    if wo.status == WorkOrderStatus.IN_PROGRESS:
        raise HTTPException(status_code=400, detail="Cannot delete a work order that is In Progress. Please complete or cancel it first.")

    # ── 1. Unlink Battery.work_order_id → tránh FK violation khi xóa WO ──────
    # Check cả chiều thuận (wo.battery_id) và chiều ngược (Battery.work_order_id == wo.id)
    batteries_to_unlink = (await db.execute(
        select(Battery).where(Battery.work_order_id == work_order_id)
    )).scalars().all()
    for bat in batteries_to_unlink:
        bat.work_order_id = None

    # ── 2. Alert gắn với WO bị xóa → đánh dấu Dismissed (không quay lại danh sách Active) ──
    alerts_to_unlink = (await db.execute(
        select(MaintenanceAlert).where(MaintenanceAlert.work_order_id == work_order_id)
    )).scalars().all()
    for alert in alerts_to_unlink:
        alert.work_order_id = None
        alert.status = "Dismissed"
        alert.handled_by = str(user.id)

    # ── 3. Xóa WO ─────────────────────────────────────────────────────────────
    await db.flush()   # Apply unlink trước
    await db.delete(wo)
    await db.flush()   # Verify delete staged OK

    await db.commit()


# ── Inspection & Update Status ────────────────────────────────────────────────

@router.patch("/work-orders/{work_order_id}/inspection", response_model=WorkOrderResponse)
async def update_inspection(
    work_order_id: int,
    body: InspectionUpdate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    wo = await db.get(WorkOrder, work_order_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")

    # Idempotent: nếu đã COMPLETED rồi thì không làm gì thêm
    if wo.status == WorkOrderStatus.COMPLETED and body.status == WorkOrderStatus.COMPLETED:
        return wo

    # Khi Complete: bắt buộc phải có action_taken
    if body.status == WorkOrderStatus.COMPLETED:
        if not body.action_taken:
            raise HTTPException(
                status_code=400,
                detail="action_taken is required when completing a Work Order"
            )

    old_status = wo.status.value
    wo.action_taken = body.action_taken
    wo.status = body.status
    if body.diagnosis:
        wo.diagnosis = body.diagnosis
    if body.resulting_drone_status:
        wo.resulting_drone_status = body.resulting_drone_status
    now = get_vn_naive_datetime()
    
    # ── Log proof images to work_order fields (chuyển Base64 -> file tĩnh + URL ngắn 1 lần) ──
    normalized_wo_proof_url = (
        normalize_and_store_image(body.proof_image_url, category="work_orders")
        if body.proof_image_url
        else None
    )
    normalized_parts_proof_url = (
        normalize_and_store_image(body.parts_replaced_proof_url, category="work_orders")
        if body.parts_replaced_proof_url
        else None
    )
    if normalized_wo_proof_url:
        wo.proof_image_url = normalized_wo_proof_url

    if normalized_parts_proof_url:
        wo.parts_replaced_proof_url = normalized_parts_proof_url

    # ── Update inspection_items_json if provided ──────────────────────────────
    # Priority: 1. Explicit inspection_items, 2. Auto-generate from defect_type
    if body.inspection_items:
        wo.inspection_items_json = body.inspection_items
    elif body.defect_type:
        # Auto-generate inspection checklist from defect type
        from app.modules.fleet.technician.schemas import build_inspection_items_from_defect_type
        wo.inspection_items_json = build_inspection_items_from_defect_type(body.defect_type)

    if body.status == WorkOrderStatus.COMPLETED:
        wo.resolved_at = now

        # Clear work_order_id từ battery (pin không còn dùng)
        if wo.battery_id:
            battery = await db.get(Battery, wo.battery_id)
            if battery:
                battery.work_order_id = None

        # Update drone status based on resulting_drone_status (technician chọn)
        if wo.drone_id and body.resulting_drone_status:
            drone = await db.get(Drone, wo.drone_id)
            if drone:
                try:
                    old_drone_status = drone.status
                    drone.status = DroneStatus(body.resulting_drone_status)
                    # Update drone.image_url with short proof URL
                    if normalized_wo_proof_url:
                        drone.image_url = normalized_wo_proof_url
                    print(f"[DEBUG] Drone {wo.drone_id}: {old_drone_status} → {drone.status}")
                except ValueError as e:
                    print(f"[ERROR] Invalid resulting_drone_status '{body.resulting_drone_status}': {e}")
        else:
            print(f"[DEBUG] Skipped drone update: wo.drone_id={wo.drone_id}, resulting_drone_status={body.resulting_drone_status}")

        # ── Tự động acknowledge maintenance alert liên quan ──
        # Tìm alert gắn với work order này (nếu có) và chuyển sang Acknowledged
        if wo.alert_id:
            alert = await db.get(MaintenanceAlert, wo.alert_id)
            if alert and alert.status == "Pending":
                alert.status = "Acknowledged"
                alert.acknowledged_by = user.id
                alert.acknowledged_at = now
                print(f"[MAINTENANCE] Alert #{alert.id} acknowledged by technician {user.id}")

        # ── Log to activity_logs with resource_type=drone ──────────────────────
        try:
            from app.modules.system.models import ActivityLog
            if wo.drone_id:
                activity_log = ActivityLog(
                    resource_type="drone",
                    resource_id=wo.drone_id,
                    action="INSPECTION_COMPLETED",
                    details_json={
                        "work_order_id": wo.id,
                        "technician_id": user.id,
                        "action_taken": body.action_taken,
                        "diagnosis": body.diagnosis,
                        "resulting_drone_status": body.resulting_drone_status,
                        "defect_type": body.defect_type,
                        "proof_image_url": normalized_wo_proof_url,
                        "parts_replaced_proof_url": normalized_parts_proof_url,
                        "inspection_items": body.inspection_items,
                        "timestamp": now.isoformat() if hasattr(now, "isoformat") else str(now),
                    },
                    created_at=now,
                )
                db.add(activity_log)
        except Exception as e:
            print(f"[ERROR] Failed to log inspection to activity_logs: {e}")
        try:
            from app.modules.system.notifications.service import notify_part_replacement, notify_work_order_completed
            await notify_work_order_completed(
                db, work_order=wo, drone_id=wo.drone_id, proof_image_url=normalized_wo_proof_url,
                exclude_user_ids=[str(user.id)],
            )
            if normalized_parts_proof_url:
                await notify_part_replacement(
                    db, work_order=wo, parts_note=body.action_taken, proof_image_url=normalized_parts_proof_url,
                    exclude_user_ids=[str(user.id)],
                )
        except Exception as e:
            print(f'[NOTIFICATION] Failed to notify work order completion: {e}')
    
    new_log = {
        "id": len(wo.status_logs_json or []) + 1,
        "work_order_id": wo.id,
        "action": "inspection_update",
        "from_status": old_status,
        "to_status": body.status.value,
        "changed_by": user.id,
        "created_at": now.isoformat() if hasattr(now, "isoformat") else str(now),
    }
    cur_logs = list(wo.status_logs_json or [])

    # Notify Admin + Operator khi Work Order COMPLETED
    if body.status == WorkOrderStatus.COMPLETED:
        try:
            from app.modules.system.models import Notification, NotificationType
            from app.modules.auth.models import User as _User, ROLE_NAME_TO_ID as _ROLE_MAP
            from app.shared.roles import UserRole as _Role
            from datetime import timezone as _tz
            _ts = datetime.now(_tz.utc)
            _drone_label = f"Drone #{wo.drone_id}" if wo.drone_id else f"Work Order #{wo.id}"
            _admin_role = _ROLE_MAP.get(_Role.ADMIN)
            _op_role = _ROLE_MAP.get(_Role.OPERATOR)
            _notif_ids = []
            if _admin_role:
                _notif_ids += (await db.execute(
                    select(_User.id).where(_User.role_id == _admin_role)
                )).scalars().all()
            if _op_role:
                _notif_ids += (await db.execute(
                    select(_User.id).where(_User.role_id == _op_role)
                )).scalars().all()
            for _uid in set(_notif_ids):
                db.add(Notification(
                    user_id=_uid,
                    title=f"Work Order #{wo.id} Completed",
                    message=(
                        f"{_drone_label} repair has been completed. "
                        f"Technician: {user.id}. "
                        f"Action taken: {body.action_taken or 'N/A'}."
                    ),
                    notifications_type=NotificationType.MAINTENANCE,
                    drone_id=wo.drone_id,
                    work_order_id=wo.id,
                    reference_id=f"WO_COMPLETED_{wo.id}",
                    created_at=_ts,
                ))
        except Exception as _e:
            print(f"[NOTIF] Work order completed notify error: {_e}")
    cur_logs.append(new_log)
    wo.status_logs_json = cur_logs
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    return wo


from app.modules.fleet.technician.service import run_maintenance_alerts_logic, run_battery_overdue_alerts_logic

# ── Relay Hub Flow (Transit Missions) ────────────────────────────────────────

@router.post("/missions/{mission_id}/confirm-relay-arrival", summary="Confirm drone đáp relay hub trung gian")
async def confirm_relay_arrival(
    mission_id: str,
    body: Optional[ConfirmArrivalRequest] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Technician confirm drone đã đáp xuống relay hub trung gian trong chuyến bay multi-leg.

    Actions:
    - Validate mission đang IN_PROGRESS (hoặc SCHEDULED/FLYING/ACTIVE_MISSION) và có relay hub (nhiều legs).
    - Tìm MissionLeg đang IN_PROGRESS hoặc PENDING đầu tiên chưa completed.
    - Mark leg hiện tại → COMPLETED.
    - Cập nhật mission.handling_status → AT_HUB (chờ swap pin).
    - Cập nhật drone.current_hub_id → hub trung gian vừa đáp.
    """
    from app.modules.missions.models import MissionLeg, MissionLegStatus
    from app.modules.fleet.models import DroneStatus, batteries_status

    mission = await _resolve_mission(db, mission_id)
    pending_bg_emails: list[tuple] = []
    if mission.handling_status == HandlingStatus.INCOMING:
        raise HTTPException(
            status_code=400,
            detail="Drone is still in transit on the incoming leg and has not landed at the Relay Hub yet. Please wait for the drone to land before confirming!"
        )
    if mission.status not in [
        MissionStatus.FLYING,
        MissionStatus.SCHEDULED,
    ]:
        raise HTTPException(
            status_code=400,
            detail=f"Mission is currently '{mission.status.value}' and cannot confirm relay arrival. Mission must be IN_PROGRESS/FLYING."
        )

    # Lấy tất cả legs của mission, theo thứ tự
    legs_result = await db.execute(
        select(MissionLeg)
        .where(MissionLeg.mission_id == mission.id)
        .order_by(MissionLeg.sequence_no)
    )
    legs = legs_result.scalars().all()

    if len(legs) <= 1:
        raise HTTPException(
            status_code=400,
            detail="This is a direct route with no relay hub. Use confirm-arrival instead."
        )

    # Tìm leg đang active (IN_PROGRESS) hoặc PENDING đầu tiên chưa completed
    current_leg = None
    current_leg_index = None
    for i, leg in enumerate(legs):
        if leg.status in [MissionLegStatus.IN_PROGRESS, MissionLegStatus.PENDING]:
            current_leg = leg
            current_leg_index = i
            break

    if not current_leg:
        raise HTTPException(
            status_code=400,
            detail="No active flight leg found. Have all legs already been completed?"
        )

    now = get_vn_naive_datetime()

    # Kiểm tra xem leg hiện tại có phải leg cuối cùng không
    # Nếu current_leg_index == len(legs) - 1, thì đó là leg cuối
    if current_leg_index == len(legs) - 1:
        raise HTTPException(
            status_code=400,
            detail="This is the final leg. Use confirm-arrival to complete the mission instead."
        )

    # Đảm bảo mission đang ở FLYING (khớp với bảng flow FE và live-tracking/telemetry)
    if mission.status == MissionStatus.SCHEDULED:
        mission.status = MissionStatus.FLYING
        mission.start_time = mission.start_time or now
        mission.departed_at = mission.departed_at or now

    # Cập nhật leg hiện tại → COMPLETED
    current_leg.status = MissionLegStatus.COMPLETED
    current_leg.completed_at = now

    # Cập nhật drone về relay hub (to_hub_id của leg vừa completed)
    relay_hub_id = current_leg.to_hub_id
    if mission.drone_id and relay_hub_id:
        drone = await db.get(Drone, mission.drone_id)
        if drone:
            drone.current_hub_id = relay_hub_id
            drone.status = DroneStatus.AVAILABLE

    # Tháo pin cũ khỏi drone → về Battery Management tại relay hub để sạc
    # (swap-battery sẽ lắp pin mới sau). Đồng thời chốt snapshot pin lịch sử cho chặng vừa hoàn tất.
    if mission.battery_id and relay_hub_id:
        old_battery = await db.get(Battery, mission.battery_id)
        if old_battery:
            if old_battery.charge_level_pct is not None:
                from app.modules.missions.bundle_service import upsert_leg_battery_snapshot
                upsert_leg_battery_snapshot(
                    mission=mission,
                    sequence_no=current_leg.sequence_no or (current_leg_index + 1),
                    battery_id=old_battery.id,
                    end_charge_pct=old_battery.charge_level_pct,
                    capacity_wh=old_battery.capacity_wh,
                )
            old_battery.drone_id = None
            old_battery.current_hub_id = relay_hub_id
            old_battery.status = batteries_status.ACTIVE

    # Cập nhật mission handling_status → AT_HUB (chờ Technician swap pin)
    mission.handling_status = HandlingStatus.AT_HUB

    # ── Log DRONE_CHECKIN_RELAY hình ảnh vào activity_logs ───────────────────
    if body and body.proof_image_url:
        try:
            from app.modules.system.models import ActivityLog
            db.add(ActivityLog(
                resource_type="mission",
                resource_id=str(mission.id),
                action="DRONE_CHECKIN_RELAY",
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value,
                description=f"Drone check-in at relay hub #{relay_hub_id} for leg #{current_leg.id}",
                status="success",
                details_json={
                    "mission_id": mission.id,
                    "leg_id": current_leg.id,
                    "leg_sequence_no": current_leg.sequence_no,
                    "hub_id": relay_hub_id,
                    "stage": "DRONE_CHECKIN_RELAY",
                    "order_id": mission.order_id,
                    "proof_image_url": body.proof_image_url,
                    "technician_id": str(user.id),
                    "recorded_at": get_vn_naive_datetime().isoformat(),
                },
            ))
        except Exception as e:
            print(f"[ERROR] Failed to log relay check-in image: {e}")

    await db.commit()

    # Xây dựng next_leg từ current_leg_index
    next_leg = None
    if current_leg_index + 1 < len(legs):
        next_leg = legs[current_leg_index + 1]

    relay_hub = await db.get(Hub, relay_hub_id) if relay_hub_id else None
    designated_bat = await db.get(Battery, str(next_leg.battery_id)) if (next_leg and next_leg.battery_id) else None
    return {
        "message": "Relay arrival confirmed. Drone is awaiting battery swap at the relay hub.",
        "mission_id": mission.id,
        "order_id": mission.order_id,
        "completed_leg": {
            "id": current_leg.id,
            "sequence_no": current_leg.sequence_no,
            "from_hub_id": current_leg.from_hub_id,
            "to_hub_id": current_leg.to_hub_id,
            "battery_id": current_leg.battery_id,
            "status": current_leg.status.value,
        },
        "next_leg": {
            "id": next_leg.id,
            "sequence_no": next_leg.sequence_no,
            "from_hub_id": next_leg.from_hub_id,
            "to_hub_id": next_leg.to_hub_id,
            "battery_id": next_leg.battery_id,
            "designated_battery_id": designated_bat.id if designated_bat else next_leg.battery_id,
            "designated_battery_serial": designated_bat.serial_number if designated_bat else None,
            "designated_battery_model": designated_bat.battery_model if designated_bat else None,
            "designated_battery_charge_pct": designated_bat.charge_level_pct if designated_bat else None,
        } if next_leg else None,
        "designated_battery_id": designated_bat.id if designated_bat else (next_leg.battery_id if next_leg else None),
        "designated_battery_serial": designated_bat.serial_number if designated_bat else None,
        "designated_battery_model": designated_bat.battery_model if designated_bat else None,
        "relay_hub": relay_hub.name if relay_hub else str(relay_hub_id),
        "relay_hub_id": relay_hub_id,
        "handling_status": mission.handling_status.value,
        "status": mission.status.value if hasattr(mission.status, "value") else str(mission.status),
    }


class SwapBatteryRequest(BaseModel):
    new_battery_id: Optional[str] = None
    battery_id: Optional[str] = None


@router.post("/missions/{mission_id}/swap-battery", summary="Thay pin tại relay hub trung gian")
async def swap_battery_at_relay(
    mission_id: str,
    body: Optional[SwapBatteryRequest] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Technician thay pin cho drone tại relay hub trung gian.

    Yêu cầu:
    - Mission phải đang FLYING/IN_PROGRESS, handling_status = AT_HUB (đã confirm relay arrival).
    - Pin mới phải: tại đúng relay hub, sạc 100%, status ACTIVE, chưa gắn drone khác, model tương thích.

    Actions:
    - Tháo pin cũ: battery.drone_id = None, battery.current_hub_id = relay_hub_id.
    - Gán pin mới: battery.drone_id = mission.drone_id, mission.battery_id = new_battery_id.
    - Cập nhật leg tiếp theo: battery_id = new_battery_id.
    - Ghi MissionBatterySwapHistory.
    - mission.handling_status → READY (sẵn sàng dispatch).
    """
    from sqlalchemy import and_
    from app.modules.missions.models import MissionLeg, MissionLegStatus
    from app.modules.fleet.models import DroneStatus, batteries_status
    from app.modules.missions.technician.router import get_compatible_battery_models

    mission = await _resolve_mission(db, mission_id)
    pending_bg_emails: list[tuple] = []
    if mission.handling_status not in [HandlingStatus.AT_HUB, HandlingStatus.READY]:
        raise HTTPException(
            status_code=400,
            detail=f"Mission must be in AT_HUB status (relay arrival confirmed) before swapping battery. Current: {mission.handling_status}."
        )

    # Bắt buộc chặng bay đến Relay Hub đã được Technician bấm Confirm Relay Arrival (không còn leg IN_PROGRESS)
    unconfirmed_leg = (await db.execute(
        select(MissionLeg)
        .where(
            MissionLeg.mission_id == mission.id,
            MissionLeg.status == MissionLegStatus.IN_PROGRESS,
        )
        .limit(1)
    )).scalars().first()
    if unconfirmed_leg:
        raise HTTPException(
            status_code=400,
            detail="Incoming flight leg has not been confirmed yet. Please confirm relay arrival before swapping battery."
        )

    # Lấy relay hub hiện tại từ drone hoặc leg tiếp theo
    drone = await db.get(Drone, mission.drone_id) if mission.drone_id else None
    if not drone:
        raise HTTPException(status_code=400, detail="Mission has no assigned drone.")

    next_leg_result = await db.execute(
        select(MissionLeg)
        .where(
            MissionLeg.mission_id == mission.id,
            MissionLeg.status == MissionLegStatus.PENDING,
        )
        .order_by(MissionLeg.sequence_no)
        .limit(1)
    )
    next_leg = next_leg_result.scalars().first()

    relay_hub_id = drone.current_hub_id or (next_leg.from_hub_id if next_leg else None)
    if not relay_hub_id and user.hub_id and str(user.hub_id).isdigit():
        relay_hub_id = int(user.hub_id)
    if not relay_hub_id:
        raise HTTPException(status_code=400, detail="Unable to determine the drone's current relay hub.")

    compatible_models = await get_compatible_battery_models(db, drone.model)

    active_statuses = [
        MissionStatus.SCHEDULED,
        MissionStatus.FLYING,
    ]
    # Tập các mã pin đã được giữ bởi các Mission active KHÁC (gồm cả Mission.battery_id và MissionLeg.battery_id)
    other_mission_bats_res = await db.execute(
        select(Mission.battery_id).where(
            and_(
                Mission.id != mission.id,
                Mission.status.in_(active_statuses),
                Mission.battery_id.is_not(None),
            )
        )
    )
    other_reserved_bat_ids = {str(r[0]) for r in other_mission_bats_res.all() if r[0]}

    other_leg_bats_res = await db.execute(
        select(MissionLeg.battery_id)
        .join(Mission, MissionLeg.mission_id == Mission.id)
        .where(
            and_(
                Mission.id != mission.id,
                Mission.status.in_(active_statuses),
                MissionLeg.status.in_([MissionLegStatus.PENDING, MissionLegStatus.IN_PROGRESS]),
                MissionLeg.battery_id.is_not(None),
            )
        )
    )
    for r in other_leg_bats_res.all():
        if r[0]:
            other_reserved_bat_ids.add(str(r[0]))

    target_battery_id = None
    if body:
        target_battery_id = (body.new_battery_id or body.battery_id or "").strip() or None

    if target_battery_id:
        new_battery = await db.get(Battery, target_battery_id)
        if not new_battery:
            raise HTTPException(status_code=404, detail=f"Battery '{target_battery_id}' not found.")

        if new_battery.current_hub_id != relay_hub_id:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {new_battery.id} does not belong to the current relay hub (Hub {relay_hub_id})."
            )
        if new_battery.status != batteries_status.ACTIVE:
            raise HTTPException(status_code=400, detail=f"Battery {new_battery.id} is not in Active status.")
        if (new_battery.charge_level_pct or 0) <= 0:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {new_battery.id} is depleted (currently {new_battery.charge_level_pct}%)."
            )
        if new_battery.drone_id is not None and new_battery.drone_id != mission.drone_id:
            raise HTTPException(status_code=400, detail=f"Battery {new_battery.id} is currently mounted on another drone.")
        if compatible_models and new_battery.battery_model and new_battery.battery_model not in compatible_models:
            raise HTTPException(
                status_code=400,
                detail=f"Battery {new_battery.id} (model: {new_battery.battery_model}) is incompatible with {drone.model}. Required: {', '.join(compatible_models)}."
            )
    else:
        # Ưu tiên viên pin đã được AI / Operator chỉ định sẵn cho chặng kế tiếp (next_leg.battery_id)
        new_battery = None
        if next_leg and next_leg.battery_id:
            designated_bat = await db.get(Battery, str(next_leg.battery_id))
            if (
                designated_bat
                and designated_bat.current_hub_id == relay_hub_id
                and designated_bat.status == batteries_status.ACTIVE
                and (designated_bat.charge_level_pct or 0) > 0
                and (designated_bat.drone_id is None or designated_bat.drone_id == mission.drone_id)
                and (not compatible_models or not designated_bat.battery_model or designated_bat.battery_model in compatible_models)
                and designated_bat.id not in other_reserved_bat_ids
            ):
                new_battery = designated_bat

        # Nếu pin chỉ định trước không khả dụng hoặc chưa có, tự động chọn pin có năng lượng cao nhất tương thích rảnh tại relay hub
        if not new_battery:
            auto_stmt = select(Battery).where(
                and_(
                    Battery.current_hub_id == relay_hub_id,
                    Battery.battery_model.in_(compatible_models),
                    Battery.charge_level_pct > 0,
                    Battery.status == batteries_status.ACTIVE,
                    Battery.drone_id.is_(None),
                )
            ).order_by(Battery.charge_level_pct.desc(), Battery.capacity_wh.desc())
            res_auto = await db.execute(auto_stmt)
            candidates = [b for b in res_auto.scalars().all() if b.id not in other_reserved_bat_ids]
            new_battery = candidates[0] if candidates else None

        if not new_battery:
            raise HTTPException(
                status_code=400,
                detail=f"No available battery compatible with {drone.model} is currently at Relay Hub #{relay_hub_id}."
            )

    # Kiểm tra pin mới chưa bị giữ bởi Mission active khác (hoặc chặng trung gian của Mission khác)
    if new_battery.id in other_reserved_bat_ids:
        raise HTTPException(
            status_code=400,
            detail=f"Battery {new_battery.id} is currently reserved by another active mission."
        )

    now = get_vn_naive_datetime()
    old_battery_id = mission.battery_id

    # Tháo pin cũ
    if old_battery_id and old_battery_id != new_battery.id:
        old_battery = await db.get(Battery, old_battery_id)
        if old_battery:
            old_battery.drone_id = None
            old_battery.current_hub_id = relay_hub_id  # pin cũ ở lại relay hub để sạc
            old_battery.status = batteries_status.ACTIVE  # reset về ACTIVE để cronjob sạc nhận ra

    # Gán pin mới
    new_battery.drone_id = mission.drone_id
    new_battery.current_hub_id = relay_hub_id
    mission.battery_id = new_battery.id
    if mission.drone_id:
        drone = await db.get(Drone, mission.drone_id)
        if drone and new_battery.charge_level_pct is not None:
            drone.battery_level_pct = new_battery.charge_level_pct

    # Cập nhật battery_id cho leg tiếp theo (PENDING)
    if next_leg:
        next_leg.battery_id = new_battery.id

    # Ghi nhận thay pin hoàn tất

    # Cập nhật handling_status → READY
    mission.handling_status = HandlingStatus.READY

    # ── Mục 9: Log battery swap history ───────────────────────────────────
    if old_battery_id and old_battery_id != new_battery.id:
        try:
            from app.modules.system.models import ActivityLog
            old_battery = await db.get(Battery, old_battery_id)
            old_pct = old_battery.charge_level_pct if old_battery else None
            
            # Log for drone resource
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="BATTERY_SWAPPED",
                resource_type="drone",
                resource_id=mission.drone_id,
                description=f"Battery swapped on Drone {mission.drone_id}: {old_battery_id} → {new_battery.id}",
                status="success",
                details_json={
                    "stage": "BATTERY_INSTALLED_ON_DRONE",
                    "action": "swap",
                    "removed_battery_id": old_battery_id,
                    "installed_battery_id": new_battery.id,
                    "battery_pct_before": old_pct,
                    "battery_pct_after": new_battery.charge_level_pct,
                    "drone_id": mission.drone_id,
                    "mission_id": mission.id,
                    "leg_id": next_leg.id if next_leg else None,
                    "hub_id": relay_hub_id,
                },
                created_at=now,
            ))
            
            # Log for old battery resource
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="BATTERY_REMOVED",
                resource_type="battery",
                resource_id=old_battery_id,
                description=f"Battery {old_battery_id} removed from Drone {mission.drone_id}",
                status="success",
                details_json={
                    "stage": "BATTERY_REMOVED",
                    "battery_id": old_battery_id,
                    "drone_id": mission.drone_id,
                    "mission_id": mission.id,
                    "leg_id": next_leg.id if next_leg else None,
                    "hub_id": relay_hub_id,
                    "charge_level_pct": old_pct,
                },
                created_at=now,
            ))
            
            # Log for new battery resource
            db.add(ActivityLog(
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value if user.role else None,
                action="BATTERY_INSTALLED",
                resource_type="battery",
                resource_id=new_battery.id,
                description=f"Battery {new_battery.id} installed on Drone {mission.drone_id}",
                status="success",
                details_json={
                    "stage": "BATTERY_INSTALLED_ON_DRONE",
                    "battery_id": new_battery.id,
                    "drone_id": mission.drone_id,
                    "mission_id": mission.id,
                    "leg_id": next_leg.id if next_leg else None,
                    "hub_id": relay_hub_id,
                    "charge_level_pct": new_battery.charge_level_pct,
                },
                created_at=now,
            ))
            
            # Update battery & drone image URLs if provided (chuyển Base64 -> URL ngắn 1 lần)
            if body and body.proof_image_url:
                stored_swap_url = normalize_and_store_image(body.proof_image_url, category="fleet")
                new_battery.image_url = stored_swap_url
                drone.image_url = stored_swap_url
                
        except Exception as e:
            print(f"[ACTIVITY LOG ERROR] Failed to log battery swap: {e}")
    try:
        from app.modules.system.notifications.service import notify_battery_swap
        await notify_battery_swap(
            db, mission=mission, relay_hub_id=relay_hub_id, old_battery_id=old_battery_id,
            new_battery_id=new_battery.id, proof_image_url=(body.proof_image_url if body else None),
            exclude_user_ids=[str(user.id)],
        )
    except Exception as e:
        print(f'[NOTIFICATION] Failed to notify battery swap: {e}')
    await db.commit()

    return {
        "message": "Battery swap successful. Drone is ready for the next leg.",
        "mission_id": mission.id,
        "order_id": mission.order_id,
        "relay_hub_id": relay_hub_id,
        "old_battery_id": old_battery_id,
        "new_battery_id": new_battery.id,
        "new_battery_serial": new_battery.serial_number,
        "new_battery_model": new_battery.battery_model,
        "handling_status": mission.handling_status.value,
        "status": mission.status.value if hasattr(mission.status, "value") else str(mission.status),
    }


@router.post("/missions/{mission_id}/ready", summary="Technician xác nhận drone đã sẵn sàng bay")
async def mark_mission_ready(
    mission_id: str,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Technician xác nhận đã kiểm tra drone và lắp pin xong — sẵn sàng bay.

    Yêu cầu:
    - handling_status = AT_HUB (drone đang ở hub, chờ chuẩn bị).
    - Mission phải có drone_id và battery_id.

    Actions:
    - mission.handling_status → READY.
    """
    mission = await _resolve_mission(db, mission_id)
    pending_bg_emails: list[tuple] = []

    if mission.handling_status != HandlingStatus.AT_HUB:
        raise HTTPException(
            status_code=400,
            detail=f"Mission must be in AT_HUB status before marking READY. Current: {mission.handling_status}."
        )

    if not mission.drone_id:
        raise HTTPException(status_code=400, detail="Mission has no assigned drone. Operator must assign a drone first.")

    if not mission.battery_id:
        raise HTTPException(status_code=400, detail="Mission has no assigned battery. Please install a battery before marking READY.")

    mission.handling_status = HandlingStatus.READY
    await db.commit()

    return {
        "message": "Mission is ready for flight. Technician can now dispatch.",
        "mission_id": mission.id,
        "handling_status": mission.handling_status.value,
        "drone_id": mission.drone_id,
        "battery_id": mission.battery_id,
    }


@router.post("/missions/{mission_id}/dispatch", summary="Dispatch drone bay tiếp chặng kế tiếp")
async def dispatch_drone(
    mission_id: str,
    body: Optional[OrderProofImageCreate] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Technician dispatch drone bay tiếp chặng kế tiếp sau khi swap pin tại relay hub (hoặc xuất phát từ origin hub).
    Technician chủ động cho drone bay tiếp, không cần chờ Operator phê duyệt lại (Issue #3).

    Yêu cầu:
    - handling_status = READY (đã chuẩn bị / thay pin xong).

    Actions:
    - Cập nhật mission.status → FLYING ("Flying") (khớp với bảng status FE và live-tracking).
    - Leg tiếp theo (PENDING) → IN_PROGRESS, started_at = now.
    - mission.handling_status → INCOMING (drone đang bay, không còn ở hub).
    - Drone.status → In Flight, drone.current_hub_id = None.
    - Tạo thông báo (Notification) gửi trực tiếp cho tất cả Operators để tiếp tục theo dõi chuyến bay.
    """
    from app.modules.missions.models import (
        MissionLeg,
        MissionLegStatus,
        Order as OrderModel,
        OrderStatus,
    )
    from app.modules.system.models import Notification, NotificationType
    from app.modules.fleet.models import DroneStatus
    from app.shared.workers import get_operator_ids

    mission = await _resolve_mission(db, mission_id)
    pending_bg_emails: list[tuple] = []

    now = get_vn_naive_datetime()

    # Fetch toàn bộ legs của mission trong 1 query duy nhất (thay vì 5 queries rời rạc)
    all_legs = (await db.execute(
        select(MissionLeg)
        .where(MissionLeg.mission_id == mission.id)
        .order_by(MissionLeg.sequence_no)
    )).scalars().all()

    # Chặn trường hợp drone vừa đáp xuống Relay Hub nhưng Technician chưa bấm Confirm Relay Arrival
    in_progress_leg = next((lg for lg in all_legs if lg.status == MissionLegStatus.IN_PROGRESS), None)
    pending_leg = next((lg for lg in all_legs if lg.status == MissionLegStatus.PENDING), None)
    if in_progress_leg and pending_leg:
        raise HTTPException(
            status_code=400,
            detail="Incoming relay leg has not been confirmed yet. Please confirm relay arrival and swap battery before dispatching the next leg."
        )

    if mission.handling_status != HandlingStatus.READY:
        raise HTTPException(
            status_code=400,
            detail=f"Mission must be in READY status (battery installed/swapped) before dispatch. Current: {mission.handling_status}."
        )

    next_leg = next((lg for lg in all_legs if lg.status == MissionLegStatus.PENDING), None)
    if not next_leg:
        next_leg = next((lg for lg in all_legs if lg.status == MissionLegStatus.IN_PROGRESS), None)

    if not next_leg and not all_legs and mission.origin_hub_id and mission.destination_hub_id:
        next_leg = MissionLeg(
            mission_id=mission.id,
            sequence_no=1,
            from_hub_id=mission.origin_hub_id,
            to_hub_id=mission.destination_hub_id,
            battery_id=mission.battery_id,
            status=MissionLegStatus.PENDING,
            created_at=now,
            updated_at=now,
        )
        db.add(next_leg)
        await db.flush()
        all_legs = [next_leg]

    if not next_leg:
        raise HTTPException(
            status_code=400,
            detail="No PENDING flight legs remaining. Have all legs already been completed?"
        )

    # Chuyển leg sang IN_PROGRESS
    next_leg.status = MissionLegStatus.IN_PROGRESS
    next_leg.started_at = now
    if mission.battery_id and not next_leg.battery_id:
        next_leg.battery_id = mission.battery_id

    # Cập nhật trạng thái Mission sang FLYING ("Flying") khớp với bảng flow
    mission.status = MissionStatus.FLYING
    if not mission.start_time:
        mission.start_time = now
    if not mission.departed_at:
        mission.departed_at = now

    # ── Set leg_destination_type: destination vs connection ──
    total_legs = len(all_legs)
    
    if next_leg.sequence_no < total_legs:
        mission.leg_destination_type = "connection"  # Bay đến relay hub
    else:
        mission.leg_destination_type = "destination"  # Bay đến destination cuối
    mission.handling_status = HandlingStatus.INCOMING

    # Chuyển các đơn thuộc chặng sắp bay (đơn tại Origin Hub ở Leg 1, đơn gộp tại Relay Hub ở Leg kế tiếp) sang IN_DELIVERY
    from app.modules.missions.bundle_service import extract_mission_bundle_info
    _dispatch_bundle_ids = extract_mission_bundle_info(mission).get("bundled_order_ids") or []
    if _dispatch_bundle_ids:
        _disp_orders = (
            await db.execute(select(OrderModel).where(OrderModel.id.in_(_dispatch_bundle_ids)))
        ).scalars().all()
        for _do in _disp_orders:
            if _do.status == OrderStatus.AT_HUB and (
                not next_leg.from_hub_id
                or _do.origin_hub_id == next_leg.from_hub_id
                or _do.id == mission.order_id
            ):
                _do.status = OrderStatus.IN_DELIVERY
                _do.updated_at = now

    # Drone cất cánh → In Flight, rời hub
    if mission.drone_id:
        drone = await db.get(Drone, mission.drone_id)
        if drone:
            drone.status = DroneStatus.IN_FLIGHT
            drone.current_hub_id = None

    # Pin cất cánh cùng drone → rời Battery Management (current_hub_id = None)
    if mission.battery_id:
        battery = await db.get(Battery, mission.battery_id)
        if battery:
            battery.current_hub_id = None
            battery.status = batteries_status.ACTIVE

    # Thông tin leg đang bay và leg tiếp theo (nếu có)
    remaining_legs_result = await db.execute(
        select(MissionLeg)
        .where(
            MissionLeg.mission_id == mission.id,
            MissionLeg.status == MissionLegStatus.PENDING,
        )
        .order_by(MissionLeg.sequence_no)
    )
    remaining = remaining_legs_result.scalars().all()

    from app.modules.system.models import Hub as HubModel
    from_hub = await db.get(HubModel, next_leg.from_hub_id) if next_leg.from_hub_id else None
    to_hub = await db.get(HubModel, next_leg.to_hub_id) if next_leg.to_hub_id else None
    from_hub_label = from_hub.name if from_hub else f"Hub #{next_leg.from_hub_id}"
    to_hub_label = to_hub.name if to_hub else f"Hub #{next_leg.to_hub_id}"
    total_legs = next_leg.sequence_no + len(remaining)

    notify_msg = (
        f"Technician dispatched Drone #{mission.drone_id} for mission {mission.id} "
        f"(Order: {mission.order_id or 'N/A'}): flying leg {next_leg.sequence_no}/{total_legs} "
        f"from {from_hub_label} → {to_hub_label}."
    )

    # Gửi Notification thực tế vào Database cho tất cả Operators (Issue #3)
    try:
        operator_ids = await get_operator_ids(db)
        for op_id in operator_ids:
            db.add(Notification(
                user_id=op_id,
                title=f"Drone #{mission.drone_id} dispatched leg {next_leg.sequence_no}/{total_legs}",
                message=notify_msg,
                notifications_type=NotificationType.MISSION_STATUS,
                mission_id=str(mission.id),
                reference_id="TECHNICIAN_DISPATCH",
                created_at=now,
            ))
    except Exception as e:
        print(f"[NOTIFICATION] Lỗi gửi thông báo dispatch cho Operator: {e}")
    try:
        from app.modules.system.notifications.service import notify_next_leg_takeoff
        await notify_next_leg_takeoff(
            db, mission=mission, leg_sequence=next_leg.sequence_no, total_legs=total_legs,
            from_hub_id=next_leg.from_hub_id, audience=('customer',), exclude_user_ids=[str(user.id)],
        )
    except Exception as e:
        print(f'[NOTIFICATION] Failed to notify next leg takeoff: {e}')

    # ── Mục 8: Log hình ảnh minh chứng PACKAGE_LOADED_TO_DRONE cho tất cả orders ────
    if body and body.proof_image_url and mission.order_id:
        # Lấy order từ mission
        order_obj = await db.get(OrderModel, mission.order_id)
        if order_obj:
            proof_entry = build_order_proof_image_entry(
                stage="PACKAGE_LOADED_TO_DRONE",
                checklist=body.checklist,
                proof_image_url=body.proof_image_url,
                hub_id=mission.origin_hub_id,
                mission_id=mission.id,
                drone_id=mission.drone_id,
                note=body.note,
                technician_id=str(user.id),
                recorded_at=now,
            )
            
            # Thêm vào mảng proof_images_json của order chính và toàn bộ đơn gộp phụ (nếu có)
            order_obj.proof_images_json = list(order_obj.proof_images_json or []) + [proof_entry]
            from app.modules.missions.bundle_service import extract_mission_bundle_info as _emb_arr
            _sec_proof_arr_ids = _emb_arr(mission).get("secondary_order_ids") or []
            if _sec_proof_arr_ids:
                _sec_proof_arr_orders = (
                    await db.execute(select(OrderModel).where(OrderModel.id.in_(_sec_proof_arr_ids)))
                ).scalars().all()
                for _spao in _sec_proof_arr_orders:
                    _spao.proof_images_json = list(_spao.proof_images_json or []) + [proof_entry]
            
            # Ghi log vào activity_logs
            try:
                from app.modules.system.models import ActivityLog
                db.add(ActivityLog(
                    user_id=str(user.id),
                    user_email=user.email,
                    role=user.role.value if user.role else None,
                    action="RECORD_PROOF_IMAGE",
                    resource_type="order",
                    resource_id=order_obj.id,
                    description=f"Recorded proof image at PACKAGE_LOADED_TO_DRONE stage for mission {mission.id}",
                    status="success",
                    details_json={
                        "stage": "PACKAGE_LOADED_TO_DRONE",
                        "mission_id": mission.id,
                        "drone_id": mission.drone_id,
                        "hub_id": mission.origin_hub_id,
                        "has_image": bool(body.proof_image_url),
                        "checklist_items": len(body.checklist) if body.checklist else 0,
                    },
                    created_at=now,
                ))
            except Exception as e:
                print(f"[ACTIVITY LOG ERROR] Failed to log proof image for dispatch: {e}")

    # ── Log DRONE_CHECKOUT_RELAY hình ảnh vào activity_logs ─────────────────
    if body and body.proof_image_url and next_leg:
        try:
            from app.modules.system.models import ActivityLog
            db.add(ActivityLog(
                resource_type="mission",
                resource_id=str(mission.id),
                action="DRONE_CHECKOUT_RELAY",
                user_id=str(user.id),
                user_email=user.email,
                role=user.role.value,
                description=f"Drone check-out at relay hub leg #{next_leg.id} dispatch",
                status="success",
                details_json={
                    "mission_id": mission.id,
                    "leg_id": next_leg.id,
                    "leg_sequence_no": next_leg.sequence_no,
                    "hub_id": next_leg.from_hub_id,
                    "stage": "DRONE_CHECKOUT_RELAY",
                    "order_id": mission.order_id,
                    "proof_image_url": body.proof_image_url,
                    "technician_id": str(user.id),
                    "recorded_at": now.isoformat(),
                },
            ))
        except Exception as e:
            print(f"[ERROR] Failed to log relay check-out image: {e}")

    await db.commit()

    # Email "Đang giao" cho người nhận khi drone cất cánh chặng đầu (kèm Hub đích + ETA)
    if next_leg.sequence_no == 1 and mission.order_id:
        try:
            _tx_order = await db.get(OrderModel, mission.order_id)
            if _tx_order and _tx_order.receiver_email:
                import asyncio as _tx_asyncio
                from app.core.email import hub_info as _tx_hub_info, send_delivery_email as _tx_send
                from app.core.config import settings as _tx_settings
                _tx_origin = await db.get(HubModel, _tx_order.origin_hub_id) if _tx_order.origin_hub_id else None
                _tx_dest = await db.get(HubModel, _tx_order.destination_hub_id) if _tx_order.destination_hub_id else None
                _tx_eta = _tx_order.estimated_window_end.strftime("%H:%M %d/%m/%Y") if _tx_order.estimated_window_end else None
                _tx_asyncio.create_task(_tx_send(
                    to_email=_tx_order.receiver_email, order_id=_tx_order.id, mission_code=str(mission.id),
                    frontend_url=_tx_settings.FRONTEND_URL, destination_hub=_tx_hub_info(_tx_dest),
                    origin_hub=_tx_hub_info(_tx_origin), eta=_tx_eta,
                    receiver_name=_tx_order.receiver_name, receiver_phone=_tx_order.receiver_phone,
                ))
        except Exception as _tx_err:
            print(f"[EMAIL] Failed to queue in-transit email: {_tx_err}")
    # Spawn background task giả lập drone bay theo leg vừa dispatch
    try:
        from app.shared.drone_simulator import simulate_mission_flight
        asyncio.create_task(simulate_mission_flight(str(mission.id)))
        print(f"[DISPATCH] Spawned simulator task cho mission {mission.id}")
    except Exception as e:
        print(f"[DISPATCH] Lỗi spawn simulator: {e}")

    return {
        "message": f"Drone dispatched. Proceeding on leg {next_leg.sequence_no} → {to_hub_label}.",
        "mission_id": mission.id,
        "order_id": mission.order_id,
        "status": mission.status.value if hasattr(mission.status, "value") else str(mission.status),
        "handling_status": mission.handling_status.value,
        "dispatched_leg": {
            "id": next_leg.id,
            "sequence_no": next_leg.sequence_no,
            "from_hub_id": next_leg.from_hub_id,
            "to_hub_id": next_leg.to_hub_id,
            "status": next_leg.status.value,
            "started_at": now.isoformat(),
        },
        "remaining_legs": len(remaining),
        "notify_operator": notify_msg,
    }

# ── Background Workers / Cronjobs ─────────────────────────────────────────────

@router.post("/cron/maintenance-alerts", summary="FDE-118: Worker sinh Maintenance Alert")
async def worker_maintenance_alerts(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    inserted_ids = await run_maintenance_alerts_logic(db)
    return {
        "message": "Maintenance alerts generated successfully",
        "alerts_created": len(inserted_ids),
        "alert_ids": inserted_ids
    }


@router.post("/cron/battery-overdue-alerts", summary="FDE-119: Worker cảnh báo Pin & Quá hạn")
async def worker_battery_overdue_alerts(
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db)
):
    batt_ids, overdue_ids = await run_battery_overdue_alerts_logic(db)
    return {
        "message": "Battery and overdue alerts generated successfully",
        "battery_alerts_created": len(batt_ids),
        "overdue_alerts_created": len(overdue_ids)
    }


# ── Parts Management (Quản lý vật tư tại Hub) ──────────────────────────────────────
#
# Quản lý vật tư theo danh mục loại (PartCategory) và tồn kho tại mỗi Hub (HubInventory).
# Yêu cầu cấp phát vật tư từ Technician (PartsRequest).
#
# Phân quyền:
# - TECHNICIAN: quản lý tồn kho tại Hub của mình, yêu cầu cấp phát vật tư.
# - ADMIN: quản lý danh mục vật tư (PartCategory), duyệt yêu cầu cấp phát.

# ==================== PART CATEGORY ENDPOINTS (Admin Only) ====================

@router.get("/part-categories", response_model=List[PartCategoryResponse], summary="Lấy danh sách danh mục vật tư")
async def list_part_categories(
    is_active: Optional[bool] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy danh sách danh mục vật tư (tất cả hoặc chỉ active).
    - TECHNICIAN & ADMIN: có thể xem.
    - Query param `is_active=true|false` để lọc.
    """
    query = select(PartCategory).order_by(PartCategory.id)

    if is_active is not None:
        query = query.where(PartCategory.is_active == is_active)

    result = await db.execute(query)
    return result.scalars().all()


@router.get("/part-categories/{category_id}", response_model=PartCategoryResponse, summary="Lấy chi tiết danh mục vật tư")
async def get_part_category(
    category_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """Lấy chi tiết danh mục vật tư theo ID."""
    category = await db.get(PartCategory, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Part category not found")
    return category


@router.post("/part-categories", response_model=PartCategoryResponse, status_code=201, summary="Tạo danh mục vật tư")
async def create_part_category(
    body: PartCategoryCreate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    ADMIN ONLY: Tạo danh mục vật tư mới.
    """
    now = get_vn_naive_datetime()
    
    # Check if name already exists
    existing = await db.execute(
        select(PartCategory).where(PartCategory.name == body.name)
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=400, detail="Part category name already exists")

    category = PartCategory(
        name=body.name,
        category_type=body.category_type,
        compatible_drone_models=body.compatible_drone_models,
        unit_cost=body.unit_cost,
        description=body.description,
        is_active=body.is_active,
        created_at=now,
    )
    db.add(category)
    await db.commit()
    await db.refresh(category)
    return category


@router.put("/part-categories/{category_id}", response_model=PartCategoryResponse, summary="Cập nhật danh mục vật tư")
async def update_part_category(
    category_id: int,
    body: PartCategoryUpdate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    ADMIN ONLY: Cập nhật danh mục vật tư (partial update).
    """
    category = await db.get(PartCategory, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Part category not found")

    # Check name uniqueness if updating
    if body.name is not None and body.name != category.name:
        existing = await db.execute(
            select(PartCategory).where(PartCategory.name == body.name)
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Part category name already exists")
        category.name = body.name

    if body.category_type is not None:
        category.category_type = body.category_type
    if body.compatible_drone_models is not None:
        category.compatible_drone_models = body.compatible_drone_models
    if body.unit_cost is not None:
        category.unit_cost = body.unit_cost
    if body.description is not None:
        category.description = body.description
    if body.is_active is not None:
        category.is_active = body.is_active

    await db.commit()
    await db.refresh(category)
    return category


@router.delete("/part-categories/{category_id}", status_code=204, summary="Xóa danh mục vật tư")
async def delete_part_category(
    category_id: int,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    ADMIN ONLY: Xóa danh mục vật tư (thường là soft delete bằng set is_active=False).
    Hard delete nếu chưa có parts request nào liên quan.
    """
    category = await db.get(PartCategory, category_id)
    if not category:
        raise HTTPException(status_code=404, detail="Part category not found")

    # Check if there are related parts requests
    related_requests = await db.execute(
        select(PartsRequest).where(PartsRequest.part_category_id == category_id).limit(1)
    )
    if related_requests.scalar_one_or_none():
        # Soft delete: set is_active = False
        category.is_active = False
        await db.commit()
    else:
        # Hard delete if no related requests
        await db.delete(category)
        await db.commit()


# ==================== HUB INVENTORY ENDPOINTS ====================

@router.get("/hub-inventories", response_model=List[HubInventoryResponse], summary="Lấy danh sách tồn kho vật tư tại Hub")
async def list_hub_inventories(
    hub_id: Optional[int] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy danh sách tồn kho vật tư tại Hub.
    - TECHNICIAN: tự động lọc theo Hub của technician (bỏ qua tham số hub_id).
    - ADMIN: có thể truyền `?hub_id=` để lọc theo Hub cụ thể, không truyền thì trả tất cả.
    """
    query = select(HubInventory).order_by(HubInventory.id)

    # TECHNICIAN chỉ xem tồn kho tại Hub của mình
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id:
            return []
        query = query.where(HubInventory.hub_id == int(user.hub_id))
    elif hub_id is not None:
        # ADMIN có thể lọc theo hub_id
        query = query.where(HubInventory.hub_id == hub_id)

    result = await db.execute(query)
    return result.scalars().all()


@router.get("/hub-inventories/{inventory_id}", response_model=HubInventoryDetailedResponse, summary="Lấy chi tiết tồn kho")
async def get_hub_inventory(
    inventory_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy chi tiết tồn kho vật tư (bao gồm thông tin loại vật tư).
    - TECHNICIAN: chỉ xem tồn kho tại Hub của mình.
    """
    inventory = await db.get(HubInventory, inventory_id)
    if not inventory:
        raise HTTPException(status_code=404, detail="Hub inventory not found")

    # Check permission
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id or inventory.hub_id != int(user.hub_id):
            raise HTTPException(status_code=403, detail="Inventory item does not belong to your hub")

    # Get part category
    part_category = await db.get(PartCategory, inventory.part_category_id)
    if not part_category:
        raise HTTPException(status_code=404, detail="Part category not found")

    return {
        "id": inventory.id,
        "hub_id": inventory.hub_id,
        "part_category": part_category,
        "quantity": inventory.quantity,
        "min_stock_threshold": inventory.min_stock_threshold,
        "is_low_stock": inventory.quantity < inventory.min_stock_threshold,
        "updated_at": inventory.updated_at,
    }


@router.post("/hub-inventories", response_model=HubInventoryResponse, status_code=201, summary="Tạo tồn kho vật tư")
async def create_hub_inventory(
    body: HubInventoryCreate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Tạo bản ghi tồn kho vật tư mới tại Hub.
    - TECHNICIAN: hub_id tự động lấy từ user.hub_id.
    - ADMIN: có thể tạo cho hub bất kỳ (nếu truyền hub_id trong headers hoặc gán qua admin interface khác).
    """
    now = get_vn_naive_datetime()

    # TECHNICIAN: tự động sử dụng hub của mình
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id:
            raise HTTPException(status_code=400, detail="Technician is not assigned to any hub")
        target_hub_id = int(user.hub_id)
    else:
        # ADMIN: có thể được gán hub nào đó thông qua request context hoặc default
        target_hub_id = user.hub_id if (user.hub_id and str(user.hub_id).isdigit()) else None
        if not target_hub_id:
            raise HTTPException(status_code=400, detail="Hub ID is not specified")

    # Verify hub exists
    hub = await db.get(Hub, target_hub_id)
    if not hub:
        raise HTTPException(status_code=404, detail=f"Hub #{target_hub_id} not found")

    # Verify part category exists
    part_category = await db.get(PartCategory, body.part_category_id)
    if not part_category:
        raise HTTPException(status_code=404, detail=f"Part category #{body.part_category_id} not found")

    # Check if inventory already exists for this hub + part
    existing = await db.execute(
        select(HubInventory).where(
            (HubInventory.hub_id == target_hub_id) &
            (HubInventory.part_category_id == body.part_category_id)
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=400,
            detail=f"Inventory record already exists for Hub #{target_hub_id} and Part Category #{body.part_category_id}"
        )

    inventory = HubInventory(
        hub_id=target_hub_id,
        part_category_id=body.part_category_id,
        quantity=body.quantity,
        min_stock_threshold=body.min_stock_threshold,
        updated_at=now,
    )
    db.add(inventory)
    await db.commit()
    await db.refresh(inventory)
    return inventory


@router.put("/hub-inventories/{inventory_id}", response_model=HubInventoryResponse, summary="Cập nhật tồn kho")
async def update_hub_inventory(
    inventory_id: int,
    body: HubInventoryUpdate,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Cập nhật tồn kho vật tư (quantity, min_stock_threshold).
    - TECHNICIAN: chỉ cập nhật tồn kho tại Hub của mình.
    - ADMIN: cập nhật bất kỳ.
    """
    inventory = await db.get(HubInventory, inventory_id)
    if not inventory:
        raise HTTPException(status_code=404, detail="Hub inventory not found")

    # Permission check
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id or inventory.hub_id != int(user.hub_id):
            raise HTTPException(status_code=403, detail="Inventory item does not belong to your hub")

    if body.quantity is not None:
        inventory.quantity = body.quantity
    if body.min_stock_threshold is not None:
        inventory.min_stock_threshold = body.min_stock_threshold

    inventory.updated_at = get_vn_naive_datetime()
    await db.commit()
    await db.refresh(inventory)
    return inventory


@router.patch("/hub-inventories/{inventory_id}/adjust", response_model=HubInventoryResponse, summary="Điều chỉnh số lượng tồn kho")
async def adjust_hub_inventory_quantity(
    inventory_id: int,
    delta: int,
    reason: Optional[str] = None,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Điều chỉnh số lượng tồn kho theo delta (có thể âm để trừ tồn kho).
    VD: PATCH /hub-inventories/1/adjust?delta=-2&reason=used_for_repair
    
    - delta: số lượng thay đổi (âm để trừ, dương để cộng)
    - reason: lý do điều chỉnh (optional, vd: "used_for_repair", "inventory_correction")
    """
    inventory = await db.get(HubInventory, inventory_id)
    if not inventory:
        raise HTTPException(status_code=404, detail="Hub inventory not found")

    # Permission check
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id or inventory.hub_id != int(user.hub_id):
            raise HTTPException(status_code=403, detail="Inventory item does not belong to your hub")

    new_qty = inventory.quantity + delta
    if new_qty < 0:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid adjustment quantity: {inventory.quantity} + ({delta}) = {new_qty} < 0"
        )

    inventory.quantity = new_qty
    inventory.updated_at = get_vn_naive_datetime()

    await db.commit()
    await db.refresh(inventory)
    return inventory


@router.delete("/hub-inventories/{inventory_id}", status_code=204, summary="Xóa tồn kho")
async def delete_hub_inventory(
    inventory_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Xóa bản ghi tồn kho (thường khi loại vật tư không còn sử dụng tại hub này).
    - TECHNICIAN: chỉ xóa tồn kho tại Hub của mình.
    - ADMIN: xóa bất kỳ.
    """
    inventory = await db.get(HubInventory, inventory_id)
    if not inventory:
        raise HTTPException(status_code=404, detail="Hub inventory not found")

    # Permission check
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id or inventory.hub_id != int(user.hub_id):
            raise HTTPException(status_code=403, detail="Inventory item does not belong to your hub")

    await db.delete(inventory)
    await db.commit()


# ==================== PARTS REQUEST ENDPOINTS (REMOVED - Use HubInventory instead) ====================
# Technician không gửi yêu cầu cho admin nữa, thay vào đó chọn trực tiếp từ HubInventory khi làm work order

@router.get("/parts-requests/{request_id}", response_model=PartsRequestResponse, summary="Lấy chi tiết yêu cầu cấp phát")
async def get_parts_request(
    request_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """Lấy chi tiết yêu cầu cấp phát (technician chỉ xem của mình, admin xem tất cả)."""
    parts_request = await db.get(PartsRequest, request_id)
    if not parts_request:
        raise HTTPException(status_code=404, detail="Parts request not found")

    # Permission check
    if user.role == UserRole.TECHNICIAN:
        if str(parts_request.requested_by) != str(user.id):
            raise HTTPException(status_code=403, detail="You do not have permission to view this request")

    return parts_request


@router.post("/parts-requests/{request_id}/fulfill", response_model=PartsRequestResponse, summary="Admin/Technician: Xác nhận nhập hàng & cập nhật tồn kho")
async def fulfill_parts_request(
    request_id: int,
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Xác nhận nhập hàng & tự động cập nhật tồn kho HubInventory.
    - ADMIN hoặc TECHNICIAN (tại hub của mình) có thể fulfill.
    - Chuyển status từ APPROVED → FULFILLED.
    - Tự động tăng quantity trong HubInventory tương ứng.
    """
    parts_request = await db.get(PartsRequest, request_id)
    if not parts_request:
        raise HTTPException(status_code=404, detail="Parts request not found")

    if parts_request.status != PartsRequestStatus.APPROVED:
        raise HTTPException(
            status_code=400,
            detail=f"Only requests in APPROVED status can be fulfilled; current status is {parts_request.status.value}"
        )

    # Permission check
    if user.role == UserRole.TECHNICIAN:
        if not user.hub_id or parts_request.hub_id != int(user.hub_id):
            raise HTTPException(status_code=403, detail="Request does not belong to your hub")

    now = get_vn_naive_datetime()

    # Update HubInventory
    inventory = await db.execute(
        select(HubInventory).where(
            (HubInventory.hub_id == parts_request.hub_id) &
            (HubInventory.part_category_id == parts_request.part_category_id)
        )
    )
    inv = inventory.scalar_one_or_none()

    if inv:
        # Increase quantity
        inv.quantity += parts_request.quantity_needed
        inv.updated_at = now
    else:
        # Create new inventory record if doesn't exist
        inv = HubInventory(
            hub_id=parts_request.hub_id,
            part_category_id=parts_request.part_category_id,
            quantity=parts_request.quantity_needed,
            min_stock_threshold=5,
            updated_at=now,
        )
        db.add(inv)

    # Update parts request
    parts_request.status = PartsRequestStatus.FULFILLED
    parts_request.fulfilled_at = now

    await db.commit()
    await db.refresh(parts_request)
    return parts_request


# ── Outbound History (Chuyến bay đã gửi đi từ hub của technician) ────────────

@router.get("/outbound-history", summary="Lịch sử gửi hàng đi từ Hub")
async def get_outbound_history(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lịch sử gửi hàng đi từ hub của technician.

    Hiển thị:
    - Khi khách hàng gửi hàng tại hub (order.origin_received_at)
    - Khi drone xuất phát (mission.start_time)
    - Status hiện tại chuyến bay

    Sorted by order.origin_received_at descending (gửi mới nhất trước)
    """
    from sqlalchemy import cast, String
    from app.modules.missions.bundle_service import get_all_hubs_cached

    try:
        tech_hub_id = None
        if user.hub_id and str(user.hub_id).isdigit():
            tech_hub_id = int(user.hub_id)

        if tech_hub_id is None:
            return []

        query = (
            select(
                Mission.id,
                Mission.order_id,
                Mission.origin_hub_id,
                Mission.destination_hub_id,
                Mission.start_time,
                cast(Mission.status, String).label("status"),
                Order.origin_received_at,
                Order.receiver_name,
                Drone.id.label("drone_id"),
                Drone.name.label("drone_code"),
                Battery.id.label("battery_id"),
                Battery.serial_number.label("battery_code"),
                Hub.name.label("origin_hub_name"),
                Order.proof_images_json.label("proof_images_json"),
                Drone.image_url.label("drone_image_url"),
            )
            .outerjoin(Drone, Mission.drone_id == Drone.id)
            .outerjoin(Battery, Mission.battery_id == Battery.id)
            .outerjoin(Order, Mission.order_id == Order.id)
            .outerjoin(Hub, Mission.origin_hub_id == Hub.id)
            .where(Mission.origin_hub_id == tech_hub_id)
            .order_by(Order.origin_received_at.desc().nullslast(), Mission.id.desc())
            .limit(limit)
            .offset(offset)
        )

        rows = (await db.execute(query)).all()
        hub_name_map = {h.id: h.name for h in await get_all_hubs_cached(db)}

        response = []
        for row in rows:
            (
                m_id, order_id, origin_hub_id, dest_hub_id,
                start_time, m_status, origin_received_at, receiver_name,
                drone_id, drone_code, battery_id, battery_code, origin_hub_name,
                proof_images, drone_image_url,
            ) = row

            dest_hub_name = hub_name_map.get(dest_hub_id) if dest_hub_id else None
            response.append({
                "mission_id": str(m_id) if m_id else None,
                "order_id": order_id,
                "origin_hub_id": origin_hub_id,
                "origin_hub_name": origin_hub_name,
                "destination_hub_id": dest_hub_id,
                "destination_hub_name": dest_hub_name,
                "customer_dropoff_at": origin_received_at.isoformat() if origin_received_at else None,
                "drone_departed_at": start_time.isoformat() if start_time else None,
                "status": m_status,
                "receiver_name": receiver_name,
                "drone_id": drone_id,
                "drone_code": drone_code,
                "battery_id": battery_id,
                "battery_code": battery_code,
                "proof_images": proof_images,
                "drone_image_url": drone_image_url,
            })

        return response

    except Exception as e:
        import traceback
        print(f"[OUTBOUND_HISTORY] Error: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Lỗi lấy lịch sử gửi hàng: {str(e)}")


# ── Confirmation History (Lịch sử xác nhận khách hàng nhận hàng) ────────────────
@router.get("/confirmation-history", summary="Lịch sử xác nhận khách nhận hàng (kèm hình ảnh)")
async def get_confirmation_history(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_technician),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lịch sử các lần khách hàng nhận hàng thành công tại hub của technician.

    Hiển thị:
    - Lúc khách hàng nhận hàng (order.destination_received_at)
    - Hình ảnh khách nhận hàng (proof_images_json stage=CUSTOMER_PICKUP_CONFIRMED)
    - Thông tin drone, pin, hành trình

    Sorted by order.destination_received_at descending (nhận hàng mới nhất trước)
    """
    from sqlalchemy import cast, String
    from app.modules.missions.bundle_service import get_all_hubs_cached

    try:
        tech_hub_id = None
        if user.hub_id and str(user.hub_id).isdigit():
            tech_hub_id = int(user.hub_id)

        if tech_hub_id is None:
            return []

        from types import SimpleNamespace as _SNS
        from app.modules.missions.bundle_service import extract_mission_bundle_info

        query = (
            select(
                Mission.id,
                Mission.order_id,
                Mission.origin_hub_id,
                Mission.destination_hub_id,
                Mission.start_time,
                Mission.arrived_at,
                cast(Mission.status, String).label("status"),
                Order.destination_received_at,
                Order.receiver_name,
                Drone.id.label("drone_id"),
                Drone.name.label("drone_code"),
                Battery.id.label("battery_id"),
                Battery.serial_number.label("battery_code"),
                Hub.name.label("destination_hub_name"),
                Order.proof_images_json.label("proof_images_json"),
                Drone.image_url.label("drone_image_url"),
                Battery.image_url.label("battery_image_url"),
                Mission.checkpoints_json.label("checkpoints_json"),
            )
            .outerjoin(Drone, Mission.drone_id == Drone.id)
            .outerjoin(Battery, Mission.battery_id == Battery.id)
            .outerjoin(Order, Mission.order_id == Order.id)
            .outerjoin(Hub, Mission.destination_hub_id == Hub.id)
            .where(
                Mission.status.in_([MissionStatus.MISSION_COMPLETED, MissionStatus.ARRIVAL_COMPLETED]),
                Mission.destination_hub_id == tech_hub_id,
            )
            .order_by(Order.destination_received_at.desc().nullslast(), Mission.id.desc())
            .limit(limit)
            .offset(offset)
        )

        rows = (await db.execute(query)).all()
        hub_name_map = {h.id: h.name for h in await get_all_hubs_cached(db)}

        # Batch-fetch tất cả các đơn (chính & phụ) thuộc các mission này
        all_hist_order_ids: set[str] = set()
        row_bundles: list[tuple[Any, dict]] = []
        for row in rows:
            b_info = extract_mission_bundle_info(
                _SNS(order_id=row[1], checkpoints_json=row[17])
            )
            row_bundles.append((row, b_info))
            for oid in (b_info.get("bundled_order_ids") or ([row[1]] if row[1] else [])):
                if oid:
                    all_hist_order_ids.add(str(oid))

        hist_orders_by_id: dict[str, Order] = {}
        if all_hist_order_ids:
            ho_res = await db.execute(select(Order).where(Order.id.in_(list(all_hist_order_ids))))
            for ho in ho_res.scalars().all():
                hist_orders_by_id[str(ho.id)] = ho

        response = []
        for row, b_info in row_bundles:
            (
                m_id, primary_order_id, origin_hub_id, dest_hub_id,
                start_time, arrived_at, m_status, destination_received_at, receiver_name,
                drone_id, drone_code, battery_id, battery_code, dest_hub_name,
                proof_images, drone_image_url, battery_image_url, _cps,
            ) = row

            ord_ids_list = b_info.get("bundled_order_ids") or ([primary_order_id] if primary_order_id else [])
            for oid in ord_ids_list:
                oid_str = str(oid)
                o_obj = hist_orders_by_id.get(oid_str)
                eff_received_at = o_obj.destination_received_at if o_obj else destination_received_at
                # Chỉ đưa vào lịch sử những đơn đã thực sự được khách nhận hàng
                if eff_received_at is None and str(m_status) != MissionStatus.MISSION_COMPLETED.value:
                    continue
                if o_obj is not None and eff_received_at is None:
                    continue

                eff_orig_hub_id = (o_obj.origin_hub_id if (o_obj and o_obj.origin_hub_id) else origin_hub_id)
                origin_hub_name = hub_name_map.get(eff_orig_hub_id) if eff_orig_hub_id else None
                eff_proofs = (o_obj.proof_images_json if o_obj else proof_images) or []
                customer_pickup_image = None
                for img in eff_proofs:
                    if isinstance(img, dict) and img.get("stage") == "CUSTOMER_PICKUP_CONFIRMED":
                        customer_pickup_image = img
                        break

                response.append({
                    "mission_id": str(m_id) if m_id else None,
                    "order_id": oid_str,
                    "is_bundled": b_info["is_bundled"],
                    "is_secondary_bundled_order": bool(primary_order_id and oid_str != str(primary_order_id)),
                    "origin_hub_id": eff_orig_hub_id,
                    "origin_hub_name": origin_hub_name,
                    "destination_hub_id": dest_hub_id,
                    "destination_hub_name": dest_hub_name,
                    "drone_departed_at": start_time.isoformat() if start_time else None,
                    "drone_arrived_at": arrived_at.isoformat() if arrived_at else None,
                    "customer_pickup_at": eff_received_at.isoformat() if eff_received_at else None,
                    "status": m_status,
                    "receiver_name": o_obj.receiver_name if o_obj else receiver_name,
                    "drone_id": drone_id,
                    "drone_code": drone_code,
                    "battery_id": battery_id,
                    "battery_code": battery_code,
                    "customer_pickup_proof": customer_pickup_image,
                    "drone_image_url": drone_image_url,
                    "battery_image_url": battery_image_url,
                })

        response.sort(key=lambda x: x.get("customer_pickup_at") or "", reverse=True)
        return response

    except Exception as e:
        import traceback
        print(f"[CONFIRMATION_HISTORY] Error: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Lỗi lấy lịch sử xác nhận: {str(e)}")
