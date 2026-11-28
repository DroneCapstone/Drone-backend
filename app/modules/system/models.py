import enum
from datetime import datetime, timezone
from sqlalchemy import BigInteger, Integer, Float, String, Boolean, DateTime, Text, Enum as SAEnum, JSON, Index, text
from sqlalchemy.orm import Mapped, mapped_column
from app.database.db import Base


class NotificationType(str, enum.Enum):
    MISSION_STATUS = "Mission_Status"
    PAYMENT = "Payment"
    SYSTEM_ALERT = "System_Alert"
    AI_WARNING = "AI_Warning"
    MAINTENANCE = "Maintenance"


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        Index("idx_notifications_user_created", "user_id", "created_at"),
        Index("idx_notifications_user_unread", "user_id", postgresql_where=text("is_read = false")),
        Index("idx_notifications_ref_created", "reference_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    message: Mapped[str] = mapped_column(String, nullable=False)
    notifications_type: Mapped[NotificationType] = mapped_column(
        SAEnum(NotificationType, name="notifications_type", create_type=False, values_callable=lambda x: [e.value for e in x]),
        nullable=False,
    )
    reference_id: Mapped[str | None] = mapped_column(String, nullable=True)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    drone_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    work_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mission_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Danh sách đường dẫn ảnh minh chứng đính kèm thông báo (vd: ["/uploads/evidence/2026-11-26/abc.jpg"])
    image_urls: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Dữ liệu chi tiết chuẩn của sự kiện (xem app/shared/notification_payload.py):
    # event, order_id, mission_id, hub_name, relay_hub_name, drone_id, battery_id, work_order_id,
    # weather_evidence, checklist, proof_image_url, note
    payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class EvidencePhoto(Base):
    """Ảnh minh chứng tại từng khâu vận hành (nhận hàng, relay, hạ cánh, bảo trì...)."""
    __tablename__ = "evidence_photos"
    __table_args__ = (
        Index("idx_evidence_order", "order_id"),
        Index("idx_evidence_mission", "mission_id"),
        Index("idx_evidence_drone", "drone_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    stage: Mapped[str] = mapped_column(String(40), nullable=False)
    url: Mapped[str] = mapped_column(String, nullable=False)
    order_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    mission_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    drone_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    work_order_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    uploaded_by: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Hub(Base):
    __tablename__ = "hubs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str | None] = mapped_column(String, nullable=True)
    name: Mapped[str | None] = mapped_column(String, nullable=True)
    address: Mapped[str | None] = mapped_column(String, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

class AuditLog:
    """Đã xóa DB table — class này chỉ giữ lại để không break import cũ, không map vào DB."""
    pass


# ── Activity Logs ─────────────────────────────────────────────────
class ActivityLog(Base):
    """
    Ghi lại hành động do user khởi tạo.
    Ví dụ: LOGIN, CREATE_ORDER, APPROVE_REQUEST, CANCEL_MISSION...
    """
    __tablename__ = "activity_logs"
    __table_args__ = (
        Index("idx_activity_logs_resource_created", "resource_type", "resource_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Người thực hiện
    user_id: Mapped[str | None] = mapped_column(String, nullable=True)
    user_email: Mapped[str | None] = mapped_column(String, nullable=True)   # denorm để dễ query
    role: Mapped[str | None] = mapped_column(String, nullable=True)          # ADMIN / OPERATOR / ...
    # Hành động
    action: Mapped[str] = mapped_column(String(100), nullable=False)         # LOGIN, CREATE_ORDER, ...
    resource_type: Mapped[str | None] = mapped_column(String(100), nullable=True)  # order / mission / drone...
    resource_id: Mapped[str | None] = mapped_column(String, nullable=True)   # ID của resource bị tác động
    description: Mapped[str | None] = mapped_column(Text, nullable=True)     # Mô tả ngắn gọn
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="success")  # success / failed
    details_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # Payload bổ sung
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                  default=lambda: datetime.now(timezone.utc))


# ── System Logs ───────────────────────────────────────────────────
class SystemLog(Base):
    """
    Ghi lại sự kiện tự động của hệ thống: workers, cron jobs, lỗi nền...
    Không phải do user trực tiếp khởi tạo.
    """
    __tablename__ = "system_logs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Nguồn phát sinh
    source: Mapped[str] = mapped_column(String(100), nullable=False)   # worker name / module path
    level: Mapped[str] = mapped_column(String(20), nullable=False, default="INFO")   # INFO/WARNING/ERROR/CRITICAL
    event: Mapped[str] = mapped_column(String(100), nullable=False)    # WORKER_RUN / MISSION_AUTO_CANCEL / ...
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False,
                                                  default=lambda: datetime.now(timezone.utc))
