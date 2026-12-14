from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, or_, and_
from typing import Optional, Union, Any
from dataclasses import dataclass
from pydantic import BaseModel, ConfigDict, Field
from datetime import datetime, timezone
import re
import time

from app.database.db import get_async_db
from app.shared.dependencies import RoleChecker, CurrentUser
from app.modules.iot_telemetry.protection import ensure_drone_not_observation_only
from app.shared.roles import UserRole
from app.modules.fleet.models import (
    Drone,
    DroneStatus,
    Battery,
    batteries_status,
    BatteryAvailableStatus,
    compute_battery_available_status,
    WorkOrder,
    WorkOrderStatus,
    MaintenanceAlert,
    MaintenanceSchedule,
    BatteryModelCatalog,
)
from app.modules.system.models import Hub, Notification, NotificationType
from app.modules.auth.models import User, Account
from app.modules.missions.models import Mission, MissionStatus, TelemetryLog
from app.modules.missions.bundle_service import (
    get_all_hubs_cached,
    register_route_cache_invalidator,
    invalidate_planning_metadata_caches,
    invalidate_route_analysis_cache,
)
from app.modules.ai_predictions.models import AIPrediction

router = APIRouter(prefix="/admin/fleet", tags=["Fleet"])

allow_admin = RoleChecker([UserRole.ADMIN])


@dataclass(frozen=True)
class _CachedBatteryModel:
    name: str
    compatible_drone_models: Optional[list]
    capacity_wh: float
    unit_cost: Optional[float]


_FLEET_ADMIN_CACHE_TTL_SEC = 15.0
_DRONES_SUMMARY_CACHE: Optional[tuple[float, "DroneAdminSummaryResponse"]] = None
_DRONES_LIST_CACHE: dict[tuple, tuple[float, list["DroneAdminListItemResponse"]]] = {}
_BATTERIES_LIST_CACHE: dict[tuple, tuple[float, list["BatteryResponse"]]] = {}

_CATALOG_MAP_TTL_SEC = 300.0
_CATALOG_MAP_CACHE: Optional[tuple[float, dict[str, _CachedBatteryModel]]] = None


def _invalidate_fleet_admin_caches() -> None:
    global _DRONES_SUMMARY_CACHE, _CATALOG_MAP_CACHE
    _DRONES_SUMMARY_CACHE = None
    _DRONES_LIST_CACHE.clear()
    _BATTERIES_LIST_CACHE.clear()
    _CATALOG_MAP_CACHE = None


register_route_cache_invalidator(_invalidate_fleet_admin_caches)


# ── Helper Functions ──────────────────────────────────────────────────────────

def get_drone_asset_serial(drone: Drone, hub_code: Optional[str] = None) -> str:
    """Format asset tag / serial number hiển thị trên UI FE-Admin (ví dụ FC30-HCM-0001)."""
    h_tag = "HCM"
    if hub_code:
        h_tag = hub_code.replace("HUB-", "")
    model_name = drone.model or ""
    if "FlyCart" in model_name:
        m_tag = "FC30"
    elif "Matrice" in model_name:
        m_tag = "M350"
    elif "Aurelia" in model_name:
        m_tag = "X6"
    else:
        m_tag = "DRN"
    m_num = re.search(r"DRN-?(\d+)$", str(drone.id))
    clean_id = m_num.group(1) if m_num else str(drone.id).replace("DRN-", "")
    return f"{m_tag}-{h_tag}-{clean_id}"


def get_drone_admin_state(status: DroneStatus | str) -> str:
    """Ánh xạ operational_status hiện có thành admin_state (ACTIVE / INACTIVE)."""
    st = status.value if hasattr(status, "value") else str(status)
    if st == DroneStatus.RETIRED.value or st == "Retired":
        return "INACTIVE"
    return "ACTIVE"


def format_ui_code(code: Optional[str], default_prefix: str = "HCM-01") -> str:
    if not code:
        return default_prefix
    if code.startswith("HUB-"):
        # Map HUB-BENTHANH -> HCM-01, HUB-SAIGON -> HCM-02, or keep clean prefix
        return code.replace("HUB-", "")
    return code


# ── Schemas ───────────────────────────────────────────────────────────────────

class DroneCreate(BaseModel):
    name: Optional[str] = None
    model: str
    serial_number: Optional[str] = None
    payload_capacity_kg: float
    max_speed: float
    status: DroneStatus = DroneStatus.AVAILABLE
    current_hub_id: Optional[int] = None
    acquisition_cost: Optional[float] = None


class DroneUpdate(BaseModel):
    name: Optional[str] = None
    model: Optional[str] = None
    serial_number: Optional[str] = None
    payload_capacity_kg: Optional[float] = None
    max_speed: Optional[float] = None
    status: Optional[DroneStatus] = None
    current_hub_id: Optional[int] = None
    acquisition_cost: Optional[float] = None


class DroneResponse(BaseModel):
    id: Union[str, int]
    name: str
    model: str
    serial_number: Optional[str] = None
    payload_capacity_kg: float
    max_speed: float
    status: DroneStatus
    current_hub_id: Optional[int] = None
    battery_level_pct: Optional[int] = None
    utilization_pct: Optional[float] = None
    acquisition_cost: Optional[float] = None

    class Config:
        from_attributes = True


class DroneAdminListItemResponse(BaseModel):
    id: str
    name: str
    model: str
    serial_number: Optional[str] = None
    hub_id: Optional[int] = None
    hub_name: Optional[str] = None
    hub_code: Optional[str] = None
    battery_level_pct: Optional[int] = 100
    status: str
    admin_state: str
    payload_capacity_kg: float
    max_speed: float
    installed_battery_id: Optional[str] = None
    utilization_pct: Optional[float] = 0.0

    class Config:
        from_attributes = True


class DroneAdminSummaryResponse(BaseModel):
    total_drones: int
    available_drones: int
    maintenance_drones: int
    in_flight_drones: int


class DroneAdminStateUpdate(BaseModel):
    admin_state: str  # ACTIVE or INACTIVE


class DroneBatteryLevelUpdate(BaseModel):
    battery_level_pct: int = Field(..., ge=0, le=100, description="Mức pin mới (0-100%)")
    reason: Optional[str] = Field(default=None, max_length=255, description="Lý do điều chỉnh (ghi vào nhật ký)")


class DroneOverviewMaintenanceStatus(BaseModel):
    open_work_orders: int = 0
    completed_work_orders: int = 0
    last_maintenance: Optional[str] = None
    next_maintenance: Optional[str] = None
    schedule_status: str = "Normal"  # Overdue, Normal
    maintenance_note: Optional[str] = None


class DroneOverviewFlightActivity(BaseModel):
    last_flight: Optional[str] = None
    total_flights: int = 0
    total_flight_hours: float = 0.0


class DroneOverviewWorkOrderItem(BaseModel):
    work_order_code: str
    issue: str
    status: str
    technician_name: Optional[str] = None
    updated_at: Optional[str] = None


class DroneDetailAdminResponse(BaseModel):
    id: str
    name: str
    model: str
    serial_number: Optional[str] = None
    payload_capacity_kg: float
    max_speed: float
    status: str
    admin_state: str
    assigned_hub_id: Optional[int] = None
    assigned_hub_name: Optional[str] = None
    assigned_hub_code: Optional[str] = None
    current_hub_id: Optional[int] = None
    current_hub_name: Optional[str] = None
    current_hub_code: Optional[str] = None
    battery_level_pct: Optional[int] = 100
    installed_battery_id: Optional[str] = None
    installed_battery_serial: Optional[str] = None
    installed_battery_model: Optional[str] = None
    maintenance_status: DroneOverviewMaintenanceStatus
    recent_work_orders: list[DroneOverviewWorkOrderItem] = []
    flight_activity: DroneOverviewFlightActivity

    class Config:
        from_attributes = True


class DroneMaintenanceTabResponse(BaseModel):
    open_work_orders: int
    completed_work_orders: int
    maintenance_schedule: str  # Overdue / Normal
    maintenance_overview: dict
    recent_technician_records: list[dict]


class AdminWorkOrderItemResponse(BaseModel):
    id: int
    work_order_code: str
    drone_id: Optional[str] = None
    battery_id: Optional[str] = None
    issue: str
    status: str
    technician_id: Optional[str] = None
    technician_name: Optional[str] = None
    updated_at: Optional[str] = None
    diagnosis: Optional[str] = None
    corrective_action: Optional[str] = None

    class Config:
        from_attributes = True


class AdminFlightItemResponse(BaseModel):
    flight_id: str
    mission_id: str
    route: str
    departure: Optional[str] = None
    arrival: Optional[str] = None
    duration_minutes: Optional[int] = None
    energy_wh: Optional[float] = None
    status: str


class AdminFlightHistoryResponse(BaseModel):
    total_flights: int
    flight_hours: float
    latest_flight: Optional[str] = None
    flights: list[AdminFlightItemResponse] = []


class BatteryCreate(BaseModel):
    quantity: int = 1
    serial_number: Optional[str] = None        # Tùy chọn (tự sinh nếu bỏ trống)
    serial_numbers: Optional[list[str]] = None # Tùy chọn khi nhập theo lô (tự sinh cho các viên còn thiếu)
    battery_model: Optional[str] = None        # tên model (TB48D / Aurelia UltraPower / DJI DB2000...)
    capacity_wh: Optional[float] = None        # tự điền từ catalog nếu không truyền
    unit_cost_override: Optional[float] = None
    acquisition_cost: Optional[float] = None   # Tổng chi phí nhập
    status: batteries_status = batteries_status.ACTIVE
    current_hub_id: Optional[int] = None       # null = kho Admin, hoặc ID Hub cụ thể
    drone_id: Optional[Union[str, int]] = None
    charge_level_pct: Optional[int] = 100


class BatteryUpdate(BaseModel):
    serial_number: Optional[str] = None
    battery_model: Optional[str] = None
    capacity_wh: Optional[float] = None
    status: Optional[batteries_status] = None
    current_hub_id: Optional[int] = None
    drone_id: Optional[Union[str, int]] = None
    charge_level_pct: Optional[int] = None
    last_charged_at: Optional[datetime] = None


class BatteryResponse(BaseModel):
    id: str
    serial_number: Optional[str] = None
    capacity_wh: float
    status: batteries_status
    drone_id: Optional[Union[str, int]] = None
    current_hub_id: Optional[int] = None
    charge_level_pct: Optional[int] = None
    battery_model: Optional[str] = None
    unit_cost: Optional[float] = None          # giá từ catalog
    acquisition_cost: Optional[float] = None   # Tổng chi phí đợt nhập
    quantity: Optional[int] = 1                # Số lượng viên pin trong đợt nhập
    battery_ids: Optional[list[str]] = None    # Danh sách ID tạo ra (nếu nhập lô)
    compatible_drone_models: Optional[list] = None
    last_charged_at: Optional[datetime] = None
    available_status: Optional[BatteryAvailableStatus] = None
    lifecycle_status: Optional[str] = None
    days_until_expiry: Optional[int] = None

    class Config:
        from_attributes = True


class BatterySupplyRequest(BaseModel):
    hub_id: int
    battery_ids: list[str]
    note: Optional[str] = None


class BatterySupplyResponse(BaseModel):
    message: str
    hub_id: int
    hub_name: str
    supplied_count: int
    battery_ids: list[str]
    notified_technician_count: int


class BatteryModelCatalogCreate(BaseModel):
    name: str
    compatible_drone_models: Optional[list] = None
    capacity_wh: float
    unit_cost: Optional[float] = None
    description: Optional[str] = None


class BatteryModelCatalogUpdate(BaseModel):
    name: Optional[str] = None
    compatible_drone_models: Optional[list] = None
    capacity_wh: Optional[float] = None
    unit_cost: Optional[float] = None
    description: Optional[str] = None
    is_active: Optional[bool] = None


class BatteryModelCatalogResponse(BaseModel):
    id: int
    name: str
    compatible_drone_models: Optional[list] = None
    capacity_wh: float
    unit_cost: Optional[float] = None
    description: Optional[str] = None
    is_active: bool

    class Config:
        from_attributes = True


# ── Drone Endpoints ───────────────────────────────────────────────────────────

@router.get("/drones/summary", response_model=DroneAdminSummaryResponse, summary="Thống kê 4 thẻ KPI Drones")
async def get_drones_summary(
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Trả về 4 KPI đầu trang Drones list."""
    global _DRONES_SUMMARY_CACHE
    now_mono = time.monotonic()
    if _DRONES_SUMMARY_CACHE is not None and (now_mono - _DRONES_SUMMARY_CACHE[0]) <= _FLEET_ADMIN_CACHE_TTL_SEC:
        return _DRONES_SUMMARY_CACHE[1].model_copy(deep=True)

    rows = (await db.execute(
        select(Drone.status, func.count(Drone.id)).group_by(Drone.status)
    )).all()
    counts = {st: int(cnt) for st, cnt in rows}
    total = sum(counts.values())

    res = DroneAdminSummaryResponse(
        total_drones=total,
        available_drones=counts.get(DroneStatus.AVAILABLE, 0),
        maintenance_drones=counts.get(DroneStatus.MAINTENANCE, 0),
        in_flight_drones=counts.get(DroneStatus.IN_FLIGHT, 0),
    )
    _DRONES_SUMMARY_CACHE = (now_mono, res)
    return res.model_copy(deep=True)


@router.get("/drones", response_model=list[DroneAdminListItemResponse], summary="Lấy danh sách tất cả drone kèm bộ lọc Admin")
async def list_drones(
    search: Optional[str] = Query(None, description="Tìm theo tên drone, model, ID hoặc serial"),
    hub_id: Optional[int] = Query(None, description="Lọc theo Hub ID"),
    status: Optional[str] = Query(None, description="Lọc theo trạng thái (AVAILABLE, IN FLIGHT, MAINTENANCE)"),
    admin_state: Optional[str] = Query(None, description="Lọc theo trạng thái quản trị (ACTIVE, INACTIVE)"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Trả về toàn bộ drone trong hệ thống với đầy đủ thông tin giao diện Admin (dùng Hub RAM cache + 1 SQL round-trip + cache 15s).
    """
    cache_key = (
        (search or "").strip().lower(),
        hub_id,
        (status or "").strip().lower(),
        (admin_state or "").strip().upper(),
    )
    now_mono = time.monotonic()
    cached = _DRONES_LIST_CACHE.get(cache_key)
    if cached is not None and (now_mono - cached[0]) <= _FLEET_ADMIN_CACHE_TTL_SEC:
        return [item.model_copy(deep=True) for item in cached[1]]

    # Dùng RAM cache cho Hubs (0 DB round-trip khi warm)
    hub_map = {h.id: h for h in await get_all_hubs_cached(db)}

    # Gộp Drone + installed_battery_id thành 1 SQL query duy nhất
    bat_id_sq = (
        select(Battery.id)
        .where(Battery.drone_id == Drone.id)
        .limit(1)
        .scalar_subquery()
    )
    query = select(Drone, bat_id_sq.label("installed_battery_id"))
    if hub_id is not None:
        query = query.where(Drone.current_hub_id == hub_id)
    if status:
        query = query.where(func.lower(Drone.status) == status.lower())
    if admin_state:
        if admin_state.upper() == "INACTIVE":
            query = query.where(Drone.status == DroneStatus.RETIRED)
        elif admin_state.upper() == "ACTIVE":
            query = query.where(Drone.status != DroneStatus.RETIRED)

    if search:
        s = f"%{search.strip()}%"
        query = query.where(
            or_(
                Drone.id.ilike(s),
                Drone.name.ilike(s),
                Drone.model.ilike(s),
            )
        )

    query = query.order_by(Drone.id.asc())
    drone_rows = (await db.execute(query)).all()

    results: list[DroneAdminListItemResponse] = []
    for d, installed_bat_id in drone_rows:
        h = hub_map.get(d.current_hub_id)
        hub_name = h.name if h else (f"Hub #{d.current_hub_id}" if d.current_hub_id else None)
        hub_code = h.code if h else None
        st_val = d.status.value.upper() if hasattr(d.status, "value") else str(d.status).upper()
        results.append(
            DroneAdminListItemResponse(
                id=d.id,
                name=d.name,
                model=d.model,
                serial_number=d.serial_number,
                hub_id=d.current_hub_id,
                hub_name=hub_name,
                hub_code=hub_code,
                battery_level_pct=d.battery_level_pct or 100,
                status=st_val,
                admin_state=get_drone_admin_state(d.status),
                payload_capacity_kg=d.payload_capacity_kg,
                max_speed=d.max_speed,
                installed_battery_id=installed_bat_id,
                utilization_pct=d.utilization_pct or 0.0,
            )
        )

    if len(_DRONES_LIST_CACHE) >= 32:
        _DRONES_LIST_CACHE.clear()
    _DRONES_LIST_CACHE[cache_key] = (now_mono, results)
    return [item.model_copy(deep=True) for item in results]


@router.patch("/drones/{drone_id}/admin-state", summary="Cập nhật trạng thái quản trị (Kích hoạt / Vô hiệu hóa Drone)")
async def update_drone_admin_state(
    drone_id: str,
    body: DroneAdminStateUpdate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Cập nhật admin_state cho Drone:
    - INACTIVE: chuyển sang DroneStatus.RETIRED (Chặn nếu đang bay IN_FLIGHT).
    - ACTIVE: chuyển sang DroneStatus.AVAILABLE.
    """
    drone = await db.get(Drone, str(drone_id))
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    await ensure_drone_not_observation_only(db, drone.id)

    target = body.admin_state.strip().upper()
    if target == "INACTIVE":
        if drone.status == DroneStatus.IN_FLIGHT:
            raise HTTPException(
                status_code=400,
                detail="Cannot deactivate drone while it is in flight."
            )
        drone.status = DroneStatus.RETIRED
    elif target == "ACTIVE":
        drone.status = DroneStatus.AVAILABLE
    else:
        raise HTTPException(status_code=400, detail="admin_state must be 'ACTIVE' or 'INACTIVE'")

    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    return {
        "message": f"Drone {drone.id} admin_state updated to {target}",
        "drone_id": drone.id,
        "admin_state": target,
        "status": drone.status.value if hasattr(drone.status, "value") else str(drone.status),
    }


@router.patch("/drones/{drone_id}/battery-level", summary="Admin chỉnh % pin của Drone (vd 100 -> 87)")
async def update_drone_battery_level(
    drone_id: str,
    body: DroneBatteryLevelUpdate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Admin đặt lại % pin của Drone (0-100). Mức pin của drone chính là mức sạc của viên pin đang lắp trên nó,
    nên endpoint cập nhật ĐỒNG THỜI `drones.battery_level_pct` và `batteries.charge_level_pct` của pin đang lắp.

    - Chặn khi Drone đang bay (IN_FLIGHT): simulator ghi đè mức pin theo từng điểm telemetry.
    - Chặn khi Drone chưa lắp pin nào.
    - Ghi ActivityLog (DRONE_BATTERY_ADJUSTED) với giá trị cũ/mới, người chỉnh và lý do.
    """
    from app.modules.system.models import ActivityLog
    from app.core.timezone import get_vn_datetime

    drone = await db.get(Drone, str(drone_id))
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    await ensure_drone_not_observation_only(db, drone.id)
    if drone.status == DroneStatus.IN_FLIGHT:
        raise HTTPException(status_code=400, detail="Cannot change battery level while the drone is in flight.")

    battery = (await db.execute(
        select(Battery).where(Battery.drone_id == drone.id).order_by(Battery.update_at.desc().nullslast()).limit(1)
    )).scalars().first()
    if battery is None:
        raise HTTPException(status_code=400, detail="This drone has no battery installed, so its level cannot be set.")

    new_pct = int(body.battery_level_pct)
    old_drone_pct = drone.battery_level_pct
    old_battery_pct = battery.charge_level_pct

    now = get_vn_datetime()
    drone.battery_level_pct = new_pct
    battery.charge_level_pct = new_pct
    battery.update_at = now
    # Pin chỉ tính là "đầy" khi 100%: nếu hạ xuống dưới 100 thì giữ nguyên last_charged_at (lần sạc đầy gần nhất)

    reason = (body.reason or "").strip() or None
    db.add(ActivityLog(
        user_id=str(user.id),
        user_email=user.email,
        role=user.role.value if user.role else None,
        action="DRONE_BATTERY_ADJUSTED",
        resource_type="drone",
        resource_id=drone.id,
        description=(
            f"Admin adjusted battery of drone {drone.id} from {old_drone_pct}% to {new_pct}%"
            + (f" (reason: {reason})" if reason else "")
        ),
        status="success",
        details_json={
            "stage": "DRONE_BATTERY_ADJUSTED",
            "drone_id": drone.id,
            "battery_id": battery.id,
            "old_drone_battery_pct": old_drone_pct,
            "old_battery_charge_pct": old_battery_pct,
            "new_battery_pct": new_pct,
            "reason": reason,
            "adjusted_by": str(user.id),
        },
        created_at=now,
    ))
    await db.commit()

    _invalidate_fleet_admin_caches()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache as _inv_route
    _inv_route()
    return {
        "message": f"Drone {drone.id} battery set to {new_pct}%",
        "drone_id": drone.id,
        "battery_id": battery.id,
        "old_battery_level_pct": old_drone_pct,
        "battery_level_pct": new_pct,
    }


@router.post("/drones/{drone_id}/deactivate", summary="Vô hiệu hóa Drone (Alias Deactivate)")
async def deactivate_drone(
    drone_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    return await update_drone_admin_state(drone_id, DroneAdminStateUpdate(admin_state="INACTIVE"), user, db)


@router.post("/drones/{drone_id}/activate", summary="Kích hoạt Drone (Alias Activate)")
async def activate_drone(
    drone_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    return await update_drone_admin_state(drone_id, DroneAdminStateUpdate(admin_state="ACTIVE"), user, db)


@router.get("/drones/{drone_id}", response_model=DroneDetailAdminResponse, summary="Chi tiết Drone — Tab Overview")
async def get_drone(
    drone_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Trả về toàn bộ thông tin chi tiết của Drone phục vụ màn hình Tab Overview:
    - Drone info & Operational info
    - Pin đang gắn
    - Maintenance status & Ghi chú chu kỳ
    - 2 Work orders gần nhất
    - Thống kê chuyến bay (Flight activity)
    """
    drone = await db.get(Drone, str(drone_id))
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")

    # Hub info từ RAM cache
    from app.modules.missions.bundle_service import get_all_hubs_cached
    hub = next((h for h in await get_all_hubs_cached(db) if h.id == drone.current_hub_id), None) if drone.current_hub_id else None
    hub_name = hub.name if hub else (f"Hub #{drone.current_hub_id}" if drone.current_hub_id else None)
    hub_code = hub.code if hub else None

    # Battery info
    bat_res = await db.execute(select(Battery).where(Battery.drone_id == drone.id))
    bat = bat_res.scalars().first()

    # Work orders: chỉ lấy counts trong SQL + tối đa 2 WO gần nhất + 1 WO mở gần nhất
    from sqlalchemy import case
    wo_counts_row = (await db.execute(
        select(
            func.count(case((WorkOrder.status != WorkOrderStatus.COMPLETED, 1))),
            func.count(case((WorkOrder.status == WorkOrderStatus.COMPLETED, 1))),
        ).where(WorkOrder.drone_id == drone.id)
    )).one()
    open_wo_count = int(wo_counts_row[0] or 0)
    comp_wo_count = int(wo_counts_row[1] or 0)

    recent_wo_list = (await db.execute(
        select(WorkOrder).where(WorkOrder.drone_id == drone.id).order_by(WorkOrder.id.desc()).limit(2)
    )).scalars().all()

    first_comp_resolved_at = (await db.execute(
        select(WorkOrder.resolved_at)
        .where(WorkOrder.drone_id == drone.id, WorkOrder.status == WorkOrderStatus.COMPLETED)
        .order_by(WorkOrder.id.desc())
        .limit(1)
    )).scalar_one_or_none() if comp_wo_count > 0 else None

    first_open_issue = (await db.execute(
        select(WorkOrder.issue_description)
        .where(WorkOrder.drone_id == drone.id, WorkOrder.status != WorkOrderStatus.COMPLETED)
        .order_by(WorkOrder.id.desc())
        .limit(1)
    )).scalar_one_or_none() if open_wo_count > 0 else None

    # Lấy tên technician chỉ cho 2 work orders gần nhất
    tech_ids = {w.technician_id for w in recent_wo_list if w.technician_id}
    tech_map = {}
    if tech_ids:
        users_res = await db.execute(select(User.id, User.full_name).where(User.id.in_(tech_ids)))
        tech_map = {uid: (fname or "Technician") for uid, fname in users_res.all()}

    recent_wos: list[DroneOverviewWorkOrderItem] = []
    for w in recent_wo_list:
        upd = (w.resolved_at or w.created_at).strftime("%d/%m/%Y, %H:%M") if (w.resolved_at or w.created_at) else None
        recent_wos.append(
            DroneOverviewWorkOrderItem(
                work_order_code=f"WO-2026-{w.id:03d}",
                issue=w.issue_description or w.title or "General inspection",
                status=w.status.value.upper() if hasattr(w.status, "value") else str(w.status).upper(),
                technician_name=tech_map.get(w.technician_id),
                updated_at=upd,
            )
        )

    # Maintenance Schedule từ DB thật
    sched_res = await db.execute(
        select(MaintenanceSchedule).where(MaintenanceSchedule.drone_id == drone.id).order_by(MaintenanceSchedule.next_inspection_at.asc())
    )
    sched = sched_res.scalars().first()

    last_maint_date = None
    if first_comp_resolved_at:
        last_maint_date = first_comp_resolved_at.strftime("%d/%m/%Y, %H:%M")
    elif recent_wo_list and (recent_wo_list[0].resolved_at or recent_wo_list[0].created_at):
        dt = recent_wo_list[0].resolved_at or recent_wo_list[0].created_at
        last_maint_date = dt.strftime("%d/%m/%Y, %H:%M")
    elif sched and sched.last_inspection_at:
        last_maint_date = sched.last_inspection_at.strftime("%d/%m/%Y, %H:%M")

    next_maint_date = sched.next_inspection_at.strftime("%d/%m/%Y, %H:%M") if sched and sched.next_inspection_at else None
    maint_schedule_status = "Overdue" if open_wo_count > 0 else (str(sched.status).capitalize() if sched and sched.status else "Normal")
    maint_note = (
        first_open_issue if first_open_issue
        else (f"{sched.maintenance_type} (every {sched.interval_days} days / {sched.interval_flight_hours:.0f} flight hrs)" if sched else None)
    )

    # Missions / Flight activity tổng hợp trực tiếp trong SQL
    msn_agg = (await db.execute(
        select(
            func.count(Mission.id),
            func.coalesce(func.sum(func.extract("epoch", Mission.arrived_at - Mission.departed_at)), 0.0),
            func.max(Mission.departed_at),
        ).where(Mission.drone_id == drone.id)
    )).one()
    total_flights = int(msn_agg[0] or 0)
    total_hours = float(msn_agg[1] or 0.0) / 3600.0
    last_flight_str = msn_agg[2].strftime("%d/%m/%Y, %H:%M") if msn_agg[2] else None

    st_val = drone.status.value.upper() if hasattr(drone.status, "value") else str(drone.status).upper()

    return DroneDetailAdminResponse(
        id=drone.id,
        name=drone.name,
        model=drone.model,
        serial_number=drone.serial_number,
        payload_capacity_kg=drone.payload_capacity_kg,
        max_speed=drone.max_speed,
        status=st_val,
        admin_state=get_drone_admin_state(drone.status),
        assigned_hub_id=drone.current_hub_id,
        assigned_hub_name=hub_name,
        assigned_hub_code=hub_code,
        current_hub_id=drone.current_hub_id,
        current_hub_name=hub_name,
        current_hub_code=hub_code,
        battery_level_pct=drone.battery_level_pct or 100,
        installed_battery_id=bat.id if bat else None,
        installed_battery_serial=bat.serial_number if bat else None,
        installed_battery_model=bat.battery_model if bat else None,
        maintenance_status=DroneOverviewMaintenanceStatus(
            open_work_orders=open_wo_count,
            completed_work_orders=comp_wo_count,
            last_maintenance=last_maint_date,
            next_maintenance=next_maint_date,
            schedule_status=maint_schedule_status,
            maintenance_note=maint_note,
        ),
        recent_work_orders=recent_wos,
        flight_activity=DroneOverviewFlightActivity(
            last_flight=last_flight_str,
            total_flights=total_flights,
            total_flight_hours=round(total_hours, 1),
        ),
    )


@router.get("/drones/{drone_id}/maintenance", response_model=DroneMaintenanceTabResponse, summary="Chi tiết Drone — Tab Maintenance")
async def get_drone_maintenance_tab(
    drone_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Dữ liệu cho màn hình Tab Maintenance của Drone."""
    drone = await db.get(Drone, str(drone_id))
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")

    wo_res = await db.execute(
        select(WorkOrder).where(WorkOrder.drone_id == drone.id).order_by(WorkOrder.id.desc())
    )
    work_orders = wo_res.scalars().all()
    open_wos = [w for w in work_orders if w.status != WorkOrderStatus.COMPLETED]
    comp_wos = [w for w in work_orders if w.status == WorkOrderStatus.COMPLETED]

    tech_ids = {w.technician_id for w in work_orders if w.technician_id}
    tech_map = {}
    if tech_ids:
        users_res = await db.execute(select(User).where(User.id.in_(tech_ids)))
        tech_map = {u.id: (u.full_name or "Technician") for u in users_res.scalars().all()}

    recent_records = []
    for w in work_orders[:5]:
        recent_records.append({
            "work_order": f"WO-2026-{w.id:03d}",
            "issue": w.issue_description or w.title or "General maintenance",
            "status": w.status.value.upper() if hasattr(w.status, "value") else str(w.status).upper(),
            "technician": tech_map.get(w.technician_id, "Unassigned"),
            "action": "View",
        })

    sched_res = await db.execute(
        select(MaintenanceSchedule).where(MaintenanceSchedule.drone_id == drone.id).order_by(MaintenanceSchedule.next_inspection_at.asc())
    )
    sched = sched_res.scalars().first()

    open_cnt = len(open_wos)
    comp_cnt = len(comp_wos)
    sched_status = "Overdue" if open_cnt > 0 else (str(sched.status).capitalize() if sched and sched.status else "Normal")

    last_m_str = (
        comp_wos[0].resolved_at.strftime("%d/%m/%Y, %H:%M") if comp_wos and comp_wos[0].resolved_at
        else (sched.last_inspection_at.strftime("%d/%m/%Y, %H:%M") if sched and sched.last_inspection_at else None)
    )
    next_m_str = sched.next_inspection_at.strftime("%d/%m/%Y, %H:%M") if sched and sched.next_inspection_at else None

    return DroneMaintenanceTabResponse(
        open_work_orders=open_cnt,
        completed_work_orders=comp_cnt,
        maintenance_schedule=sched_status,
        maintenance_overview={
            "last_maintenance": last_m_str,
            "next_maintenance": next_m_str,
            "status": sched_status,
            "open_work_orders": open_cnt,
            "maintenance_note": open_wos[0].issue_description if open_wos and open_wos[0].issue_description else (f"{sched.maintenance_type} (every {sched.interval_days} days / {sched.interval_flight_hours:.0f} flight hrs)" if sched else None),
        },
        recent_technician_records=recent_records,
    )


@router.get("/drones/{drone_id}/work-orders", response_model=list[AdminWorkOrderItemResponse], summary="Chi tiết Drone — Tab Work Orders")
async def get_drone_work_orders(
    drone_id: str,
    search: Optional[str] = Query(None, description="Tìm theo mã WO- hoặc nội dung issue"),
    status: Optional[str] = Query(None, description="Lọc theo trạng thái"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Danh sách Work Orders của Drone phục vụ Tab Work Orders."""
    query = select(WorkOrder).where(WorkOrder.drone_id == str(drone_id))
    if status:
        query = query.where(func.lower(WorkOrder.status) == status.lower())
    if search:
        s = f"%{search.strip()}%"
        query = query.where(
            or_(
                WorkOrder.issue_description.ilike(s),
                WorkOrder.title.ilike(s),
            )
        )
    query = query.order_by(WorkOrder.id.desc())
    wos = (await db.execute(query)).scalars().all()

    tech_ids = {w.technician_id for w in wos if w.technician_id}
    tech_map = {}
    if tech_ids:
        users_res = await db.execute(select(User).where(User.id.in_(tech_ids)))
        tech_map = {u.id: (u.full_name or "Technician") for u in users_res.scalars().all()}

    results = []
    for w in wos:
        st_val = w.status.value.upper() if hasattr(w.status, "value") else str(w.status).upper()
        upd = (w.resolved_at or w.created_at).strftime("%d/%m/%Y, %H:%M") if (w.resolved_at or w.created_at) else None
        results.append(
            AdminWorkOrderItemResponse(
                id=w.id,
                work_order_code=f"WO-2026-{w.id:03d}",
                drone_id=w.drone_id,
                battery_id=w.battery_id,
                issue=w.issue_description or w.title or "General maintenance",
                status=st_val,
                technician_id=w.technician_id,
                technician_name=tech_map.get(w.technician_id),
                updated_at=upd,
                diagnosis=w.diagnosis,
                corrective_action=w.action_taken,
            )
        )

    return results


@router.get("/work-orders/{work_order_id}", response_model=AdminWorkOrderItemResponse, summary="Chi tiết phiếu Work Order (Modal Chi tiết)")
async def get_admin_work_order_detail(
    work_order_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Xem chi tiết Work Order theo ID số hoặc mã WO-2026-XXX."""
    # Trích xuất số nếu là WO-2026-004
    wo_int_id = None
    if work_order_id.startswith("WO-"):
        parts = work_order_id.split("-")
        try:
            wo_int_id = int(parts[-1])
        except ValueError:
            pass
    else:
        try:
            wo_int_id = int(work_order_id)
        except ValueError:
            pass

    wo = None
    if wo_int_id:
        wo = await db.get(WorkOrder, wo_int_id)
    if not wo:
        raise HTTPException(status_code=404, detail="Work order not found")

    tech = await db.get(User, wo.technician_id) if wo.technician_id else None
    st_val = wo.status.value.upper() if hasattr(wo.status, "value") else str(wo.status).upper()
    upd = (wo.resolved_at or wo.created_at).strftime("%d/%m/%Y, %H:%M") if (wo.resolved_at or wo.created_at) else None

    return AdminWorkOrderItemResponse(
        id=wo.id,
        work_order_code=f"WO-2026-{wo.id:03d}",
        drone_id=wo.drone_id,
        battery_id=wo.battery_id,
        issue=wo.issue_description or wo.title or "General maintenance",
        status=st_val,
        technician_id=wo.technician_id,
        technician_name=tech.full_name if tech else None,
        updated_at=upd,
        diagnosis=wo.diagnosis,
        corrective_action=wo.action_taken,
    )


@router.get("/work-orders/{work_order_id}/proof-images", response_model=dict, summary="Hình ảnh minh chứng và lịch sử kiểm tra của Work Order (Admin)")
async def get_admin_work_order_proof_images(
    work_order_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Trả về toàn bộ hình ảnh minh chứng và lịch sử kiểm tra của một Work Order.
    Admin xem được tất cả Work Order trên mọi Hub, không giới hạn hub scope.

    Nếu Work Order tồn tại nhưng chưa có hình ảnh → trả 200 với danh sách rỗng.

    Response:
    - work_order_id, drone_id, technician_id, technician_name
    - proof_image_url, parts_replaced_proof_url (URL ảnh đơn)
    - proof_images: list (từ proof_images_json property)
    - parts_replaced_images: list (từ parts_replaced_proof_json property)
    - inspection_items: list checklist
    - status_logs: list lịch sử trạng thái
    - created_at, completed_at
    """
    # Parse work_order_id — hỗ trợ cả "52" và "WO-2026-052"
    wo_int_id = None
    if isinstance(work_order_id, str) and work_order_id.upper().startswith("WO-"):
        try:
            wo_int_id = int(work_order_id.split("-")[-1])
        except ValueError:
            pass
    else:
        try:
            wo_int_id = int(work_order_id)
        except ValueError:
            pass

    if not wo_int_id:
        raise HTTPException(status_code=400, detail="Invalid work_order_id format")

    wo = await db.get(WorkOrder, wo_int_id)
    if not wo:
        raise HTTPException(status_code=404, detail=f"Work order #{wo_int_id} not found")

    # Enrich technician_name
    tech = await db.get(User, wo.technician_id) if wo.technician_id else None

    return {
        "work_order_id": wo.id,
        "work_order_code": f"WO-2026-{wo.id:03d}",
        "drone_id": wo.drone_id,
        "battery_id": wo.battery_id,
        "technician_id": wo.technician_id,
        "technician_name": tech.full_name if tech else None,
        "status": wo.status.value if hasattr(wo.status, "value") else str(wo.status),
        "diagnosis": wo.diagnosis,
        "action_taken": wo.action_taken,
        "resulting_drone_status": wo.resulting_drone_status,
        "proof_image_url": wo.proof_image_url,
        "parts_replaced_proof_url": wo.parts_replaced_proof_url,
        "proof_images": list(reversed(wo.proof_images_json or [])),
        "parts_replaced_images": list(reversed(wo.parts_replaced_proof_json or [])),
        "inspection_items": wo.inspection_items_json or [],
        "status_logs": list(reversed(wo.status_logs_json or [])),
        "created_at": wo.created_at.isoformat() if wo.created_at else None,
        "started_at": wo.started_at.isoformat() if wo.started_at else None,
        "completed_at": wo.completed_at.isoformat() if wo.completed_at else None,
        "resolved_at": wo.resolved_at.isoformat() if wo.resolved_at else None,
    }


@router.get("/drones/{drone_id}/flight-history", response_model=AdminFlightHistoryResponse, summary="Chi tiết Drone — Tab Flight History")
async def get_drone_flight_history(
    drone_id: str,
    search: Optional[str] = Query(None, description="Tìm theo mã chuyến bay, mission hoặc route"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Lấy danh sách lịch sử chuyến bay và các chỉ số KPI cho Tab Flight History."""
    hubs_res = await db.execute(select(Hub))
    hub_map = {h.id: h for h in hubs_res.scalars().all()}

    query = select(Mission).where(Mission.drone_id == str(drone_id)).order_by(Mission.departed_at.desc().nullslast())
    missions = (await db.execute(query)).scalars().all()

    total_hours = 0.0
    flights: list[AdminFlightItemResponse] = []
    for m in missions:
        dep = m.departed_at or m.start_time
        arr = m.arrived_at or m.end_time
        dur_min = None
        if dep and arr:
            delta = arr - dep
            dur_min = max(1, int(delta.total_seconds() / 60))
            total_hours += delta.total_seconds() / 3600.0

        h1 = hub_map.get(m.origin_hub_id)
        h2 = hub_map.get(m.destination_hub_id)
        c1 = format_ui_code(h1.code if h1 else None, "HCM-01")
        c2 = format_ui_code(h2.code if h2 else None, "HCM-02")
        route_str = f"{c1} -> {c2}"
        
        dep_str = dep.strftime("%d/%m/%Y, %H:%M") if dep else None
        arr_str = arr.strftime("%d/%m/%Y, %H:%M") if arr else None

        date_prefix = dep.strftime("%Y%m%d") if dep else "2026"
        seq = m.id.split("-")[-1] if "-" in m.id else m.id
        flt_id = f"FLT-{date_prefix}-{seq}"
        st_val = m.status.value.upper() if hasattr(m.status, "value") else str(m.status).upper()

        flights.append(
            AdminFlightItemResponse(
                flight_id=flt_id,
                mission_id=m.id,
                route=route_str,
                departure=dep_str,
                arrival=arr_str,
                duration_minutes=dur_min,
                energy_wh=round(float(m.payload_weight or 1.0) * 91.2, 1) if m.payload_weight else None,
                status=st_val,
            )
        )

    if search:
        s = search.strip().lower()
        flights = [f for f in flights if s in f.flight_id.lower() or s in f.mission_id.lower() or s in f.route.lower()]

    latest_flight = flights[0].departure.split(",")[0] if flights and flights[0].departure else None

    return AdminFlightHistoryResponse(
        total_flights=len(flights),
        flight_hours=round(total_hours, 1),
        latest_flight=latest_flight,
        flights=flights,
    )


@router.get("/flights", response_model=list, summary="Lịch sử di chuyển toàn đội bay")
async def get_admin_all_flights(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    status: Optional[str] = Query(None, description="Filter by mission status"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch sử di chuyển toàn đội bay (Admin view toàn hệ thống).
    
    Return danh sách missions kèm:
    - flight_id, mission_id, route, departure, arrival, duration, energy, status
    - legs chi tiết (MissionLeg nếu có)
    - hub trung chuyển
    - pin từng chặng
    - telemetry & checkpoints ảnh
    """
    hubs_res = await db.execute(select(Hub))
    hub_map = {h.id: h for h in hubs_res.scalars().all()}
    
    query = select(Mission).order_by(Mission.departed_at.desc().nullslast())
    
    # Filter by status if provided
    if status:
        query = query.where(Mission.status == status)
    
    query = query.limit(limit).offset(offset)
    missions = (await db.execute(query)).scalars().all()
    
    flights = []
    for m in missions:
        dep = m.departed_at or m.start_time
        arr = m.arrived_at or m.end_time
        dur_min = None
        if dep and arr:
            delta = arr - dep
            dur_min = max(1, int(delta.total_seconds() / 60))
        
        h1 = hub_map.get(m.origin_hub_id)
        h2 = hub_map.get(m.destination_hub_id)
        c1 = format_ui_code(h1.code if h1 else None, "HCM-01")
        c2 = format_ui_code(h2.code if h2 else None, "HCM-02")
        route_str = f"{c1} -> {c2}"
        
        dep_str = dep.strftime("%d/%m/%Y, %H:%M") if dep else None
        arr_str = arr.strftime("%d/%m/%Y, %H:%M") if arr else None
        
        date_prefix = dep.strftime("%Y%m%d") if dep else "2026"
        seq = m.id.split("-")[-1] if "-" in m.id else m.id
        flt_id = f"FLT-{date_prefix}-{seq}"
        st_val = m.status.value.upper() if hasattr(m.status, "value") else str(m.status).upper()
        
        flight_entry = {
            "flight_id": flt_id,
            "mission_id": m.id,
            "drone_id": m.drone_id,
            "route": route_str,
            "departure": dep_str,
            "arrival": arr_str,
            "duration_minutes": dur_min,
            "energy_wh": round(float(m.payload_weight or 1.0) * 91.2, 1) if m.payload_weight else None,
            "status": st_val,
            "battery_id": m.battery_id,
            "origin_hub_id": m.origin_hub_id,
            "destination_hub_id": m.destination_hub_id,
            "payload_weight_kg": m.payload_weight,
        }
        flights.append(flight_entry)
    
    return flights


@router.get("/flights/{flight_id}", response_model=dict, summary="Chi tiết chuyến bay kèm legs, hub trung chuyển, pin, telemetry")
async def get_admin_flight_detail(
    flight_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Xem chi tiết một chuyến bay theo mã FLT-... hoặc MSN-... kèm:
    - flight_id, mission_id, route, departure, arrival, duration, energy, status
    - legs chi tiết (MissionLeg nếu có)
    - hub trung chuyển
    - pin từng chặng
    - telemetry & checkpoints ảnh
    """
    target_msn_id = flight_id
    if flight_id.startswith("FLT-"):
        # Match theo mission ID tương ứng hoặc lấy mission mới nhất
        seq = flight_id.split("-")[-1]
        msn_res = await db.execute(
            select(Mission).where(Mission.id.ilike(f"%{seq}%")).order_by(Mission.id.desc())
        )
        mission = msn_res.scalars().first()
    else:
        mission = await db.get(Mission, target_msn_id)

    if mission:
        h1 = await db.get(Hub, mission.origin_hub_id) if mission.origin_hub_id else None
        h2 = await db.get(Hub, mission.destination_hub_id) if mission.destination_hub_id else None
        c1 = format_ui_code(h1.code if h1 else None, "HCM-01")
        c2 = format_ui_code(h2.code if h2 else None, "HCM-02")
        dep = mission.departed_at or mission.start_time
        arr = mission.arrived_at or mission.end_time
        
        # Lấy energy từ TelemetryLog nếu có
        tlog_res = await db.execute(
            select(func.max(TelemetryLog.energy_consumed_wh)).where(TelemetryLog.mission_id == mission.id)
        )
        energy_wh = tlog_res.scalar()
        if not energy_wh:
            # Fallback AIPrediction
            ai_res = await db.execute(
                select(AIPrediction.estimated_energy_wh).where(AIPrediction.mission_id == mission.id)
            )
            energy_wh = ai_res.scalar()
        if not energy_wh:
            energy_wh = 182.4

        dur_min = None
        if dep and arr:
            delta = arr - dep
            dur_min = max(1, int(delta.total_seconds() / 60))

        st_val = mission.status.value.upper() if hasattr(mission.status, "value") else str(mission.status).upper()
        date_prefix = dep.strftime("%Y%m%d") if dep else "2026"
        seq = mission.id.split("-")[-1] if "-" in mission.id else mission.id
        
        # Lấy battery info
        battery = None
        if mission.battery_id:
            battery = await db.get(Battery, mission.battery_id)
        
        # Lấy telemetry logs (checkpoints & ảnh)
        telemetry_logs = []
        tlog_query = (
            select(TelemetryLog)
            .where(TelemetryLog.mission_id == mission.id)
            .order_by(TelemetryLog.timestamp.asc())
        )
        tlogs = (await db.execute(tlog_query)).scalars().all()
        for tlog in tlogs[:10]:  # Giới hạn 10 checkpoints
            checkpoint = {
                "timestamp": tlog.timestamp.isoformat() if tlog.timestamp else None,
                "latitude": tlog.latitude,
                "longitude": tlog.longitude,
                "altitude_m": tlog.altitude_m,
                "battery_pct": tlog.battery_pct,
                "energy_consumed_wh": tlog.energy_consumed_wh,
                "image_url": tlog.image_url,
            }
            telemetry_logs.append(checkpoint)
        
        # Lấy MissionLegs
        from app.modules.missions.models import MissionLeg, Incident
        from app.modules.missions.bundle_service import extract_leg_battery_snapshots
        leg_snaps = extract_leg_battery_snapshots(mission)
        legs_res = await db.execute(
            select(MissionLeg).where(MissionLeg.mission_id == mission.id).order_by(MissionLeg.sequence_no)
        )
        legs_data = []
        all_legs_list = legs_res.scalars().all()
        for leg in all_legs_list:
            leg_bat = await db.get(Battery, leg.battery_id) if leg.battery_id else None
            lh1 = await db.get(Hub, leg.from_hub_id) if leg.from_hub_id else None
            lh2 = await db.get(Hub, leg.to_hub_id) if leg.to_hub_id else None
            snap = leg_snaps.get(int(leg.sequence_no)) or {} if leg.sequence_no is not None else {}
            legs_data.append({
                "leg_id": leg.id,
                "sequence_no": leg.sequence_no,
                "from_hub_id": leg.from_hub_id,
                "from_hub_name": lh1.name if lh1 else None,
                "to_hub_id": leg.to_hub_id,
                "to_hub_name": lh2.name if lh2 else None,
                "battery_id": leg.battery_id,
                "battery_code": leg_bat.serial_number if leg_bat else None,
                "start_battery_pct": snap.get("start_charge_pct"),
                "end_battery_pct": snap.get("end_charge_pct"),
                "status": leg.status.value if hasattr(leg.status, "value") else str(leg.status) if leg.status else None,
                "started_at": leg.started_at.isoformat() if leg.started_at else None,
                "completed_at": leg.completed_at.isoformat() if leg.completed_at else None,
            })

        last_leg_snap = (
            leg_snaps.get(int(all_legs_list[-1].sequence_no)) or {}
            if all_legs_list and all_legs_list[-1].sequence_no is not None
            else {}
        )
        frozen_arrival_pct = (
            mission.battery_charge_at_arrival
            if mission.battery_charge_at_arrival is not None
            else last_leg_snap.get("end_charge_pct")
        )
        is_mission_finished = st_val in ("MISSION_COMPLETED", "ARRIVAL_COMPLETED", "COMPLETED", "INCIDENT_RETURN", "CANCELLED")

        # Lấy Incidents
        inc_res = await db.execute(
            select(Incident).where(Incident.mission_id == str(mission.id)).order_by(Incident.id.desc())
        )
        incidents_data = []
        for inc in inc_res.scalars().all():
            incidents_data.append({
                "id": inc.id,
                "severity": inc.severity.value if hasattr(inc.severity, "value") else str(inc.severity) if inc.severity else None,
                "status": inc.status.value if hasattr(inc.status, "value") else str(inc.status) if inc.status else None,
                "description": inc.description,
                "reported_at": inc.reported_at.isoformat() if inc.reported_at else None,
            })

        return {
            "flight_id": flight_id if flight_id.startswith("FLT-") else f"FLT-{date_prefix}-{seq}",
            "mission_id": mission.id,
            "order_id": mission.order_id,
            "drone_id": mission.drone_id,
            "route": f"{c1} -> {c2}",
            "origin_hub_id": mission.origin_hub_id,
            "origin_hub_name": h1.name if h1 else None,
            "destination_hub_id": mission.destination_hub_id,
            "destination_hub_name": h2.name if h2 else None,
            "departure": dep.strftime("%d/%m/%Y, %H:%M") if dep else None,
            "arrival": arr.strftime("%d/%m/%Y, %H:%M") if arr else None,
            "duration_minutes": dur_min,
            "energy_wh": round(float(energy_wh), 1) if energy_wh is not None else None,
            "status": st_val,
            "battery_id": mission.battery_id,
            "battery_model": battery.battery_model if battery else None,
            "battery_charge_pct": (
                frozen_arrival_pct
                if (is_mission_finished and frozen_arrival_pct is not None)
                else (battery.charge_level_pct if battery else None)
            ),
            "payload_weight_kg": mission.payload_weight,
            "legs": legs_data,
            "legs_count": len(legs_data),
            "incidents": incidents_data,
            "incidents_count": len(incidents_data),
            "telemetry_logs": telemetry_logs,
            "checkpoint_count": len(telemetry_logs),
        }

    raise HTTPException(status_code=404, detail="Flight not found")


DRONE_DEFAULT_COSTS = {
    "DJI Matrice 100": 85000000.0,
    "Aurelia X6 Pro": 250000000.0,
    "DJI FlyCart 15 Heavy": 420000000.0,
}


@router.get(
    "/drones/maintenance-due",
    summary="Danh sách drone cần bảo dưỡng định kỳ theo giờ bay",
)
async def get_drones_maintenance_due(
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    **[Admin API] Danh sách drone đang tiến gần hoặc vượt ngưỡng bảo dưỡng định kỳ.**

    - `status = WARNING`: 40h ≤ giờ bay < 50h — sắp đến hạn.
    - `status = OVERDUE`: giờ bay ≥ 50h — đã quá hạn, cần bảo dưỡng ngay.
    - Ngưỡng: 40h warning / 50h overdue (định nghĩa trong preventive_maintenance_scheduler).
    """
    from app.modules.fleet.technician.service import WARNING_THRESHOLD_HOURS, MAINTENANCE_THRESHOLD_HOURS
    from app.modules.system.models import Hub

    result = await db.execute(
        select(Drone).where(
            Drone.total_flight_hours >= WARNING_THRESHOLD_HOURS
        ).order_by(Drone.total_flight_hours.desc())
    )
    drones = result.scalars().all()

    hub_ids = {d.current_hub_id for d in drones if d.current_hub_id}
    hub_map = {}
    if hub_ids:
        hubs = (await db.execute(select(Hub).where(Hub.id.in_(hub_ids)))).scalars().all()
        hub_map = {h.id: h.name for h in hubs}

    items = []
    for d in drones:
        hours = float(d.total_flight_hours or 0.0)
        is_overdue = hours >= MAINTENANCE_THRESHOLD_HOURS
        items.append({
            "drone_id": d.id,
            "drone_name": d.name,
            "drone_model": d.model,
            "serial_number": d.serial_number,
            "hub_id": d.current_hub_id,
            "hub_name": hub_map.get(d.current_hub_id) if d.current_hub_id else None,
            "total_flight_hours": round(hours, 2),
            "maintenance_threshold_hours": MAINTENANCE_THRESHOLD_HOURS,
            "hours_until_due": round(max(0.0, MAINTENANCE_THRESHOLD_HOURS - hours), 2),
            "status": "OVERDUE" if is_overdue else "WARNING",
            "last_maintenance_at": d.last_maintenance_at.isoformat() if d.last_maintenance_at else None,
            "drone_status": d.status.value if hasattr(d.status, "value") else str(d.status),
        })

    return {
        "total": len(items),
        "overdue_count": sum(1 for i in items if i["status"] == "OVERDUE"),
        "warning_count": sum(1 for i in items if i["status"] == "WARNING"),
        "drones": items,
    }


@router.post("/drones", response_model=DroneResponse, status_code=201, summary="Thêm drone mới vào kho")
async def create_drone(
    body: DroneCreate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    from app.shared.id_generator import generate_sequential_id
    from app.shared.fleet_naming import generate_drone_name
    from app.modules.system.service import log_activity

    drone_id = await generate_sequential_id(
        db, Drone, "DRN", model_name=body.model, payload_capacity_kg=body.payload_capacity_kg
    )

    serial_str = (body.serial_number or "").strip()
    if serial_str:
        # Kiểm tra serial_number đã tồn tại chưa nếu Admin có nhập
        existing_sn = await db.execute(select(Drone).where(Drone.serial_number == serial_str))
        if existing_sn.scalar_one_or_none():
            raise HTTPException(status_code=400, detail=f"Serial number '{serial_str}' already exists in the system.")
    else:
        serial_str = f"SN-{drone_id}"

    drone_name = (body.name or "").strip()
    if not drone_name:
        drone_name = await generate_drone_name(
            db=db,
            model=body.model,
            payload_capacity_kg=body.payload_capacity_kg
        )

    cost = body.acquisition_cost
    if cost is None or cost <= 0:
        cost = DRONE_DEFAULT_COSTS.get(body.model, 150000000.0)

    drone = Drone(
        id=drone_id,
        name=drone_name,
        model=body.model,
        serial_number=serial_str,
        payload_capacity_kg=body.payload_capacity_kg,
        max_speed=body.max_speed,
        status=body.status,
        current_hub_id=body.current_hub_id,
    )
    db.add(drone)
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()

    # Ghi nhận chi phí mua sắm Drone
    try:
        hub_info = f"at Hub #{body.current_hub_id}" if body.current_hub_id else "into Admin central warehouse"
        await log_activity(
            db,
            action="DRONE_ACQUISITION",
            user_id=user.id,
            user_email=user.email,
            role=user.role.value,
            resource_type="drones",
            resource_id=drone.id,
            description=f"Registered new drone {drone.name} ({drone.model}) - Serial: {serial_str} {hub_info}. Cost: {cost:,.0f} VND",
            details={
                "serial_number": serial_str,
                "model": body.model,
                "acquisition_cost": cost,
                "current_hub_id": body.current_hub_id
            }
        )
    except Exception:
        pass

    return DroneResponse(
        id=drone.id,
        name=drone.name,
        model=drone.model,
        serial_number=drone.serial_number,
        payload_capacity_kg=drone.payload_capacity_kg,
        max_speed=drone.max_speed,
        status=drone.status,
        current_hub_id=drone.current_hub_id,
        battery_level_pct=drone.battery_level_pct,
        utilization_pct=drone.utilization_pct,
        acquisition_cost=cost,
    )


@router.put("/drones/{drone_id}", response_model=DroneResponse, summary="Cập nhật toàn bộ thông tin drone")
async def update_drone(
    drone_id: str,
    body: DroneUpdate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    drone = await db.get(Drone, drone_id)
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    await ensure_drone_not_observation_only(db, drone.id)

    if body.serial_number is not None:
        new_sn = body.serial_number.strip()
        if new_sn and new_sn != drone.serial_number:
            chk = await db.execute(select(Drone).where(Drone.serial_number == new_sn))
            if chk.scalar_one_or_none():
                raise HTTPException(status_code=400, detail=f"Serial number '{new_sn}' already exists in the system.")
            drone.serial_number = new_sn

    if body.name is not None:
        drone.name = body.name
    if body.model is not None:
        drone.model = body.model
    if body.payload_capacity_kg is not None:
        drone.payload_capacity_kg = body.payload_capacity_kg
    if body.max_speed is not None:
        drone.max_speed = body.max_speed
    if body.status is not None:
        drone.status = body.status
    if body.current_hub_id is not None:
        drone.current_hub_id = body.current_hub_id

    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    return drone


@router.delete("/drones/{drone_id}", status_code=204, summary="Xóa drone khỏi hệ thống")
async def delete_drone(
    drone_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    drone = await db.get(Drone, str(drone_id))
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")
    await ensure_drone_not_observation_only(db, drone.id)
    await db.delete(drone)
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()


# ── Battery Endpoints ─────────────────────────────────────────────────────────

def _battery_to_response(battery: Battery, catalog_map: dict | None = None) -> BatteryResponse:
    """catalog_map: {model_name: BatteryModelCatalog} — pass để tránh query DB nhiều lần."""
    from app.modules.fleet.models import compute_battery_lifecycle
    lifecycle_status, days_until_expiry = compute_battery_lifecycle(battery)

    unit_cost = None
    compatible = None
    if catalog_map and battery.battery_model:
        cat = catalog_map.get(battery.battery_model)
        if cat:
            unit_cost = cat.unit_cost
            compatible = cat.compatible_drone_models

    return BatteryResponse(
        id=battery.id,
        serial_number=battery.serial_number,
        capacity_wh=battery.capacity_wh,
        status=battery.status,
        drone_id=battery.drone_id,
        current_hub_id=battery.current_hub_id,
        charge_level_pct=battery.charge_level_pct,
        battery_model=battery.battery_model,
        unit_cost=unit_cost,
        acquisition_cost=unit_cost,
        quantity=1,
        battery_ids=[battery.id],
        compatible_drone_models=compatible,
        last_charged_at=battery.last_charged_at,
        available_status=compute_battery_available_status(battery),
        lifecycle_status=lifecycle_status.value if hasattr(lifecycle_status, "value") else str(lifecycle_status),
        days_until_expiry=days_until_expiry,
    )


async def _get_catalog_map(db: AsyncSession) -> dict[str, _CachedBatteryModel]:
    """Load toàn bộ BatteryModelCatalog với RAM TTL cache 300s (object detached an toàn qua các request)."""
    global _CATALOG_MAP_CACHE
    now_mono = time.monotonic()
    if _CATALOG_MAP_CACHE is not None and (now_mono - _CATALOG_MAP_CACHE[0]) <= _CATALOG_MAP_TTL_SEC:
        return _CATALOG_MAP_CACHE[1]

    rows = (await db.execute(select(BatteryModelCatalog))).scalars().all()
    cmap = {
        r.name: _CachedBatteryModel(
            name=r.name,
            compatible_drone_models=list(r.compatible_drone_models) if r.compatible_drone_models is not None else None,
            capacity_wh=float(r.capacity_wh),
            unit_cost=float(r.unit_cost) if r.unit_cost is not None else None,
        )
        for r in rows
    }
    _CATALOG_MAP_CACHE = (now_mono, cmap)
    return cmap


@router.get("/batteries", response_model=list[BatteryResponse], summary="Lấy danh sách tất cả pin")
async def list_batteries(
    hub_id: Optional[int] = Query(None, description="Lọc theo Hub"),
    battery_model: Optional[str] = Query(None, description="Lọc theo model (DJI TB30...)"),
    status: Optional[str] = Query(None, description="Active / Replaced"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    cache_key = (
        hub_id,
        (battery_model or "").strip().lower(),
        (status or "").strip().lower(),
    )
    now_mono = time.monotonic()
    cached = _BATTERIES_LIST_CACHE.get(cache_key)
    if cached is not None and (now_mono - cached[0]) <= _FLEET_ADMIN_CACHE_TTL_SEC:
        return [item.model_copy(deep=True) for item in cached[1]]

    q = select(Battery)
    if hub_id:
        q = q.where(Battery.current_hub_id == hub_id)
    if battery_model:
        q = q.where(Battery.battery_model.ilike(f"%{battery_model}%"))
    if status:
        q = q.where(Battery.status == status)
    result = await db.execute(q.order_by(Battery.id))
    catalog_map = await _get_catalog_map(db)
    items = [_battery_to_response(b, catalog_map) for b in result.scalars().all()]

    if len(_BATTERIES_LIST_CACHE) >= 32:
        _BATTERIES_LIST_CACHE.clear()
    _BATTERIES_LIST_CACHE[cache_key] = (now_mono, items)
    return [item.model_copy(deep=True) for item in items]


@router.get("/batteries/{battery_id}", response_model=BatteryResponse, summary="Xem chi tiết một pin")
async def get_battery(
    battery_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    battery = await db.get(Battery, str(battery_id))
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")
    catalog_map = await _get_catalog_map(db)
    return _battery_to_response(battery, catalog_map)


@router.get("/batteries/{battery_id}/history", response_model=list, summary="Lịch sử pin (install/swap/charge)")
async def get_admin_battery_history(
    battery_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy lịch sử tải/dỡ/đổi/kiểm tra của pin (Battery History).
    
    Admin view toàn hệ thống - Return danh sách từ activity_logs.
    Bao gồm: install, remove, swap, inspection actions + proof images.
    
    Response schema theo database spec:
    {
        "id": int,
        "action": str,  # BATTERY_INSTALLED_ON_DRONE | BATTERY_SWAPPED | BATTERY_CHARGED
        "drone_id": optional[str],
        "battery_id": str,
        "charge_level_pct": optional[float],
        "hub_id": optional[int],
        "mission_id": optional[str],
        "proof_image_url": optional[str],
        "note": optional[str],
        "technician_id": optional[str],
        "recorded_at": datetime,
    }
    """
    battery = await db.get(Battery, battery_id)
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")
    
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
        details = log.details_json or {}
        entry = {
            "id": log.id,
            "action": log.action,
            "drone_id": details.get("drone_id"),
            "battery_id": battery_id,
            "charge_level_pct": details.get("charge_level_pct"),
            "hub_id": details.get("hub_id"),
            "mission_id": details.get("mission_id"),
            "proof_image_url": details.get("proof_image_url"),
            "note": details.get("note"),
            "technician_id": details.get("technician_id"),
            "recorded_at": log.created_at.isoformat() if log.created_at else None,
        }
        battery_history.append(entry)
    
    return battery_history


@router.get("/drones/{drone_id}/battery-history", response_model=list, summary="Lịch sử gắn pin của drone")
async def get_admin_drone_battery_history(
    drone_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lịch sử sử dụng pin của drone theo từng Mission và từng Leg.

    Bao gồm:
    - Pin sử dụng tại Hub xuất phát (dispatch đầu tiên)
    - Pin sử dụng trong từng leg (mỗi leg có battery_id riêng)
    - Pin cũ / pin mới khi swap tại Relay Hub
    - Mission ID, Leg ID, Hub ID
    - Mức pin lúc bắt đầu và kết thúc chặng
    - Thời gian ghi nhận
    """
    from app.modules.missions.models import Mission, MissionLeg, MissionLegStatus
    from app.modules.system.models import ActivityLog
    from app.modules.auth.models import User as UserModel

    drone = await db.get(Drone, drone_id)
    if not drone:
        raise HTTPException(status_code=404, detail="Drone not found")

    # ── 1. Lấy tất cả Mission của drone (đã completed hoặc đang flying) ──────
    missions_result = await db.execute(
        select(Mission)
        .where(Mission.drone_id == drone_id)
        .order_by(Mission.departed_at.desc().nullslast(), Mission.id.desc())
        .limit(limit)
        .offset(offset)
    )
    missions = missions_result.scalars().all()

    if not missions:
        return []

    mission_ids = [m.id for m in missions]

    # ── 2. Lấy tất cả legs của các missions này ──────────────────────────────
    legs_result = await db.execute(
        select(MissionLeg)
        .where(MissionLeg.mission_id.in_(mission_ids))
        .order_by(MissionLeg.mission_id, MissionLeg.sequence_no)
    )
    legs_by_mission: dict[str, list] = {}
    for leg in legs_result.scalars().all():
        legs_by_mission.setdefault(leg.mission_id, []).append(leg)

    # ── 3. Lấy swap logs từ activity_logs ────────────────────────────────────
    swap_logs_result = await db.execute(
        select(ActivityLog)
        .where(
            ActivityLog.resource_type == "drone",
            ActivityLog.resource_id == drone_id,
            ActivityLog.action.in_(["BATTERY_SWAPPED", "BATTERY_INSTALLED_ON_DRONE", "BATTERY_INSTALLED"]),
        )
        .order_by(ActivityLog.created_at.asc())
    )
    # Map: mission_id → list of swap logs
    swap_logs_by_mission: dict[str, list] = {}
    for log in swap_logs_result.scalars().all():
        d = log.details_json or {}
        mid = d.get("mission_id")
        if mid:
            swap_logs_by_mission.setdefault(str(mid), []).append(log)

    # ── 4. Lấy battery info để enrich ────────────────────────────────────────
    battery_ids = set()
    for m in missions:
        if m.battery_id:
            battery_ids.add(m.battery_id)
    for legs in legs_by_mission.values():
        for leg in legs:
            if leg.battery_id:
                battery_ids.add(leg.battery_id)
    battery_map: dict[str, Battery] = {}
    if battery_ids:
        bats = await db.execute(select(Battery).where(Battery.id.in_(list(battery_ids))))
        for b in bats.scalars():
            battery_map[b.id] = b

    # ── 5. Lấy hub info ──────────────────────────────────────────────────────
    hub_ids = set()
    for m in missions:
        if m.origin_hub_id: hub_ids.add(m.origin_hub_id)
        if m.destination_hub_id: hub_ids.add(m.destination_hub_id)
    for legs in legs_by_mission.values():
        for leg in legs:
            if leg.from_hub_id: hub_ids.add(leg.from_hub_id)
            if leg.to_hub_id: hub_ids.add(leg.to_hub_id)

    # ── 6. Lấy actual_start_battery_pct từ telemetry_logs ───────────────────
    # Query điểm telemetry đầu tiên của mỗi mission → battery_pct thực tế lúc cất cánh
    # Đây là nguồn dữ liệu cố định duy nhất (không bị ảnh hưởng bởi sạc/dùng lại sau này)
    from app.modules.missions.models import TelemetryLog
    tel_start_map: dict[str, int] = {}  # mission_id → battery_pct lúc bắt đầu
    if mission_ids:
        tel_start_res = await db.execute(
            select(
                TelemetryLog.mission_id,
                TelemetryLog.battery_pct,
            )
            .distinct(TelemetryLog.mission_id)
            .where(
                TelemetryLog.mission_id.in_(mission_ids),
                TelemetryLog.battery_pct.isnot(None),
            )
            .order_by(TelemetryLog.mission_id, TelemetryLog.timestamp.asc())
        )
        for row in tel_start_res.all():
            tel_start_map[row[0]] = int(round(row[1]))
    hub_map: dict[int, str] = {}
    if hub_ids:
        hubs = await db.execute(select(Hub).where(Hub.id.in_(list(hub_ids))))
        for h in hubs.scalars():
            hub_map[h.id] = h.name

    # ── 6. Build response ─────────────────────────────────────────────────────
    from app.modules.missions.bundle_service import extract_leg_battery_snapshots
    history = []

    for mission in missions:
        legs = legs_by_mission.get(str(mission.id), [])
        swaps = swap_logs_by_mission.get(str(mission.id), [])
        leg_snaps = extract_leg_battery_snapshots(mission)

        if legs:
            # Multi-leg mission: ghi nhận từng leg (ưu tiên snapshot lịch sử khóa cứng trong checkpoints_json)
            for leg in legs:
                bat_id = leg.battery_id or mission.battery_id
                bat = battery_map.get(bat_id) if bat_id else None
                snap = leg_snaps.get(int(leg.sequence_no)) or {} if leg.sequence_no is not None else {}

                # Tìm swap log tương ứng với leg này (khớp theo leg_id, installed_battery_id, hoặc hub_id)
                leg_swap = next(
                    (
                        s for s in swaps
                        if (s.details_json or {}).get("leg_id") == leg.id
                        or (bat_id and (s.details_json or {}).get("installed_battery_id") == bat_id)
                        or (leg.sequence_no > 1 and leg.from_hub_id and (s.details_json or {}).get("hub_id") == leg.from_hub_id)
                    ),
                    None,
                )
                d = leg_swap.details_json if leg_swap else {}

                snap_start = snap.get("start_charge_pct")
                snap_end = snap.get("end_charge_pct")
                swap_after = d.get("battery_pct_after")
                leg_st = str(leg.status.value if hasattr(leg.status, "value") else leg.status or "").upper()
                is_leg_done = (leg.completed_at is not None) or (leg_st == "COMPLETED")

                is_swap = leg.sequence_no > 1  # Leg 1 = install, leg > 1 = sau khi swap
                preferred_start_pct = (
                    swap_after
                    if (is_swap and swap_after is not None)
                    else (snap_start if snap_start is not None else swap_after)
                )
                actual_start_pct = (
                    preferred_start_pct
                    if preferred_start_pct is not None
                    else tel_start_map.get(str(mission.id))
                )
                begin_pct = (
                    preferred_start_pct
                    if preferred_start_pct is not None
                    else (
                        actual_start_pct
                        if actual_start_pct is not None
                        else (None if is_leg_done else (bat.charge_level_pct if bat else None))
                    )
                )
                end_pct = (
                    snap_end
                    if snap_end is not None
                    else (mission.battery_charge_at_arrival if leg.sequence_no == len(legs) else None)
                )
                history.append({
                    "action": "swap" if is_swap else "install",
                    "stage": "BATTERY_SWAPPED" if is_swap else "BATTERY_INSTALLED_ON_DRONE",
                    "mission_id": mission.id,
                    "leg_id": leg.id,
                    "leg_sequence_no": leg.sequence_no,
                    "from_hub_id": leg.from_hub_id,
                    "from_hub_name": hub_map.get(leg.from_hub_id) if leg.from_hub_id else None,
                    "to_hub_id": leg.to_hub_id,
                    "to_hub_name": hub_map.get(leg.to_hub_id) if leg.to_hub_id else None,
                    "installed_battery_id": bat_id,
                    "installed_battery_code": bat.serial_number if bat else None,
                    "removed_battery_id": d.get("removed_battery_id"),
                    "battery_pct_begin": begin_pct,
                    "actual_start_battery_pct": actual_start_pct,
                    "battery_pct_end": end_pct,
                    "leg_started_at": leg.started_at.isoformat() if leg.started_at else None,
                    "leg_completed_at": leg.completed_at.isoformat() if leg.completed_at else None,
                    "technician_id": d.get("technician_id") or mission.arrival_confirmed_by,
                    "recorded_at": (leg.started_at or mission.departed_at or mission.start_time),
                })
        else:
            # Single-leg / no-leg mission: dùng mission.battery_id + snapshot chặng 1 nếu có
            bat_id = mission.battery_id
            bat = battery_map.get(bat_id) if bat_id else None
            swap = swaps[0] if swaps else None
            d = swap.details_json if swap else {}
            snap = leg_snaps.get(1) or {}
            snap_start = snap.get("start_charge_pct")
            snap_end = snap.get("end_charge_pct")
            swap_after = d.get("battery_pct_after")
            actual_start_pct = (
                snap_start
                if snap_start is not None
                else (swap_after if swap_after is not None else tel_start_map.get(str(mission.id)))
            )
            begin_pct = (
                snap_start
                if snap_start is not None
                else (
                    swap_after
                    if swap_after is not None
                    else (
                        actual_start_pct
                        if actual_start_pct is not None
                        else (None if mission.arrived_at else (bat.charge_level_pct if bat else None))
                    )
                )
            )
            end_pct = snap_end if snap_end is not None else mission.battery_charge_at_arrival

            history.append({
                "action": "install",
                "stage": "BATTERY_INSTALLED_ON_DRONE",
                "mission_id": mission.id,
                "leg_id": None,
                "leg_sequence_no": 1,
                "from_hub_id": mission.origin_hub_id,
                "from_hub_name": hub_map.get(mission.origin_hub_id) if mission.origin_hub_id else None,
                "to_hub_id": mission.destination_hub_id,
                "to_hub_name": hub_map.get(mission.destination_hub_id) if mission.destination_hub_id else None,
                "installed_battery_id": bat_id,
                "installed_battery_code": bat.serial_number if bat else None,
                "removed_battery_id": None,
                "battery_pct_begin": begin_pct,
                "actual_start_battery_pct": actual_start_pct,
                "battery_pct_end": end_pct,
                "leg_started_at": mission.departed_at.isoformat() if mission.departed_at else None,
                "leg_completed_at": mission.arrived_at.isoformat() if mission.arrived_at else None,
                "technician_id": d.get("technician_id") or mission.arrival_confirmed_by,
                "recorded_at": mission.departed_at or mission.start_time,
            })

    # Sort by recorded_at desc
    history.sort(key=lambda x: str(x.get("recorded_at") or ""), reverse=True)
    # Normalize datetimes
    for item in history:
        if hasattr(item.get("recorded_at"), "isoformat"):
            item["recorded_at"] = item["recorded_at"].isoformat()

    return history


@router.post("/batteries", response_model=BatteryResponse, status_code=201, summary="Thêm pin mới vào kho (hỗ trợ đơn chiếc hoặc theo lô)")
async def create_battery(
    body: BatteryCreate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Thêm pin mới vào kho (hỗ trợ nhập 1 viên hoặc nhập theo lô).
    - quantity = 1: Bắt buộc truyền serial_number nhập tay.
    - quantity > 1: Bắt buộc truyền danh sách serial_numbers nhập tay (độ dài = quantity).
    - Tự động tra cứu dung lượng capacity_wh và đơn giá unit_cost từ BatteryModelCatalog nếu không truyền ghi đè.
    - Ghi nhận chi phí mua sắm vào activity_logs (action='BATTERY_BATCH_IMPORT').
    """
    from app.shared.id_generator import generate_sequential_id
    from app.modules.system.service import log_activity
    from datetime import timezone as _tz

    catalog_map = await _get_catalog_map(db)
    cat = catalog_map.get(body.battery_model) if body.battery_model else None

    capacity = body.capacity_wh
    if capacity is None:
        if cat:
            capacity = cat.capacity_wh
        else:
            raise HTTPException(
                status_code=400,
                detail="Must provide capacity_wh or select a battery_model available in the catalog."
            )

    unit_cost = body.unit_cost_override or (cat.unit_cost if cat else 0.0) or 0.0
    qty = max(1, body.quantity)

    # ── Trường hợp 1: Nhập đơn chiếc (quantity = 1) ──
    if qty == 1:
        battery_id = await generate_sequential_id(
            db, Battery, "BAT", model_name=body.battery_model
        )
        serial_str = (body.serial_number or "").strip()
        if not serial_str and body.serial_numbers and len(body.serial_numbers) == 1:
            serial_str = (body.serial_numbers[0] or "").strip()
        if serial_str:
            existing = await db.execute(
                select(Battery).where(Battery.serial_number == serial_str)
            )
            if existing.scalar_one_or_none():
                raise HTTPException(status_code=400, detail=f"Serial number '{serial_str}' already exists in the system.")
        else:
            serial_str = f"SN-{battery_id}"

        total_cost = body.acquisition_cost if (body.acquisition_cost and body.acquisition_cost > 0) else unit_cost

        battery = Battery(
            id=battery_id,
            serial_number=serial_str,
            battery_model=body.battery_model,
            capacity_wh=capacity,
            status=body.status,
            current_hub_id=body.current_hub_id,
            drone_id=str(body.drone_id) if body.drone_id else None,
            charge_level_pct=body.charge_level_pct,
            create_at=datetime.now(_tz.utc),
            update_at=datetime.now(_tz.utc),
        )
        db.add(battery)
        await db.commit()
        from app.modules.missions.bundle_service import invalidate_route_analysis_cache
        invalidate_route_analysis_cache()
        await db.refresh(battery)

        try:
            hub_info = f"at Hub #{body.current_hub_id}" if body.current_hub_id else "into Admin central warehouse"
            await log_activity(
                db,
                action="BATTERY_BATCH_IMPORT",
                user_id=user.id,
                user_email=user.email,
                role=user.role.value,
                resource_type="batteries",
                resource_id=battery.id,
                description=f"Stocked 1 battery {battery.id} ({body.battery_model or 'N/A'}) - Serial: {serial_str} {hub_info}. Cost: {total_cost:,.0f} VND",
                details={
                    "quantity": 1,
                    "battery_ids": [battery.id],
                    "serial_numbers": [serial_str],
                    "acquisition_cost": total_cost,
                    "current_hub_id": body.current_hub_id
                }
            )
        except Exception:
            pass

        resp = _battery_to_response(battery, catalog_map)
        resp.acquisition_cost = total_cost
        resp.quantity = 1
        resp.battery_ids = [battery.id]
        return resp

    # ── Trường hợp 2: Nhập theo lô (quantity > 1) ──
    else:
        provided_serials = [s.strip() for s in (body.serial_numbers or []) if s and s.strip()]
        if len(provided_serials) > qty:
            raise HTTPException(
                status_code=400,
                detail=f"Provided {len(provided_serials)} serial_numbers for batch of {qty} batteries."
            )

        if len(set(provided_serials)) != len(provided_serials):
            raise HTTPException(
                status_code=400,
                detail="Duplicate serial_numbers found within the same import batch."
            )

        if provided_serials:
            existing_res = await db.execute(
                select(Battery.serial_number).where(Battery.serial_number.in_(provided_serials))
            )
            dup_serials = existing_res.scalars().all()
            if dup_serials:
                raise HTTPException(
                    status_code=400,
                    detail=f"The following serial numbers already exist in the system: {', '.join(dup_serials)}"
                )

        total_cost = body.acquisition_cost if (body.acquisition_cost and body.acquisition_cost > 0) else (unit_cost * qty)
        now_dt = datetime.now(_tz.utc)
        created_batteries = []
        battery_ids = []
        serials = []

        # Sinh mã {ModelCode}-BATXXXX 1 lần rồi tăng tuần tự trong RAM thay vì N câu SELECT MAX
        first_bid = await generate_sequential_id(
            db, Battery, "BAT", model_name=body.battery_model
        )
        m_bat = re.match(r"^(.*BAT-?)(\d+)$", first_bid)
        if m_bat:
            prefix, num_part = m_bat.group(1), m_bat.group(2)
            base_num = int(num_part)
            pad_len = len(num_part)
        else:
            prefix, base_num, pad_len = "GEN-BAT", None, 4

        for idx in range(qty):
            if base_num is not None:
                b_id = f"{prefix}{(base_num + idx):0{pad_len}d}"
            else:
                b_id = await generate_sequential_id(
                    db, Battery, "BAT", model_name=body.battery_model
                )
            sn = provided_serials[idx] if idx < len(provided_serials) else f"SN-{b_id}"
            serials.append(sn)
            b_obj = Battery(
                id=b_id,
                serial_number=sn,
                battery_model=body.battery_model,
                capacity_wh=capacity,
                status=body.status,
                current_hub_id=body.current_hub_id,
                drone_id=str(body.drone_id) if body.drone_id else None,
                charge_level_pct=body.charge_level_pct,
                create_at=now_dt,
                update_at=now_dt,
            )
            db.add(b_obj)
            created_batteries.append(b_obj)
            battery_ids.append(b_id)

        await db.commit()
        from app.modules.missions.bundle_service import invalidate_route_analysis_cache
        invalidate_route_analysis_cache()

        try:
            hub_info = f"at Hub #{body.current_hub_id}" if body.current_hub_id else "into Admin central warehouse"
            await log_activity(
                db,
                action="BATTERY_BATCH_IMPORT",
                user_id=user.id,
                user_email=user.email,
                role=user.role.value,
                resource_type="batteries",
                resource_id=f"BATCH-{battery_ids[0]}",
                description=f"Batch imported {qty} batteries ({body.battery_model or 'N/A'}) {hub_info}. Cost: {total_cost:,.0f} VND",
                details={
                    "quantity": qty,
                    "battery_ids": battery_ids,
                    "serial_numbers": serials,
                    "acquisition_cost": total_cost,
                    "current_hub_id": body.current_hub_id
                }
            )
        except Exception:
            pass

        first_b = created_batteries[0]
        resp = _battery_to_response(first_b, catalog_map)
        resp.acquisition_cost = total_cost
        resp.quantity = qty
        resp.battery_ids = battery_ids
        return resp


@router.put("/batteries/{battery_id}", response_model=BatteryResponse, summary="Cập nhật thông tin pin")
async def update_battery(
    battery_id: str,
    body: BatteryUpdate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    battery = await db.get(Battery, str(battery_id))
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")

    if body.serial_number is not None:
        battery.serial_number = body.serial_number
    if body.battery_model is not None:
        battery.battery_model = body.battery_model
        # Tự cập nhật capacity_wh từ catalog nếu model thay đổi và chưa truyền capacity
        if body.capacity_wh is None:
            cat_rows = (await db.execute(
                select(BatteryModelCatalog).where(BatteryModelCatalog.name == body.battery_model)
            )).scalar_one_or_none()
            if cat_rows:
                battery.capacity_wh = cat_rows.capacity_wh
    if body.capacity_wh is not None:
        battery.capacity_wh = body.capacity_wh
    if body.status is not None:
        battery.status = body.status
    if body.current_hub_id is not None:
        battery.current_hub_id = body.current_hub_id
    if body.drone_id is not None:
        battery.drone_id = str(body.drone_id)
    if body.charge_level_pct is not None:
        battery.charge_level_pct = body.charge_level_pct
    if body.last_charged_at is not None:
        battery.last_charged_at = body.last_charged_at

    from datetime import timezone as _tz
    battery.update_at = datetime.now(_tz.utc)

    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()
    catalog_map = await _get_catalog_map(db)
    return _battery_to_response(battery, catalog_map)


@router.delete("/batteries/{battery_id}", status_code=204, summary="Xóa pin khỏi hệ thống")
async def delete_battery(
    battery_id: str,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    battery = await db.get(Battery, str(battery_id))
    if not battery:
        raise HTTPException(status_code=404, detail="Battery not found")
    await db.delete(battery)
    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()


@router.post("/batteries/supply", response_model=BatterySupplyResponse, summary="Phân bổ pin từ kho Admin về Hub & Gửi thông báo cho Technician")
async def supply_batteries(
    body: BatterySupplyRequest,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Admin phân bổ danh sách pin từ kho tổng về Hub cụ thể:
    1. Kiểm tra Hub tồn tại.
    2. Cập nhật current_hub_id = hub_id cho các pin được chỉ định.
    3. Tự động gửi Notification cho các Technician đang hoạt động tại Hub đó.
    4. Ghi activity_logs với action='BATTERY_SUPPLY'.
    """
    hub = await db.get(Hub, body.hub_id)
    if not hub:
        raise HTTPException(status_code=404, detail=f"Hub #{body.hub_id} not found.")

    clean_ids = [str(bid).strip() for bid in body.battery_ids if str(bid).strip()]
    if not clean_ids:
        raise HTTPException(status_code=400, detail="battery_ids list cannot be empty.")

    res = await db.execute(select(Battery).where(Battery.id.in_(clean_ids)))
    batteries = res.scalars().all()
    found_ids = {b.id for b in batteries}
    missing_ids = set(clean_ids) - found_ids
    if missing_ids:
        raise HTTPException(
            status_code=404,
            detail=f"Battery IDs not found: {', '.join(sorted(missing_ids))}"
        )

    # Kiểm tra pin có đang gắn trên drone không
    in_flight_or_mounted = [b.id for b in batteries if b.drone_id is not None]
    if in_flight_or_mounted:
        raise HTTPException(
            status_code=400,
            detail=f"The following batteries are currently mounted on a drone and cannot be dispatched: {', '.join(in_flight_or_mounted)}"
        )

    now_utc = datetime.now(timezone.utc)
    for b in batteries:
        b.current_hub_id = body.hub_id
        b.update_at = now_utc

    # Tìm kỹ thuật viên đang active tại Hub
    tech_stmt = select(Account).where(
        Account.role_id == "TECHNICIAN",
        Account.is_active == True,
        Account.hub_id == body.hub_id,
    )
    techs = (await db.execute(tech_stmt)).scalars().all()

    # Bắn Notification cho các Technician tại Hub
    for tech in techs:
        db.add(Notification(
            user_id=tech.id,
            title=f"Receive {len(batteries)} new batteries from Admin",
            message=(
                f"Admin has allocated {len(batteries)} new batteries to Hub #{hub.id} ({hub.name}). "
                f"Battery IDs: {', '.join(b.id for b in batteries)}. Please inspect and receive them."
            ),
            notifications_type=NotificationType.MAINTENANCE,
            reference_id=f"BATTERY_SUPPLY_HUB_{hub.id}",
            created_at=now_utc,
        ))

    await db.commit()
    from app.modules.missions.bundle_service import invalidate_route_analysis_cache
    invalidate_route_analysis_cache()

    # Ghi log activity
    try:
        from app.modules.system.service import log_activity
        await log_activity(
            db,
            action="BATTERY_SUPPLY",
            user_id=user.id,
            user_email=user.email,
            role=user.role.value,
            resource_type="batteries",
            resource_id=f"SUPPLY-HUB-{hub.id}",
            description=f"Admin allocated {len(batteries)} batteries to Hub #{hub.id} ({hub.name}). Notified {len(techs)} technician(s).",
            details={
                "hub_id": hub.id,
                "hub_name": hub.name,
                "battery_ids": [b.id for b in batteries],
                "note": body.note,
                "notified_technician_ids": [t.id for t in techs],
            }
        )
    except Exception:
        pass

    return BatterySupplyResponse(
        message=f"Successfully allocated {len(batteries)} batteries to Hub #{hub.id} ({hub.name}).",
        hub_id=hub.id,
        hub_name=hub.name or f"Hub #{hub.id}",
        supplied_count=len(batteries),
        battery_ids=[b.id for b in batteries],
        notified_technician_count=len(techs),
    )


# ── Battery Model Catalog Endpoints ──────────────────────────────────────────

@router.get("/battery-models", response_model=list[BatteryModelCatalogResponse],
            summary="Danh mục model pin (DJI TB30 / TB60 / TB65...)")
async def list_battery_models(
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Trả về toàn bộ catalog model pin kèm giá và danh sách drone tương thích."""
    rows = (await db.execute(
        select(BatteryModelCatalog).order_by(BatteryModelCatalog.name)
    )).scalars().all()
    return rows


@router.post("/battery-models", response_model=BatteryModelCatalogResponse, status_code=201,
             summary="Tạo model pin mới trong catalog")
async def create_battery_model(
    body: BatteryModelCatalogCreate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    existing = (await db.execute(
        select(BatteryModelCatalog).where(BatteryModelCatalog.name == body.name)
    )).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail=f"Model '{body.name}' already exists.")

    from datetime import timezone as _tz
    cat = BatteryModelCatalog(
        name=body.name,
        compatible_drone_models=body.compatible_drone_models,
        capacity_wh=body.capacity_wh,
        unit_cost=body.unit_cost,
        description=body.description,
        is_active=True,
        created_at=datetime.now(_tz.utc),
    )
    db.add(cat)
    await db.commit()
    await db.refresh(cat)
    from app.modules.missions.bundle_service import invalidate_planning_metadata_caches
    invalidate_planning_metadata_caches()
    return cat


@router.patch("/battery-models/{model_id}", response_model=BatteryModelCatalogResponse,
              summary="Cập nhật model pin (giá, drone tương thích...)")
async def update_battery_model(
    model_id: int,
    body: BatteryModelCatalogUpdate,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    cat = await db.get(BatteryModelCatalog, model_id)
    if not cat:
        raise HTTPException(status_code=404, detail="Catalog entry not found.")

    if body.name is not None:
        cat.name = body.name
    if body.compatible_drone_models is not None:
        cat.compatible_drone_models = body.compatible_drone_models
    if body.capacity_wh is not None:
        cat.capacity_wh = body.capacity_wh
    if body.unit_cost is not None:
        cat.unit_cost = body.unit_cost
    if body.description is not None:
        cat.description = body.description
    if body.is_active is not None:
        cat.is_active = body.is_active

    await db.commit()
    await db.refresh(cat)
    from app.modules.missions.bundle_service import invalidate_planning_metadata_caches
    invalidate_planning_metadata_caches()
    return cat


# ── Drone Daily Stats ─────────────────────────────────────────────────────────

@router.get(
    "/drones/daily-stats",
    summary="Thống kê hoạt động drone theo ngày",
)
async def get_drone_daily_stats(
    drone_id: Optional[str] = Query(None, description="Filter theo drone_id cụ thể"),
    days: int = Query(30, ge=1, le=365, description="Số ngày gần nhất"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    **[Admin] Lịch sử hoạt động drone theo ngày.**

    Trả về dữ liệu `{stat_date, drone_id, drone_name, mission_count, completed_count,
    incident_count, total_distance_km, total_flight_min, total_energy_wh}`.

    Dùng để vẽ trend chart utilization per drone.
    """
    from datetime import timedelta
    from app.modules.fleet.models import DroneDailyStat

    cutoff = datetime.now() - timedelta(days=days)

    q = select(DroneDailyStat).where(DroneDailyStat.stat_date >= cutoff)
    if drone_id:
        q = q.where(DroneDailyStat.drone_id == drone_id)
    q = q.order_by(DroneDailyStat.stat_date.desc(), DroneDailyStat.drone_id)

    stats = (await db.execute(q)).scalars().all()

    # Drone names
    drone_ids = {s.drone_id for s in stats}
    drone_name_map: dict[str, str] = {}
    if drone_ids:
        drones = (await db.execute(select(Drone).where(Drone.id.in_(drone_ids)))).scalars().all()
        drone_name_map = {d.id: d.name for d in drones}

    return {
        "days": days,
        "total_records": len(stats),
        "data": [
            {
                "stat_date": s.stat_date.strftime("%Y-%m-%d") if s.stat_date else None,
                "drone_id": s.drone_id,
                "drone_name": drone_name_map.get(s.drone_id, s.drone_id),
                "mission_count": s.mission_count,
                "completed_count": s.completed_count,
                "incident_count": s.incident_count,
                "total_distance_km": s.total_distance_km,
                "total_flight_min": s.total_flight_min,
                "total_energy_wh": s.total_energy_wh,
            }
            for s in stats
        ],
    }


# ── Global Battery History (Toàn hệ thống) ───────────────────────────────────

@router.get("/battery-history", response_model=list, summary="Lịch sử sử dụng pin toàn hệ thống theo Mission và Leg")
async def get_global_battery_history(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    drone_id: Optional[str] = Query(None, description="Lọc theo drone"),
    battery_id: Optional[str] = Query(None, description="Lọc theo battery"),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lịch sử sử dụng pin toàn hệ thống, gom theo Mission và từng Leg.
    Bao gồm: install tại Hub xuất phát, swap tại Relay Hub.
    Trả về: Mission ID, Leg ID, Route (from→to), Battery ID, Mức pin đầu/cuối, Technician, Thời gian.
    """
    from app.modules.missions.models import Mission, MissionLeg, MissionLegStatus, Order
    from app.modules.auth.models import User as UserModel
    from app.modules.system.models import ActivityLog

    # Lấy missions có battery
    query = select(Mission).where(Mission.battery_id.isnot(None))
    if drone_id:
        query = query.where(Mission.drone_id == drone_id)
    if battery_id:
        query = query.where(Mission.battery_id == battery_id)
    query = query.order_by(Mission.departed_at.desc().nullslast(), Mission.id.desc()).limit(limit).offset(offset)
    missions = (await db.execute(query)).scalars().all()
    if not missions:
        return []

    mission_ids = [m.id for m in missions]

    # Legs
    legs_result = await db.execute(
        select(MissionLeg).where(MissionLeg.mission_id.in_(mission_ids)).order_by(MissionLeg.mission_id, MissionLeg.sequence_no)
    )
    legs_by_mission: dict[str, list] = {}
    for leg in legs_result.scalars().all():
        legs_by_mission.setdefault(leg.mission_id, []).append(leg)

    # Swap activity logs
    swap_logs_result = await db.execute(
        select(ActivityLog).where(
            ActivityLog.resource_type == "drone",
            ActivityLog.action.in_(["BATTERY_SWAPPED", "BATTERY_INSTALLED_ON_DRONE", "BATTERY_INSTALLED"]),
        ).order_by(ActivityLog.created_at.asc())
    )
    swap_map: dict[str, list] = {}
    for log in swap_logs_result.scalars().all():
        mid = (log.details_json or {}).get("mission_id")
        if mid:
            swap_map.setdefault(str(mid), []).append(log)

    # Enrich battery, hub, technician
    bat_ids = set()
    hub_ids_set = set()
    tech_ids_set = set()
    for m in missions:
        if m.battery_id: bat_ids.add(m.battery_id)
        if m.origin_hub_id: hub_ids_set.add(m.origin_hub_id)
        if m.destination_hub_id: hub_ids_set.add(m.destination_hub_id)
        if m.arrival_confirmed_by: tech_ids_set.add(str(m.arrival_confirmed_by))
    for legs in legs_by_mission.values():
        for leg in legs:
            if leg.battery_id: bat_ids.add(leg.battery_id)
            if leg.from_hub_id: hub_ids_set.add(leg.from_hub_id)
            if leg.to_hub_id: hub_ids_set.add(leg.to_hub_id)

    bat_map = {b.id: b for b in (await db.execute(select(Battery).where(Battery.id.in_(list(bat_ids))))).scalars()}
    from app.modules.system.models import Hub as HubModel
    hub_map = {h.id: h.name for h in (await db.execute(select(HubModel).where(HubModel.id.in_(list(hub_ids_set))))).scalars()}

    for logs in swap_map.values():
        for log in logs:
            if log.user_id: tech_ids_set.add(str(log.user_id))
    tech_map = {}
    if tech_ids_set:
        for t in (await db.execute(select(UserModel).where(UserModel.id.in_(list(tech_ids_set))))).scalars():
            tech_map[str(t.id)] = t.full_name

    # ── Lấy actual_start_battery_pct từ telemetry_logs ───────────────────────
    from app.modules.missions.models import TelemetryLog
    tel_start_map: dict[str, int] = {}
    if mission_ids:
        tel_start_res = await db.execute(
            select(TelemetryLog.mission_id, TelemetryLog.battery_pct)
            .distinct(TelemetryLog.mission_id)
            .where(
                TelemetryLog.mission_id.in_(mission_ids),
                TelemetryLog.battery_pct.isnot(None),
            )
            .order_by(TelemetryLog.mission_id, TelemetryLog.timestamp.asc())
        )
        for row in tel_start_res.all():
            tel_start_map[row[0]] = int(round(row[1]))

    from app.modules.missions.bundle_service import extract_leg_battery_snapshots
    history = []
    for mission in missions:
        legs = legs_by_mission.get(str(mission.id), [])
        swaps = swap_map.get(str(mission.id), [])
        leg_snaps = extract_leg_battery_snapshots(mission)

        def build_entry(bat_id, from_hub_id, to_hub_id, leg_id, seq_no, started_at, completed_at, is_swap, swap_log):
            d = swap_log.details_json if swap_log else {}
            tech_id = (swap_log.user_id if swap_log else None) or mission.arrival_confirmed_by
            bat = bat_map.get(bat_id) if bat_id else None
            snap = leg_snaps.get(int(seq_no)) or {} if seq_no is not None else {}
            snap_start = snap.get("start_charge_pct")
            snap_end = snap.get("end_charge_pct")
            swap_after = d.get("battery_pct_after")
            is_done = completed_at is not None

            # Ưu tiên % pin lúc swap thật (cho chặng relay) -> snapshot cố định theo từng chặng -> telemetry đầu mission
            preferred_start_pct = (
                swap_after
                if (is_swap and swap_after is not None)
                else (snap_start if snap_start is not None else swap_after)
            )
            actual_start_pct = (
                preferred_start_pct
                if preferred_start_pct is not None
                else tel_start_map.get(str(mission.id))
            )
            begin_pct = (
                preferred_start_pct
                if preferred_start_pct is not None
                else (
                    actual_start_pct
                    if actual_start_pct is not None
                    else (None if is_done else (bat.charge_level_pct if bat else None))
                )
            )
            end_pct = (
                snap_end
                if snap_end is not None
                else (mission.battery_charge_at_arrival if (not legs or seq_no == len(legs)) else None)
            )
            return {
                "action": "swap" if is_swap else "install",
                "stage": "BATTERY_SWAPPED" if is_swap else "BATTERY_INSTALLED_ON_DRONE",
                "mission_id": mission.id,
                "order_id": mission.order_id,
                "leg_id": leg_id,
                "leg_sequence_no": seq_no,
                "drone_id": mission.drone_id,
                "from_hub_id": from_hub_id,
                "from_hub_name": hub_map.get(from_hub_id) if from_hub_id else None,
                "to_hub_id": to_hub_id,
                "to_hub_name": hub_map.get(to_hub_id) if to_hub_id else None,
                "installed_battery_id": bat_id,
                "installed_battery_code": bat.serial_number if bat else None,
                "battery_model": bat.battery_model if bat else None,
                "removed_battery_id": d.get("removed_battery_id"),
                "battery_pct_begin": begin_pct,
                "actual_start_battery_pct": actual_start_pct,  # % pin thực tế lúc cất cánh từng chặng (cố định lịch sử)
                "battery_pct_end": end_pct,  # % pin thực tế lúc đáp từng chặng (cố định lịch sử)
                "leg_started_at": started_at.isoformat() if started_at else None,
                "leg_completed_at": completed_at.isoformat() if completed_at else None,
                "technician_id": str(tech_id) if tech_id else None,
                "technician_name": tech_map.get(str(tech_id)) if tech_id else None,
                "recorded_at": (started_at or mission.departed_at or mission.start_time),
            }

        if legs:
            for leg in legs:
                is_swap = leg.sequence_no > 1
                leg_bat_id = leg.battery_id or mission.battery_id
                swap_log = next(
                    (
                        s for s in swaps
                        if (s.details_json or {}).get("leg_id") == leg.id
                        or (leg_bat_id and (s.details_json or {}).get("installed_battery_id") == leg_bat_id)
                        or (is_swap and leg.from_hub_id and (s.details_json or {}).get("hub_id") == leg.from_hub_id)
                    ),
                    None,
                )
                history.append(build_entry(
                    leg_bat_id,
                    leg.from_hub_id, leg.to_hub_id,
                    leg.id, leg.sequence_no,
                    leg.started_at, leg.completed_at,
                    is_swap, swap_log,
                ))
        else:
            swap_log = swaps[0] if swaps else None
            history.append(build_entry(
                mission.battery_id,
                mission.origin_hub_id, mission.destination_hub_id,
                None, 1,
                mission.departed_at, mission.arrived_at,
                False, swap_log,
            ))

    history.sort(key=lambda x: str(x.get("recorded_at") or ""), reverse=True)
    for item in history:
        if hasattr(item.get("recorded_at"), "isoformat"):
            item["recorded_at"] = item["recorded_at"].isoformat()
    return history


# ── Global Work Orders ────────────────────────────────────────────────────────

@router.get("/work-orders", response_model=list, summary="Danh sách Work Order toàn hệ thống")
async def get_global_work_orders(
    status: Optional[str] = Query(None, description="Lọc: Pending | In Progress | Completed"),
    drone_id: Optional[str] = Query(None, description="Lọc theo drone"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """Danh sách tất cả Work Order toàn hệ thống. Tránh FE phải gọi API theo từng Drone."""
    from app.modules.auth.models import User as UserModel
    from sqlalchemy import cast, String

    query = select(
        WorkOrder,
        Drone.name.label("drone_code"),
        Drone.model.label("drone_model"),
        UserModel.full_name.label("technician_name"),
    ).outerjoin(Drone, WorkOrder.drone_id == Drone.id).outerjoin(
        UserModel, cast(WorkOrder.technician_id, String) == UserModel.id
    )
    if status:
        query = query.where(cast(WorkOrder.status, String).ilike(f"%{status}%"))
    if drone_id:
        query = query.where(WorkOrder.drone_id == drone_id)
    query = query.order_by(WorkOrder.id.desc()).limit(limit).offset(offset)
    rows = (await db.execute(query)).all()

    result = []
    for wo, drone_code, drone_model, tech_name in rows:
        d = wo.__dict__.copy()
        d.pop("_sa_instance_state", None)
        d["drone_code"] = drone_code
        d["drone_model"] = drone_model
        d["technician_name"] = tech_name
        d["status"] = wo.status.value if hasattr(wo.status, "value") else str(wo.status)
        result.append(d)
    return result


# ── Global Maintenance Alerts ─────────────────────────────────────────────────

@router.get("/maintenance-alerts", response_model=list, summary="Danh sách cảnh báo bảo trì toàn hệ thống")
async def get_global_maintenance_alerts(
    status: Optional[str] = Query(None, description="Lọc: Pending | Acknowledged | Resolved"),
    drone_id: Optional[str] = Query(None, description="Lọc theo drone"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Danh sách cảnh báo bảo trì toàn hệ thống.
    Liên kết Work Order, Drone, Mission, Hub.
    """
    from app.modules.auth.models import User as UserModel
    from app.modules.system.models import Hub as HubModel

    query = select(
        MaintenanceAlert,
        Drone.name.label("drone_code"),
        Drone.model.label("drone_model"),
        Drone.current_hub_id.label("hub_id"),
        HubModel.name.label("hub_name"),
        WorkOrder.status.label("work_order_status"),
        WorkOrder.action_taken.label("work_order_action"),
    ).outerjoin(Drone, MaintenanceAlert.drone_id == Drone.id
    ).outerjoin(HubModel, Drone.current_hub_id == HubModel.id
    ).outerjoin(WorkOrder, MaintenanceAlert.work_order_id == WorkOrder.id)

    if status:
        query = query.where(MaintenanceAlert.status.ilike(f"%{status}%"))
    if drone_id:
        query = query.where(MaintenanceAlert.drone_id == drone_id)
    query = query.order_by(MaintenanceAlert.id.desc()).limit(limit).offset(offset)
    rows = (await db.execute(query)).all()

    result = []
    for alert, drone_code, drone_model, hub_id, hub_name, wo_status, wo_action in rows:
        result.append({
            "id": alert.id,
            "drone_id": alert.drone_id,
            "drone_code": drone_code,
            "drone_model": drone_model,
            "hub_id": hub_id,
            "hub_name": hub_name,
            "source": alert.source,
            "title": alert.title,
            "description": alert.description,
            "status": alert.status,
            "work_order_id": alert.work_order_id,
            "work_order_status": wo_status.value if hasattr(wo_status, "value") else wo_status,
            "work_order_action": wo_action,
            "mission_id": alert.mission_id,
            "incident_id": alert.incident_id,
            "created_at": alert.created_at.isoformat() if alert.created_at else None,
            "handled_at": alert.handled_at.isoformat() if alert.handled_at else None,
            "handled_by": alert.handled_by,
        })
    return result
