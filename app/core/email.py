import asyncio
import html
import urllib.parse
import weakref
import httpx
from app.core.config import settings

# [PERF NOTE] KHÔNG dùng httpx.post (blocking I/O) trong các hàm async def gửi email!
# Blocking I/O sẽ làm treo toàn bộ FastAPI event loop tới 10s (ảnh hưởng cả live-tracking và mọi API khác).
# Dùng AsyncClient theo từng event loop (hỗ trợ an toàn cả main uvicorn loop lẫn worker thread chạy asyncio.run).
_BREVO_CLIENTS_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()


def _get_brevo_async_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _BREVO_CLIENTS_BY_LOOP.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=10.0)
        _BREVO_CLIENTS_BY_LOOP[loop] = client
    return client


async def _send_brevo_email_async(
    to_email: str,
    subject: str,
    html_body: str,
    log_label: str,
) -> bool:
    """Gửi email bất đồng bộ qua Brevo API mà không làm nghẽn asyncio event loop."""
    try:
        client = _get_brevo_async_client()
        response = await client.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": settings.BREVO_API_KEY,
                "Content-Type": "application/json",
            },
            json={
                "sender": {"name": "DroneOptAI", "email": settings.EMAIL_FROM},
                "to": [{"email": to_email}],
                "subject": subject,
                "htmlContent": html_body,
            },
        )
        response.raise_for_status()
        print(f"[EMAIL] Gửi {log_label} thành công đến {to_email}")
        return True
    except Exception as e:
        print(f"[EMAIL] Lỗi gửi {log_label} email: {e}")
        return False


async def send_reset_email(to_email: str, reset_link: str) -> bool:
    body = f"""
    <h3>Reset Your DroneOptAI Password</h3>
    <p>Click the link below to reset your password (expires in 15 minutes):</p>
    <a href="{reset_link}">{reset_link}</a>
    <p>If you did not request this, please ignore this email.</p>
    """
    return await _send_brevo_email_async(
        to_email=to_email,
        subject="Reset Your DroneOptAI Password",
        html_body=body,
        log_label="reset_password",
    )


# ══════════════════════════════════════════════════════════════════════════════
# Customer emails — quản lý tập trung tại đây (BE 1)
#
#   send_order_confirmation_email     Xác nhận tạo đơn
#   send_payment_confirmation_email   Thanh toán thành công + hướng dẫn gửi hàng tại Hub gốc
#   send_mission_scheduled_email      Lên lịch bay
#   send_delivery_email               Đang giao (drone đã cất cánh)
#   send_hub_arrival_email            Tới Hub đích, chờ nhận + hướng dẫn nhận hàng
#   send_incident_notification_email  Sự cố chuyến bay
#   send_refund_email                 Hoàn tiền / Hủy đơn / Đền bù trễ hạn SLA
#   send_order_cancelled_email        Đơn bị hủy
#
# Mọi email dùng chung _layout() và các khối: _hub_card() (tên + mã + địa chỉ + bản đồ),
# _pickup_steps() (hướng dẫn nhận hàng), _dropoff_steps() (hướng dẫn gửi hàng).
# Mọi giá trị động đều được html.escape() trước khi đưa vào HTML.
# ══════════════════════════════════════════════════════════════════════════════

PICKUP_DAYS = 5  # Khớp với PICKUP_CANCEL_AFTER trong app/shared/workers.py


def _e(value) -> str:
    """Escape giá trị động đưa vào HTML (tên hub, ghi chú, lý do sự cố... do người dùng/kỹ thuật viên nhập)."""
    return html.escape("" if value is None else str(value), quote=True)


def hub_info(hub) -> dict | None:
    """Chuẩn hóa Hub (ORM object hoặc dict) thành dict {name, code, address, latitude, longitude}."""
    if hub is None:
        return None
    if isinstance(hub, dict):
        get = hub.get
    else:
        def get(key, default=None):
            return getattr(hub, key, default)
    name = get("name")
    if not name and not get("address"):
        return None
    return {
        "name": name, "code": get("code"), "address": get("address"),
        "latitude": get("latitude"), "longitude": get("longitude"),
    }


def _maps_url(hub: dict) -> str | None:
    lat, lng = hub.get("latitude"), hub.get("longitude")
    if lat is not None and lng is not None:
        return f"https://www.google.com/maps/search/?api=1&query={lat},{lng}"
    if hub.get("address"):
        return "https://www.google.com/maps/search/?api=1&query=" + urllib.parse.quote(str(hub["address"]))
    return None


def _hub_card(label: str, hub: dict | str | None, accent: str) -> str:
    """Khối thông tin Hub: tên, mã, ĐỊA CHỈ và link bản đồ."""
    if isinstance(hub, str):
        hub = {"name": hub}
    if not hub:
        return ""
    code = f" <span style='color:#6b7280'>({_e(hub['code'])})</span>" if hub.get("code") else ""
    address = (
        f"<div style='margin-top:4px;font-size:14px;color:#111827'>📍 {_e(hub['address'])}</div>"
        if hub.get("address")
        else "<div style='margin-top:4px;font-size:13px;color:#b45309'>Address not available — please contact support. / "
             "Chưa có địa chỉ — vui lòng liên hệ hỗ trợ.</div>"
    )
    maps = _maps_url(hub)
    maps_link = (
        f"<div style='margin-top:6px'><a href='{_e(maps)}' style='color:{accent};font-size:13px;font-weight:600'>"
        f"Open in Google Maps / Mở bản đồ</a></div>" if maps else ""
    )
    return (
        f"<div style='background:#ffffff;border:1px solid #e5e7eb;border-left:4px solid {accent};"
        f"border-radius:6px;padding:12px 14px;margin:12px 0'>"
        f"<div style='font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#6b7280'>{_e(label)}</div>"
        f"<div style='margin-top:2px;font-size:15px;font-weight:700;color:#111827'>{_e(hub.get('name') or 'Hub')}{code}</div>"
        f"{address}{maps_link}</div>"
    )


def _steps_card(title: str, steps: list[str], accent: str) -> str:
    items = "".join(f"<li style='margin:4px 0'>{s}</li>" for s in steps)
    return (
        f"<div style='background:#f3f4f6;border-radius:6px;padding:12px 16px;margin:14px 0'>"
        f"<div style='font-weight:700;color:{accent};margin-bottom:6px'>{title}</div>"
        f"<ol style='margin:0;padding-left:20px;font-size:13px;color:#374151;line-height:1.5'>{items}</ol></div>"
    )


def _pickup_steps(order_id: str, accent: str, days: int = PICKUP_DAYS, receiver_phone: str | None = None) -> str:
    """Hướng dẫn nhận hàng đúng 3 bước (đơn giản, thân thiện với người nhận)."""
    code = f"<b>{_e(order_id)}</b>"
    phone_en = f" and your phone number (<b>{_e(receiver_phone)}</b>)" if receiver_phone else " and your phone number"
    phone_vi = f" và số điện thoại (<b>{_e(receiver_phone)}</b>)" if receiver_phone else " và số điện thoại của bạn"
    return _steps_card("How to collect your package / Hướng dẫn nhận hàng (3 bước)", [
        f"Bring your Order ID {code}{phone_en} to the hub address above. / "
        f"Mang Mã đơn {code}{phone_vi} đến địa chỉ Hub nêu trên.",
        "The hub technician will match your details and take a photo as proof of handover. / "
        "Kỹ thuật viên tại Hub đối chiếu thông tin và chụp ảnh minh chứng bàn giao.",
        f"Please note: packages are kept for <b>{days} days</b>, then the order is cancelled automatically. / "
        f"Lưu ý: hàng được lưu kho <b>{days} ngày</b>, sau đó đơn sẽ tự động bị hủy.",
    ], accent)


def _recipient_card(name: str | None, phone: str | None) -> str:
    """Thông tin người nhận (tên + số điện thoại dùng để nhận hàng)."""
    if not name and not phone:
        return ""
    parts = [p for p in (name, phone) if p]
    return (
        "<div style='background:#ffffff;border:1px solid #e5e7eb;border-radius:6px;padding:10px 14px;margin:12px 0'>"
        "<div style='font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#6b7280'>Recipient / Người nhận</div>"
        f"<div style='margin-top:2px;font-size:14px;font-weight:600;color:#111827'>{' · '.join(_e(p) for p in parts)}</div>"
        "</div>"
    )


def _weather_phrase(weather: dict | None) -> str | None:
    """Câu thời tiết ngắn gọn cho khách (chỉ gió / mưa, không đưa thông số kỹ thuật khác)."""
    if not weather:
        return None
    wind = weather.get("wind_gust_ms") or weather.get("wind_speed_ms") or weather.get("wind_gust") or weather.get("wind_speed")
    rain = weather.get("precipitation_mm") or weather.get("precipitation")
    bits_en, bits_vi = [], []
    try:
        if wind and float(wind) >= 8:
            bits_en.append(f"strong wind (~{float(wind):.0f} m/s)")
            bits_vi.append(f"gió mạnh (~{float(wind):.0f} m/s)")
        if rain and float(rain) > 0:
            bits_en.append(f"rain ({float(rain):.1f} mm)")
            bits_vi.append(f"có mưa ({float(rain):.1f} mm)")
    except (TypeError, ValueError):
        return None
    if not bits_en:
        return None
    return f"{', '.join(bits_en)} / {', '.join(bits_vi)}"


def _reason_block(code: str | None, weather: dict | None = None, accent: str = "#6b7280") -> str:
    """Lý do bằng ngôn ngữ đơn giản: đổi Hub / thời tiết / lỗi điều phối."""
    phrase = _weather_phrase(weather)
    if code == "HUB_CHANGE":
        en = "You cancelled this order so you can place it again with a different hub."
        vi = "Bạn đã hủy đơn này để đặt lại đơn mới với Hub khác."
    elif code == "CUSTOMER_CANCEL":
        en = "You cancelled this order before handing the package over at the hub."
        vi = "Bạn đã hủy đơn trước khi gửi hàng tại Hub."
    elif code == "WEATHER":
        en = "Your delivery arrived later than promised because of bad weather. For safety, the drone had to slow down or change route."
        vi = "Đơn của bạn đến trễ hơn cam kết do thời tiết xấu. Vì an toàn, drone phải bay chậm hoặc đổi đường bay."
        if phrase:
            en += f" Weather on the route: {phrase.split(' / ')[0]}."
            vi += f" Thời tiết trên tuyến: {phrase.split(' / ')[1]}."
    elif code == "OPERATOR":
        en = "Your delivery arrived later than promised because of a scheduling issue on our side. We apologise."
        vi = "Đơn của bạn đến trễ hơn cam kết do khâu điều phối của chúng tôi. Chúng tôi xin lỗi vì sự bất tiện này."
    else:
        return ""
    return (
        f"<div style='background:#ffffff;border-left:4px solid {accent};border-radius:6px;padding:12px 14px;margin:12px 0;"
        f"font-size:14px;color:#111827'><div style='font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#6b7280'>"
        f"Reason / Lý do</div><div style='margin-top:4px'>{en}</div><div style='margin-top:4px;color:#374151'>{vi}</div></div>"
    )


def _dropoff_steps(order_id: str, accent: str, deadline: str | None = None) -> str:
    code = f"<b>{_e(order_id)}</b>"
    dl_en = f" before <b>{_e(deadline)}</b>" if deadline else ""
    dl_vi = f" trước <b>{_e(deadline)}</b>" if deadline else ""
    return _steps_card("How to hand over your package / Hướng dẫn gửi hàng tại Hub", [
        f"Bring the package to the origin hub shown above{dl_en}. / Mang kiện hàng tới Hub gốc nêu trên{dl_vi}.",
        f"Show order code {code} to the hub technician. / Xuất trình mã đơn {code} cho kỹ thuật viên tại Hub.",
        "The technician checks the package (type, weight) and photographs it as proof. / "
        "Kỹ thuật viên kiểm tra kiện hàng (loại, khối lượng) và chụp ảnh làm minh chứng.",
        "Your flight is scheduled once the package is received. / Chuyến bay được lên lịch sau khi hàng được tiếp nhận.",
    ], accent)


def _table(rows: list[tuple[str, str | None]]) -> str:
    body = "".join(
        f"<tr><td style='color:#6b7280;padding:4px 12px 4px 0'>{_e(k)}</td><td style='font-weight:600;color:#111827'>{v}</td></tr>"
        for k, v in rows if v not in (None, "")
    )
    return f"<table style='border-collapse:collapse;font-size:14px;margin:8px 0'>{body}</table>" if body else ""


def _button(url: str | None, label: str, color: str) -> str:
    if not url:
        return ""
    return (
        f"<p style='margin:18px 0 6px'><a href='{_e(url)}' style='display:inline-block;padding:10px 20px;"
        f"background-color:{color};color:#ffffff;text-decoration:none;border-radius:6px;font-weight:bold'>{_e(label)}</a></p>"
    )


def _layout(accent: str, heading: str, body_html: str, subtitle: str = "DroneOptAI") -> str:
    """Khung email chung cho mọi mẫu."""
    return f"""
    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
        <div style="background-color: {accent}; padding: 20px; text-align: center;">
            <h1 style="color: #ffffff; margin: 0;">{_e(subtitle)}</h1>
        </div>
        <div style="padding: 24px; background-color: #f9fafb; border: 1px solid #e5e7eb;">
            <h2 style="color: #111827; margin-top: 0;">{heading}</h2>
            {body_html}
            <p style="color: #6b7280; font-size: 13px; margin-top: 20px;">
                If you have any questions, please contact support by replying to this email. /
                Nếu có thắc mắc, vui lòng liên hệ hỗ trợ qua email này.
            </p>
        </div>
        <div style="padding: 12px; text-align: center; color: #9ca3af; font-size: 12px;">
            DroneOptAI — Drone Delivery System · Hệ thống giao hàng bằng drone
        </div>
    </div>
    """


def _tracking_url(frontend_url: str | None, order_id: str, sender: bool = False) -> str | None:
    if not frontend_url:
        return None
    base = frontend_url.rstrip("/")
    return f"{base}/customer/deliveries/{order_id}" if sender else f"{base}/orders/{order_id}/tracking"


# ── 1. Xác nhận tạo đơn ────────────────────────────────────────────────────────

async def send_order_confirmation_email(
    to_email: str,
    order_id: str,
    package_label: str | None = None,
    payload_kg: float | None = None,
    delivery_mode: str | None = None,
    origin_hub_name: str | None = None,
    destination_hub_name: str | None = None,
    delivery_fee: float | None = None,
    estimated_window_end: str | None = None,
    frontend_url: str | None = None,
    origin_hub: dict | None = None,
    destination_hub: dict | None = None,
    receiver_name: str | None = None,
    receiver_phone: str | None = None,
) -> bool:
    """Xác nhận tạo đơn: Hub gửi/nhận (tên + địa chỉ), người nhận và hướng dẫn nhận hàng 3 bước."""
    accent = "#f97316"
    origin = hub_info(origin_hub) or ({"name": origin_hub_name} if origin_hub_name else None)
    dest = hub_info(destination_hub) or ({"name": destination_hub_name} if destination_hub_name else None)
    rows = [
        ("Package", _e(package_label or "Standard Package")),
        ("Weight", f"{_e(payload_kg)} kg" if payload_kg else None),
        ("Delivery mode", _e(delivery_mode or "Standard")),
        ("Delivery fee", f"{int(delivery_fee):,} VND" if delivery_fee else None),
        ("Estimated arrival", _e(estimated_window_end) if estimated_window_end else None),
    ]
    body = (
        "<p>Your delivery request has been received. Please complete payment to proceed. / "
        "Yêu cầu giao hàng đã được ghi nhận. Vui lòng thanh toán để tiếp tục.</p>"
        f"<p><b>Order ID:</b> {_e(order_id)}</p>{_table(rows)}"
        f"{_hub_card('Origin hub — drop off here / Hub gửi hàng', origin, accent)}"
        f"{_hub_card('Destination hub — pick up here / Hub nhận hàng', dest, '#16a34a')}"
        f"{_recipient_card(receiver_name, receiver_phone)}"
        f"{_pickup_steps(order_id, '#16a34a', receiver_phone=receiver_phone)}"
        f"{_button(_tracking_url(frontend_url, order_id, sender=True), 'View Order Details', accent)}"
        "<p style='color:#6b7280;font-size:12px'>If you did not create this order, contact support immediately. / "
        "Nếu bạn không tạo đơn này, hãy liên hệ hỗ trợ ngay.</p>"
    )
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Order #{order_id} confirmed — complete payment to proceed",
        html_body=_layout(accent, "Order Confirmed / Đã tạo đơn", body),
        log_label="order_confirmation",
    )


# ── 2. Thanh toán thành công ───────────────────────────────────────────────────

async def send_payment_confirmation_email(
    to_email: str,
    order_id: str,
    amount: float | None = None,
    paid_at: str | None = None,
    frontend_url: str | None = None,
    origin_hub: dict | None = None,
    handover_deadline: str | None = None,
) -> bool:
    """Thanh toán thành công + địa chỉ Hub gốc và hướng dẫn gửi hàng."""
    accent = "#22c55e"
    rows = [
        ("Amount paid", f"{int(amount):,} VND" if amount else None),
        ("Paid at", _e(paid_at) if paid_at else None),
        ("Hand over before", _e(handover_deadline) if handover_deadline else None),
    ]
    body = (
        "<p>Your payment has been confirmed. Please drop off your package at the origin hub. / "
        "Thanh toán đã được xác nhận. Vui lòng mang hàng tới Hub gốc.</p>"
        f"<p><b>Order ID:</b> {_e(order_id)}</p>{_table(rows)}"
        f"{_hub_card('Origin hub — drop off here / Hub gửi hàng', hub_info(origin_hub), accent)}"
        f"{_dropoff_steps(order_id, accent, handover_deadline)}"
        f"{_button(_tracking_url(frontend_url, order_id, sender=True), 'View Order', accent)}"
    )
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Payment confirmed for Order #{order_id} — drop off at the origin hub",
        html_body=_layout(accent, "Payment Received / Đã nhận thanh toán", body, "DroneOptAI — Payment"),
        log_label="payment_confirmation",
    )


# ── 3. Lên lịch bay ────────────────────────────────────────────────────────────

async def send_mission_scheduled_email(
    to_email: str,
    order_id: str,
    mission_id: str | None = None,
    frontend_url: str | None = None,
    origin_hub: dict | None = None,
    destination_hub: dict | None = None,
    eta: str | None = None,
    receiver_name: str | None = None,
    receiver_phone: str | None = None,
) -> bool:
    """Đơn đã được lên lịch bay: Hub gốc → Hub đích (kèm địa chỉ), ETA, người nhận và 3 bước nhận hàng."""
    accent = "#7c3aed"
    rows = [("Estimated arrival", _e(eta) if eta else None)]
    body = (
        "<p>Your order has been scheduled for a drone flight. The drone takes off once the origin hub has received the "
        "package. / Đơn hàng đã được lên lịch bay; drone sẽ cất cánh sau khi Hub gốc nhận được hàng.</p>"
        f"<p><b>Order ID:</b> {_e(order_id)}</p>{_table(rows)}"
        f"{_hub_card('From — origin hub / Hub xuất phát', hub_info(origin_hub), accent)}"
        f"{_hub_card('To — pick up here / Hub nhận hàng', hub_info(destination_hub), '#16a34a')}"
        f"{_recipient_card(receiver_name, receiver_phone)}"
        f"{_pickup_steps(order_id, accent, receiver_phone=receiver_phone)}"
        f"{_button(_tracking_url(frontend_url, order_id), 'Track Order', accent)}"
    )
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Order {order_id} has been scheduled for flight",
        html_body=_layout(accent, "Your Order Is Scheduled / Đơn hàng đã được lên lịch bay", body),
        log_label="mission scheduled",
    )


# ── 4. Đang giao ───────────────────────────────────────────────────────────────

async def send_delivery_email(
    to_email: str,
    order_id: str,
    mission_code: str | None = None,
    frontend_url: str | None = None,
    destination_hub: dict | None = None,
    origin_hub: dict | None = None,
    eta: str | None = None,
    receiver_name: str | None = None,
    receiver_phone: str | None = None,
) -> bool:
    """Đơn đang được drone giao: Hub đích (kèm địa chỉ), ETA, người nhận và 3 bước nhận hàng."""
    accent = "#2563eb"
    rows = [("Estimated arrival", _e(eta) if eta else None)]
    body = (
        "<p>Your order is on its way by drone to the destination hub. / "
        "Đơn hàng đang được drone vận chuyển tới Hub đích.</p>"
        f"<p><b>Order ID:</b> {_e(order_id)}</p>{_table(rows)}"
        f"{_hub_card('Arriving at — pick up here / Hub nhận hàng', hub_info(destination_hub), '#16a34a')}"
        f"{_recipient_card(receiver_name, receiver_phone)}"
        "<p style='font-size:13px;color:#374151'>We will email you again when the package is ready for collection. / "
        "Chúng tôi sẽ gửi email khi hàng sẵn sàng để nhận.</p>"
        f"{_pickup_steps(order_id, accent, receiver_phone=receiver_phone)}"
        f"{_button(_tracking_url(frontend_url, order_id), 'Track Order', accent)}"
    )
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Order {order_id} is out for delivery",
        html_body=_layout(accent, "Your Order Is Out for Delivery / Đơn hàng đang được giao", body),
        log_label="delivery",
    )


# ── 5. Tới Hub đích, chờ nhận ──────────────────────────────────────────────────

async def send_hub_arrival_email(
    to_email: str,
    order_id: str,
    hub_name: str | None = None,
    frontend_url: str | None = None,
    hub: dict | None = None,
    arrived_at: str | None = None,
    reminder: bool = False,
    receiver_name: str | None = None,
    receiver_phone: str | None = None,
) -> bool:
    """Đơn đã tới Hub đích: tên + địa chỉ Hub, người nhận, 3 bước nhận hàng (lưu kho 5 ngày)."""
    accent = "#16a34a"
    hub_data = hub_info(hub) or ({"name": hub_name} if hub_name else None)
    rows = [("Arrived at", _e(arrived_at) if arrived_at else None)]
    intro = (
        "<p><b>Reminder:</b> your package is still waiting for you. / "
        "<b>Nhắc nhở:</b> kiện hàng của bạn vẫn đang chờ bạn tới nhận.</p>"
        if reminder else
        "<p>Your order has arrived at the destination hub. Please pick it up soon. / "
        "Đơn hàng đã tới Hub đích. Vui lòng sớm tới nhận hàng.</p>"
    )
    body = (
        f"{intro}<p><b>Order ID:</b> {_e(order_id)}</p>{_table(rows)}"
        f"{_hub_card('Pickup hub / Hub nhận hàng', hub_data, accent)}"
        f"{_recipient_card(receiver_name, receiver_phone)}"
        f"{_pickup_steps(order_id, accent, receiver_phone=receiver_phone)}"
        f"{_button(_tracking_url(frontend_url, order_id), 'View Order Details', accent)}"
    )
    heading = "Reminder: Package Waiting / Nhắc nhận hàng" if reminder else "Your Order Has Arrived! / Hàng đã tới Hub"
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Order {order_id} has arrived at the pickup hub",
        html_body=_layout(accent, heading, body),
        log_label="hub arrival",
    )


# ── 6. Sự cố chuyến bay ────────────────────────────────────────────────────────

async def send_incident_notification_email(
    to_email: str,
    order_id: str,
    incident_detail: str = "",
    role: str = "sender",  # "sender" hoặc "receiver"
    hub: dict | None = None,
    frontend_url: str | None = None,
    reason_code: str | None = None,   # "WEATHER" | "OPERATOR" | None
    weather: dict | None = None,
) -> bool:
    """
    Sự cố chuyến bay. Người nhận chỉ cần biết: hàng an toàn + chưa cần tới Hub (không có chi tiết kỹ thuật).
    Người gửi thêm lý do ngắn gọn và Hub đang giữ hàng.
    """
    accent = "#dc2626"
    is_sender = role == "sender"
    if is_sender:
        short = (incident_detail or "").strip()
        short = (short[:140] + "…") if len(short) > 140 else short
        detail_html = (
            f"<p style='font-size:13px;color:#4b5563'>Note from our team / Ghi chú từ đội kỹ thuật: {_e(short)}</p>"
            if short and not reason_code else ""
        )
        body = (
            f"<p>Your order <b>#{_e(order_id)}</b> hit a problem during the flight, but your package is safe. We are arranging "
            f"another flight and will let you know. You do not need to do anything. / Đơn hàng <b>#{_e(order_id)}</b> gặp "
            f"sự cố trong lúc bay nhưng kiện hàng vẫn an toàn. Chúng tôi đang sắp xếp chuyến bay khác và sẽ báo bạn. "
            f"Bạn không cần làm gì thêm.</p>"
            f"{_reason_block(reason_code, weather, accent)}{detail_html}"
            f"{_hub_card('Your package is being kept at / Hàng đang được giữ tại', hub_info(hub), accent)}"
            f"{_button(_tracking_url(frontend_url, order_id, sender=True), 'View Order', accent)}"
        )
    else:
        body = (
            f"<p>The delivery of order <b>#{_e(order_id)}</b> is delayed because of a technical problem. "
            f"The package is safe. <b>Please do not go to the hub yet</b> — we will email you when it is ready to collect. / "
            f"Việc giao đơn hàng <b>#{_e(order_id)}</b> bị chậm do sự cố kỹ thuật. Kiện hàng vẫn an toàn. "
            f"<b>Vui lòng chưa tới Hub</b> — chúng tôi sẽ email khi hàng sẵn sàng để nhận.</p>"
            f"{_reason_block(reason_code, weather, accent)}"
            f"{_button(_tracking_url(frontend_url, order_id), 'Track Order', accent)}"
        )
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Delivery delayed — Order {order_id} / Giao hàng bị chậm",
        html_body=_layout(accent, "Delivery Delayed / Giao hàng bị chậm", body, "DroneOptAI"),
        log_label=f"incident ({'sender' if is_sender else 'receiver'})",
    )


# ── 7. Hoàn tiền / Hủy đơn / Đền bù trễ hạn SLA ────────────────────────────────

_REFUND_HEADINGS = {
    "FULL": "Full refund processed / Hoàn tiền toàn bộ",
    "PARTIAL": "Partial refund processed / Hoàn tiền một phần",
    "SLA_COMPENSATION": "Late-delivery compensation / Đền bù giao hàng trễ",
    "HUB_CHANGE": "100% refund — hub change / Hoàn 100% do đổi Hub",
    "CUSTOMER_CANCEL": "Order cancelled & 100% refunded / Hủy đơn và hoàn 100%",
}


async def send_refund_email(
    to_email: str,
    order_id: str,
    refund_amount: float,
    refund_reason: str,
    refund_type: str | None = None,
    original_amount: float | None = None,
    origin_hub: dict | None = None,
    destination_hub: dict | None = None,
    late_minutes: float | None = None,
    weather_summary: str | None = None,
    frontend_url: str | None = None,
    reason_code: str | None = None,   # "HUB_CHANGE" | "WEATHER" | "OPERATOR" | "CUSTOMER_CANCEL"
    weather: dict | None = None,
) -> bool:
    """
    Hoàn tiền / đền bù với lý do viết đơn giản (đổi Hub, thời tiết kèm gió/mưa, hoặc lỗi điều phối).
    Không đưa mã chính sách hay thông số kỹ thuật vào email.
    """
    kind = refund_type if refund_type in _REFUND_HEADINGS else "FULL"
    code = reason_code or {"HUB_CHANGE": "HUB_CHANGE", "CUSTOMER_CANCEL": "CUSTOMER_CANCEL"}.get(kind)
    accent = "#16a34a" if kind != "SLA_COMPENSATION" else "#0ea5e9"
    reason_html = _reason_block(code, weather, accent)
    rows = [
        ("Refund amount", f"<span style='color:{accent}'>{refund_amount:,.0f} VND</span>"),
        ("Amount paid", f"{original_amount:,.0f} VND" if original_amount and kind in ("PARTIAL", "SLA_COMPENSATION") else None),
        ("Delay", f"about {late_minutes:.0f} min / khoảng {late_minutes:.0f} phút" if late_minutes else None),
        ("Reason", _e(refund_reason) if not reason_html else None),
    ]
    show_hubs = kind in ("HUB_CHANGE", "CUSTOMER_CANCEL", "SLA_COMPENSATION")
    next_step = (
        "<p style='color:#374151'>You can place a new order with another hub at any time. / "
        "Bạn có thể đặt đơn mới với Hub khác bất cứ lúc nào.</p>" if kind == "HUB_CHANGE" else ""
    )
    body = (
        f"<p>We have processed a refund for your order. / Chúng tôi đã xử lý hoàn tiền cho đơn hàng của bạn.</p>"
        f"<p><b>Order ID:</b> {_e(order_id)}</p>{_table(rows)}{reason_html}{next_step}"
        + (f"{_hub_card('Origin hub / Hub gốc', hub_info(origin_hub), accent)}"
           f"{_hub_card('Destination hub / Hub đích', hub_info(destination_hub), '#16a34a')}" if show_hubs else "")
        + "<p style='color:#4b5563'>The refund reaches your bank account within 1–3 business days. / "
          "Tiền hoàn về tài khoản ngân hàng của bạn trong 1–3 ngày làm việc.</p>"
        + _button(_tracking_url(frontend_url, order_id, sender=True), "View Order", accent)
    )
    heading = _REFUND_HEADINGS[kind]
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] {heading.split(' / ')[0]} — order {order_id}",
        html_body=_layout(accent, heading, body, "DroneOptAI — Refund"),
        log_label="refund",
    )


# ── 8. Đơn bị hủy ──────────────────────────────────────────────────────────────

async def send_order_cancelled_email(
    to_email: str,
    order_id: str,
    reason: str | None = None,
    refunded: bool = False,
    frontend_url: str | None = None,
    destination_hub: dict | None = None,
) -> bool:
    """Thông báo đơn hàng đã bị hủy (gửi người nhận): không cần tới Hub nhận hàng."""
    accent = "#6b7280"
    body = (
        f"<p>Order <b>#{_e(order_id)}</b> has been cancelled. <b>Please do not go to the hub to collect it.</b> / "
        f"Đơn hàng <b>#{_e(order_id)}</b> đã bị hủy. <b>Vui lòng không tới Hub để nhận hàng.</b></p>"
        f"{_table([('Reason', _e(reason) if reason else None)])}"
        f"{_hub_card('Pickup hub (no longer needed) / Hub nhận hàng (không còn cần thiết)', hub_info(destination_hub), accent)}"
        + ("<p>The sender's payment will be refunded. / Khoản thanh toán của người gửi sẽ được hoàn lại.</p>" if refunded else "")
        + _button(_tracking_url(frontend_url, order_id), "View Order", accent)
    )
    return await _send_brevo_email_async(
        to_email=to_email,
        subject=f"[DroneOptAI] Order {order_id} has been cancelled",
        html_body=_layout(accent, "Order Cancelled / Đơn hàng đã bị hủy", body),
        log_label="order cancelled",
    )
