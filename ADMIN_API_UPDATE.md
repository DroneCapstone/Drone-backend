# Admin API Update

**Branch:** `feat/proof-images-audit-trail`
**Commit:** `4dc675e`

---

## New Endpoints

### 1. GET `/api/v1/admin/fleet/battery-history`

Lịch sử sử dụng pin toàn hệ thống, gom theo Mission và từng Leg.

**Query Params:**

| Param | Type | Mô tả |
|-------|------|-------|
| `drone_id` | string | Lọc theo drone |
| `battery_id` | string | Lọc theo battery |
| `limit` | int | Mặc định 100, tối đa 500 |
| `offset` | int | Mặc định 0 |

**Response mỗi item:**

```json
{
  "action": "install",
  "stage": "BATTERY_INSTALLED_ON_DRONE",
  "mission_id": "MSN-20261129-0001",
  "order_id": "ORD-20261129-0001",
  "leg_id": 12,
  "leg_sequence_no": 1,
  "drone_id": "FC15-DRN0020",
  "from_hub_id": 1,
  "from_hub_name": "Hub Hà Nội",
  "to_hub_id": 3,
  "to_hub_name": "Hub Đà Nẵng",
  "installed_battery_id": "TB48-BAT0020",
  "installed_battery_code": "TB48S-20261001",
  "battery_model": "TB48",
  "removed_battery_id": null,
  "battery_pct_begin": 100,
  "battery_pct_end": 42,
  "leg_started_at": "2026-11-29T09:00:00",
  "leg_completed_at": "2026-11-29T11:30:00",
  "technician_id": "tech-001",
  "technician_name": "Nguyen Van A",
  "recorded_at": "2026-11-29T09:00:00"
}
```

**Logic:**
- Leg 1 → `action: install`
- Leg 2+ → `action: swap` (thay pin tại relay hub)
- `battery_pct_end` lấy từ `mission.battery_charge_at_arrival` cho leg cuối

---

### 2. GET `/api/v1/admin/fleet/work-orders`

Danh sách Work Order toàn hệ thống. Tránh FE phải gọi API theo từng Drone.

**Query Params:**

| Param | Type | Mô tả |
|-------|------|-------|
| `status` | string | Lọc: `Pending`, `In Progress`, `Completed` |
| `drone_id` | string | Lọc theo drone |
| `limit` | int | Mặc định 100, tối đa 500 |
| `offset` | int | Mặc định 0 |

**Response mỗi item:**

```json
{
  "id": 42,
  "drone_id": "FC15-DRN0020",
  "drone_code": "FC15-DRN0020",
  "drone_model": "DJI FlyCart 15 Heavy",
  "technician_id": "tech-001",
  "technician_name": "Nguyen Van A",
  "issue_description": "Telemetry signal lost",
  "action_taken": "Replaced telemetry module",
  "diagnosis": "Antenna connector loose",
  "status": "Completed",
  "resulting_drone_status": "Available",
  "inspection_items_json": [...],
  "proof_image_url": "https://.../uploads/work_orders/...",
  "parts_replaced_proof_url": "https://.../uploads/work_orders/...",
  "created_at": "2026-11-29T08:00:00",
  "completed_at": "2026-11-29T10:00:00"
}
```

---

### 3. GET `/api/v1/admin/fleet/maintenance-alerts`

Danh sách cảnh báo bảo trì toàn hệ thống, liên kết Work Order và Drone.

**Query Params:**

| Param | Type | Mô tả |
|-------|------|-------|
| `status` | string | Lọc: `Pending`, `Acknowledged`, `Resolved` |
| `drone_id` | string | Lọc theo drone |
| `limit` | int | Mặc định 100, tối đa 500 |
| `offset` | int | Mặc định 0 |

**Response mỗi item:**

```json
{
  "id": 15,
  "drone_id": "FC15-DRN0020",
  "drone_code": "FC15-DRN0020",
  "drone_model": "DJI FlyCart 15 Heavy",
  "hub_id": 3,
  "hub_name": "Hub Đà Nẵng",
  "source": "Incident",
  "title": "Telemetry signal lost (>10s)",
  "description": "...",
  "status": "Pending",
  "work_order_id": 42,
  "work_order_status": "In Progress",
  "work_order_action": "Replaced telemetry module",
  "mission_id": "MSN-20261129-0001",
  "incident_id": 7,
  "created_at": "2026-11-29T12:00:00",
  "handled_at": null,
  "handled_by": null
}
```

---

### 4. GET `/api/v1/admin/orders/package-history`

Lịch sử xử lý hàng hóa theo Order, liên kết Mission và Flight.

**Query Params:**

| Param | Type | Mô tả |
|-------|------|-------|
| `status` | string | Lọc theo order status |
| `hub_id` | int | Lọc theo origin hoặc destination hub |
| `limit` | int | Mặc định 100, tối đa 500 |
| `offset` | int | Mặc định 0 |

**Response mỗi item:**

```json
{
  "order_id": "ORD-20261129-0001",
  "order_status": "DELIVERED_TO_CUSTOMER",
  "payment_status": "PAID",
  "receiver_name": "Tran Thi B",
  "package_type": "Standard",
  "payload_kg": 2.5,
  "origin_hub_id": 1,
  "origin_hub_name": "Hub Hà Nội",
  "destination_hub_id": 3,
  "destination_hub_name": "Hub Đà Nẵng",
  "created_at": "2026-11-29T07:00:00",
  "mission_id": "MSN-20261129-0001",
  "mission_status": "MISSION_COMPLETED",
  "drone_id": "FC15-DRN0020",
  "drone_departed_at": "2026-11-29T09:00:00",
  "drone_arrived_at": "2026-11-29T11:30:00",
  "arrival_confirmed_at": "2026-11-29T11:35:00",
  "milestones": {
    "received_at_origin": "2026-11-29T08:00:00",
    "loaded_to_drone": "2026-11-29T08:50:00",
    "unloaded_from_drone": "2026-11-29T11:35:00",
    "customer_pickup": "2026-11-29T14:00:00"
  },
  "stages_recorded": [
    "CUSTOMER_PICKUP_CONFIRMED",
    "PACKAGE_LOADED_TO_DRONE",
    "PACKAGE_RECEIVED_AT_ORIGIN_HUB",
    "PACKAGE_UNLOADED_FROM_DRONE"
  ],
  "proof_images_count": 4,
  "proof_images": [...]
}
```

---

## Fixed / Updated Endpoints

### 5. GET `/api/v1/admin/orders/{order_id}/proof-images`

**Vấn đề:** Trả 404 vì path sai (`/orders/` thay vì `/admin/orders/`).

**Fix:** Sửa route từ `"/orders/{order_id}/proof-images"` → `"/admin/orders/{order_id}/proof-images"`.

**Thêm mới:** `technician_name` trong mỗi proof image entry.

**Response:**

```json
{
  "order_id": "ORD-20261129-0001",
  "order_status": "DELIVERED_TO_CUSTOMER",
  "payment_status": "PAID",
  "created_at": "2026-11-29T07:00:00",
  "origin_hub_id": 1,
  "destination_hub_id": 3,
  "package_label": "LABEL-001",
  "package_type": "Standard",
  "payload_kg": 2.5,
  "proof_images_count": 4,
  "stages_recorded": [
    "PACKAGE_RECEIVED_AT_ORIGIN_HUB",
    "PACKAGE_LOADED_TO_DRONE",
    "PACKAGE_UNLOADED_FROM_DRONE",
    "CUSTOMER_PICKUP_CONFIRMED"
  ],
  "proof_images": [
    {
      "stage": "PACKAGE_RECEIVED_AT_ORIGIN_HUB",
      "proof_image_url": "https://.../uploads/proofs/...",
      "technician_id": "tech-001",
      "technician_name": "Nguyen Van A",
      "hub_id": 1,
      "recorded_at": "2026-11-29T08:00:00"
    }
  ],
  "activity_logs": [...]
}
```

---

### 6. GET `/api/v1/operator/missions/{mission_id}/proof-images`

**Xác nhận:** Admin có quyền truy cập vì `allow_operator = RoleChecker([OPERATOR, ADMIN])`.

Trả về ảnh theo từng chặng:

| Stage | Nguồn |
|-------|-------|
| `DRONE_CHECKIN_RELAY` | `activity_logs` |
| `DRONE_CHECKOUT_RELAY` | `activity_logs` |
| `PACKAGE_LOADED_TO_DRONE` | `order.proof_images_json` |
| `PACKAGE_UNLOADED_FROM_DRONE` | `order.proof_images_json` |

Không bao gồm `CUSTOMER_PICKUP_CONFIRMED`.

---

### 7. GET `/api/v1/admin/fleet/flights/{flight_id}`

**Thêm mới:** `order_id`, `legs[]`, `incidents[]` vào response.

**Response (fields mới):**

```json
{
  "flight_id": "FLT-20261129-0001",
  "mission_id": "MSN-20261129-0001",
  "order_id": "ORD-20261129-0001",
  "drone_id": "FC15-DRN0020",
  "legs": [
    {
      "leg_id": 12,
      "sequence_no": 1,
      "from_hub_id": 1,
      "from_hub_name": "Hub Hà Nội",
      "to_hub_id": 3,
      "to_hub_name": "Hub Đà Nẵng",
      "battery_id": "TB48-BAT0020",
      "battery_code": "TB48S-20261001",
      "status": "COMPLETED",
      "started_at": "2026-11-29T09:00:00",
      "completed_at": "2026-11-29T11:30:00"
    }
  ],
  "legs_count": 1,
  "incidents": [
    {
      "id": 7,
      "severity": "High",
      "status": "CLOSED",
      "description": "Telemetry signal lost",
      "reported_at": "2026-11-29T10:00:00"
    }
  ],
  "incidents_count": 0
}
```

---

## Files Changed

| File | Thay đổi |
|------|---------|
| `app/modules/fleet/admin/router.py` | Thêm 3 endpoints mới: `/battery-history`, `/work-orders`, `/maintenance-alerts`. Enrich `/flights/{id}` với legs + incidents |
| `app/modules/system/admin/router.py` | Thêm `/admin/orders/package-history`. Fix path `/admin/orders/{id}/proof-images`. Thêm `technician_name` vào proof images |

---

## Notes

- Tất cả endpoints yêu cầu `Authorization: Bearer <admin_token>`
- `technician_name` được enrich từ bảng `users` cho các API lịch sử
- `/admin/fleet/battery-history` đọc từ `missions` + `mission_legs` (không phụ thuộc `activity_logs`) nên trả đầy đủ kể cả chuyến bay không thay pin
- `/admin/orders/package-history` sort by `created_at DESC`
- `/admin/fleet/battery-history` sort by `recorded_at DESC`
- `/admin/fleet/work-orders` sort by `id DESC`
- `/admin/fleet/maintenance-alerts` sort by `id DESC`
