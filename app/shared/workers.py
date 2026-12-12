import asyncio
from datetime import datetime, timedelta, timezone
from app.core.timezone import get_vn_naive_datetime, get_vn_datetime
from sqlalchemy import select, and_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from app.modules.missions.models import Mission, MissionStatus, MissionLeg, MissionLegStatus, HandlingStatus, TelemetryLog, Incident, IncidentStatus, IncidentSeverity
from app.modules.system.models import Notification, NotificationType
from app.modules.auth.models import User, ROLE_NAME_TO_ID
from app.shared.roles import UserRole
from app.modules.fleet.models import MaintenanceAlert


async def _slog(db: AsyncSession, source: str, event: str, msg: str,
                level: str = "INFO", details: dict | None = None) -> None:
    """Ghi system log — wrapper ngắn gọn dùng trong workers."""
    try:
        from app.modules.system.service import log_system_event
        await log_system_event(db, source=source, event=event,
                               message=msg, level=level, details=details)
    except Exception:
        pass

async def get_operator_ids(db: AsyncSession) -> list[str]:
    operator_role_id = ROLE_NAME_TO_ID.get(UserRole.OPERATOR, "OPERATOR")
    result = await db.execute(
        select(User.id).where(and_(User.role_id == operator_role_id, User.is_active == True))
    )
    return list(result.scalars().all())


async def get_admin_ids(db: AsyncSession) -> list[str]:
    admin_role_id = ROLE_NAME_TO_ID.get(UserRole.ADMIN, "ADMIN")
    result = await db.execute(
        select(User.id).where(and_(User.role_id == admin_role_id, User.is_active == True))
    )
    return list(result.scalars().all())


async def get_operator_and_admin_ids(db: AsyncSession) -> list[str]:
    """Trả về danh sách hợp nhất (không trùng) các Operator & Admin đang active."""
    op_ids = await get_operator_ids(db)
    adm_ids = await get_admin_ids(db)
    return list(dict.fromkeys(list(op_ids) + list(adm_ids)))

async def get_technician_ids(db: AsyncSession) -> list[str]:
    technician_role_id = ROLE_NAME_TO_ID.get(UserRole.TECHNICIAN)
    if not technician_role_id:
        return []
    result = await db.execute(
        select(User.id).where(and_(User.role_id == technician_role_id, User.is_active == True))
    )
    return result.scalars().all()

async def run_approval_deadline_watcher(db: AsyncSession):
    """
    Worker 1: Quản lý đếm ngược (Approval Deadline Watcher)
    Tự động hủy các chuyến bay chưa được duyệt khi đã quá giờ scheduled_time.
    """
    from datetime import timedelta
    now = get_vn_naive_datetime()
    overdue_cutoff = now - PICKUP_CANCEL_AFTER   # cùng mốc 5 ngày với nhắc nhận hàng / email
    result = await db.execute(
        select(Mission).where(
            and_(
                Mission.status == MissionStatus.SCHEDULED,
                Mission.scheduled_time <= overdue_cutoff
            )
        )
    )
    overdue_missions = result.scalars().all()
    
    if not overdue_missions:
        return

    operator_ids = await get_operator_ids(db)
    
    for mission in overdue_missions:
        mission.status = MissionStatus.CANCELLED
        
        # Notify Customer
        if mission.customer_id:
            db.add(Notification(
                user_id=mission.customer_id,
                title="Mission Cancelled",
                message=f"Your mission #{mission.id} has been cancelled due to exceeding the approval deadline.",
                notifications_type=NotificationType.MISSION_STATUS,
                mission_id=str(mission.id),
                created_at=now
            ))
            
        # Notify Operators
        for op_id in operator_ids:
            db.add(Notification(
                user_id=op_id,
                title="Overdue Mission Cancelled",
                message=f"Mission #{mission.id} was automatically cancelled due to exceeding the approval deadline.",
                notifications_type=NotificationType.MISSION_STATUS,
                mission_id=str(mission.id),
                created_at=now
            ))
            
    await db.commit()


async def run_telemetry_signal_loss_watcher(db: AsyncSession):
    """
    Worker 2: Quét log telemetry, phát hiện mất tín hiệu quá 10s, tạo Incident HIGH + MaintenanceAlert và gửi Notification cho Operator & Admin.
    """
    now = get_vn_naive_datetime()
    now_tz = get_vn_datetime()
    threshold_time = now - timedelta(seconds=10)
    
    # Tìm các chuyến bay thực sự đang trên không (bỏ qua drone đã đáp Hub AT_HUB / CANNOT_CONTINUE)
    flying_missions_result = await db.execute(
        select(Mission).where(
            and_(
                Mission.status == MissionStatus.FLYING,
                or_(
                    Mission.handling_status.is_(None),
                    Mission.handling_status == HandlingStatus.INCOMING,
                ),
            )
        )
    )
    flying_missions = flying_missions_result.scalars().all()

    if not flying_missions:
        return

    # Batch-fetch chặng đang bay (IN_PROGRESS) để tránh báo giả SIGNAL LOSS ngay khi vừa Dispatch chặng mới từ Relay Hub
    flying_mids = [m.id for m in flying_missions]
    leg_grace_cutoff = now - timedelta(seconds=35)
    active_legs_res = await db.execute(
        select(MissionLeg.mission_id, MissionLeg.started_at)
        .where(
            and_(
                MissionLeg.mission_id.in_(flying_mids),
                MissionLeg.status == MissionLegStatus.IN_PROGRESS,
            )
        )
    )
    active_leg_started_by_mid: dict = {}
    for mid, started_at in active_legs_res.all():
        if started_at is not None:
            prev = active_leg_started_by_mid.get(mid)
            if prev is None or started_at > prev:
                active_leg_started_by_mid[mid] = started_at

    # Batch-fetch log telemetry mới nhất cho tất cả flying_missions trong 1 câu SQL (diệt N+1)
    latest_logs_res = await db.execute(
        select(TelemetryLog)
        .distinct(TelemetryLog.mission_id)
        .where(TelemetryLog.mission_id.in_(flying_mids))
        .order_by(TelemetryLog.mission_id, TelemetryLog.timestamp.desc())
    )
    latest_log_by_mid = {lg.mission_id: lg for lg in latest_logs_res.scalars().all()}

    stale_missions = []
    for m in flying_missions:
        if m.id not in latest_log_by_mid:
            continue
        leg_started = active_leg_started_by_mid.get(m.id) or m.departed_at or m.start_time
        # Grace period 35s sau khi vừa cất cánh chặng mới (đặc biệt chặng 2 từ Relay Hub):
        # simulator cần vài giây khởi tạo trước khi ghi điểm TelemetryLog đầu tiên của chặng mới,
        # tránh đọc nhầm log cũ của chặng trước rồi báo giả [SIGNAL LOSS] ngay tại Relay Hub.
        if leg_started is not None:
            leg_started_naive = leg_started.replace(tzinfo=None) if getattr(leg_started, "tzinfo", None) else leg_started
            if leg_started_naive > leg_grace_cutoff:
                continue
        if latest_log_by_mid[m.id].timestamp < threshold_time:
            stale_missions.append((m, latest_log_by_mid[m.id]))
    if not stale_missions:
        return

    stale_mids = [str(m.id) for m, _ in stale_missions]
    existing_alert_mids = set((await db.execute(
        select(MaintenanceAlert.mission_id).where(
            and_(
                MaintenanceAlert.mission_id.in_(stale_mids),
                MaintenanceAlert.source == "Incident",
                MaintenanceAlert.title.in_([
                    "Telemetry signal lost (>10s)",
                    "Signal lost for over 3s",
                    "Mất tín hiệu quá 3s",
                ]),
                MaintenanceAlert.status.in_(["Pending", "PENDING"]),
            )
        )
    )).scalars().all())

    missions_to_alert = [(m, lg) for m, lg in stale_missions if str(m.id) not in existing_alert_mids]
    if not missions_to_alert:
        return

    recipient_ids = await get_operator_and_admin_ids(db)
    dirty = False

    for mission, latest_log in missions_to_alert:
        existing_inc_res = await db.execute(
            select(Incident).where(
                and_(
                    Incident.mission_id == str(mission.id),
                    Incident.status.in_([IncidentStatus.OPEN, IncidentStatus.INVESTIGATING]),
                )
            ).limit(1)
        )
        inc = existing_inc_res.scalars().first()
        if not inc:
            inc = Incident(
                mission_id=str(mission.id),
                drone_id=str(mission.drone_id) if mission.drone_id else None,
                reporter_id=mission.operator_id,
                severity=IncidentSeverity.HIGH,
                description=(
                    f"[SIGNAL LOSS] Telemetry signal lost for Mission #{mission.id} "
                    f"(Drone #{mission.drone_id}) since {latest_log.timestamp} at "
                    f"({latest_log.latitude:.5f}, {latest_log.longitude:.5f})."
                ),
                status=IncidentStatus.OPEN,
                reported_at=now_tz,
                requires_technical_inspection=True,
            )
            db.add(inc)
            await db.flush()

        alert = MaintenanceAlert(
            drone_id=mission.drone_id,
            source="Incident",
            incident_id=inc.id,
            mission_id=str(mission.id),
            title="Telemetry signal lost (>10s)",
            description=(
                f"SIGNAL LOSS ALERT #{inc.id}\n"
                f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                f"Drone: {mission.drone_id}\n"
                f"Mission: {mission.id}\n"
                f"Order: {mission.order_id}\n"
                f"Signal lost at: {latest_log.timestamp if 'latest_log' in locals() else 'Unknown'}\n"
                f"Loss duration: >10 seconds (Critical threshold exceeded)\n"
                f"\nINCIDENT ANALYSIS:\n"
                f"Complete telemetry signal loss - drone may be damaged or crashed.\n"
                f"Last known location: GPS ({latest_log.latitude}, {latest_log.longitude}) if available\n"
                f"\nIMMEDIATE ACTIONS:\n"
                f"✓ Locate and visually inspect drone at last known position\n"
                f"✓ Check for physical damage, battery leaks, water damage\n"
                f"✓ Test telemetry module and antenna connections\n"
                f"✓ Verify receiver pairing and signal strength\n"
                f"✓ Update telemetry firmware if needed\n"
                f"✓ Replace telemetry module if defective\n"
                f"\nDrone grounded pending inspection and repair."
            ),
            status="Pending",
            created_at=now
        )
        db.add(alert)
        await db.flush()
        dirty = True

        # Thông báo khẩn tới toàn bộ Operator & Admin
        for uid in recipient_ids:
            db.add(Notification(
                user_id=uid,
                title="Drone Signal Loss Alert",
                message=(
                    f"Mission #{mission.id} (Drone #{mission.drone_id}) has lost telemetry signal "
                    f"for over 10 seconds! Last contact: {latest_log.timestamp}."
                ),
                notifications_type=NotificationType.SYSTEM_ALERT,
                mission_id=str(mission.id),
                drone_id=str(mission.drone_id) if mission.drone_id else None,
                reference_id=str(inc.id),
                created_at=now_tz
            ))

    if dirty:
        await db.commit()


async def run_battery_charging_simulation(db: AsyncSession):
    """
    Worker 3: Giả lập trạm sạc tự động tại Hub theo thuật toán CC-CV.
    
    Lý do áp dụng thuật toán CC-CV thay vì sạc tuyến tính (Linear Charging):
    - Sạc tuyến tính (vd: cộng đều đặn 20% mỗi chu kỳ cho đến khi đầy) là phi thực tế với đặc tính vật lý của pin Li-Po/Li-ion.
    - Trong thực tế, để chống cháy nổ và bảo vệ cell pin, hệ thống quản lý pin (BMS) áp dụng CC-CV:
      1. Giai đoạn CC (Constant Current): Từ 0-80%, dòng điện được bơm tối đa, mức pin (SoC) tăng tuyến tính rất nhanh.
      2. Giai đoạn CV (Constant Voltage): Từ 80-100%, điện áp giữ cố định, dòng điện phải giảm dần theo hàm mũ, 
         làm cho tốc độ sạc chậm lại đáng kể khi tiến gần về 100% (Trickle charge).
    - Việc áp dụng mô hình toán học này vào phần mềm giúp Digital Twin của hệ thống Drone mô phỏng chính xác
      khoảng thời gian chết (downtime), giúp AI điều phối quyết định việc lấy pin 85% đi bay ngay thay vì đợi sạc đầy 100%.
    """
    from app.modules.fleet.models import Battery, batteries_status
    
    # Tìm các pin đang ở Hub (drone_id IS NULL), đang ACTIVE và pin chưa đầy
    result = await db.execute(
        select(Battery).where(
            and_(
                Battery.current_hub_id.isnot(None),
                Battery.drone_id.is_(None),
                Battery.status == batteries_status.ACTIVE,
                Battery.charge_level_pct < 100
            )
        )
    )
    charging_batteries = result.scalars().all()
    
    if not charging_batteries:
        return
        
    for battery in charging_batteries:
        current_charge = battery.charge_level_pct if battery.charge_level_pct is not None else 0
        
        if current_charge < 80:
            # Giai đoạn 1 (CC): Sạc nhanh tuyến tính thực tế theo chu kỳ 5 phút (+6% mỗi chu kỳ)
            new_charge = current_charge + 6
        else:
            # Giai đoạn 2 (CV): Sạc chậm dần theo hàm mũ (Exponential decay)
            # Delta_SoC = 0.2 * (100 - SoC_current), tối thiểu +1% mỗi chu kỳ
            new_charge = current_charge + max(1.0, 0.2 * (100 - current_charge))
            
        # Làm tròn số và chặn trần tối đa ở 100%
        battery.charge_level_pct = min(round(new_charge), 100)
        battery.update_at = datetime.now(timezone.utc)

        # Ghi nhận thời điểm pin được sạc đầy 100% (lần cuối cùng)
        if battery.charge_level_pct >= 100:
            battery.last_charged_at = datetime.now(timezone.utc)
        
    await db.commit()


# ── Hằng số cấu hình cho nhắc nhận hàng ────────────────────────────
PICKUP_REMINDER_REF = "PICKUP_REMINDER"          # Marker để nhận diện thông báo nhắc (dedup)
PICKUP_REMINDER_INTERVAL = timedelta(hours=5)    # Cứ mỗi 5 tiếng nhắc 1 lần
PICKUP_CANCEL_AFTER = timedelta(days=5)          # Quá 5 ngày không nhận thì hủy


def _as_naive_utc(dt: datetime | None) -> datetime | None:
    """
    Chuẩn hóa datetime về naive UTC để so sánh nhất quán.
    - Cột arrived_at là DateTime (không timezone) -> naive.
    - Cột notifications.created_at là DateTime(timezone=True) -> có thể trả về aware.
    So sánh naive với aware sẽ raise TypeError, nên phải quy về cùng dạng.
    """
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


async def run_pickup_reminder_watcher(db: AsyncSession):
    """
    Worker: Nhắc customer tới nhận hàng và tự hủy khi quá hạn.

    Quét các kiện hàng drone đã chở tới Hub đích nhưng khách CHƯA tới nhận
    (arrived_at đã set, arrival_confirmed_at còn trống, mission chưa bị hủy/hoàn tất).

    Với mỗi kiện, tính thời gian chờ kể từ arrived_at:
    - Nếu >= 5 ngày: tự hủy chuyến (status = CANCELLED) và thông báo cho Customer + Operators.
    - Ngược lại: cứ mỗi 5 tiếng gửi 1 thông báo nhắc cho Customer.
      Chống spam theo "Cách B": không thêm cột DB, mà truy vấn bảng notifications tìm
      thông báo nhắc gần nhất của kiện (reference_id == PICKUP_REMINDER_REF); chỉ gửi
      thông báo mới nếu đã đủ 5 tiếng kể từ lần nhắc gần nhất (hoặc kể từ arrived_at nếu chưa nhắc lần nào).
    """
    now = get_vn_naive_datetime()

    # Lấy các kiện đang chờ khách tới nhận (drone đã đáp hub đích: arrived_at != None, khách chưa nhận: arrival_confirmed_at == None)
    # Kiện đang chờ người nhận tới lấy = đơn DELIVERED_TO_HUB (technician đã xác nhận hàng tại hub đích)
    # và mission chưa hoàn tất/hủy. (arrival_confirmed_at được set ngay khi technician xác nhận nên không dùng làm điều kiện lọc.)
    from app.modules.missions.models import Order as _PickupOrder, OrderStatus as _PickupOrderStatus
    result = await db.execute(
        select(Mission)
        .join(_PickupOrder, _PickupOrder.id == Mission.order_id)
        .where(
            and_(
                Mission.arrived_at.is_not(None),
                _PickupOrder.status == _PickupOrderStatus.DELIVERED_TO_HUB,
                Mission.status.notin_([
                    MissionStatus.CANCELLED,
                    MissionStatus.MISSION_COMPLETED,
                    MissionStatus.INCIDENT_RETURN,
                    MissionStatus.FAILED,
                ]),
            )
        )
    )
    waiting_missions = result.scalars().all()

    if not waiting_missions:
        return

    operator_ids = await get_operator_ids(db)

    for mission in waiting_missions:
        arrived_at = _as_naive_utc(mission.arrival_confirmed_at or mission.arrived_at)
        if arrived_at is None:
            continue

        waited = now - arrived_at

        # ── Vế 1: Quá 5 ngày -> hủy hàng ──────────────────────────
        if waited >= PICKUP_CANCEL_AFTER:
            mission.status = MissionStatus.CANCELLED
            mission.handling_status = None

            if mission.order_id:
                from app.modules.missions.models import Order, OrderStatus
                order_obj = await db.get(Order, mission.order_id)
                if order_obj:
                    order_obj.status = OrderStatus.CANCELLED
                    order_obj.cancelled_at = now
                    order_obj.updated_at = now

            # Notify Customer
            if mission.customer_id:
                db.add(Notification(
                    user_id=mission.customer_id,
                    title="Package Cancelled",
                    message=(
                        f"The package for mission #{mission.id} has been cancelled because the recipient did not "
                        f"pick it up within 5 days of arrival at the Hub."
                    ),
                    notifications_type=NotificationType.MISSION_STATUS,
                    mission_id=str(mission.id),
                    created_at=now,
                ))

            # Notify Operators
            for op_id in operator_ids:
                db.add(Notification(
                    user_id=op_id,
                    title="Unclaimed Package Cancelled",
                    message=(
                        f"Mission #{mission.id} was automatically cancelled because the recipient did not "
                        f"pick up the package within 5 days."
                    ),
                    notifications_type=NotificationType.MISSION_STATUS,
                    mission_id=str(mission.id),
                    created_at=now,
                ))
            continue

        # ── Vế 2: Chưa tới 5 ngày -> nhắc mỗi 5 tiếng ─────────────
        # Không có customer thì không có ai để nhắc
        if not mission.customer_id:
            continue

        # Cách B: tìm thông báo nhắc gần nhất của kiện này
        last_reminder_result = await db.execute(
            select(Notification)
            .where(
                and_(
                    Notification.mission_id == str(mission.id),
                    Notification.reference_id == PICKUP_REMINDER_REF,
                )
            )
            .order_by(Notification.created_at.desc())
            .limit(1)
        )
        last_reminder = last_reminder_result.scalar_one_or_none()

        # Mốc tính 5 tiếng: lần nhắc gần nhất, hoặc arrived_at nếu chưa nhắc lần nào
        anchor = _as_naive_utc(last_reminder.created_at) if last_reminder else arrived_at

        if now - anchor >= PICKUP_REMINDER_INTERVAL:
            # Nhắc người NHẬN (recipient) qua email; sender chỉ nhận thông báo trạng thái.
            if mission.order_id:
                try:
                    from app.modules.missions.models import Order as _Order
                    from app.modules.system.models import Hub as _Hub
                    from app.core.email import hub_info as _hub_info, send_hub_arrival_email
                    from app.core.config import settings as _settings
                    _ord = await db.get(_Order, mission.order_id)
                    if _ord and _ord.receiver_email:
                        _hub = await db.get(_Hub, _ord.destination_hub_id) if _ord.destination_hub_id else None
                        await send_hub_arrival_email(
                            to_email=_ord.receiver_email,
                            order_id=_ord.id,
                            hub_name=_hub.name if _hub else None,
                            frontend_url=_settings.FRONTEND_URL,
                            hub=_hub_info(_hub),
                            arrived_at=mission.arrived_at.strftime('%H:%M %d/%m/%Y') if mission.arrived_at else None,
                            reminder=True,
                            receiver_name=_ord.receiver_name,
                            receiver_phone=_ord.receiver_phone,
                        )
                except Exception as _e:
                    print(f"[PICKUP_REMINDER] Failed to email recipient: {_e}")

            db.add(Notification(
                user_id=mission.customer_id,
                title="Recipient Has Not Picked Up the Package",
                message=(
                    f"The package for mission #{mission.id} is waiting at the destination Hub. "
                    f"We have reminded the recipient by email. The order will be automatically cancelled "
                    f"5 days after arriving at the Hub if it is not picked up."
                ),
                notifications_type=NotificationType.MISSION_STATUS,
                reference_id=PICKUP_REMINDER_REF,
                mission_id=str(mission.id),
                created_at=now,
            ))

    await db.commit()


# ── Hằng số cho Aging Priority ──────────────────────────────────────
from app.modules.missions.models import DeliveryMode as _DeliveryMode

# Mốc 3 giờ kể từ lúc đặt đơn: đơn NORMAL chưa có mission -> Aging Priority.
# Dùng chung cho run_aging_priority_watcher, run_deadline_alert_watcher, run_critical_order_notifier.
AGING_PRIORITY_AFTER = timedelta(hours=3)
AGING_REF_PREFIX = "AGING_PRIORITY"


def _effective_aging_deadline(order) -> datetime | None:
    """aging_deadline đã lưu, hoặc created_at + 3h (đơn NORMAL cũ chưa có aging_deadline)."""
    if getattr(order, "aging_deadline", None):
        return order.aging_deadline
    if order.delivery_mode == _DeliveryMode.NORMAL and order.created_at:
        return order.created_at + AGING_PRIORITY_AFTER
    return None


def _is_aging_priority(order, now: datetime) -> bool:
    """Đơn đang ở diện Aging Priority (đã gắn cờ, hoặc đã qua mốc 3h)."""
    if order.is_aging_priority:
        return True
    deadline = _effective_aging_deadline(order)
    return bool(deadline and deadline <= now and order.delivery_mode == _DeliveryMode.NORMAL)


async def run_aging_priority_watcher(db: AsyncSession):
    """
    Worker định kỳ (15 phút/lần):
    Tự động đánh dấu Aging Priority cho đơn NORMAL khi sắp hết hạn lưu kho (now >= aging_deadline).

    Logic:
    - Quét các đơn NORMAL đang ở trạng thái chờ gom chuyến/xử lý (PENDING, AWAITING_DROP_OFF, AT_HUB)
      chưa có mission và is_aging_priority=False.
    - Nếu now >= aging_deadline → set is_aging_priority=True + notify Customer & tất cả Operators.
    - Đơn có is_aging_priority=True được cộng điểm ưu tiên lên 50.0 (ngang Express) và gán trạng thái URGENT.
    """
    from app.modules.missions.models import Order, OrderStatus, Mission

    now = get_vn_naive_datetime()

    # Lấy đơn NORMAL đủ điều kiện nâng cấp
    result = await db.execute(
        select(Order).where(
            and_(
                Order.delivery_mode == _DeliveryMode.NORMAL,
                Order.status.in_([
                    OrderStatus.PENDING,
                    OrderStatus.AWAITING_DROP_OFF,
                    OrderStatus.AT_HUB,
                ]),
                Order.is_aging_priority == False,     # noqa: E712
                or_(
                    Order.aging_deadline <= now,
                    and_(Order.aging_deadline.is_(None), Order.created_at <= now - AGING_PRIORITY_AFTER),
                ),
            )
        )
    )
    normal_orders = result.scalars().all()

    if not normal_orders:
        return

    operator_ids = await get_operator_ids(db)

    for order in normal_orders:
        # Kiểm tra đơn này đã có mission chưa (nếu đã có thì không cần notify)
        mission_check = await db.execute(
            select(Mission).where(Mission.order_id == order.id).limit(1)
        )
        if mission_check.scalar_one_or_none():
            # Đã có mission → bỏ qua, không cần Aging Priority
            continue

        # Nâng cấp lên Aging Priority
        order.is_aging_priority = True
        order.updated_at = now
        ref_id = f"{AGING_REF_PREFIX}_{order.id}"

        # Notify Customer
        if order.customer_id:
            db.add(Notification(
                user_id=order.customer_id,
                title="Your Order Has Been Prioritized",
                message=(
                    f"Order #{order.id} has been waiting 3 hours without a flight, so it has been "
                    f"upgraded to Aging Priority to be scheduled as soon as possible."
                ),
                notifications_type=NotificationType.MISSION_STATUS,
                reference_id=ref_id,
                created_at=now,
            ))

        # Notify Operators — cần lên lịch bay gấp
        for op_id in operator_ids:
            db.add(Notification(
                user_id=op_id,
                title="Aging Priority: Urgent Flight Scheduling Required",
                message=(
                    f"Order #{order.id} (NORMAL mode) has waited 3 hours and reached Aging Priority. "
                    f"Delivery deadline: {order.estimated_window_end.strftime('%H:%M %d/%m') if order.estimated_window_end else 'N/A'}. "
                    f"Please schedule a mission immediately to avoid SLA breach."
                ),
                notifications_type=NotificationType.MISSION_STATUS,
                reference_id=ref_id,
                created_at=now,
            ))

    await db.commit()



# ── Critical Order Notification ──────────────────────────────────────

CRITICAL_NOTIF_INTERVAL_HOURS = 1   # gửi lại mỗi 1h nếu vẫn Critical

async def run_critical_order_notifier(db: AsyncSession):
    """
    Worker: Quét các đơn CRITICAL (Slack <= 0, chưa có Mission) và thông báo cho Operator + Customer.

    Chạy mỗi 15 phút trong realtime cron.
    Dedup: chỉ gửi lại nếu đã qua CRITICAL_NOTIF_INTERVAL_HOURS kể từ lần thông báo gần nhất.
    Không ảnh hưởng đơn đã có Mission đang hoạt động.
    """
    from app.modules.missions.models import Order, OrderStatus, Mission
    from app.modules.auth.models import User, ROLE_NAME_TO_ID
    from app.shared.roles import UserRole as _Role

    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Lấy đơn AT_HUB, PENDING hoặc trạng thái chờ, chưa bị hủy
    actionable_statuses = [OrderStatus.AT_HUB, OrderStatus.PENDING, OrderStatus.AWAITING_DROP_OFF]
    result = await db.execute(
        select(Order).where(
            and_(
                Order.status.in_(actionable_statuses),
                Order.estimated_window_end.isnot(None),
                Order.estimated_window_end <= now,  # đã quá customer_deadline
            )
        )
    )
    overdue_orders = result.scalars().all()

    if not overdue_orders:
        return

    # Lọc đơn đã có Mission active → bỏ qua
    overdue_ids = [o.id for o in overdue_orders]
    active_mission_result = await db.execute(
        select(Mission.order_id).where(
            and_(
                Mission.order_id.in_(overdue_ids),
                Mission.status.in_([
                    MissionStatus.SCHEDULED,
                    MissionStatus.FLYING,
                ])
            )
        )
    )
    has_mission_ids = {row[0] for row in active_mission_result.all() if row[0]}

    critical_orders = [o for o in overdue_orders if o.id not in has_mission_ids]
    if not critical_orders:
        return

    # Lấy Operator IDs
    operator_ids = await get_operator_ids(db)
    cutoff = now - timedelta(hours=CRITICAL_NOTIF_INTERVAL_HOURS)

    for order in critical_orders:
        # Dedup: kiểm tra đã gửi thông báo Critical trong khoảng time gần nhất chưa
        existing = await db.execute(
            select(Notification)
            .where(
                and_(
                    Notification.reference_id == f"CRITICAL_{order.id}",
                    Notification.created_at >= cutoff,
                )
            )
            .limit(1)
        )
        if existing.scalar_one_or_none():
            continue  # đã gửi gần đây → bỏ qua

        overdue_mins = round((now - order.estimated_window_end).total_seconds() / 60.0, 0)
        d_mode = order.delivery_mode.value if hasattr(order.delivery_mode, "value") else str(order.delivery_mode or "UNKNOWN")

        aging = _is_aging_priority(order, now)
        aging_tag = " [AGING PRIORITY]" if aging else ""

        # Notify Operators
        for op_id in operator_ids:
            db.add(Notification(
                user_id=op_id,
                title=f"CRITICAL{aging_tag} — Order #{order.id} overdue by {int(overdue_mins)} mins",
                message=(
                    f"Order #{order.id} ({d_mode}) is overdue for delivery by {int(overdue_mins)} mins "
                    f"with no Mission assigned."
                    + (" It passed the 3-hour mark and is already at Aging Priority." if aging else "")
                    + " Schedule a flight immediately!"
                ),
                notifications_type=NotificationType.MISSION_STATUS,
                mission_id=str(order.id),
                reference_id=f"CRITICAL_{order.id}",
                created_at=now,
            ))

        # Notify Customer
        if order.customer_id:
            db.add(Notification(
                user_id=order.customer_id,
                title="Your Order Is Delayed",
                message=(
                    f"Your order #{order.id} is taking longer than expected. "
                    + ("It has already been given Aging Priority. " if aging else "")
                    + "Our team is handling this urgently and will update you as soon as possible."
                ),
                notifications_type=NotificationType.MISSION_STATUS,
                mission_id=str(order.id),
                reference_id=f"CRITICAL_{order.id}",
                created_at=now,
            ))

    await db.commit()


# ── Deadline Alert Watcher ────────────────────────────────────────────
# Chạy mỗi 15 phút. Quét đơn chưa có Mission đang tiến gần hạn giao (slack <= 60 phút)
# và thông báo cho Operator + Technician để chuẩn bị.
DEADLINE_ALERT_REF_PREFIX = "DEADLINE_ALERT"
DEADLINE_ALERT_RESEND_MINS = 30   # gửi lại mỗi 30 phút nếu tình trạng không đổi


async def run_deadline_alert_watcher(db: AsyncSession):
    """
    Worker: Cảnh báo đơn hàng sắp quá hạn cho Operator và Technician.

    Điều kiện kích hoạt:
    - Đơn có trạng thái AT_HUB hoặc PENDING, chưa bị hủy.
    - estimated_window_end trong tương lai (chưa overdue — overdue đã do run_critical_order_notifier xử lý).
    - Slack (= coordination_deadline - now) <= 60 phút (MEDIUM hoặc HIGH).
    - Chưa có Mission đang hoạt động cho đơn đó.

    Dedup: chỉ gửi lại nếu >= DEADLINE_ALERT_RESEND_MINS kể từ lần gửi gần nhất.
    """
    from app.modules.missions.models import Order, OrderStatus, Mission, DeliveryMode as _DM
    import math

    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Lấy đơn chưa bị huỷ, còn trong hạn, có estimated_window_end
    result = await db.execute(
        select(Order).where(
            and_(
                Order.status.in_([OrderStatus.AT_HUB, OrderStatus.PENDING]),
                Order.estimated_window_end.isnot(None),
                Order.estimated_window_end > now,   # chưa overdue
            )
        )
    )
    pending_orders = result.scalars().all()
    if not pending_orders:
        return

    # Lọc bỏ đơn đã có Mission active
    all_ids = [o.id for o in pending_orders]
    active_ms_result = await db.execute(
        select(Mission.order_id).where(
            and_(
                Mission.order_id.in_(all_ids),
                Mission.status.in_([
                    MissionStatus.SCHEDULED,
                    MissionStatus.FLYING,
                ])
            )
        )
    )
    has_active_mission = {row[0] for row in active_ms_result.all() if row[0]}

    # Tính slack cho từng đơn (dùng công thức tương đương compute_urgency_fields)
    FLIGHT_MINS_DEFAULT = 20  # fallback nếu không tính được

    operator_ids = await get_operator_ids(db)
    technician_ids = await get_technician_ids(db)
    cutoff = now - timedelta(minutes=DEADLINE_ALERT_RESEND_MINS)

    for order in pending_orders:
        if order.id in has_active_mission:
            continue

        w_end = order.estimated_window_end
        coord_deadline = w_end - timedelta(minutes=FLIGHT_MINS_DEFAULT + 30)
        slack_mins = (coord_deadline - now).total_seconds() / 60.0

        # Chỉ cảnh báo khi MEDIUM (<=60) hoặc HIGH (<=30) — CRITICAL do worker khác xử lý
        if slack_mins > 60 or slack_mins <= 0:
            continue

        aging = _is_aging_priority(order, now)
        # Đơn đã qua mốc 3h (Aging Priority) luôn được coi là HIGH
        priority_level = "HIGH" if (slack_mins <= 30 or aging) else "MEDIUM"
        d_mode = order.delivery_mode.value if hasattr(order.delivery_mode, "value") else str(order.delivery_mode or "UNKNOWN")
        ref_id = f"{DEADLINE_ALERT_REF_PREFIX}_{order.id}"

        # Dedup: kiểm tra đã gửi trong khoảng thời gian gần nhất chưa
        existing = await db.execute(
            select(Notification)
            .where(
                and_(
                    Notification.reference_id == ref_id,
                    Notification.created_at >= cutoff,
                )
            )
            .limit(1)
        )
        if existing.scalar_one_or_none():
            continue

        slack_str = f"{int(slack_mins)} mins"
        eta_str = w_end.strftime("%H:%M %d/%m") if w_end else "N/A"

        # ── Notify Operators ─────────────────────────────────────────────────
        for op_id in operator_ids:
            db.add(Notification(
                user_id=op_id,
                title=f"[{priority_level}]{' [AGING PRIORITY]' if aging else ''} Order #{order.id} nearing deadline ({slack_str})",
                message=(
                    f"Order #{order.id} ({d_mode}) has no Mission yet"
                    f"{' and has passed the 3-hour mark (Aging Priority)' if aging else ''}. "
                    f"{slack_str} remaining before the dispatch deadline. "
                    f"Committed ETA: {eta_str}. Please schedule immediately!"
                ),
                notifications_type=NotificationType.MISSION_STATUS,
                reference_id=ref_id,
                created_at=now,
            ))
        # NOTE: Deadline alert is Operator-only — Technician notifications
        # are sent when a Mission is actually scheduled or drone arrives.

    await db.commit()


# ── Nhắc khách mang hàng tới Hub đúng hạn bàn giao (handover deadline) ───────────
HANDOVER_REMINDER_REF_PREFIX = "HANDOVER_REMINDER"
HANDOVER_REMINDER_WINDOW = timedelta(minutes=60)   # nhắc khi còn <= 60 phút tới hạn bàn giao


def _compute_handover_deadline(order) -> datetime | None:
    """handover_deadline: EXPRESS = created+3h, NORMAL = created+3h, SCHEDULED = requested-3h (VN naive)."""
    from app.modules.missions.models import DeliveryMode
    if order.delivery_mode == DeliveryMode.EXPRESS and order.created_at:
        return order.created_at + timedelta(hours=3)
    if order.delivery_mode == DeliveryMode.NORMAL and order.created_at:
        return order.created_at + timedelta(hours=3)
    if order.delivery_mode == DeliveryMode.SCHEDULED and order.requested_delivery_at:
        return order.requested_delivery_at.replace(tzinfo=None) - timedelta(hours=3)
    return None


async def run_handover_reminder_watcher(db: AsyncSession):
    """
    Worker: nhắc Customer (sender) mang hàng tới Hub gửi đúng giờ theo handover deadline.
    Chỉ nhắc đơn đã thanh toán, đang AWAITING_DROP_OFF, còn <= 60 phút tới hạn. Mỗi đơn nhắc 1 lần.
    """
    from app.modules.missions.models import Order, OrderStatus

    now = get_vn_naive_datetime()
    result = await db.execute(
        select(Order).where(Order.status == OrderStatus.AWAITING_DROP_OFF)
    )
    orders = result.scalars().all()
    if not orders:
        return

    for order in orders:
        if not order.customer_id:
            continue
        deadline = _compute_handover_deadline(order)
        if deadline is None:
            continue
        remaining = deadline - now
        if remaining > HANDOVER_REMINDER_WINDOW or remaining <= timedelta(0):
            continue

        ref_id = f"{HANDOVER_REMINDER_REF_PREFIX}_{order.id}"
        existing = await db.execute(
            select(Notification.id).where(Notification.reference_id == ref_id).limit(1)
        )
        if existing.scalar_one_or_none():
            continue

        db.add(Notification(
            user_id=str(order.customer_id),
            title=f"Please drop off Order #{order.id} at the Hub on time",
            message=(
                f"Order #{order.id} must be handed over at the origin Hub before "
                f"{deadline.strftime('%H:%M %d/%m/%Y')} ({max(int(remaining.total_seconds() // 60), 1)} minutes left). "
                f"Late drop-off may delay or cancel your flight."
            ),
            notifications_type=NotificationType.MISSION_STATUS,
            reference_id=ref_id,
            created_at=now,
        ))

    await db.commit()
