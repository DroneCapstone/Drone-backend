"""
POST /operator/missions/{mission_id}/weather-notice
Operator xác nhận đổi Route / trễ hạn do thời tiết -> đẩy thông báo cho Customer, Operator/Admin, Technician.
"""
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.db import get_async_db
from app.modules.missions.models import Mission, MissionStatus, Order
from app.modules.system.models import Hub
from app.shared.dependencies import CurrentUser, RoleChecker
from app.shared.roles import UserRole
from app.shared.weather_notifications import notify_weather_event

router = APIRouter(prefix="/operator/missions", tags=["Missions"])
allow_operator = RoleChecker([UserRole.OPERATOR, UserRole.ADMIN])


class WeatherNoticeRequest(BaseModel):
    kind: Literal["REROUTE", "DELAY"]
    reason: str = Field(..., min_length=3, max_length=300, description="Vd: strong crosswinds on the planned corridor")
    weather_summary: Optional[str] = Field(default=None, max_length=300)
    new_eta: Optional[datetime] = Field(default=None, description="ETA mới (giờ VN); nếu có sẽ cập nhật estimated_window_end của đơn")
    new_destination_hub_id: Optional[int] = Field(default=None, description="Chỉ dùng thông tin hiển thị cho kind=REROUTE")


@router.post("/{mission_id}/weather-notice", summary="Notify weather reroute/delay")
async def send_weather_notice(
    mission_id: str,
    body: WeatherNoticeRequest,
    user: CurrentUser = Depends(allow_operator),
    db: AsyncSession = Depends(get_async_db),
):
    mission = await db.get(Mission, mission_id)
    if not mission:
        raise HTTPException(status_code=404, detail="Mission not found")
    if mission.status in (MissionStatus.CANCELLED, MissionStatus.MISSION_COMPLETED):
        raise HTTPException(status_code=400, detail="Mission is already finished or cancelled")

    new_hub_name = None
    if body.new_destination_hub_id:
        hub = await db.get(Hub, body.new_destination_hub_id)
        new_hub_name = hub.name if hub else None

    new_eta = body.new_eta.replace(tzinfo=None) if body.new_eta else None
    if new_eta and mission.order_id:
        order = await db.get(Order, mission.order_id)
        if order:
            order.estimated_window_end = new_eta

    sent = await notify_weather_event(
        db, mission, body.kind, body.reason,
        weather_summary=body.weather_summary, new_eta=new_eta, new_hub_name=new_hub_name,
    )
    await db.commit()
    return {"message": "Weather notification sent", "mission_id": mission.id, "kind": body.kind, "notifications_created": sent}
