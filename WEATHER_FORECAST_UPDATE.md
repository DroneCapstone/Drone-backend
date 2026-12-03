# Weather Forecast per Hub Update

**Branch:** `feat/proof-images-audit-trail`
**Commit:** `c9d2f3e`

---

## Tổng quan

Trước đây hệ thống chỉ lấy thời tiết **hiện tại** tại midpoint của từng leg (trung điểm giữa 2 hub). Sau update này, mỗi route option trong route analysis sẽ trả thêm `hub_weather_forecast` — thời tiết tại **từng Hub cụ thể** theo **thời gian bay tích lũy**.

**Ví dụ:**
```
Hub A (cất cánh lúc T+0)   → thời tiết hiện tại tại Hub A
Hub B (đến lúc T+14 phút)  → dự báo tại Hub B lúc T+14p
Hub C (đến lúc T+28 phút)  → dự báo tại Hub C lúc T+28p
```

---

## Hàm mới trong `app/shared/weather.py`

### `fetch_weather_at(lat, lng, offset_minutes)`

Lấy thời tiết tại tọa độ `(lat, lng)` tại thời điểm `now + offset_minutes`.

```python
async def fetch_weather_at(
    lat: float,
    lng: float,
    offset_minutes: float = 0.0,
) -> Optional[WeatherData]
```

**Logic:**
- `offset_minutes = 0` → gọi `fetch_weather()` thông thường (thời tiết hiện tại)
- `offset_minutes > 0` → gọi Open-Meteo **hourly forecast** (`&hourly=...&forecast_hours=N`)
- Làm tròn offset về giờ gần nhất (Open-Meteo hourly resolution = 1 giờ)
- Giới hạn tối đa 48 giờ
- Cache TTL riêng: 30 phút cho hourly forecast (ít thay đổi hơn current)
- Fallback về `fetch_weather()` nếu hourly API lỗi

---

### `fetch_route_weather(hubs, leg_durations_min, altitude_m)`

Lấy thời tiết tại **từng Hub** theo thời gian bay tích lũy, fetch song song.

```python
async def fetch_route_weather(
    hubs: list,                      # list Hub objects (origin + relay + destination)
    leg_durations_min: list[float],  # thời gian từng leg (phút)
    altitude_m: float = 50.0,        # độ cao bay để evaluate wind shear
) -> list[dict]
```

**Tham số `hubs`:**
- `hubs[0]` = Hub xuất phát → `offset = 0` (thời tiết hiện tại)
- `hubs[1]` = Hub relay hoặc đích → `offset = leg_durations_min[0]`
- `hubs[2]` = Hub đích (nếu có relay) → `offset = leg_durations_min[0] + leg_durations_min[1]`

**Response mỗi phần tử:**
```json
{
  "hub_id": 1,
  "hub_name": "Hub Hà Nội",
  "arrival_offset_min": 0.0,
  "is_forecast": false,
  "weather": {
    "temperature_c": 28.5,
    "wind_speed_ms": 3.2,
    "wind_gust_ms": 5.1,
    "precipitation_mm": 0.0,
    "humidity_pct": 75.0,
    "condition_label": "Partly cloudy",
    "is_bad_weather": false,
    "warning_message": null,
    "weather_summary": "Optimal Flight Window (Partly cloudy): Calm airflow..."
  }
}
```

---

## Tích hợp vào Route Analysis

**File:** `app/modules/missions/operator/router.py`

Trong `compute_mission_routes_internal()`, sau khi build `legs_raw`:

```python
# Tính leg_durations từ distance + speed
# Gọi fetch_route_weather() song song cho tất cả hubs trong route
hub_weather_forecast = await fetch_route_weather(
    hubs=route_hubs,
    leg_durations_min=leg_durations,
    altitude_m=route_altitude,
)
```

Field mới được thêm vào `RouteOptionSchema`:

```python
hub_weather_forecast: Optional[list] = None
```

---

## Response Example (Route Analysis)

```json
{
  "routeId": "R-ORD-001-FAST",
  "route_string": "Hub HN → Hub ĐN",
  "distanceKm": 10.5,
  "predictedDurationMin": 15,
  "weather": {
    "is_bad_weather": false,
    "weather_summary": "Optimal Flight Window..."
  },
  "hub_weather_forecast": [
    {
      "hub_id": 1,
      "hub_name": "Hub Hà Nội",
      "arrival_offset_min": 0.0,
      "is_forecast": false,
      "weather": {
        "temperature_c": 28.5,
        "wind_speed_ms": 3.2,
        "condition_label": "Partly cloudy",
        "is_bad_weather": false,
        "weather_summary": "Optimal Flight Window..."
      }
    },
    {
      "hub_id": 3,
      "hub_name": "Hub Đà Nẵng",
      "arrival_offset_min": 14.6,
      "is_forecast": true,
      "weather": {
        "temperature_c": 31.0,
        "wind_speed_ms": 7.8,
        "condition_label": "Slight rain",
        "is_bad_weather": false,
        "warning_message": null,
        "weather_summary": "Flyable with Caution..."
      }
    }
  ]
}
```

---

## Thời gian bay tính như thế nào

```
flight_time (phút) = (khoảng_cách_km × 1000 m) ÷ tốc_độ_m_s ÷ 60
```

**Tốc độ bay hành trình:** `12.0 m/s` (~43.2 km/h)

| Khoảng cách | Thời gian bay |
|-------------|--------------|
| 5 km | ~7 phút |
| 10 km | ~14 phút |
| 20 km | ~28 phút |
| 30 km | ~42 phút |

Relay hub overhead: +3 phút mỗi hub trung gian (không tính vào flight_time).

---

## Open-Meteo API

**Current weather** (đã có trước):
```
GET https://api.open-meteo.com/v1/forecast
  ?latitude=...&longitude=...
  &current=temperature_2m,wind_speed_10m,...
```

**Hourly forecast** (mới thêm):
```
GET https://api.open-meteo.com/v1/forecast
  ?latitude=...&longitude=...
  &hourly=temperature_2m,wind_speed_10m,...
  &forecast_hours=2
  &timezone=Asia/Ho_Chi_Minh
```

---

## Cache Strategy

| Loại | TTL | Stale TTL |
|------|-----|-----------|
| Current weather | 15 phút | 60 phút (SWR) |
| Hourly forecast | 30 phút | — |

Cache key cho hourly: `(lat_grid, lng_grid, hour_offset)` — tách biệt với current cache.

---

## Files Changed

| File | Thay đổi |
|------|---------|
| `app/shared/weather.py` | Thêm `fetch_weather_at()`, `fetch_route_weather()` |
| `app/modules/missions/schemas.py` | Thêm `hub_weather_forecast: Optional[list]` vào `RouteOptionSchema` |
| `app/modules/missions/operator/router.py` | Import `fetch_route_weather`, tích hợp vào `compute_mission_routes_internal()`, pass `hub_weather_forecast` vào `RouteOptionSchema` |

---

## Notes

- `hub_weather_forecast` là optional — nếu fetch thất bại hoàn toàn thì trả `null`, không ảnh hưởng route planning
- Wrapped trong `try/except` để lỗi weather không block mission analysis
- `is_forecast: true` giúp FE phân biệt dữ liệu thực tế vs dự báo
- `is_bad_weather` trong mỗi hub entry giúp FE highlight hub nào có thời tiết xấu khi drone đến
