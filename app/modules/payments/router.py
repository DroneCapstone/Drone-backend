"""
app/modules/payments/router.py
────────────────────────────────
Payment endpoints dùng PayOS.

Endpoints:
  POST /payments/orders/{order_id}/checkout   → Tạo payment link
  GET  /payments/orders/{order_id}/status     → Kiểm tra trạng thái thanh toán
  POST /payments/webhook                      → PayOS webhook callback
  POST /payments/orders/{order_id}/cancel     → Huỷ payment link
"""

import asyncio
import hmac
import hashlib
import json
import time
import random

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import datetime, timezone
from pydantic import BaseModel
from typing import Optional
from app.core.timezone import get_vn_naive_datetime, to_vn_datetime

from app.database.db import get_async_db
from app.shared.dependencies import RoleChecker, CurrentUser
from app.shared.roles import UserRole
from app.modules.missions.models import Order, PaymentStatus, OrderStatus, OrderStatus
from app.core.config import settings
from app.modules.payments.payos_client import get_payos
from app.shared.notification_payload import make_payload

router = APIRouter(prefix="/payments", tags=["Payments"])

allow_customer = RoleChecker([UserRole.CUSTOMER, UserRole.ADMIN])
allow_all      = RoleChecker([UserRole.CUSTOMER, UserRole.OPERATOR, UserRole.ADMIN])
allow_admin    = RoleChecker([UserRole.ADMIN])


# ── Schemas ───────────────────────────────────────────────────────────────────

class CheckoutResponse(BaseModel):
    order_id: str
    payment_order_code: int
    checkout_url: str
    qr_code: Optional[str] = None
    # VietQR fields — FE dùng để tạo QR trực tiếp
    bin: Optional[str] = None
    account_number: Optional[str] = None
    account_name: Optional[str] = None
    description: Optional[str] = None
    payment_link_id: Optional[str] = None
    amount: int  # Luôn là integer VND
    payment_status: PaymentStatus


class PaymentStatusResponse(BaseModel):
    order_id: str
    payment_status: PaymentStatus
    paid_at: Optional[datetime] = None
    payment_transaction_id: Optional[str] = None
    amount: Optional[float] = None
    # Refund eligibility
    can_refund: bool = False
    refundable_amount: float = 0.0
    refund_unavailable_reason: Optional[str] = None
    # Thông tin tài khoản ngân hàng (chỉ Admin thấy — dùng để hiển thị trước khi Confirm Refund)
    payment_account_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_bin: Optional[str] = None


class RefundRequest(BaseModel):
    amount: Optional[float] = None  # Nếu None thì hoàn toàn bộ
    # FULL | PARTIAL | SLA_COMPENSATION | HUB_CHANGE | CUSTOMER_CANCEL. None = tự suy ra từ amount.
    refund_type: Optional[str] = None
    reason: str  # Lý do hoàn tiền


class RefundResponse(BaseModel):
    message: str
    order_id: str
    refund_id: str  # Unique ID cho lần refund này (từ activity_logs)
    refund_status: str  # COMPLETED
    refund_amount: float
    refund_reason: str
    refund_at: datetime
    # Thông tin tài khoản nhận tiền (chỉ Admin thấy)
    payment_account_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_bin: Optional[str] = None


# ── Shared refund eligibility helper ─────────────────────────────────────────

def _compute_refund_eligibility(order: Order) -> dict:
    """
    Tính toán khả năng hoàn tiền.
    Business Rule: mỗi order chỉ được refund 1 lần duy nhất.
    """
    fee = float(order.delivery_fee or 0)

    # Đã refund rồi (bất kể partial hay full) → không cho refund nữa
    if order.payment_status == PaymentStatus.REFUNDED:
        return {
            "can_refund": False,
            "refundable_amount": 0.0,
            "refund_unavailable_reason": f"Order has already been refunded ({float(order.refund_amount or 0):,.0f} VND). Each order can only be refunded once.",
        }
    if order.payment_status != PaymentStatus.PAID:
        return {
            "can_refund": False,
            "refundable_amount": 0.0,
            "refund_unavailable_reason": f"Order payment status is '{order.payment_status.value if order.payment_status else 'UNPAID'}', only PAID orders can be refunded.",
        }
    if not order.payment_order_code:
        return {
            "can_refund": False,
            "refundable_amount": 0.0,
            "refund_unavailable_reason": "Order has no PayOS payment reference (payment_order_code missing).",
        }
    return {
        "can_refund": True,
        "refundable_amount": fee,
        "refund_unavailable_reason": None,
    }


# ── Tạo payment link ──────────────────────────────────────────────────────────

@router.post(
    "/orders/{order_id}/checkout",
    response_model=CheckoutResponse,
    summary="Create PayOS payment link for an order",
)
async def create_checkout(
    order_id: str,
    user: CurrentUser = Depends(allow_customer),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Tạo payment link PayOS cho một đơn hàng.

    - Nếu đơn hàng đã có link (status=PENDING), trả về link cũ luôn.
    - `delivery_fee` phải được set trước khi gọi endpoint này.
    - Sau khi tạo thành công, `payment_status` chuyển sang `PENDING`.
    - FE redirect user đến `checkout_url` hoặc hiển thị `qr_code`.
    """
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    # Chỉ cho phép customer của đơn hàng đó (hoặc admin)
    if user.role.value not in ("Admin",) and order.customer_id != user.id:
        raise HTTPException(status_code=403, detail="Not authorized to pay for this order")

    if order.payment_status == PaymentStatus.PAID:
        raise HTTPException(status_code=400, detail="Order has already been paid")

    if not order.delivery_fee or order.delivery_fee <= 0:
        raise HTTPException(status_code=400, detail="Order does not have a delivery fee set (delivery_fee)")

    # Nếu đã có link PENDING → trả lại từ DB (đã lưu lúc tạo)
    if order.payment_status == PaymentStatus.PENDING and order.payment_checkout_url and order.payment_order_code:
        # Nếu DB chưa có qr_code (đơn cũ tạo trước fix) → thử lấy từ PayOS status
        qr = order.payment_qr_code
        bin_ = order.payment_bin
        acc_num = order.payment_account_number
        acc_name = order.payment_account_name
        return CheckoutResponse(
            order_id=order_id,
            payment_order_code=order.payment_order_code,
            checkout_url=order.payment_checkout_url,
            qr_code=qr,
            bin=bin_,
            account_number=acc_num,
            account_name=acc_name,
            amount=int(round(order.delivery_fee)),
            payment_status=order.payment_status,
        )

    # Tạo orderCode duy nhất (PayOS yêu cầu số nguyên dương)
    order_code = int(time.time() * 1000) % 9999999 + random.randint(1, 999)

    amount_vnd = int(round(order.delivery_fee))  # Làm tròn VND integer

    frontend_url = settings.FRONTEND_URL.rstrip("/")
    return_url  = f"{frontend_url}/payment/success?order_id={order_id}"
    cancel_url  = f"{frontend_url}/payment/cancel?order_id={order_id}"

    try:
        payos = get_payos()
        from payos import PaymentData, ItemData
        payment_data = PaymentData(
            orderCode=order_code,
            amount=amount_vnd,
            description=f"Pay order {order_id[:10]}"[:25],  # PayOS max 25 ký tự
            items=[
                ItemData(
                    name=f"Delivery {order.package_label or order_id[:8]}"[:50],
                    quantity=1,
                    price=amount_vnd,
                )
            ],
            returnUrl=return_url,
            cancelUrl=cancel_url,
        )
        response = await asyncio.to_thread(payos.createPaymentLink, payment_data)
    except Exception as e:
        import traceback
        print(f"[PayOS ERROR] {traceback.format_exc()}")
        raise HTTPException(status_code=400, detail=f"PayOS error: {str(e)}")

    # Lưu vào DB — bao gồm VietQR fields để reuse sau
    now = get_vn_naive_datetime()
    res_data = response.to_json()
    order.payment_status        = PaymentStatus.PENDING
    order.payment_order_code    = order_code
    order.payment_checkout_url  = res_data.get("checkoutUrl") or response.checkoutUrl
    order.payment_qr_code       = res_data.get("qrCode")
    order.payment_bin           = res_data.get("bin")
    order.payment_account_number = res_data.get("accountNumber")
    order.payment_account_name  = res_data.get("accountName")
    order.updated_at            = now
    await db.commit()

    return CheckoutResponse(
        order_id=order_id,
        payment_order_code=order_code,
        checkout_url=res_data.get("checkoutUrl") or response.checkoutUrl,
        qr_code=res_data.get("qrCode"),
        bin=res_data.get("bin"),
        account_number=res_data.get("accountNumber"),
        account_name=res_data.get("accountName"),
        description=res_data.get("description"),
        payment_link_id=res_data.get("paymentLinkId"),
        amount=amount_vnd,
        payment_status=PaymentStatus.PENDING,
    )


# ── Helper Notification ───────────────────────────────────────────────────────

async def _notify_customer_payment_confirmed(db: AsyncSession, order: Order, paid_time: datetime) -> None:
    """Gửi Notification + Email xác nhận thanh toán cho Customer (chống gửi trùng)."""
    if not order.customer_id:
        return
    try:
        from app.modules.system.models import Notification, NotificationType
        from app.core.timezone import get_vn_datetime
        ref_id = f"ORDER_PAID_{order.id}"
        existing = (await db.execute(
            select(Notification.id).where(Notification.reference_id == ref_id).limit(1)
        )).scalar_one_or_none()
        if existing:
            return
        vn_now = get_vn_datetime()
        time_str = paid_time.strftime("%H:%M:%S %d/%m/%Y") if paid_time else vn_now.strftime("%H:%M:%S %d/%m/%Y")
        fee_str = f"{int(round(order.delivery_fee or 0)):,} VND"
        db.add(Notification(
            user_id=str(order.customer_id),
            title=f"Payment confirmed for Order #{order.id}",
            message=(
                f"Payment of {fee_str} for Order #{order.id} was confirmed at {time_str}. "
                f"Please drop off your package at the origin Hub so our staff can receive it and dispatch a Drone."
            ),
            notifications_type=NotificationType.PAYMENT,
            reference_id=ref_id,
            payload=make_payload("ORDER_PAID", order_id=order.id, note=fee_str),
            created_at=vn_now,
        ))

        # Thông báo Technician tại Hub gửi (Hub A): khách sẽ mang kiện hàng tới để nhận
        if order.origin_hub_id:
            from app.modules.auth.models import User as _TUser, ROLE_NAME_TO_ID as _ROLE_MAP
            from app.modules.system.models import Hub as _THub
            from app.shared.roles import UserRole as _TRole
            _tech_role_id = _ROLE_MAP.get(_TRole.TECHNICIAN)
            if _tech_role_id:
                _origin_hub = await db.get(_THub, int(order.origin_hub_id))
                _hub_name = _origin_hub.name if _origin_hub else f"Hub #{order.origin_hub_id}"
                _tech_ids = (await db.execute(
                    select(_TUser.id).where(
                        _TUser.role_id == _tech_role_id,
                        _TUser.hub_id == int(order.origin_hub_id),
                    )
                )).scalars().all()
                for _tid in _tech_ids:
                    db.add(Notification(
                        user_id=_tid,
                        title=f"Incoming package for Order #{order.id} — {_hub_name}",
                        message=(
                            f"Customer has placed and paid Order #{order.id} "
                            f"({order.package_label or 'Package'}, {order.payload_kg} kg). "
                            f"Please be ready to receive the package at {_hub_name}."
                        ),
                        notifications_type=NotificationType.MISSION_STATUS,
                        reference_id=f"ORDER_INCOMING_TECH_{order.id}",
                        payload=make_payload(
                            "ORDER_INCOMING", order_id=order.id, hub_name=_hub_name,
                            checklist=[
                                {"item_name": "Verify package matches order (type, weight)", "is_completed": False},
                                {"item_name": "Photograph package at handover", "is_completed": False},
                            ],
                        ),
                        created_at=vn_now,
                    ))

        # Gửi email xác nhận thanh toán (non-blocking)
        _sender_email = (order.sender_email or "").strip()
        if _sender_email:
            import asyncio as _ao
            from app.core.email import send_payment_confirmation_email as _send_pay_email
            from app.core.config import settings as _s
            from app.core.email import hub_info as _email_hub_info
            from app.modules.system.models import Hub as _EmailHub
            from app.shared.workers import _compute_handover_deadline
            _email_origin = await db.get(_EmailHub, int(order.origin_hub_id)) if order.origin_hub_id else None
            _deadline = _compute_handover_deadline(order)
            _asyncio_task = _ao.create_task(
                _send_pay_email(
                    to_email=_sender_email,
                    order_id=order.id,
                    amount=order.delivery_fee,
                    paid_at=time_str,
                    frontend_url=_s.FRONTEND_URL,
                    origin_hub=_email_hub_info(_email_origin),
                    handover_deadline=_deadline.strftime('%H:%M %d/%m/%Y') if _deadline else None,
                )
            )
            del _asyncio_task  # Không cần await
    except Exception as e:
        print(f"[NOTIFY PAYMENT ERROR] {e}")


# ── Kiểm tra trạng thái ───────────────────────────────────────────────────────

@router.get(
    "/orders/{order_id}/status",
    response_model=PaymentStatusResponse,
    summary="Check payment status",
)
async def get_payment_status(
    order_id: str,
    user: CurrentUser = Depends(allow_all),
    db: AsyncSession = Depends(get_async_db),
):
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if user.role == UserRole.CUSTOMER and str(order.customer_id) != str(user.id):
        raise HTTPException(status_code=403, detail="ORDER_ACCESS_DENIED")

    # Nếu vẫn PENDING → chủ động hỏi PayOS để sync trạng thái thực tế
    if order.payment_status == PaymentStatus.PENDING and order.payment_order_code:
        try:
            payos = get_payos()
            payment_info = await asyncio.to_thread(payos.getPaymentLinkInformation, order.payment_order_code)
            info_data = payment_info.to_json() if hasattr(payment_info, "to_json") else {}
            remote_status = str(info_data.get("status", "")).upper()
            if remote_status == "PAID":
                now = get_vn_naive_datetime()
                order.payment_status = PaymentStatus.PAID
                order.paid_at = now
                order.updated_at = now
                if order.status == OrderStatus.PENDING:
                    order.status = OrderStatus.AWAITING_DROP_OFF
                transaction_list = info_data.get("transactions", [])
                if transaction_list:
                    order.payment_transaction_id = str(transaction_list[0].get("reference", ""))
                await _notify_customer_payment_confirmed(db, order, now)
                await db.commit()
            elif remote_status in ("CANCELLED", "EXPIRED"):
                order.payment_status = PaymentStatus.FAILED
                order.updated_at = get_vn_naive_datetime()
                await db.commit()
        except Exception:
            pass  # Nếu PayOS lỗi thì trả về status hiện tại trong DB

    is_admin = user.role.value in ("Admin",) if hasattr(user.role, "value") else str(user.role) in ("Admin",)
    return PaymentStatusResponse(
        order_id=order_id,
        payment_status=order.payment_status or PaymentStatus.UNPAID,
        paid_at=to_vn_datetime(order.paid_at),
        payment_transaction_id=order.payment_transaction_id,
        amount=order.delivery_fee,
        payment_account_name=order.payment_account_name if is_admin else None,
        payment_account_number=order.payment_account_number if is_admin else None,
        payment_bin=order.payment_bin if is_admin else None,
        **_compute_refund_eligibility(order),
    )


# ── Webhook từ PayOS ──────────────────────────────────────────────────────────

@router.post("/webhook", summary="PayOS webhook callback (no auth required)")
async def payos_webhook(
    request: Request,
    db: AsyncSession = Depends(get_async_db),
):
    """
    PayOS gọi endpoint này sau khi user thanh toán xong.

    Verify HMAC-SHA256 signature trước khi xử lý.
    Cập nhật `payment_status = PAID` và `paid_at` cho Order tương ứng.
    """
    body_bytes = await request.body()
    try:
        payload = json.loads(body_bytes)
    except Exception:
        return JSONResponse(status_code=400, content={"error": "Invalid JSON"})

    # ── Verify signature ────────────────────────────────────────────────────
    # PayOS gửi signature trong payload["signature"]
    received_sig = payload.get("signature", "")
    data = payload.get("data", {})

    # If data is empty (PayOS verification call during webhook registration) -> return 200 immediately
    if not data:
        return JSONResponse(status_code=200, content={"message": "OK"})

    # Build canonical string: sort keys alphabetically, normalize null/undefined to empty string
    sorted_keys = sorted(data.keys())
    parts = []
    for k in sorted_keys:
        v = data[k]
        if v is None or str(v) in ("undefined", "null"):
            v = ""
        parts.append(f"{k}={v}")
    canonical = "&".join(parts)

    expected_sig = hmac.new(
        settings.PAYOS_CHECKSUM_KEY.encode(),
        canonical.encode(),
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(received_sig.lower(), expected_sig.lower()):
        return JSONResponse(status_code=400, content={"error": "Invalid signature"})

    # ── Xử lý kết quả thanh toán ────────────────────────────────────────────
    order_code     = data.get("orderCode")
    # PayOS gửi code trong data, không phải root level
    status_code    = str(data.get("code", "") or payload.get("code", ""))
    transaction_id = str(data.get("reference", "") or data.get("transactionDateTime", ""))

    if not order_code:
        return JSONResponse(status_code=200, content={"message": "Ignored"})

    # Tìm Order theo payment_order_code
    result = await db.execute(
        select(Order).where(Order.payment_order_code == int(order_code))
    )
    order = result.scalar_one_or_none()
    if not order:
        return JSONResponse(status_code=200, content={"message": "Order not found, ignored"})

    now = get_vn_naive_datetime()

    if status_code == "00":
        order.payment_status         = PaymentStatus.PAID
        order.payment_transaction_id = transaction_id
        order.paid_at                = now
        order.updated_at             = now
        # Chuyển order sang AWAITING_DROP_OFF — KH cần mang hàng đến hub
        if order.status == OrderStatus.PENDING:
            order.status = OrderStatus.AWAITING_DROP_OFF
        await _notify_customer_payment_confirmed(db, order, now)
    else:
        order.payment_status = PaymentStatus.FAILED
        order.updated_at     = now

    await db.commit()
    return JSONResponse(status_code=200, content={"message": "OK"})


# ── Đăng ký Webhook URL với PayOS ────────────────────────────────────────────

@router.post(
    "/register-webhook",
    summary="Register Webhook URL with PayOS (one-time setup)",
    include_in_schema=True,
)
async def register_webhook(
    user: CurrentUser = Depends(allow_admin),
):
    """
    Gọi PayOS API để đăng ký webhook URL.
    Chỉ cần chạy 1 lần sau khi deploy.
    Webhook URL: {BACKEND_URL}/api/v1/payments/webhook
    """
    import httpx
    webhook_url = f"{settings.BACKEND_URL.rstrip(chr(47))}/api/v1/payments/webhook"

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://api-merchant.payos.vn/confirm-webhook",
                json={"webhookUrl": webhook_url},
                headers={
                    "x-client-id": settings.PAYOS_CLIENT_ID,
                    "x-api-key": settings.PAYOS_API_KEY,
                },
                timeout=10,
            )
            return {"status": resp.status_code, "response": resp.json()}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))


# ── Hoàn tiền (Refund) ────────────────────────────────────────────────────────

# -- Shared refund helpers ------------------------------------------------------

REFUND_TYPE_LABELS_EN = {
    "FULL": "Full refund",
    "PARTIAL": "Partial refund",
    "SLA_COMPENSATION": "SLA delay compensation",
    "HUB_CHANGE": "Full refund (Hub change)",
    "CUSTOMER_CANCEL": "Full refund (order cancelled)",
}


def _get_refund_label(refund_type: Optional[str]) -> str:
    """Lấy label hiển thị từ refund_type do FE truyền. Không tự suy ra."""
    rt = (refund_type or "").upper()
    return REFUND_TYPE_LABELS_EN.get(rt, "Refund")

async def execute_order_refund(
    db: AsyncSession,
    order: Order,
    refund_amount: float,
    reason: str,
    initiated_by: str = "Admin",
    refund_type: Optional[str] = None,
) -> tuple[datetime, str]:
    """
    Ghi nhận hoàn tiền trong hệ thống.
    PayOS Payout chưa được kích hoạt → Admin tự chuyển khoản thủ công ngoài hệ thống.
    Returns: (now, refund_id)
    Does NOT commit: the caller commits.
    """
    import uuid as _uuid
    from app.modules.system.models import ActivityLog

    now = get_vn_naive_datetime()
    is_full = refund_amount >= float(order.delivery_fee or 0)
    # Business Rule: luôn set REFUNDED sau khi refund (bất kể partial hay full)
    # Mỗi order chỉ được refund 1 lần duy nhất
    order.payment_status = PaymentStatus.REFUNDED
    order.refund_at = now
    order.refund_amount = refund_amount
    order.refund_reason = reason
    order.refund_status = "COMPLETED"
    order.updated_at = now

    # ── Tạo refund_id duy nhất cho lần refund này ────────────────────────────
    refund_id = f"REF-{order.id}-{_uuid.uuid4().hex[:8].upper()}"

    # ── Lưu refund history vào activity_logs ─────────────────────────────────
    db.add(ActivityLog(
        user_email=initiated_by,
        role="ADMIN",
        action="ORDER_REFUND",
        resource_type="order",
        resource_id=order.id,
        description=f"{_get_refund_label(refund_type)} of {int(refund_amount):,} VND for Order #{order.id}. Reason: {reason}",
        status="success",
        details_json={
            "refund_id": refund_id,
            "order_id": order.id,
            "refund_amount": refund_amount,
            "refund_type": refund_type,
            "refund_reason": reason,
            "refund_status": "COMPLETED",
            "is_full_refund": is_full,
            "payment_account_name": order.payment_account_name,
            "payment_account_number": order.payment_account_number,
            "payment_bin": order.payment_bin,
            "initiated_by": initiated_by,
            "refund_at": now.isoformat(),
        },
        created_at=now,
    ))

    kind_label = _get_refund_label(refund_type)
    try:
        from app.modules.system.models import Notification as _Notif, NotificationType as _NT
        from app.shared.workers import get_operator_ids, get_admin_ids
        amt = f"{int(refund_amount):,} VND"
        async with db.begin_nested():
            if order.customer_id:
                db.add(_Notif(
                    user_id=str(order.customer_id),
                    title=f"{kind_label} recorded for Order #{order.id}",
                    message=(
                        f"{kind_label} of {amt} for order #{order.id} has been recorded. "
                        f"Reason: {reason}. Admin will transfer funds to your bank account shortly."
                    ),
                    notifications_type=_NT.PAYMENT,
                    reference_id=f"REFUND_CUSTOMER_{order.id}_{refund_id}",
                    payload=make_payload(f"REFUND", order_id=order.id, note=f"{amt} - {reason}"),
                    created_at=now,
                ))
            for _oid in await get_operator_ids(db):
                db.add(_Notif(
                    user_id=str(_oid),
                    title=f"{kind_label} issued for Order #{order.id}",
                    message=f"{kind_label} of {amt} issued for order #{order.id} ({initiated_by}). Reason: {reason}. Ref: {refund_id}.",
                    notifications_type=_NT.PAYMENT,
                    reference_id=f"REFUND_OPERATOR_{order.id}_{refund_id}",
                    created_at=now,
                ))
            for _aid in await get_admin_ids(db):
                db.add(_Notif(
                    user_id=str(_aid),
                    title=f"{kind_label} issued for Order #{order.id}",
                    message=f"{kind_label} of {amt} issued for order #{order.id} ({initiated_by}). Reason: {reason}. Ref: {refund_id}.",
                    notifications_type=_NT.PAYMENT,
                    reference_id=f"REFUND_ADMIN_{order.id}_{refund_id}",
                    created_at=now,
                ))
    except Exception as _e:
        print(f"[NOTIFY] Failed to send refund notification: {_e}")
    return now, refund_id


async def send_refund_confirmation_email(
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    order: Order,
    refund_amount: float,
    reason: str,
    refund_type: Optional[str] = None,
) -> None:
    """Queue the refund confirmation email to the customer (call after commit)."""
    email_addr = None
    if order.customer_id:
        from app.modules.auth.models import Account
        acc = await db.get(Account, str(order.customer_id))
        email_addr = acc.email if (acc and acc.email) else None
    email_addr = email_addr or (order.sender_email or "").strip() or None
    if not email_addr:
        print(f"[REFUND] Order {order.id} has no sender email, skipping refund email")
        return
    from app.core.email import hub_info, send_refund_email
    from app.modules.system.models import Hub
    origin_hub = await db.get(Hub, int(order.origin_hub_id)) if order.origin_hub_id else None
    dest_hub = await db.get(Hub, int(order.destination_hub_id)) if order.destination_hub_id else None
    background_tasks.add_task(
        send_refund_email,
        to_email=email_addr,
        order_id=order.id,
        refund_amount=refund_amount,
        refund_reason=reason,
        origin_hub=hub_info(origin_hub),
        destination_hub=hub_info(dest_hub),
        frontend_url=settings.FRONTEND_URL,
        refund_type=refund_type,  # FE truyền gì thì giữ nguyên
        original_amount=order.delivery_fee,
    )


@router.post(
    "/orders/{order_id}/refund",
    response_model=RefundResponse,
    summary="Admin refund for customer order",
)
async def refund_order(
    order_id: str,
    body: RefundRequest,
    background_tasks: BackgroundTasks,
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Admin hoàn tiền cho khách.
    
    - Chỉ có thể hoàn tiền cho đơn đã PAID
    - Nếu không truyền amount → hoàn toàn bộ delivery_fee
    - Gọi PayOS refund API → tiền về tài khoản ngân hàng khách (1-3 ngày)
    """
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    # ── Kiểm tra điều kiện hoàn tiền (dùng chung logic với status endpoint) ──
    eligibility = _compute_refund_eligibility(order)
    if not eligibility["can_refund"]:
        raise HTTPException(status_code=400, detail=eligibility["refund_unavailable_reason"])

    refund_amount = body.amount if body.amount and body.amount > 0 else eligibility["refundable_amount"]

    if refund_amount <= 0:
        raise HTTPException(status_code=400, detail="Refund amount must be greater than 0")

    if refund_amount > eligibility["refundable_amount"]:
        raise HTTPException(
            status_code=400,
            detail=f"Refund amount ({refund_amount:,.0f} VND) exceeds refundable amount ({eligibility['refundable_amount']:,.0f} VND).",
        )
    
    try:
        now, refund_id = await execute_order_refund(
            db, order, refund_amount, body.reason, initiated_by=f"Admin:{user.id}",
            refund_type=body.refund_type,
        )
        await db.commit()
        await send_refund_confirmation_email(
            background_tasks, db, order, refund_amount, body.reason,
            refund_type=body.refund_type,
        )

        return RefundResponse(
            message=f"Refund of {int(refund_amount):,} VND recorded. Please manually transfer to customer bank account.",
            order_id=order_id,
            refund_id=refund_id,
            refund_status="COMPLETED",
            refund_amount=refund_amount,
            refund_reason=body.reason,
            refund_at=now,
            payment_account_name=order.payment_account_name,
            payment_account_number=order.payment_account_number,
            payment_bin=order.payment_bin,
        )

    except Exception as e:
        import traceback
        print(f"[REFUND ERROR] {traceback.format_exc()}")
        raise HTTPException(status_code=400, detail=f"PayOS refund error: {str(e)}")


# ── Huỷ payment link ──────────────────────────────────────────────────────────

@router.post(
    "/orders/{order_id}/cancel",
    summary="Cancel PayOS payment link",
)
async def cancel_payment(
    order_id: str,
    user: CurrentUser = Depends(allow_customer),
    db: AsyncSession = Depends(get_async_db),
):
    order = await db.get(Order, order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    if order.payment_status == PaymentStatus.PAID:
        raise HTTPException(status_code=400, detail="Paid orders cannot be cancelled")

    if not order.payment_order_code:
        raise HTTPException(status_code=400, detail="No payment link found to cancel")

    try:
        payos = get_payos()
        await asyncio.to_thread(payos.cancelPaymentLink, order.payment_order_code)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"PayOS error: {str(e)}")

    now = get_vn_naive_datetime()
    order.payment_status = PaymentStatus.CANCELLED
    order.updated_at     = now
    await db.commit()

    return {"message": "Payment link cancelled", "order_id": order_id}


# ── Danh sách giao dịch (Admin xem toàn bộ transactions) ────────────────────────

@router.get(
    "/transactions",
    summary="Admin xem danh sách toàn bộ giao dịch",
)
async def get_transactions(
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Danh sách toàn bộ giao dịch trong hệ thống (Admin only).
    """
    from app.modules.payments.schemas import TransactionResponse
    from app.modules.missions.models import Order as OrderModel

    rows = (await db.execute(
        select(OrderModel).order_by(OrderModel.created_at.desc())
    )).scalars().all()

    transactions = [
        TransactionResponse(
            payment_id=r.id,
            order_id=r.id,
            customer_id=r.customer_id,
            amount=r.delivery_fee or 0,
            payment_status=r.payment_status.value if r.payment_status else "UNPAID",
            paid_at=r.paid_at,
            refund_at=r.refund_at,
            refund_amount=r.refund_amount,
            refund_reason=r.refund_reason,
            created_at=r.created_at,
            **_compute_refund_eligibility(r),
        )
        for r in rows
    ]

    return transactions


# ── Danh sách hoàn tiền (Admin xem toàn bộ refunds) ────────────────────────────

@router.get(
    "/refunds",
    summary="Admin xem danh sách toàn bộ hoàn tiền (mỗi lần refund có refund_id riêng)",
)
async def get_refunds(
    user: CurrentUser = Depends(allow_admin),
    db: AsyncSession = Depends(get_async_db),
):
    """
    Danh sách toàn bộ hoàn tiền từ activity_logs.
    Mỗi lần refund có refund_id riêng — hỗ trợ partial refund nhiều lần.
    Trả thêm: paid_at, customer_name, payment_id (payment_order_code).
    """
    from app.modules.system.models import ActivityLog
    from app.modules.auth.models import User as UserModel

    logs_res = await db.execute(
        select(ActivityLog)
        .where(
            ActivityLog.action == "ORDER_REFUND",
            ActivityLog.resource_type == "order",
        )
        .order_by(ActivityLog.created_at.desc())
    )
    logs = logs_res.scalars().all()

    # Lấy order_ids để enrich
    order_ids = list({log.resource_id for log in logs if log.resource_id})
    order_map = {}
    customer_ids = set()
    if order_ids:
        orders = (await db.execute(
            select(Order).where(Order.id.in_(order_ids))
        )).scalars().all()
        for o in orders:
            order_map[o.id] = o
            if o.customer_id:
                customer_ids.add(str(o.customer_id))

    # Lấy customer names
    customer_map = {}
    if customer_ids:
        users = (await db.execute(
            select(UserModel).where(UserModel.id.in_(list(customer_ids)))
        )).scalars().all()
        for u in users:
            customer_map[str(u.id)] = u.full_name

    refunds = []
    for log in logs:
        d = log.details_json or {}
        order = order_map.get(log.resource_id or "")
        customer_name = customer_map.get(str(order.customer_id)) if order and order.customer_id else None
        refunds.append({
            "refund_id": d.get("refund_id", f"REF-{log.id}"),
            "order_id": d.get("order_id") or log.resource_id,
            "payment_id": order.payment_order_code if order else None,
            "customer_name": customer_name,
            "paid_at": order.paid_at.isoformat() if order and order.paid_at else None,
            "refund_amount": d.get("refund_amount", 0),
            "refund_type": d.get("refund_type"),
            "refund_reason": d.get("refund_reason") or log.description,
            "refund_status": d.get("refund_status", "COMPLETED"),
            "is_full_refund": d.get("is_full_refund", False),
            "payment_account_name": d.get("payment_account_name"),
            "payment_account_number": d.get("payment_account_number"),
            "payment_bin": d.get("payment_bin"),
            "initiated_by": d.get("initiated_by"),
            "refund_at": d.get("refund_at") or (log.created_at.isoformat() if log.created_at else None),
        })
    return refunds
