"""Bảo vệ drone chỉ-quan-sát (bảng drone_observation_only).

Drone trong bảng này chỉ dùng để hiển thị telemetry thật từ Pi. Hệ thống không được:
dispatch / tạo mission, lắp pin, tạo work order / cảnh báo / lịch bảo trì, đổi trạng thái, hub hay xoá drone.

Tầng API dùng ensure_drone_not_observation_only() để trả lỗi 409 rõ ràng.
Tầng DB (install_observation_only_guards) chặn mọi đường khác, kể cả worker và script SQL thô.
"""
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.modules.iot_telemetry.models import DroneObservationOnly


async def is_observation_only(db: AsyncSession, drone_id: str | None) -> bool:
    if not drone_id:
        return False
    return (await db.get(DroneObservationOnly, str(drone_id))) is not None


async def ensure_drone_not_observation_only(db: AsyncSession, drone_id: str | None) -> None:
    if await is_observation_only(db, drone_id):
        raise HTTPException(
            status_code=409,
            detail=f"Drone {drone_id} is an observation-only IoT drone; it cannot be modified or used in operations.",
        )


# Bảng có cột drone_id mà nghiệp vụ ghi vào (không gồm bảng IoT và bảng thống kê).
_GUARDED_CHILD_TABLES = ("missions", "batteries", "work_orders", "maintenance_alerts", "maintenance_schedules")

_GUARD_SQL = [
    # 1) Đóng băng dòng drones: mọi UPDATE (kể cả UPDATE hàng loạt của worker/script) giữ nguyên giá trị cũ.
    """
    CREATE OR REPLACE FUNCTION observation_only_freeze_drone() RETURNS trigger AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM drone_observation_only o WHERE o.drone_id = OLD.id) THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_observation_only_freeze_drone ON drones",
    """
    CREATE TRIGGER trg_observation_only_freeze_drone
    BEFORE UPDATE ON drones FOR EACH ROW EXECUTE FUNCTION observation_only_freeze_drone()
    """,
    # 2) Không xoá được drone chỉ-quan-sát (phải xoá khỏi drone_observation_only trước).
    """
    CREATE OR REPLACE FUNCTION observation_only_block_drone_delete() RETURNS trigger AS $$
    BEGIN
        IF EXISTS (SELECT 1 FROM drone_observation_only o WHERE o.drone_id = OLD.id) THEN
            RAISE EXCEPTION 'Drone % is observation-only and cannot be deleted', OLD.id;
        END IF;
        RETURN OLD;
    END;
    $$ LANGUAGE plpgsql
    """,
    "DROP TRIGGER IF EXISTS trg_observation_only_block_drone_delete ON drones",
    """
    CREATE TRIGGER trg_observation_only_block_drone_delete
    BEFORE DELETE ON drones FOR EACH ROW EXECUTE FUNCTION observation_only_block_drone_delete()
    """,
    # 3) Bỏ qua (không lỗi) mọi dòng nghiệp vụ gắn vào drone chỉ-quan-sát, để INSERT ... SELECT hàng loạt
    #    của worker vẫn chạy cho các drone khác.
    """
    CREATE OR REPLACE FUNCTION observation_only_skip_child_row() RETURNS trigger AS $$
    BEGIN
        IF NEW.drone_id IS NOT NULL
           AND EXISTS (SELECT 1 FROM drone_observation_only o WHERE o.drone_id = NEW.drone_id) THEN
            IF TG_OP = 'UPDATE' THEN
                RETURN OLD;
            END IF;
            RETURN NULL;
        END IF;
        RETURN NEW;
    END;
    $$ LANGUAGE plpgsql
    """,
]
for _table in _GUARDED_CHILD_TABLES:
    _GUARD_SQL.append(f"DROP TRIGGER IF EXISTS trg_observation_only_skip_{_table} ON {_table}")
    _GUARD_SQL.append(
        f"CREATE TRIGGER trg_observation_only_skip_{_table} BEFORE INSERT OR UPDATE ON {_table} "
        f"FOR EACH ROW EXECUTE FUNCTION observation_only_skip_child_row()"
    )


async def install_observation_only_guards(conn: AsyncConnection) -> None:
    """Idempotent: gọi lúc khởi động (sau create_all)."""
    for stmt in _GUARD_SQL:
        await conn.execute(text(stmt))
