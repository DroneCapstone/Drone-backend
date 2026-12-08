"""Telemetry thật từ companion computer (Raspberry Pi) gắn trên drone.

Tách riêng khỏi telemetry giả lập của missions: chỉ nhận dữ liệu do Pi đọc từ autopilot (MAVLink).
"""
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database.db import Base


class DroneIotLatest(Base):
    """Bản tin mới nhất của mỗi drone (1 dòng / drone, upsert mỗi lần Pi gửi)."""

    __tablename__ = "drone_iot_latest"

    drone_id: Mapped[str] = mapped_column(String(50), ForeignKey("drones.id", ondelete="CASCADE"), primary_key=True)
    device_id: Mapped[str] = mapped_column(String(100), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    battery_voltage_v: Mapped[float | None] = mapped_column(Float, nullable=True)
    battery_current_a: Mapped[float | None] = mapped_column(Float, nullable=True)
    battery_remaining_pct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    battery_consumed_mah: Mapped[float | None] = mapped_column(Float, nullable=True)
    battery_cell_voltages_v: Mapped[list | None] = mapped_column(JSON, nullable=True)
    battery_temperature_c: Mapped[float | None] = mapped_column(Float, nullable=True)

    gps_fix_type: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gps_satellites: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gps_hdop: Mapped[float | None] = mapped_column(Float, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    altitude_msl_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    relative_altitude_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    ground_speed_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    heading_deg: Mapped[float | None] = mapped_column(Float, nullable=True)

    armed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    system_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    flight_mode: Mapped[int | None] = mapped_column(Integer, nullable=True)
    autopilot_sysid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    heartbeat_age_s: Mapped[float | None] = mapped_column(Float, nullable=True)


class DroneIotHistory(Base):
    """Lịch sử rút gọn (tối đa 1 dòng / HISTORY_INTERVAL_S giây / drone) để vẽ biểu đồ pin và vệt GPS."""

    __tablename__ = "drone_iot_history"
    __table_args__ = (Index("idx_drone_iot_history_drone_time", "drone_id", "received_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    drone_id: Mapped[str] = mapped_column(String(50), ForeignKey("drones.id", ondelete="CASCADE"), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    battery_voltage_v: Mapped[float | None] = mapped_column(Float, nullable=True)
    battery_current_a: Mapped[float | None] = mapped_column(Float, nullable=True)
    battery_remaining_pct: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gps_fix_type: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gps_satellites: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    relative_altitude_m: Mapped[float | None] = mapped_column(Float, nullable=True)


class DroneObservationOnly(Base):
    """Drone chỉ-quan-sát (vd S550-07 gắn Pi): chỉ hiển thị telemetry, không tham gia dispatch/bảo trì/thống kê.

    Được bảo vệ ở 2 tầng:
    - API: app.modules.iot_telemetry.protection.ensure_drone_not_observation_only (trả 409).
    - DB: trigger trong db_guards.sql (đóng băng dòng drones, chặn mission/battery/work order gắn vào drone).
    Bỏ bảo vệ: xoá dòng tương ứng khỏi bảng này.
    """

    __tablename__ = "drone_observation_only"

    drone_id: Mapped[str] = mapped_column(String(50), ForeignKey("drones.id"), primary_key=True)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
