"""
app/shared/weather.py
─────────────────────
Fetch thời tiết thực tế từ Open-Meteo API theo tọa độ (lat, lng).

Open-Meteo:
- Hoàn toàn miễn phí, không cần API key, không giới hạn calls
- Dữ liệu từ các mô hình khí tượng quốc gia (NOAA, ECMWF, DWD)
- Docs: https://open-meteo.com/en/docs
"""

import asyncio
import time
import weakref
import httpx
from typing import Optional
from dataclasses import dataclass


@dataclass
class WeatherData:
    temperature: Optional[float] = None        # °C
    apparent_temperature: Optional[float] = None  # °C cảm giác
    dew_point: Optional[float] = None  # °C điểm sương
    humidity: Optional[float] = None           # %
    wind_speed: Optional[float] = None         # m/s
    wind_gust: Optional[float] = None  # m/s gió giật
    wind_direction: Optional[float] = None  # độ (0-360)
    precipitation: Optional[float] = None      # mm
    pressure: Optional[float] = None           # hPa
    cloud_cover: Optional[float] = None        # %
    weather_code: Optional[int] = None         # WMO weather code
    condition_label: str = "Clear sky"  # Nhãn mô tả tiếng Việt


# In-memory cache theo lưới 0.05° (~5.5 km, phù hợp độ phân giải Open-Meteo) kèm Stale-While-Revalidate (SWR)
# [PERF NOTE] Fresh TTL 15 phút (900s, khớp chu kỳ cập nhật Open-Meteo), Stale TTL 60 phút (3600s) tự làm mới ngầm
# để API /analyze không bao giờ bị block chờ HTTP bên ngoài khi cache vừa hết hạn.
_WEATHER_CACHE: dict[tuple[float, float], tuple[float, Optional[WeatherData]]] = {}
_WEATHER_CACHE_TTL_SEC = 900.0
_WEATHER_STALE_TTL_SEC = 3600.0
_WEATHER_NEG_CACHE_TTL_SEC = 20.0
_WEATHER_CACHE_MAX = 512
_WEATHER_CLIENTS_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()
_WEATHER_INFLIGHT_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[float, float], asyncio.Future]] = weakref.WeakKeyDictionary()


def _weather_grid_key(lat: float, lng: float) -> tuple[float, float]:
    """Làm tròn tọa độ theo lưới 0.1 độ (~11 km, khớp độ phân giải lưới Open-Meteo) để tối đa cache hit."""
    return (
        round(float(lat or 0.0), 1),
        round(float(lng or 0.0), 1),
    )


def _set_weather_cache(cache_key: tuple[float, float], value: Optional[WeatherData]) -> None:
    if len(_WEATHER_CACHE) >= _WEATHER_CACHE_MAX:
        _WEATHER_CACHE.clear()
    _WEATHER_CACHE[cache_key] = (time.monotonic(), value)


def _get_weather_async_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    client = _WEATHER_CLIENTS_BY_LOOP.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(timeout=3.0)
        _WEATHER_CLIENTS_BY_LOOP[loop] = client
    return client


# WMO weather code → mô tả ngắn gọn
WMO_DESCRIPTIONS = {
    0:  "Clear sky",
    1:  "Mainly clear",
    2:  "Partly cloudy",
    3:  "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    71: "Slight snow",
    73: "Moderate snow",
    75: "Heavy snow",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


def weather_description(code: Optional[int]) -> str:
    """Chuyển WMO weather code thành mô tả tiếng Việt."""
    if code is None:
        return "Unknown"
    return WMO_DESCRIPTIONS.get(code, f"Code {code}")


async def _fetch_weather_network(
    lat: float,
    lng: float,
    cache_key: tuple[float, float],
    use_cache: bool,
) -> Optional[WeatherData]:
    """Thực thi gọi HTTP Open-Meteo có deduplication in-flight theo `cache_key`."""
    loop = asyncio.get_running_loop()
    inflight_map = _WEATHER_INFLIGHT_BY_LOOP.setdefault(loop, {})
    if use_cache and cache_key in inflight_map:
        try:
            return await asyncio.shield(inflight_map[cache_key])
        except Exception:
            return None

    fut = loop.create_future() if use_cache else None
    if fut is not None:
        inflight_map[cache_key] = fut

    url = (
        f"https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat}&longitude={lng}"
        f"&current=temperature_2m,apparent_temperature,dew_point_2m,"
        f"relative_humidity_2m,wind_speed_10m,wind_gusts_10m,wind_direction_10m,"
        f"precipitation,surface_pressure,cloud_cover,weather_code"
        f"&wind_speed_unit=ms"
        f"&timezone=Asia%2FHo_Chi_Minh"
    )

    try:
        client = _get_weather_async_client()
        resp = await client.get(url)
        if resp.status_code != 200:
            if use_cache and cache_key not in _WEATHER_CACHE:
                _set_weather_cache(cache_key, None)
            if fut is not None and not fut.done():
                fut.set_result(None)
            return None

        data = resp.json().get("current", {})
        w_code = data.get("weather_code")
        cond_label = weather_description(int(w_code)) if w_code is not None else "Clear sky"
        w_obj = WeatherData(
            temperature=data.get("temperature_2m"),
            apparent_temperature=data.get("apparent_temperature"),
            dew_point=data.get("dew_point_2m"),
            humidity=data.get("relative_humidity_2m"),
            wind_speed=data.get("wind_speed_10m"),
            wind_gust=data.get("wind_gusts_10m"),
            wind_direction=data.get("wind_direction_10m"),
            precipitation=data.get("precipitation"),
            pressure=data.get("surface_pressure"),
            cloud_cover=data.get("cloud_cover"),
            weather_code=int(w_code) if w_code is not None else None,
            condition_label=cond_label,
        )
        _set_weather_cache(cache_key, w_obj)
        if fut is not None and not fut.done():
            fut.set_result(w_obj)
        return w_obj

    except Exception:
        if use_cache and cache_key not in _WEATHER_CACHE:
            _set_weather_cache(cache_key, None)
        if fut is not None and not fut.done():
            fut.set_result(None)
        return None
    finally:
        if fut is not None and inflight_map.get(cache_key) is fut:
            inflight_map.pop(cache_key, None)


async def fetch_weather(lat: float, lng: float, use_cache: bool = True) -> Optional[WeatherData]:
    """
    Gọi Open-Meteo API lấy thời tiết hiện tại tại tọa độ (lat, lng).
    Hỗ trợ lưới 0.05° (~5.5 km), fresh cache 15 phút và Stale-While-Revalidate 60 phút
    (trả ngay dữ liệu cũ và làm mới ngầm ở nền) để API không bị block chờ HTTP bên ngoài.
    """
    cache_key = _weather_grid_key(lat, lng)
    now_mono = time.monotonic()

    if use_cache and cache_key in _WEATHER_CACHE:
        cached_at, cached_data = _WEATHER_CACHE[cache_key]
        age = now_mono - cached_at
        if cached_data is not None:
            if age <= _WEATHER_CACHE_TTL_SEC:
                return cached_data
            if age <= _WEATHER_STALE_TTL_SEC:
                loop = asyncio.get_running_loop()
                inflight_map = _WEATHER_INFLIGHT_BY_LOOP.setdefault(loop, {})
                if cache_key not in inflight_map:
                    asyncio.create_task(_fetch_weather_network(lat, lng, cache_key, True))
                return cached_data
        elif age <= _WEATHER_NEG_CACHE_TTL_SEC:
            return None

    return await _fetch_weather_network(lat, lng, cache_key, use_cache)


def weather_to_override_dict(weather: Optional[WeatherData]) -> Optional[dict]:
    """Chuyển WeatherData thành dict tham số để truyền trực tiếp vào AI predict_flight_energy."""
    if not weather:
        return None
    return {
        "temperature_c": weather.temperature,
        "humidity_pct": weather.humidity,
        "avg_wind_speed": weather.wind_speed,
        "wind_gust_ms": weather.wind_gust,
        "wind_dir_deg": weather.wind_direction,
        "pressure_hpa": weather.pressure,
        "cloud_cover_pct": weather.cloud_cover,
        "precipitation_mm": weather.precipitation,
        "weather_code": weather.weather_code,
        "condition_label": weather.condition_label,
    }


def evaluate_weather_safety(weather: Optional[WeatherData], altitude_m: float = 45.0) -> dict:
    """
    Đánh giá mức độ an toàn thời tiết trên tuyến bay (kể cả hiệu ứng gió mạnh hơn ở tầng cao 60m).
    Ngưỡng xấu: gió hiệu dụng >= 8.0 m/s, gió giật >= 11.0 m/s, mưa >= 2.0 mm, hoặc mã giông/mưa to.
    """
    if not weather:
        return {
            "temperature_c": None,
            "wind_speed_ms": None,
            "wind_gust_ms": None,
            "precipitation_mm": None,
            "humidity_pct": None,
            "condition_label": "Weather data unavailable",
            "is_bad_weather": False,
            "warning_message": None,
            "weather_summary": "Normal weather (default)",
        }

    # Hiệu ứng đứt gió (Wind Shear): gió tầng 60m thường mạnh hơn mặt đất ~15%
    wind_mult = 1.15 if altitude_m >= 60.0 else 1.0
    base_wind = float(weather.wind_speed or 0.0)
    base_gust = float(weather.wind_gust or base_wind)
    eff_wind = round(base_wind * wind_mult, 1)
    eff_gust = round(base_gust * wind_mult, 1)
    precip = float(weather.precipitation or 0.0)
    temp = weather.temperature
    hum = weather.humidity
    w_code = weather.weather_code
    cond = weather.condition_label or (weather_description(w_code) if w_code is not None else "Clear sky")

    warnings = []
    if eff_wind >= 8.0:
        alt_note = f" at {int(altitude_m)}m altitude" if altitude_m >= 60.0 else ""
        warnings.append(f"Strong wind {eff_wind:.1f} m/s{alt_note} (>= 8.0 m/s safety threshold)")
    if eff_gust >= 11.0:
        warnings.append(f"Wind gusts {eff_gust:.1f} m/s")
    if precip >= 2.0:
        warnings.append(f"Heavy rain {precip:.1f} mm")
    elif w_code in (65, 82, 95, 96, 99):
        warnings.append(f"Extreme weather ({cond})")

    is_bad = len(warnings) > 0
    if is_bad:
        if altitude_m >= 60.0 and eff_wind >= 8.0:
            summary = (
                f"Flight Advisory ({cond}): {'; '.join(warnings)}. "
                "Upper-air wind shear increases drag and battery drain — prefer a lower-altitude (≤45m) or alternate detour corridor, or delay takeoff."
            )
        else:
            summary = (
                f"Flight Advisory ({cond}): {'; '.join(warnings)}. "
                "Elevated flight risk and energy consumption — inspect battery safety margin (>=20%) or consider delaying dispatch."
            )
    elif eff_wind >= 5.0 or eff_gust >= 8.0 or precip >= 0.2:
        summary = (
            f"Flyable with Caution ({cond}): Moderate air resistance at {int(altitude_m)}m altitude "
            "may slightly increase battery draw; maintain Eco/Safe cruise speed to protect landing reserve."
        )
    else:
        summary = (
            f"Optimal Flight Window ({cond}): Calm airflow and dry conditions keep aerodynamic drag minimal, "
            "supporting normal cruise speed and reliable battery reserve."
        )

    return {
        "temperature_c": round(float(temp), 1) if temp is not None else None,
        "wind_speed_ms": eff_wind,
        "wind_gust_ms": eff_gust,
        "precipitation_mm": round(precip, 2),
        "humidity_pct": round(float(hum), 1) if hum is not None else None,
        "condition_label": cond,
        "is_bad_weather": is_bad,
        "warning_message": "; ".join(warnings) if warnings else None,
        "weather_summary": summary,
    }
