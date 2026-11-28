"""
Thông báo đổi Route / trễ hạn do Thời tiết -> Customer, Operator/Admin, Technician tại Hub liên quan.
Không commit: caller tự commit.
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import get_vn_datetime
from app.modules.missions.models import Mission
from app.modules.system.models import Notification, NotificationType

WEATHER_KINDS = ("REROUTE", "DELAY")


async def _hub_technician_ids(db: AsyncSession, hub_ids: list[int]) -> list[str]:
    from app.modules.auth.models import User, ROLE_NAME_TO_ID
    from app.shared.roles import UserRole

    role_id = ROLE_NAME_TO_ID.get(UserRole.TECHNICIAN)
    hub_ids = [h for h in hub_ids if h]
    if not role_id or not hub_ids:
        return []
    res = await db.execute(
        select(User.id).where(User.role_id == role_id, User.is_active == True, User.hub_id.in_(hub_ids))  # noqa: E712
    )
    return [str(x) for x in res.scalars().all()]


async def notify_weather_event(
    db: AsyncSession,
    mission: Mission,
    kind: str,
    reason: str,
    weather_summary: Optional[str] = None,
    new_eta: Optional[datetime] = None,
    new_hub_name: Optional[str] = None,
    include_operators: bool = True,
) -> int:
    """
    kind: "REROUTE" (đổi Route/đích) hoặc "DELAY" (trễ hạn).
    Trả về số Notification đã tạo.
    """
    kind = kind.upper()
    if kind not in WEATHER_KINDS:
        raise ValueError(f"kind must be one of {WEATHER_KINDS}")

    from app.shared.workers import get_operator_and_admin_ids

    now = get_vn_datetime()
    weather_part = f" Conditions: {weather_summary.strip()}." if weather_summary else ""
    eta_part = f" New estimated arrival: {new_eta.strftime('%H:%M %d/%m/%Y')}." if new_eta else ""
    ref_id = f"WEATHER_{kind}_{mission.id}"

    if kind == "REROUTE":
        dest = f" to {new_hub_name}" if new_hub_name else ""
        cust_title = "Flight route changed due to weather"
        cust_msg = (
            f"Flight #{mission.id} for your order has been rerouted{dest} because of weather: "
            f"{reason.strip()}.{weather_part}{eta_part} Your package remains safe."
        )
        staff_title = f"Weather reroute — Mission #{mission.id}"
        staff_msg = (
            f"Mission #{mission.id} (Drone #{mission.drone_id}) was rerouted{dest}. "
            f"Reason: {reason.strip()}.{weather_part}{eta_part}"
        )
    else:
        cust_title = "Flight delayed due to weather"
        cust_msg = (
            f"Flight #{mission.id} for your order is delayed because of weather: "
            f"{reason.strip()}.{weather_part}{eta_part} We will update you as soon as conditions allow."
        )
        staff_title = f"Weather delay — Mission #{mission.id}"
        staff_msg = (
            f"Mission #{mission.id} (Drone #{mission.drone_id}) is delayed. "
            f"Reason: {reason.strip()}.{weather_part}{eta_part}"
        )

    count = 0
    if mission.customer_id:
        db.add(Notification(
            user_id=str(mission.customer_id), title=cust_title, message=cust_msg,
            notifications_type=NotificationType.MISSION_STATUS,
            reference_id=ref_id, mission_id=str(mission.id), created_at=now,
        ))
        count += 1

    staff_ids = set(str(x) for x in await get_operator_and_admin_ids(db)) if include_operators else set()
    staff_ids.update(await _hub_technician_ids(
        db, [mission.origin_hub_id, mission.destination_hub_id]
    ))
    for uid in staff_ids:
        db.add(Notification(
            user_id=uid, title=staff_title, message=staff_msg,
            notifications_type=NotificationType.SYSTEM_ALERT,
            reference_id=ref_id, mission_id=str(mission.id),
            drone_id=str(mission.drone_id) if mission.drone_id else None,
            created_at=now,
        ))
        count += 1
    return count
