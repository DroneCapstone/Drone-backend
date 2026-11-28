"""
Notifications API — Chuông thông báo cho từng role

GET  /notifications            — danh sách thông báo (có pagination + filter)
GET  /notifications/unread-count — số thông báo chưa đọc
PATCH /notifications/{id}/read  — đánh dấu đã đọc
PATCH /notifications/read-all   — đọc tất cả
DELETE /notifications/{id}      — xóa 1 thông báo
DELETE /notifications/clear-read — xóa tất cả đã đọc
"""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, delete, and_, or_, func
from pydantic import BaseModel
from typing import Optional, Union, List
from datetime import datetime

from app.database.db import get_async_db
from app.shared.dependencies import get_current_user, CurrentUser
from app.modules.system.models import Notification, NotificationType

router = APIRouter(prefix="/notifications", tags=["System"])


class NotificationResponse(BaseModel):
    id: int
    user_id: str
    title: str
    message: str
    notifications_type: NotificationType
    reference_id: Optional[str] = None
    is_read: bool
    created_at: datetime
    drone_id: Optional[Union[str, int]] = None
    work_order_id: Optional[int] = None
    mission_id: Optional[str] = None
    image_urls: Optional[List[str]] = None
    payload: Optional[dict] = None
    # Tóm tắt lấy từ payload để list không phải truy vấn thêm
    stage: Optional[str] = None
    hub_name: Optional[str] = None
    proof_image_url: Optional[str] = None
    has_proof: bool = False

    class Config:
        from_attributes = True


def _serialize(item, user: CurrentUser) -> NotificationResponse:
    '''Customer không được thấy drone_id / battery_id / work_order_id / checklist trong payload.'''
    from app.shared.roles import UserRole
    out = NotificationResponse.model_validate(item)
    if user.role == UserRole.CUSTOMER and out.payload:
        out.payload = {k: v for k, v in out.payload.items() if k not in ('drone_id', 'battery_id', 'work_order_id', 'checklist')}
    p = out.payload or {}
    out.stage = p.get('stage') or p.get('event')
    out.hub_name = p.get('hub_name') or p.get('relay_hub_name')
    out.proof_image_url = p.get('proof_image_url') or ((out.image_urls or [None])[0])
    out.has_proof = bool(out.proof_image_url)
    return out


class NotificationListResponse(BaseModel):
    total: int
    unread_count: int
    page: int
    page_size: int
    items: List[NotificationResponse]


# ── GET list (với pagination + filter) ────────────────────────────

@router.get("", response_model=NotificationListResponse,
            summary="List user notifications")
async def get_notifications(
    page: int = Query(1, ge=1, description="Current page number"),
    page_size: int = Query(20, ge=1, le=100, description="Number of notifications per page"),
    is_read: Optional[bool] = Query(None, description="true = read, false = unread"),
    notification_type: Optional[NotificationType] = Query(None, description="Filter by notification type"),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Lấy thông báo của người dùng hiện tại.
    Hỗ trợ phân trang và lọc theo trạng thái đọc / loại thông báo.
    """
    from sqlalchemy import case
    filters = [Notification.user_id == user.id]
    if is_read is not None:
        filters.append(Notification.is_read == is_read)
    if notification_type is not None:
        filters.append(Notification.notifications_type == notification_type)

    if is_read is None and notification_type is None:
        counts_row = (await db.execute(
            select(
                func.count(Notification.id),
                func.count(case((Notification.is_read == False, 1))),
            ).where(Notification.user_id == user.id)
        )).one()
        total = int(counts_row[0] or 0)
        unread = int(counts_row[1] or 0)
    else:
        counts_row = (await db.execute(
            select(
                select(func.count(Notification.id)).where(*filters).scalar_subquery(),
                select(func.count(Notification.id)).where(
                    Notification.user_id == user.id, Notification.is_read == False
                ).scalar_subquery(),
            )
        )).one()
        total = int(counts_row[0] or 0)
        unread = int(counts_row[1] or 0)

    items = (await db.execute(
        select(Notification)
        .where(*filters)
        .order_by(Notification.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).scalars().all()

    return NotificationListResponse(
        total=total,
        unread_count=unread,
        page=page,
        page_size=page_size,
        items=[_serialize(i, user) for i in items],
    )


# ── GET detail (chuẩn thống nhất cho 4 role) ──────────────────────────

class NotificationDetailResponse(BaseModel):
    notification: NotificationResponse
    # Dữ liệu chi tiết CHUẨN: event, order_id, mission_id, hub_name, relay_hub_name, drone_id, battery_id,
    # work_order_id, weather_evidence, checklist, proof_image_url, note (xem app/shared/notification_payload.py)
    details: dict
    order: Optional[dict] = None
    mission: Optional[dict] = None
    drone: Optional[dict] = None
    evidence: List[dict] = []


async def _detail_response(notification_id: int, user: CurrentUser, db: AsyncSession) -> "NotificationDetailResponse":
    """Dựng chi tiết (payload + ActivityLog + checkpoints + work order) và tự động đánh dấu đã đọc."""
    from app.modules.system.notifications.service import build_notification_detail
    from app.shared.roles import UserRole

    notif = await db.get(Notification, notification_id)
    if not notif or str(notif.user_id) != str(user.id):
        raise HTTPException(status_code=404, detail="Notification not found")

    ctx = await build_notification_detail(
        db, notif, is_customer=(user.role == UserRole.CUSTOMER), user_id=str(user.id),
    )
    if not notif.is_read:
        notif.is_read = True
        await db.commit()
        await db.refresh(notif)
    return NotificationDetailResponse(notification=_serialize(notif, user), **ctx)


@router.get("/{notification_id}/detail", response_model=NotificationDetailResponse,
            summary="Notification detail (alias of GET /notifications/{id}); marks it as read")
async def get_notification_detail(
    notification_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    return await _detail_response(notification_id, user, db)

# ── GET unread count ────────────────────────────────────────────────

@router.get("/unread-count", summary="Unread notification count")
async def get_unread_count(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    result = (await db.execute(
        select(func.count(Notification.id))
        .where(Notification.user_id == user.id, Notification.is_read == False)
    )).scalar() or 0
    return {"unread_count": int(result)}


# ── PATCH mark one read ─────────────────────────────────────────────

@router.get("/{notification_id}", response_model=NotificationDetailResponse,
            summary="Notification detail: stage, hub, proof image, checklist, weather snapshot (auto mark read)")
async def get_notification(
    notification_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Chi tiết thông báo kết nối ActivityLog.details_json, Mission.checkpoints_json, WorkOrder.inspection_items_json:
    - `details.stage`, `details.hub_name` (+ `hub_role` ORIGIN/RELAY/DESTINATION, `relay_hub_name`)
    - `details.proof_image_url` + `evidence[]` (ảnh của đơn hàng / Drone / Pin tại mốc đó)
    - `details.checklist` (mục đã tick), `details.weather_snapshot` (khi đổi tuyến/trễ hạn do thời tiết)
    Tự động đặt is_read = true khi mở xem.
    """
    return await _detail_response(notification_id, user, db)

@router.patch("/{notification_id}/read", response_model=NotificationResponse,
              summary="Mark a notification as read")
async def mark_as_read(
    notification_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    notif = await db.get(Notification, notification_id)
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    if notif.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not your notification")
    notif.is_read = True
    await db.commit()
    await db.refresh(notif)
    return _serialize(notif, user)


# ── PATCH mark all read ─────────────────────────────────────────────

@router.patch("/read-all", summary="Mark all notifications as read")
async def mark_all_as_read(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    await db.execute(
        update(Notification)
        .where(Notification.user_id == user.id, Notification.is_read == False)
        .values(is_read=True)
    )
    await db.commit()
    return {"message": "All notifications marked as read."}


# ── DELETE one ──────────────────────────────────────────────────────

# ── DELETE all read (phải đặt TRƯỚC /{notification_id} để tránh 422) ──

@router.delete("/clear-read", summary="Delete all read notifications")
async def clear_read_notifications(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    result = await db.execute(
        delete(Notification)
        .where(Notification.user_id == user.id, Notification.is_read == True)
    )
    await db.commit()
    return {"message": f"Deleted {result.rowcount} read notifications."}


# ── DELETE one ──────────────────────────────────────────────────────

@router.delete("/{notification_id}", status_code=204,
               summary="Delete a notification")
async def delete_notification(
    notification_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    notif = await db.get(Notification, notification_id)
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    if notif.user_id != user.id:
        raise HTTPException(status_code=403, detail="Not your notification")
    await db.delete(notif)
    await db.commit()
