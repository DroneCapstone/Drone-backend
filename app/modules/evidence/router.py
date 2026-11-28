"""
Evidence API — Ảnh minh chứng tại các khâu vận hành, tự động đẩy vào hệ thống Notifications.

POST /evidence                 — Technician/Operator/Admin tải ảnh (base64 trong JSON) cho 1 khâu
GET  /evidence                 — Xem ảnh theo order_id / mission_id / drone_id

Ảnh lưu bằng app.shared.image_storage (uploads/proofs, phục vụ qua /api/v1/uploads).
Không dùng multipart để không phụ thuộc python-multipart.
"""
import asyncio
import base64
import binascii
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import get_vn_datetime
from app.database.db import get_async_db
from app.modules.missions.models import Mission, Order
from app.modules.system.models import EvidencePhoto, Notification, NotificationType
from app.shared.image_storage import normalize_and_store_image
from app.shared.dependencies import CurrentUser, RoleChecker, get_current_user
from app.shared.roles import UserRole

router = APIRouter(prefix="/evidence", tags=["Evidence"])

allow_staff = RoleChecker([UserRole.TECHNICIAN, UserRole.OPERATOR, UserRole.ADMIN])

MAX_IMAGES_PER_REQUEST = 5
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_B64_CHARS = int(MAX_IMAGE_BYTES * 4 / 3) + 1024

# stage -> (nhãn hiển thị, customer thấy được, loại thông báo)
EVIDENCE_STAGES = {
    "ORIGIN_RECEIVED":     ("Package received at origin hub", True,  NotificationType.MISSION_STATUS),
    "RELAY_ARRIVAL":       ("Drone/package arrived at relay hub", True,  NotificationType.MISSION_STATUS),
    "BATTERY_SWAP":        ("Battery swapped at relay hub", True,  NotificationType.MISSION_STATUS),
    "DESTINATION_LANDING": ("Drone landed at destination hub", True,  NotificationType.MISSION_STATUS),
    "CUSTOMER_PICKUP":     ("Package handed to recipient", True,  NotificationType.MISSION_STATUS),
    "DRONE_STATUS_CHANGE": ("Drone status changed", False, NotificationType.MAINTENANCE),
    "MAINTENANCE":         ("Maintenance performed", False, NotificationType.MAINTENANCE),
    "PART_REPLACEMENT":    ("Component replaced", False, NotificationType.MAINTENANCE),
}


class EvidenceUploadRequest(BaseModel):
    stage: str = Field(..., description=f"Một trong: {list(EVIDENCE_STAGES)}")
    images: List[str] = Field(..., min_length=1, max_length=MAX_IMAGES_PER_REQUEST,
                              description="data:image/...;base64,... (jpeg/png/webp, tối đa 5MB/ảnh) hoặc URL sẵn có (http/https, /api/v1/uploads/...) giữ nguyên")
    order_id: Optional[str] = None
    mission_id: Optional[str] = None
    drone_id: Optional[str] = None
    work_order_id: Optional[int] = None
    note: Optional[str] = Field(default=None, max_length=500)


class EvidencePhotoOut(BaseModel):
    id: int
    stage: str
    url: str
    order_id: Optional[str] = None
    mission_id: Optional[str] = None
    drone_id: Optional[str] = None
    work_order_id: Optional[int] = None
    note: Optional[str] = None
    uploaded_by: Optional[str] = None

    class Config:
        from_attributes = True


MAX_URL_LENGTH = 500


def _is_existing_url(value: str) -> bool:
    """URL sẵn có (http/https hoặc /api/v1/uploads/...) -> giữ nguyên, không xử lý lại."""
    v = value.strip()
    return v.startswith(("http://", "https://", "/api/"))


def _stage_category(stage: str, has_work_order: bool) -> str:
    """Thư mục lưu ảnh trong uploads/<category>/ (chỉ dùng các category image_storage hỗ trợ)."""
    if has_work_order and stage in ("MAINTENANCE", "PART_REPLACEMENT"):
        return "work_orders"
    if stage in ("DRONE_STATUS_CHANGE", "MAINTENANCE", "PART_REPLACEMENT"):
        return "fleet"
    return "proofs"


def _decode_image(raw: str) -> tuple[bytes, str]:
    """Giải mã base64/data URL, kiểm tra kích thước và magic bytes. Trả về (bytes, ext)."""
    data = raw.strip()
    if data.startswith("data:"):
        _, _, data = data.partition(",")
    if len(data) > MAX_B64_CHARS:
        raise HTTPException(status_code=413, detail="Image exceeds 5MB limit")
    try:
        blob = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=400, detail="Invalid base64 image data")
    if len(blob) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="Image exceeds 5MB limit")
    if blob[:3] == b"\xff\xd8\xff":
        return blob, "jpg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return blob, "png"
    if blob[:4] == b"RIFF" and blob[8:12] == b"WEBP":
        return blob, "webp"
    raise HTTPException(status_code=400, detail="Only JPEG, PNG or WEBP images are allowed")


@router.post("", response_model=List[EvidencePhotoOut], summary="Upload stage evidence photos")
async def upload_evidence(
    body: EvidenceUploadRequest,
    user: CurrentUser = Depends(allow_staff),
    db: AsyncSession = Depends(get_async_db),
):
    stage = body.stage.upper()
    if stage not in EVIDENCE_STAGES:
        raise HTTPException(status_code=400, detail=f"Invalid stage. Must be one of: {list(EVIDENCE_STAGES)}")
    label, customer_visible, notif_type = EVIDENCE_STAGES[stage]

    if not any([body.order_id, body.mission_id, body.drone_id, body.work_order_id]):
        raise HTTPException(status_code=400, detail="Provide at least one of order_id, mission_id, drone_id, work_order_id")

    # Resolve order / mission / customer
    order_id, mission_id, drone_id = body.order_id, body.mission_id, body.drone_id
    customer_id: Optional[str] = None
    if mission_id:
        mission = await db.get(Mission, mission_id)
        if not mission:
            raise HTTPException(status_code=404, detail="Mission not found")
        order_id = order_id or mission.order_id
        drone_id = drone_id or (str(mission.drone_id) if mission.drone_id else None)
        customer_id = mission.customer_id
    if order_id:
        order = await db.get(Order, order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")
        customer_id = customer_id or order.customer_id
    if customer_visible and not (order_id or mission_id):
        raise HTTPException(status_code=400, detail=f"Stage {stage} requires order_id or mission_id")

    # Giải mã + kiểm tra TẤT CẢ ảnh trước khi ghi bất cứ thứ gì
    # Mỗi phần tử: URL sẵn có (giữ nguyên) hoặc Base64 (đã kiểm tra, sẽ lưu ra ổ đĩa server)
    prepared: List[tuple[str, Optional[str]]] = []  # (existing_url, None) | ("", data_uri)
    for img in body.images:
        if _is_existing_url(img):
            if len(img.strip()) > MAX_URL_LENGTH:
                raise HTTPException(status_code=400, detail="Image URL is too long")
            prepared.append((img.strip(), None))
        else:
            blob, ext = _decode_image(img)
            raw = img.strip()
            data_uri = raw if raw.startswith("data:image/") else f"data:image/{ext};base64,{raw}"
            prepared.append(("", data_uri))

    now = get_vn_datetime()
    category = _stage_category(stage, bool(body.work_order_id))
    urls: List[str] = []
    for existing_url, data_uri in prepared:
        if data_uri is None:
            urls.append(existing_url)
            continue
        # Lưu file vật lý uploads/<category>/..., DB chỉ giữ URL ngắn (<=250KB giữ nguyên định dạng, lớn hơn nén WebP)
        url = await asyncio.to_thread(normalize_and_store_image, data_uri, category)
        if not url or url.startswith("data:"):
            raise HTTPException(status_code=500, detail="Failed to store image")
        urls.append(url)
    photos = [
        EvidencePhoto(
            stage=stage, url=u, order_id=order_id, mission_id=mission_id, drone_id=drone_id,
            work_order_id=body.work_order_id, note=body.note, uploaded_by=user.id, created_at=now,
        )
        for u in urls
    ]
    db.add_all(photos)

    # ── Đẩy vào hệ thống Notifications (kèm image_urls) ─────────────────────────
    from app.shared.workers import get_operator_and_admin_ids
    recipients: set[str] = set(str(x) for x in await get_operator_and_admin_ids(db))
    if customer_visible and customer_id:
        recipients.add(str(customer_id))
    recipients.discard(str(user.id))

    ref_parts = [p for p in (order_id, mission_id, drone_id) if p]
    subject = f"Order #{order_id}" if order_id else (f"Mission #{mission_id}" if mission_id else f"Drone #{drone_id}")
    message = f"{label} — {subject}. {len(urls)} evidence photo(s) attached."
    if body.note:
        message += f" Note: {body.note.strip()}"
    for uid in recipients:
        db.add(Notification(
            user_id=uid,
            title=f"Evidence: {label}",
            message=message,
            notifications_type=notif_type,
            reference_id=f"EVIDENCE_{stage}_{'_'.join(ref_parts)}",
            mission_id=mission_id,
            drone_id=drone_id,
            work_order_id=body.work_order_id,
            image_urls=urls,
            created_at=now,
        ))

    await db.commit()
    for p in photos:
        await db.refresh(p)
    return photos


@router.get("", response_model=List[EvidencePhotoOut], summary="List evidence photos")
async def list_evidence(
    order_id: Optional[str] = Query(None),
    mission_id: Optional[str] = Query(None),
    drone_id: Optional[str] = Query(None),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_async_db),
):
    if not any([order_id, mission_id, drone_id]):
        raise HTTPException(status_code=400, detail="Provide order_id, mission_id or drone_id")

    q = select(EvidencePhoto)
    if order_id:
        q = q.where(EvidencePhoto.order_id == order_id)
    if mission_id:
        q = q.where(EvidencePhoto.mission_id == mission_id)
    if drone_id:
        q = q.where(EvidencePhoto.drone_id == drone_id)

    if user.role == UserRole.CUSTOMER:
        # Customer chỉ xem ảnh các khâu công khai của đơn của chính mình
        if not order_id:
            raise HTTPException(status_code=400, detail="order_id is required")
        order = await db.get(Order, order_id)
        if not order or str(order.customer_id) != str(user.id):
            raise HTTPException(status_code=404, detail="Order not found")
        visible = [s for s, (_, vis, _) in EVIDENCE_STAGES.items() if vis]
        q = q.where(EvidencePhoto.stage.in_(visible))

    q = q.order_by(EvidencePhoto.created_at.asc()).limit(200)
    return (await db.execute(q)).scalars().all()
