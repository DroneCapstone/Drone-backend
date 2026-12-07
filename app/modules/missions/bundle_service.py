import copy
import time
from dataclasses import dataclass
from typing import Optional, List, Dict, Any, Union
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_
from fastapi import HTTPException

from app.modules.ai_predictions.service import predict_flight_energy
from app.modules.missions.models import Order, OrderStatus, PaymentStatus, Mission, MissionStatus
from app.modules.fleet.models import Drone, DroneStatus, Battery
from app.modules.missions.technician.router import DRONE_BATTERY_COMPATIBILITY
from app.modules.system.models import Hub

# [PERF NOTE] Các in-memory cache (Energy/Compat/Hubs) dùng chung cho 1 worker uvicorn nhằm triệt tiêu
# hàng trăm lần gọi model ML hoặc N+1 query tới Supabase. Không xóa cache hay quay lại query lặp trong vòng lặp.
_FLIGHT_ENERGY_CACHE: dict[tuple, dict] = {}
_FLIGHT_ENERGY_CACHE_MAX = 4096

_COMPAT_MODELS_CACHE: Optional[tuple[float, dict[str, list[str]]]] = None
_COMPAT_MODELS_TTL_SEC = 300.0

_HUBS_CACHE: Optional[tuple[float, list["_CachedHub"]]] = None
_HUBS_CACHE_TTL_SEC = 300.0


@dataclass(frozen=True)
class _CachedHub:
    id: int
    code: Optional[str]
    name: str
    address: Optional[str]
    latitude: Optional[float]
    longitude: Optional[float]
    status: Optional[str]


_ROUTE_INVALIDATION_CALLBACKS: list = []


def register_route_cache_invalidator(fn) -> None:
    if fn not in _ROUTE_INVALIDATION_CALLBACKS:
        _ROUTE_INVALIDATION_CALLBACKS.append(fn)


def invalidate_route_analysis_cache() -> None:
    for fn in _ROUTE_INVALIDATION_CALLBACKS:
        try:
            fn()
        except Exception:
            pass


def invalidate_planning_metadata_caches() -> None:
    global _COMPAT_MODELS_CACHE, _HUBS_CACHE
    _COMPAT_MODELS_CACHE = None
    _HUBS_CACHE = None
    invalidate_route_analysis_cache()


async def get_all_hubs_cached(db: AsyncSession) -> list[_CachedHub]:
    """Fetch all Hubs with a 300s TTL cache (invalidated on admin Hub changes) to avoid repeated remote DB roundtrips."""
    global _HUBS_CACHE
    now_mono = time.monotonic()
    if _HUBS_CACHE is not None and (now_mono - _HUBS_CACHE[0]) <= _HUBS_CACHE_TTL_SEC:
        return _HUBS_CACHE[1]

    res = await db.execute(select(Hub).order_by(Hub.id))
    hubs = [
        _CachedHub(
            id=h.id,
            code=h.code,
            name=h.name,
            address=h.address,
            latitude=h.latitude,
            longitude=h.longitude,
            status=h.status,
        )
        for h in res.scalars().all()
    ]
    _HUBS_CACHE = (now_mono, hubs)
    return hubs


def _weather_cache_key(weather_override: Optional[dict]) -> Optional[tuple]:
    if not weather_override or not isinstance(weather_override, dict):
        return None
    fields = (
        "temperature_c", "temperature", "dew_point_c", "dew_point",
        "humidity_pct", "humidity",
        "wind_speed_ms", "avg_wind_speed", "wind_speed", "wind_gust_ms", "wind_gust",
        "wind_dir_deg", "wind_direction", "pressure_hpa", "pressure",
        "cloud_cover_pct", "cloud_cover", "precipitation_mm", "precipitation",
    )
    return tuple((k, weather_override.get(k)) for k in fields if weather_override.get(k) is not None)


def predict_flight_energy_cached(
    distance_km: float,
    payload_weight: float,
    speed: float = 10.0,
    altitude: float = 50.0,
    weather_override: Optional[dict] = None,
    bearing_deg: Optional[float] = None,
    compute_shap: bool = True,
) -> dict:
    """Memoized wrapper around `predict_flight_energy` returning an isolated copy."""
    key = (
        round(float(distance_km or 0.0), 4),
        round(float(payload_weight or 0.0), 3),
        round(float(speed or 10.0), 2),
        round(float(altitude or 50.0), 1),
        _weather_cache_key(weather_override),
        round(float(bearing_deg) % 360.0, 1) if bearing_deg is not None else None,
        bool(compute_shap),
    )
    cached = _FLIGHT_ENERGY_CACHE.get(key)
    if cached is not None:
        return copy.deepcopy(cached)

    result = predict_flight_energy(
        distance_km=distance_km,
        payload_weight=payload_weight,
        speed=speed,
        altitude=altitude,
        weather_override=weather_override,
        bearing_deg=bearing_deg,
        compute_shap=compute_shap,
    )
    if len(_FLIGHT_ENERGY_CACHE) >= _FLIGHT_ENERGY_CACHE_MAX:
        _FLIGHT_ENERGY_CACHE.clear()
    _FLIGHT_ENERGY_CACHE[key] = copy.deepcopy(result)
    return result


async def get_compatible_battery_models_map(db: AsyncSession) -> dict[str, list[str]]:
    """Batch-fetch compatible battery models grouped by drone model with short TTL cache."""
    global _COMPAT_MODELS_CACHE
    now_mono = time.monotonic()
    if _COMPAT_MODELS_CACHE is not None and (now_mono - _COMPAT_MODELS_CACHE[0]) <= _COMPAT_MODELS_TTL_SEC:
        return _COMPAT_MODELS_CACHE[1]

    stmt = (
        select(Drone.model, Battery.battery_model)
        .join(Drone, Battery.drone_id == Drone.id)
        .where(
            Drone.model.is_not(None),
            Battery.battery_model.is_not(None),
        )
        .distinct()
    )
    res = await db.execute(stmt)
    compat_map: dict[str, list[str]] = {}
    for drone_model, bat_model in res.all():
        if drone_model and bat_model:
            compat_map.setdefault(drone_model, []).append(bat_model)
    for drone_model, defaults in DRONE_BATTERY_COMPATIBILITY.items():
        if not compat_map.get(drone_model):
            compat_map[drone_model] = list(defaults)
    _COMPAT_MODELS_CACHE = (now_mono, compat_map)
    return compat_map


def resolve_compatible_models_from_map(
    compat_map: dict[str, list[str]],
    drone_model: Optional[str],
) -> list[str]:
    """Lookup compatible battery models for a drone model using a preloaded map."""
    if not drone_model:
        return []
    models = compat_map.get(drone_model)
    if models:
        return models
    return list(DRONE_BATTERY_COMPATIBILITY.get(drone_model, [drone_model]))

ACTIVE_MISSION_STATUSES = [
    MissionStatus.SCHEDULED,
    MissionStatus.FLYING,
]

def build_bundled_orders_checkpoint_entry(
    primary_order_id: str,
    all_order_ids: list[str],
    relay_pickup_map: Optional[dict[str, dict[str, Any]]] = None,
) -> Optional[dict[str, Any]]:
    """
    Tạo entry metadata lưu danh sách đơn gộp (kèm thông tin Relay Hub bốc hàng từng đơn)
    vào `missions.checkpoints_json` (không cần đổi schema DB).
    Chỉ tạo entry khi chuyến bay có từ 2 đơn trở lên.
    """
    clean_ids = list(dict.fromkeys([str(oid).strip() for oid in (all_order_ids or []) if str(oid).strip()]))
    if len(clean_ids) <= 1:
        return None
    primary = str(primary_order_id).strip()
    if primary and primary not in clean_ids:
        clean_ids.insert(0, primary)
    return {
        "type": "bundled_orders",
        "is_bundled": True,
        "bundle_mode": "RELAY_HUB_ONLY",
        "primary_order_id": primary or clean_ids[0],
        "bundled_order_ids": clean_ids,
        "secondary_order_ids": [oid for oid in clean_ids if oid != (primary or clean_ids[0])],
        "relay_pickup_map": relay_pickup_map or {},
        "order_count": len(clean_ids),
    }


def extract_mission_bundle_info(mission: Any) -> dict[str, Any]:
    """
    Trích xuất thông tin gộp đơn chính thức từ `mission.checkpoints_json`.
    Luôn trả về dict chuẩn {is_bundled, bundled_order_ids, secondary_order_ids, relay_pickup_map, order_count}.
    """
    primary_id = str(getattr(mission, "order_id", None) or "").strip()
    checkpoints = getattr(mission, "checkpoints_json", None)
    if isinstance(checkpoints, list):
        for entry in checkpoints:
            if isinstance(entry, dict) and entry.get("type") == "bundled_orders":
                raw_ids = entry.get("bundled_order_ids") or []
                clean_ids = list(dict.fromkeys([str(x).strip() for x in raw_ids if str(x).strip()]))
                if primary_id and primary_id not in clean_ids:
                    clean_ids.insert(0, primary_id)
                sec_ids = [oid for oid in clean_ids if oid != primary_id]
                return {
                    "is_bundled": len(clean_ids) > 1,
                    "bundle_mode": entry.get("bundle_mode") or "RELAY_HUB_ONLY",
                    "bundled_order_ids": clean_ids,
                    "secondary_order_ids": sec_ids,
                    "relay_pickup_map": entry.get("relay_pickup_map") or {},
                    "order_count": len(clean_ids),
                }

    default_ids = [primary_id] if primary_id else []
    return {
        "is_bundled": False,
        "bundle_mode": None,
        "bundled_order_ids": default_ids,
        "secondary_order_ids": [],
        "relay_pickup_map": {},
        "order_count": len(default_ids),
    }


async def get_active_mission_order_ids(db: AsyncSession) -> set[str]:
    """Lấy danh sách toàn bộ order_id (cả đơn chính lẫn đơn gộp phụ) của các Mission đang hoạt động."""
    res = await db.execute(
        select(Mission.order_id, Mission.checkpoints_json).where(
            Mission.status.in_(ACTIVE_MISSION_STATUSES),
            Mission.order_id.isnot(None),
        )
    )
    active_ids: set[str] = set()
    for oid, checkpoints in res.all():
        if oid:
            active_ids.add(str(oid))
        if isinstance(checkpoints, list):
            for entry in checkpoints:
                if isinstance(entry, dict) and entry.get("type") == "bundled_orders":
                    for bid in (entry.get("bundled_order_ids") or []):
                        if bid:
                            active_ids.add(str(bid))
    return active_ids


def resolve_effective_origin_from_missions(
    order: Optional[Order],
    order_missions: list[Mission],
) -> tuple[Optional[int], bool]:
    """
    [PERF NOTE] Tính Hub xuất phát thực tế trực tiếp từ danh sách Mission đã preload của Order (0 SQL),
    tránh query lại bảng `missions` thêm 1-2 lần như `resolve_effective_origin_hub_id`.
    """
    if not order:
        return None, False

    if order.status == OrderStatus.AT_HUB or order.replan_required_at is not None:
        sorted_ms = sorted(order_missions, key=lambda m: m.id, reverse=True)
        last_inc_mission = next(
            (m for m in sorted_ms if m.status in (MissionStatus.INCIDENT_RETURN, MissionStatus.FAILED)),
            None,
        )
        if (
            last_inc_mission
            and last_inc_mission.destination_hub_id
            and (order.replan_required_at is not None or last_inc_mission.arrival_confirmed_at is not None)
        ):
            newer_completed = any(
                m.id > last_inc_mission.id
                and m.status in ([MissionStatus.ARRIVAL_COMPLETED, MissionStatus.MISSION_COMPLETED] + ACTIVE_MISSION_STATUSES)
                for m in sorted_ms
            )
            if not newer_completed:
                if last_inc_mission.destination_hub_id == order.destination_hub_id:
                    return order.origin_hub_id, False
                is_diverted = (last_inc_mission.destination_hub_id != order.origin_hub_id)
                return last_inc_mission.destination_hub_id, is_diverted

    return order.origin_hub_id, False


async def resolve_effective_origin_hub_id(
    db: AsyncSession,
    order: Optional[Order],
) -> tuple[Optional[int], bool]:
    """
    Xác định Hub xuất phát thực tế cho nhiệm vụ bay mà KHÔNG làm thay đổi `order.origin_hub_id` gốc của Customer.
    Nếu đơn hàng đang cần Replan (`replan_required_at != None` hoặc Mission gần nhất kết thúc bằng `INCIDENT_RETURN`/`FAILED`),
    tự động lấy `last_incident_mission.destination_hub_id` (Hub drone vừa đáp khẩn cấp) làm điểm xuất phát cho chuyến bay mới.
    """
    if not order:
        return None, False

    if order.status == OrderStatus.AT_HUB or order.replan_required_at is not None:
        last_inc_res = await db.execute(
            select(Mission)
            .where(
                Mission.order_id == order.id,
                Mission.status.in_([MissionStatus.INCIDENT_RETURN, MissionStatus.FAILED]),
            )
            .order_by(Mission.id.desc())
            .limit(1)
        )
        last_inc_mission = last_inc_res.scalars().first()
        if (
            last_inc_mission
            and last_inc_mission.destination_hub_id
            and (order.replan_required_at is not None or last_inc_mission.arrival_confirmed_at is not None)
        ):
            newer_completed_res = await db.execute(
                select(Mission.id)
                .where(
                    Mission.order_id == order.id,
                    Mission.id > last_inc_mission.id,
                    Mission.status.in_(
                        [
                            MissionStatus.ARRIVAL_COMPLETED,
                            MissionStatus.MISSION_COMPLETED,
                        ] + ACTIVE_MISSION_STATUSES
                    ),
                )
                .limit(1)
            )
            if not newer_completed_res.scalars().first():
                # Bảo vệ: Nếu destination_hub_id của mission sự cố trùng với order.destination_hub_id
                # (ví dụ dữ liệu RTH cũ chưa cập nhật destination_hub_id về hub quay đầu),
                # KHÔNG bao giờ lấy Hub đích làm Hub xuất phát cho chuyến bay mới.
                if last_inc_mission.destination_hub_id == order.destination_hub_id:
                    return order.origin_hub_id, False
                is_diverted = (last_inc_mission.destination_hub_id != order.origin_hub_id)
                return last_inc_mission.destination_hub_id, is_diverted

    return order.origin_hub_id, False

async def get_available_orders_query(
    db: AsyncSession,
    origin_hub_id: Optional[int],
    destination_hub_id: int,
    exclude_order_ids: Optional[set[str]] = None,
    require_paid: bool = False,
    origin_hub_ids: Optional[list[int]] = None,
) -> list[Order]:
    """
    Truy vấn các đơn hàng sẵn sàng gộp:
    - Nếu truyền `origin_hub_ids` (Relay-Hub-Only mode): lọc các đơn nằm tại các Relay Hub đó
      và có cùng `destination_hub_id` với đơn chính.
    - Ngược lại dùng `origin_hub_id` đơn lẻ.
    - Trạng thái: AT_HUB, chưa gắn với Mission đang hoạt động nào.
    """
    active_order_ids = await get_active_mission_order_ids(db)
    if exclude_order_ids:
        active_order_ids.update(exclude_order_ids)

    conditions = [
        Order.destination_hub_id == destination_hub_id,
        Order.status == OrderStatus.AT_HUB,
    ]
    if origin_hub_ids is not None:
        clean_origs = [int(h) for h in origin_hub_ids if h is not None]
        if not clean_origs:
            return []
        conditions.append(Order.origin_hub_id.in_(clean_origs))
    elif origin_hub_id is not None:
        conditions.append(Order.origin_hub_id == origin_hub_id)
    else:
        return []

    if require_paid:
        conditions.append(Order.payment_status == PaymentStatus.PAID)

    query = select(Order).where(*conditions).order_by(Order.created_at.asc())
    result = await db.execute(query)
    all_orders = result.scalars().all()
    return [o for o in all_orders if o.id not in active_order_ids]


def evaluate_bundle_legs_energy(
    route_legs: list[dict[str, Any]],
    primary_payload_kg: float,
    extra_payload_by_pickup_hub: dict[int, float],
    leg_battery_energy_map: Optional[dict[int, float]] = None,
    default_battery_energy_wh: Optional[float] = None,
    safe_battery_ratio: float = 0.80,
) -> dict[str, Any]:
    """
    Phân tích năng lượng AI theo từng chặng (per-leg) khi gộp thêm đơn tại Relay Hub:
    - Chặng trước Relay Hub bốc đơn giữ nguyên tải trọng đơn chính.
    - Từ chặng xuất phát tại Relay Hub bốc đơn trở đi đến Hub đích, cộng thêm tải trọng đơn gộp
      và gọi `predict_flight_energy_cached` để tính lại năng lượng tiêu thụ thực tế.
    - Kiểm tra ngưỡng an toàn pin 80% (dự phòng tối thiểu 20%) trên từng chặng.
    """
    if not route_legs:
        return {
            "can_pass_energy_check": True,
            "base_total_energy_wh": 0.0,
            "bundled_total_energy_wh": 0.0,
            "extra_energy_wh": 0.0,
            "min_remaining_battery_pct": None,
            "failed_legs": [],
            "per_leg_energy": [],
            "reason": "No route legs provided for per-leg energy check.",
        }

    running_payload = float(primary_payload_kg or 0.0)
    base_total_wh = 0.0
    bundled_total_wh = 0.0
    per_leg_energy: list[dict[str, Any]] = []
    failed_legs: list[dict[str, Any]] = []
    min_rem_pct: Optional[float] = None

    for idx, leg in enumerate(route_legs):
        from_hid = leg.get("from_hub_id")
        to_hid = leg.get("to_hub_id")
        dist_km = float(leg.get("distance_km") or 0.0)
        speed = float(leg.get("speed") or leg.get("flight_speed_mps") or 10.0)
        altitude = float(leg.get("altitude") or leg.get("flight_altitude_m") or 50.0)

        # Chỉ bốc thêm hàng tại Relay Hub (idx > 0)
        picked_up_kg = 0.0
        if idx > 0 and from_hid is not None and int(from_hid) in extra_payload_by_pickup_hub:
            picked_up_kg = float(extra_payload_by_pickup_hub[int(from_hid)] or 0.0)
            running_payload = round(running_payload + picked_up_kg, 3)

        base_leg_wh = float(leg.get("energy_wh") or 0.0)
        if base_leg_wh <= 0.0 and dist_km > 0.0:
            base_pred = predict_flight_energy_cached(
                distance_km=dist_km,
                payload_weight=float(primary_payload_kg or 0.0),
                speed=speed,
                altitude=altitude,
            )
            base_leg_wh = float(base_pred.get("energy_wh") or base_pred.get("predicted_energy_wh") or 0.0)

        if running_payload > float(primary_payload_kg or 0.0) + 1e-6 and dist_km > 0.0:
            base_p = predict_flight_energy_cached(
                distance_km=dist_km,
                payload_weight=float(primary_payload_kg or 0.0),
                speed=speed,
                altitude=altitude,
            )
            new_p = predict_flight_energy_cached(
                distance_km=dist_km,
                payload_weight=running_payload,
                speed=speed,
                altitude=altitude,
            )
            base_model_wh = float(base_p.get("energy_wh") or base_p.get("predicted_energy_wh") or 0.0)
            new_model_wh = float(new_p.get("energy_wh") or new_p.get("predicted_energy_wh") or base_model_wh)
            delta_wh = max(0.0, new_model_wh - base_model_wh)
            bundled_leg_wh = round(base_leg_wh + delta_wh, 2)
        else:
            bundled_leg_wh = round(base_leg_wh, 2)

        base_total_wh += base_leg_wh
        bundled_total_wh += bundled_leg_wh

        bat_wh = None
        if leg_battery_energy_map and idx in leg_battery_energy_map:
            bat_wh = leg_battery_energy_map[idx]
        elif leg.get("battery_energy_wh"):
            bat_wh = float(leg["battery_energy_wh"])
        elif default_battery_energy_wh:
            bat_wh = float(default_battery_energy_wh)

        safe_limit_wh = round(bat_wh * safe_battery_ratio, 2) if bat_wh else None
        rem_pct = round(max(0.0, (1.0 - (bundled_leg_wh / bat_wh)) * 100.0), 1) if (bat_wh and bat_wh > 0) else None
        if rem_pct is not None:
            min_rem_pct = rem_pct if min_rem_pct is None else min(min_rem_pct, rem_pct)

        leg_ok = True
        if safe_limit_wh is not None and bundled_leg_wh > safe_limit_wh:
            leg_ok = False
            failed_legs.append({
                "leg_sequence": idx + 1,
                "from_hub_id": from_hid,
                "to_hub_id": to_hid,
                "payload_kg": running_payload,
                "required_energy_wh": bundled_leg_wh,
                "safe_limit_wh": safe_limit_wh,
                "battery_energy_wh": round(bat_wh, 2),
                "remaining_battery_pct": rem_pct,
            })

        per_leg_energy.append({
            "leg_sequence": idx + 1,
            "from_hub_id": from_hid,
            "to_hub_id": to_hid,
            "distance_km": round(dist_km, 2),
            "picked_up_kg": round(picked_up_kg, 2),
            "leg_payload_kg": round(running_payload, 2),
            "base_energy_wh": round(base_leg_wh, 2),
            "bundled_energy_wh": bundled_leg_wh,
            "extra_energy_wh": round(bundled_leg_wh - base_leg_wh, 2),
            "battery_energy_wh": round(bat_wh, 2) if bat_wh else None,
            "safe_limit_wh": safe_limit_wh,
            "remaining_battery_pct": rem_pct,
            "is_safe": leg_ok,
        })

    can_pass = len(failed_legs) == 0
    if can_pass:
        reason = (
            f"All {len(route_legs)} leg(s) pass 80% battery safety check "
            f"(+{round(bundled_total_wh - base_total_wh, 2)} Wh; min reserve {min_rem_pct}%)."
            if min_rem_pct is not None
            else f"All {len(route_legs)} leg(s) passed energy check (+{round(bundled_total_wh - base_total_wh, 2)} Wh)."
        )
    else:
        fl = failed_legs[0]
        reason = (
            f"Leg {fl['leg_sequence']} (Hub #{fl['from_hub_id']} -> #{fl['to_hub_id']}) with {fl['payload_kg']} kg "
            f"requires {fl['required_energy_wh']} Wh, exceeding 80% safe battery threshold ({fl['safe_limit_wh']} Wh)."
        )

    return {
        "can_pass_energy_check": can_pass,
        "base_total_energy_wh": round(base_total_wh, 2),
        "bundled_total_energy_wh": round(bundled_total_wh, 2),
        "extra_energy_wh": round(bundled_total_wh - base_total_wh, 2),
        "min_remaining_battery_pct": min_rem_pct,
        "failed_legs": failed_legs,
        "per_leg_energy": per_leg_energy,
        "reason": reason,
    }

# ══════════════════════════════════════════════════════════════════════════════
# LUỒNG 1: PRE-ANALYZE CONSOLIDATION (Gom đơn trước khi Phân tích Lộ trình)
# ══════════════════════════════════════════════════════════════════════════════

async def get_pre_analyze_bundle_candidates(
    db: AsyncSession,
    primary_order_id: str,
    require_paid: bool = False,
) -> dict[str, Any]:
    """
    Lấy danh sách các đơn hàng có thể gộp trước với đơn hàng chính.
    Hiển thị tổng tải trọng tiềm năng và gợi ý dòng Drone phù hợp (Swift, Falcon, Eagle).
    """
    clean_id = primary_order_id.strip()
    primary_order = await db.get(Order, clean_id)
    if not primary_order:
        raise HTTPException(status_code=404, detail=f"Order '{primary_order_id}' not found")

    if not primary_order.origin_hub_id or not primary_order.destination_hub_id:
        raise HTTPException(status_code=400, detail="Order is missing origin hub or destination hub information")

    hub_map = {h.id: h for h in await get_all_hubs_cached(db)}
    origin_hub = hub_map.get(primary_order.origin_hub_id)
    dest_hub = hub_map.get(primary_order.destination_hub_id)

    candidates = await get_available_orders_query(
        db=db,
        origin_hub_id=primary_order.origin_hub_id,
        destination_hub_id=primary_order.destination_hub_id,
        exclude_order_ids={primary_order.id},
        require_paid=require_paid,
    )

    candidates_data = []
    for o in candidates:
        weight = float(o.payload_kg or 0.0)
        candidates_data.append({
            "order_id": o.id,
            "package_label": o.package_label,
            "payload_kg": weight,
            "receiver_name": o.receiver_name,
            "receiver_phone": o.receiver_phone,
            "delivery_fee": float(o.delivery_fee or 0.0),
            "payment_status": o.payment_status.value if o.payment_status else "PENDING",
            "is_paid": o.payment_status == PaymentStatus.PAID,
            "created_at": o.created_at.isoformat() if o.created_at else None,
        })

    return {
        "workflow": "PRE_ANALYZE",
        "primary_order": {
            "order_id": primary_order.id,
            "package_label": primary_order.package_label,
            "payload_kg": float(primary_order.payload_kg or 0.0),
            "origin_hub_id": primary_order.origin_hub_id,
            "origin_hub_name": origin_hub.name if origin_hub else None,
            "destination_hub_id": primary_order.destination_hub_id,
            "destination_hub_name": dest_hub.name if dest_hub else None,
            "payment_status": primary_order.payment_status.value if primary_order.payment_status else "PENDING",
            "is_paid": primary_order.payment_status == PaymentStatus.PAID,
            "status": primary_order.status.value if primary_order.status else None,
        },
        "candidate_orders": candidates_data,
        "total_candidates": len(candidates_data),
        "drone_capacity_guidelines": [
            {"tier": "Light", "name_prefix": "Swift", "max_payload_kg": 1.0, "note": "Suitable for 1 lightweight order"},
            {"tier": "Medium", "name_prefix": "Falcon", "max_payload_kg": 5.0, "note": "Suitable for bundling 2–4 orders"},
            {"tier": "Heavy", "name_prefix": "Eagle", "max_payload_kg": 10.0, "note": "Suitable for bundling multiple heavy orders"},
        ]
    }

async def validate_bundle_orders(
    db: AsyncSession,
    order_ids: list[str],
    drone_id: Optional[Union[str, int]] = None,
    strict_payment: bool = False,
    relay_hub_ids: Optional[list[int]] = None,
    route_legs: Optional[list[dict[str, Any]]] = None,
    leg_battery_energy_map: Optional[dict[int, float]] = None,
    default_battery_energy_wh: Optional[float] = None,
) -> dict[str, Any]:
    """
    Xác thực tập hợp đơn hàng định gộp chung một chuyến bay (Relay-Hub-Only + Payload + Energy):
    1. Đơn đầu tiên là đơn chính (`A -> Z`).
    2. Mọi đơn phụ PHẢI nằm tại Relay Hub trên tuyến (`origin_hub_id in relay_hub_ids`) và có cùng
       `destination_hub_id == Z` (chỉ gộp tại Relay Hub, không bốc tại Hub gốc, không trả lẻ giữa đường).
    3. Tất cả đơn hàng đang AT_HUB (và PAID nếu strict_payment=True) và chưa nằm trong Mission active.
    4. Kiểm tra tải trọng <= `drone.payload_capacity_kg`.
    5. Kiểm tra năng lượng AI theo từng chặng (`evaluate_bundle_legs_energy`) đảm bảo không chặng nào
       vượt ngưỡng an toàn 80% dung lượng pin khả dụng.
    """
    clean_ids = list(dict.fromkeys([str(oid).strip() for oid in order_ids if str(oid).strip()]))
    if not clean_ids:
        raise HTTPException(status_code=400, detail="Bundled order list cannot be empty")
    if len(clean_ids) > 2:
        raise HTTPException(
            status_code=400,
            detail=(
                "Only 1 secondary order can be bundled per mission "
                "(maximum 2 orders total: 1 primary order + 1 relay-hub order)."
            ),
        )

    active_order_ids = await get_active_mission_order_ids(db)
    hub_map = {h.id: h for h in await get_all_hubs_cached(db)}
    orders: list[Order] = []
    total_payload_kg = 0.0
    total_fee = 0.0

    ref_origin = None
    ref_dest = None
    allowed_relay_set: set[int] = {int(h) for h in (relay_hub_ids or []) if h is not None}
    relay_pickup_map: dict[str, dict[str, Any]] = {}
    extra_payload_by_pickup_hub: dict[int, float] = {}

    orders_res = await db.execute(select(Order).where(Order.id.in_(clean_ids)))
    orders_by_id = {o.id: o for o in orders_res.scalars().all()}

    for idx_ord, oid in enumerate(clean_ids):
        o = orders_by_id.get(oid)
        if not o:
            raise HTTPException(status_code=404, detail=f"Order #{oid} not found")

        if strict_payment and o.payment_status != PaymentStatus.PAID:
            raise HTTPException(status_code=400, detail=f"Order #{oid} has not been paid (PAID)")

        if o.status != OrderStatus.AT_HUB:
            raise HTTPException(status_code=400, detail=f"Order #{oid} is not yet ready at the hub (AT_HUB)")

        if o.id in active_order_ids:
            raise HTTPException(status_code=400, detail=f"Order #{oid} already has an active flight mission")

        payload = float(o.payload_kg or 0.0)
        fee = float(o.delivery_fee or 0.0)

        if idx_ord == 0:
            ref_origin = o.origin_hub_id
            ref_dest = o.destination_hub_id
        else:
            if o.destination_hub_id != ref_dest:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Order #{oid} destination (Hub #{o.destination_hub_id}) does not match "
                        f"primary destination (Hub #{ref_dest}). Mid-route drop-off is not supported."
                    ),
                )
            if not allowed_relay_set:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Direct route has no intermediate relay hub; order #{oid} cannot be bundled "
                        f"(bundling is only allowed at intermediate relay hubs)."
                    ),
                )
            if o.origin_hub_id not in allowed_relay_set:
                relay_labels = ", ".join(
                    f"#{hid} ({hub_map[hid].name})" if hid in hub_map else f"#{hid}"
                    for hid in sorted(allowed_relay_set)
                )
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Order #{oid} origin (Hub #{o.origin_hub_id}) is not a relay hub on this route. "
                        f"Allowed relay hub(s): {relay_labels}."
                    ),
                )
            p_hub = hub_map.get(o.origin_hub_id)
            relay_pickup_map[o.id] = {
                "pickup_hub_id": int(o.origin_hub_id),
                "pickup_hub_name": p_hub.name if p_hub else f"Hub #{o.origin_hub_id}",
                "payload_kg": payload,
            }
            extra_payload_by_pickup_hub[int(o.origin_hub_id)] = round(
                extra_payload_by_pickup_hub.get(int(o.origin_hub_id), 0.0) + payload, 3
            )

        total_payload_kg += payload
        total_fee += fee
        orders.append(o)

    total_payload_kg = round(total_payload_kg, 2)
    total_fee = round(total_fee, 2)
    primary_payload_kg = float(orders[0].payload_kg or 0.0) if orders else 0.0

    drone_obj = None
    drone_capacity_kg = None
    remaining_capacity_kg = None
    is_valid = True
    validation_message = "Relay-hub order bundle is valid (payload & energy checks passed)."

    if drone_id is not None:
        clean_drone_id = str(drone_id).strip()
        drone_obj = await db.get(Drone, clean_drone_id)
        if not drone_obj and clean_drone_id.isdigit():
            num_suffix = f"{int(clean_drone_id):04d}"
            alt_id = f"DRN-{num_suffix}"
            drone_obj = await db.get(Drone, alt_id)
            if not drone_obj:
                d_res = await db.execute(
                    select(Drone).where(Drone.id.like(f"%-DRN{num_suffix}")).limit(1)
                )
                drone_obj = d_res.scalar_one_or_none()

        if not drone_obj:
            raise HTTPException(status_code=404, detail=f"Drone '{drone_id}' not found")

        drone_capacity_kg = float(drone_obj.payload_capacity_kg or 0.0)
        remaining_capacity_kg = round(drone_capacity_kg - total_payload_kg, 2)

        if total_payload_kg > drone_capacity_kg:
            is_valid = False
            validation_message = (
                f"Total payload ({total_payload_kg} kg) exceeds the capacity of Drone "
                f"#{drone_obj.id} ({drone_obj.name}: {drone_capacity_kg} kg). Please select a larger drone or remove some orders."
            )

    energy_analysis: Optional[dict[str, Any]] = None
    if route_legs:
        energy_analysis = evaluate_bundle_legs_energy(
            route_legs=route_legs,
            primary_payload_kg=primary_payload_kg,
            extra_payload_by_pickup_hub=extra_payload_by_pickup_hub,
            leg_battery_energy_map=leg_battery_energy_map,
            default_battery_energy_wh=default_battery_energy_wh,
        )
        if is_valid and not energy_analysis["can_pass_energy_check"]:
            is_valid = False
            validation_message = f"Energy check failed: {energy_analysis['reason']}"

    return {
        "is_valid": is_valid,
        "bundle_mode": "RELAY_HUB_ONLY",
        "message": validation_message,
        "total_orders": len(orders),
        "order_ids": clean_ids,
        "total_payload_kg": total_payload_kg,
        "total_delivery_fee": total_fee,
        "origin_hub_id": ref_origin,
        "destination_hub_id": ref_dest,
        "relay_hub_ids": sorted(allowed_relay_set),
        "relay_pickup_map": relay_pickup_map,
        "drone_id": drone_obj.id if drone_obj else None,
        "drone_name": drone_obj.name if drone_obj else None,
        "drone_capacity_kg": drone_capacity_kg,
        "remaining_capacity_kg": remaining_capacity_kg,
        "energy_analysis": energy_analysis,
        "orders_detail": [
            {
                "order_id": o.id,
                "package_label": o.package_label,
                "package_type": o.package_type,
                "origin_hub_id": o.origin_hub_id,
                "origin_hub_name": hub_map[o.origin_hub_id].name if o.origin_hub_id in hub_map else None,
                "destination_hub_id": o.destination_hub_id,
                "payload_kg": float(o.payload_kg or 0.0),
                "receiver_name": o.receiver_name,
                "delivery_fee": float(o.delivery_fee or 0.0),
                "payment_status": o.payment_status.value if o.payment_status else "PENDING",
                "is_paid": o.payment_status == PaymentStatus.PAID,
            }
            for o in orders
        ]
    }


# ══════════════════════════════════════════════════════════════════════════════
# LUỒNG 2: POST-ANALYZE CONSOLIDATION (Ghép đơn TẠI RELAY HUB sau khi Phân tích)
# ══════════════════════════════════════════════════════════════════════════════

async def get_post_analyze_bundle_candidates(
    db: AsyncSession,
    primary_order_id: str,
    drone_id: Union[str, int],
    route_id: Optional[str] = None,
    require_paid: bool = False,
    relay_hub_ids: Optional[list[int]] = None,
    route_legs: Optional[list[dict[str, Any]]] = None,
    leg_battery_energy_map: Optional[dict[int, float]] = None,
    default_battery_energy_wh: Optional[float] = None,
) -> dict[str, Any]:
    """
    Hiển thị các đơn hàng có thể ghép thêm TẠI RELAY HUB trên tuyến đường đã chọn:
    - Rule: Chỉ lấy các đơn đang AT_HUB tại Relay Hub (`origin_hub_id in relay_hub_ids`) và
      cùng Hub đích cuối cùng (`destination_hub_id == primary_order.destination_hub_id`).
    - Nếu tuyến bay thẳng không có Relay Hub (`relay_hub_ids` rỗng) -> trả danh sách rỗng.
    - Kiểm tra ĐỒNG THỜI 2 điều kiện cho từng ứng viên:
        1. Payload: `order_weight <= remaining_capacity` (`drone_capacity - primary_payload`).
        2. Energy: chạy AI `evaluate_bundle_legs_energy` trên từng chặng từ Relay Hub bốc hàng
           đến đích cuối, đảm bảo không chặng nào vượt 80% dung lượng pin khả dụng.
    """
    clean_order_id = str(primary_order_id).strip()
    primary_order = await db.get(Order, clean_order_id)
    if not primary_order:
        raise HTTPException(status_code=404, detail=f"Order '{primary_order_id}' not found")

    clean_drone_id = str(drone_id).strip()
    drone_obj = await db.get(Drone, clean_drone_id)
    if not drone_obj and clean_drone_id.isdigit():
        num_suffix = f"{int(clean_drone_id):04d}"
        alt_id = f"DRN-{num_suffix}"
        drone_obj = await db.get(Drone, alt_id)
        if not drone_obj:
            d_res = await db.execute(
                select(Drone).where(Drone.id.like(f"%-DRN{num_suffix}")).limit(1)
            )
            drone_obj = d_res.scalar_one_or_none()

    if not drone_obj:
        raise HTTPException(status_code=404, detail=f"Drone '{drone_id}' not found")

    primary_payload = float(primary_order.payload_kg or 0.0)
    drone_capacity = float(drone_obj.payload_capacity_kg or 0.0)
    remaining_capacity = round(drone_capacity - primary_payload, 2)

    hub_map = {h.id: h for h in await get_all_hubs_cached(db)}
    origin_hub = hub_map.get(primary_order.origin_hub_id)
    dest_hub = hub_map.get(primary_order.destination_hub_id)

    clean_relay_ids = [
        int(h) for h in (relay_hub_ids or [])
        if h is not None and int(h) not in (primary_order.origin_hub_id, primary_order.destination_hub_id)
    ]
    relay_hubs_info = [
        {
            "hub_id": hid,
            "hub_name": hub_map[hid].name if hid in hub_map else f"Hub #{hid}",
            "hub_code": hub_map[hid].code if hid in hub_map else None,
        }
        for hid in clean_relay_ids
    ]

    if not clean_relay_ids:
        candidates: list[Order] = []
        bundle_rule_note = (
            "Direct route has no intermediate relay hub. Order bundling is only supported "
            "for orders waiting at intermediate relay hubs heading to the same final destination."
        )
    else:
        candidates = await get_available_orders_query(
            db=db,
            origin_hub_id=None,
            origin_hub_ids=clean_relay_ids,
            destination_hub_id=primary_order.destination_hub_id,
            exclude_order_ids={primary_order.id},
            require_paid=require_paid,
        )
        bundle_rule_note = (
            "Relay-hub-only consolidation (max 1 bundled order): showing AT_HUB orders at intermediate relay hub(s) "
            "heading to the same final destination, verified against both payload capacity and per-leg AI energy (80% battery safety)."
        )

    eligible_candidates = []
    for o in candidates:
        order_weight = float(o.payload_kg or 0.0)
        can_fit = order_weight <= remaining_capacity
        pickup_hub = hub_map.get(o.origin_hub_id)

        energy_eval = evaluate_bundle_legs_energy(
            route_legs=route_legs or [],
            primary_payload_kg=primary_payload,
            extra_payload_by_pickup_hub={int(o.origin_hub_id): order_weight},
            leg_battery_energy_map=leg_battery_energy_map,
            default_battery_energy_wh=default_battery_energy_wh,
        )
        can_pass_energy = bool(energy_eval["can_pass_energy_check"])
        is_eligible = bool(can_fit and can_pass_energy)

        ineligible_reason = None
        if not can_fit:
            ineligible_reason = (
                f"Exceeds remaining payload capacity ({order_weight} kg > {remaining_capacity} kg)."
            )
        elif not can_pass_energy:
            ineligible_reason = energy_eval["reason"]

        eligible_candidates.append({
            "order_id": o.id,
            "package_label": o.package_label,
            "package_type": o.package_type,
            "payload_kg": order_weight,
            "pickup_relay_hub_id": o.origin_hub_id,
            "pickup_relay_hub_name": pickup_hub.name if pickup_hub else f"Hub #{o.origin_hub_id}",
            "destination_hub_id": o.destination_hub_id,
            "receiver_name": o.receiver_name,
            "receiver_phone": o.receiver_phone,
            "delivery_fee": float(o.delivery_fee or 0.0),
            "payment_status": o.payment_status.value if o.payment_status else "PENDING",
            "is_paid": o.payment_status == PaymentStatus.PAID,
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "can_fit_in_remaining_capacity": can_fit,
            "remaining_after_this_order": round(remaining_capacity - order_weight, 2) if can_fit else None,
            "can_pass_energy_check": can_pass_energy,
            "is_eligible_to_bundle": is_eligible,
            "ineligible_reason": ineligible_reason,
            "energy_analysis": {
                "base_total_energy_wh": energy_eval["base_total_energy_wh"],
                "bundled_total_energy_wh": energy_eval["bundled_total_energy_wh"],
                "extra_energy_wh": energy_eval["extra_energy_wh"],
                "min_remaining_battery_pct": energy_eval["min_remaining_battery_pct"],
                "reason": energy_eval["reason"],
                "per_leg_energy": energy_eval["per_leg_energy"],
            },
        })

    # Đưa các đơn đạt CẢ payload lẫn energy lên đầu, sau đó FIFO
    eligible_candidates.sort(
        key=lambda x: (not x["is_eligible_to_bundle"], not x["can_fit_in_remaining_capacity"], x["created_at"] or "")
    )

    return {
        "workflow": "POST_ANALYZE",
        "bundle_mode": "RELAY_HUB_ONLY",
        "max_secondary_orders": 1,
        "bundle_rule_note": bundle_rule_note,
        "route_id": route_id,
        "relay_hubs": relay_hubs_info,
        "primary_order": {
            "order_id": primary_order.id,
            "package_label": primary_order.package_label,
            "package_type": primary_order.package_type,
            "payload_kg": primary_payload,
            "origin_hub_id": primary_order.origin_hub_id,
            "origin_hub_name": origin_hub.name if origin_hub else None,
            "destination_hub_id": primary_order.destination_hub_id,
            "destination_hub_name": dest_hub.name if dest_hub else None,
            "payment_status": primary_order.payment_status.value if primary_order.payment_status else "PENDING",
            "is_paid": primary_order.payment_status == PaymentStatus.PAID,
        },
        "drone": {
            "id": drone_obj.id,
            "name": drone_obj.name,
            "model": drone_obj.model,
            "payload_capacity_kg": drone_capacity,
        },
        "capacity_summary": {
            "drone_capacity_kg": drone_capacity,
            "primary_order_payload_kg": primary_payload,
            "remaining_capacity_kg": remaining_capacity,
            "is_full": remaining_capacity <= 0,
        },
        "available_bundle_candidates": eligible_candidates,
        "total_available_candidates": len(eligible_candidates),
        "fittable_candidates_count": sum(1 for c in eligible_candidates if c["can_fit_in_remaining_capacity"]),
        "eligible_candidates_count": sum(1 for c in eligible_candidates if c["is_eligible_to_bundle"]),
    }


def extract_leg_battery_snapshots(mission: Any) -> dict[int, dict[str, Any]]:
    """
    Đọc danh sách snapshot % pin lịch sử của từng chặng bay đã hoàn thành
    từ `mission.checkpoints_json` (type == 'leg_battery_snapshot').
    Trả về dict mapping `sequence_no (int) -> snapshot_dict`.
    """
    raw_cps = getattr(mission, "checkpoints_json", None) or []
    if not isinstance(raw_cps, list):
        return {}
    snapshots: dict[int, dict[str, Any]] = {}
    for entry in raw_cps:
        if isinstance(entry, dict) and entry.get("type") == "leg_battery_snapshot":
            seq = entry.get("sequence_no")
            if seq is not None:
                try:
                    snapshots[int(seq)] = entry
                except (TypeError, ValueError):
                    pass
    return snapshots


def upsert_leg_battery_snapshot(
    mission: Any,
    sequence_no: int,
    battery_id: Optional[str],
    end_charge_pct: Optional[float],
    capacity_wh: Optional[float] = None,
    start_charge_pct: Optional[float] = None,
    energy_consumed_wh: Optional[float] = None,
) -> None:
    """
    Ghi chốt (freeze) mức % pin & Wh lúc chặng bay kết thúc vào `mission.checkpoints_json`
    để khi xem lại lịch sử chặng COMPLETED sẽ không bị nhảy theo trạng thái sạc mới của pin.
    """
    if mission is None or end_charge_pct is None:
        return
    seq_int = int(sequence_no or 1)
    end_pct_int = max(0, min(100, int(round(float(end_charge_pct)))))
    cap_val = round(float(capacity_wh), 2) if (capacity_wh and float(capacity_wh) > 0) else None
    end_wh = round(cap_val * (end_pct_int / 100.0), 2) if cap_val is not None else None

    existing_cps = getattr(mission, "checkpoints_json", None)
    new_cps = [
        cp for cp in (existing_cps if isinstance(existing_cps, list) else [])
        if not (isinstance(cp, dict) and cp.get("type") == "leg_battery_snapshot" and int(cp.get("sequence_no") or -1) == seq_int)
    ]

    prev_snap = extract_leg_battery_snapshots(mission).get(seq_int) or {}
    eff_start_pct = (
        int(round(float(start_charge_pct)))
        if start_charge_pct is not None
        else prev_snap.get("start_charge_pct")
    )
    eff_consumed_pct = (
        max(0, int(eff_start_pct) - end_pct_int)
        if eff_start_pct is not None
        else prev_snap.get("consumed_pct")
    )
    eff_consumed_wh = (
        round(float(energy_consumed_wh), 2)
        if energy_consumed_wh is not None
        else prev_snap.get("energy_consumed_wh")
    )

    new_cps.append({
        "type": "leg_battery_snapshot",
        "sequence_no": seq_int,
        "battery_id": str(battery_id) if battery_id else prev_snap.get("battery_id"),
        "start_charge_pct": eff_start_pct,
        "end_charge_pct": end_pct_int,
        "capacity_wh": cap_val if cap_val is not None else prev_snap.get("capacity_wh"),
        "end_energy_wh": end_wh if end_wh is not None else prev_snap.get("end_energy_wh"),
        "consumed_pct": eff_consumed_pct,
        "energy_consumed_wh": eff_consumed_wh,
    })
    mission.checkpoints_json = new_cps
