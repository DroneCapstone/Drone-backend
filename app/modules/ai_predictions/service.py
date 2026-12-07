import math
import sys
from pathlib import Path
from typing import Optional

import joblib
import numpy as np
import pandas as pd

# Đảm bảo rs_dependencies nằm trong sys.path để unpickle ModelBundle (CatBoost research model)
RS_DEP_DIR = Path(__file__).parent / "rs_dependencies"
if RS_DEP_DIR.exists() and str(RS_DEP_DIR) not in sys.path:
    sys.path.insert(0, str(RS_DEP_DIR))

MODEL_DIR = Path(__file__).parent / "models"
if not MODEL_DIR.exists():
    MODEL_DIR = Path(__file__).parent / "model"

MODEL_PATH = MODEL_DIR / "dji_model.pkl"
TEST_SET_PATH = MODEL_DIR / "weather_test_set.csv"

MODEL_VERSION = "dji_only_catboost_fs_ops_env_v1"
MODEL_METRICS_NOTE = "CatBoostRegressor (DJI_M100, FS_OPS_ENV 11 features, holdout R2=0.930, MAE=1.14 m/Wh, WMAPE=3.94%)"

model_pipeline = None
_model_load_error: Optional[str] = None
try:
    if MODEL_PATH.exists():
        model_pipeline = joblib.load(MODEL_PATH)
except Exception as exc:
    _model_load_error = repr(exc)
    model_pipeline = None

df_weather = None
try:
    if TEST_SET_PATH.exists():
        df_weather = pd.read_csv(TEST_SET_PATH)
        default_weather = {
            "temperature_c": 25.0,
            "humidity_pct": 70.0,
            "avg_wind_speed": 5.0,
            "wind_gust_ms": 6.0,
            "wind_dir_deg": 180.0,
            "pressure_hpa": 1012.0,
            "cloud_cover_pct": 20.0,
        }
        df_weather = df_weather.fillna(value=default_weather)
except Exception:
    pass


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def calculate_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute initial geographic bearing in degrees [0, 360) clockwise from true North."""
    if lat1 == lat2 and lon1 == lon2:
        return 0.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return round((math.degrees(math.atan2(y, x)) + 360.0) % 360.0, 2)


def _safe_float(val, default: float) -> float:
    if val is None or pd.isna(val):
        return default
    try:
        f = float(val)
        return default if math.isnan(f) else f
    except (ValueError, TypeError):
        return default


def _estimate_dew_point_c(temp_c: float, humidity_pct: float) -> float:
    """Magnus formula fallback when dew_point_c is not supplied."""
    rh = max(1.0, min(100.0, float(humidity_pct)))
    a, b = 17.625, 243.04
    gamma = math.log(rh / 100.0) + (a * temp_c) / (b + temp_c)
    return round((b * gamma) / (a - gamma), 2)


_CATBOOST_INFER_CACHE: dict[tuple, dict] = {}
_CATBOOST_INFER_CACHE_MAX = 4096


def _compute_catboost_treeshap(model_features: dict, compute_shap: bool = True) -> Optional[dict]:
    """
    Chạy suy luận trực tiếp trên CatBoostRegressor (`dji_model.pkl`) và tính
    Exact TreeSHAP (`get_feature_importance(type='ShapValues')`).
    Target gốc của model nghiên cứu là `energy_efficiency` (m/Wh).
    Khi `compute_shap=False` (dùng trong Dijkstra pathfinding), bỏ qua TreeSHAP để tăng tốc ~15-20x
    nhưng vẫn giữ nguyên giá trị `pred_eff` (và `energy_wh`) giống 100%.
    """
    if model_pipeline is None or not hasattr(model_pipeline, "model") or not hasattr(model_pipeline, "transform"):
        return None
    try:
        feat_names = list(getattr(model_pipeline, "features", list(model_features.keys())))
        feat_key = tuple(round(float(model_features.get(k) or 0.0), 4) for k in feat_names)
        cache_key = (feat_key, bool(compute_shap))
        cached = _CATBOOST_INFER_CACHE.get(cache_key)
        if cached is not None:
            return cached
        if not compute_shap:
            cached_full = _CATBOOST_INFER_CACHE.get((feat_key, True))
            if cached_full is not None:
                return cached_full

        # DEF-10: model được train với payload tính bằng GRAM; phần còn lại của hệ thống dùng kg.
        model_input = dict(model_features)
        if model_input.get("payload") is not None:
            model_input["payload"] = float(model_input["payload"]) * 1000.0
        df_row = pd.DataFrame([{k: model_input.get(k) for k in feat_names}])
        X_proc = model_pipeline.transform(df_row)
        pred_eff = float(model_pipeline.model.predict(X_proc)[0])
        if math.isnan(pred_eff) or pred_eff <= 0.5:
            return None

        if not compute_shap:
            out = {
                "pred_eff": pred_eff,
                "base_eff": pred_eff,
                "phi_eff": {},
                "features": feat_names,
            }
            if len(_CATBOOST_INFER_CACHE) >= _CATBOOST_INFER_CACHE_MAX:
                _CATBOOST_INFER_CACHE.clear()
            _CATBOOST_INFER_CACHE[cache_key] = out
            return out

        from catboost import Pool

        shap_row = model_pipeline.model.get_feature_importance(Pool(X_proc), type="ShapValues")[0]
        base_eff = float(shap_row[-1])
        phi_eff = {feat: float(val) for feat, val in zip(feat_names, shap_row[:-1])}
        out = {
            "pred_eff": pred_eff,
            "base_eff": base_eff,
            "phi_eff": phi_eff,
            "features": feat_names,
        }
        if len(_CATBOOST_INFER_CACHE) >= _CATBOOST_INFER_CACHE_MAX:
            _CATBOOST_INFER_CACHE.clear()
        _CATBOOST_INFER_CACHE[cache_key] = out
        return out
    except Exception:
        return None


_FEATURE_LABELS = {
    "speed": "Flight Speed",
    "altitude": "Flight Altitude",
    "payload": "Cargo Payload",
    "temperature_c": "Ambient Temperature",
    "dew_point_c": "Dew Point",
    "humidity_pct": "Relative Humidity",
    "wind_speed_ms": "Wind Speed",
    "wind_gust_ms": "Wind Gust",
    "wind_dir_deg": "Wind Direction",
    "precipitation_mm": "Precipitation",
    "pressure_hpa": "Atmospheric Pressure",
}


def _format_feature_value(feat: str, val: float, rel_angle: float) -> str:
    if feat == "speed":
        return f"{val:.1f} m/s ({val * 3.6:.1f} km/h)"
    if feat == "altitude":
        return f"{val:.0f} m"
    if feat == "payload":
        return f"{val:.2f} kg"
    if feat in ("temperature_c", "dew_point_c"):
        return f"{val:.1f} °C"
    if feat == "humidity_pct":
        return f"{val:.0f}%"
    if feat in ("wind_speed_ms", "wind_gust_ms"):
        return f"{val:.1f} m/s"
    if feat == "wind_dir_deg":
        return f"{val:.0f}° (relative wind angle {rel_angle:.0f}°)"
    if feat == "precipitation_mm":
        return f"{val:.2f} mm"
    if feat == "pressure_hpa":
        return f"{val:.1f} hPa"
    return f"{val:.2f}"


def predict_flight_energy(
    distance_km: float,
    payload_weight: float,
    speed: float = 10.0,
    altitude: float = 50.0,
    weather_override: Optional[dict] = None,
    bearing_deg: Optional[float] = None,
    compute_shap: bool = True,
) -> dict:
    """
    [Core AI Service] Dự đoán tiêu thụ năng lượng của Drone bằng mô hình nghiên cứu thật
    (`dji_model.pkl` — CatBoostRegressor, FS_OPS_ENV 11 features, target `energy_efficiency` m/Wh)
    kết hợp Exact TreeSHAP cộng tính (`base_value + sum(shap_values) == energy_wh`).
    """
    dist_km = max(0.05, float(distance_km or 0.0))
    dist_m = dist_km * 1000.0
    payload_kg = max(0.0, float(payload_weight or 0.0))
    safe_speed = max(1.0, float(speed or 10.0))
    safe_alt = max(10.0, float(altitude or 50.0))

    precip = 0.0
    dew_point = None
    if weather_override and isinstance(weather_override, dict):
        temp = _safe_float(
            weather_override.get("temperature_c")
            if weather_override.get("temperature_c") is not None
            else weather_override.get("temperature"),
            26.0,
        )
        hum = _safe_float(
            weather_override.get("humidity_pct")
            if weather_override.get("humidity_pct") is not None
            else weather_override.get("humidity"),
            70.0,
        )
        base_wind = _safe_float(
            weather_override.get("wind_speed_ms")
            if weather_override.get("wind_speed_ms") is not None
            else (
                weather_override.get("avg_wind_speed")
                if weather_override.get("avg_wind_speed") is not None
                else weather_override.get("wind_speed")
            ),
            4.5,
        )
        base_gust = _safe_float(
            weather_override.get("wind_gust_ms")
            if weather_override.get("wind_gust_ms") is not None
            else weather_override.get("wind_gust"),
            base_wind + 1.5,
        )
        wind_dir = _safe_float(
            weather_override.get("wind_dir_deg")
            if weather_override.get("wind_dir_deg") is not None
            else weather_override.get("wind_direction"),
            180.0,
        )
        press = _safe_float(
            weather_override.get("pressure_hpa")
            if weather_override.get("pressure_hpa") is not None
            else weather_override.get("pressure"),
            1012.0,
        )
        cloud = _safe_float(
            weather_override.get("cloud_cover_pct")
            if weather_override.get("cloud_cover_pct") is not None
            else weather_override.get("cloud_cover"),
            20.0,
        )
        precip = _safe_float(
            weather_override.get("precipitation_mm")
            if weather_override.get("precipitation_mm") is not None
            else weather_override.get("precipitation"),
            0.0,
        )
        if weather_override.get("dew_point_c") is not None:
            dew_point = _safe_float(weather_override.get("dew_point_c"), _estimate_dew_point_c(temp, hum))
        elif weather_override.get("dew_point") is not None:
            dew_point = _safe_float(weather_override.get("dew_point"), _estimate_dew_point_c(temp, hum))
    elif df_weather is not None and not df_weather.empty:
        row_idx = int(round(dist_km * 10 + payload_kg * 3)) % len(df_weather)
        weather_sample = df_weather.iloc[row_idx]
        temp = _safe_float(weather_sample.get("temperature_c"), 26.0)
        hum = _safe_float(weather_sample.get("humidity_pct"), 70.0)
        base_wind = _safe_float(weather_sample.get("avg_wind_speed"), 4.5)
        base_gust = _safe_float(weather_sample.get("wind_gust_ms"), 6.0)
        wind_dir = _safe_float(weather_sample.get("wind_dir_deg"), 180.0)
        press = _safe_float(weather_sample.get("pressure_hpa"), 1012.0)
        cloud = _safe_float(weather_sample.get("cloud_cover_pct"), 20.0)
    else:
        temp, hum, base_wind, base_gust, wind_dir, press, cloud = 26.0, 70.0, 4.5, 6.0, 180.0, 1012.0, 20.0

    if dew_point is None:
        dew_point = _estimate_dew_point_c(temp, hum)

    # Hiệu ứng đứt gió tầng cao (Wind Shear): ở độ cao >= 60m tốc độ gió tăng ~15%
    wind_mult = 1.15 if safe_alt >= 60.0 else 1.0
    wind_spd = round(base_wind * wind_mult, 2)
    wind_gust = round(base_gust * wind_mult, 2)

    # Góc đón gió chuẩn nghiên cứu: 0° = headwind, 90° = crosswind, 180° = tailwind
    if bearing_deg is not None:
        hub_bearing = float(bearing_deg) % 360.0
    else:
        hub_bearing = 0.0
    rel_angle = abs(wind_dir - hub_bearing) % 360.0
    if rel_angle > 180.0:
        rel_angle = 360.0 - rel_angle
    rel_angle = round(rel_angle, 2)
    headwind_comp = round(math.cos(math.radians(rel_angle)) * wind_spd, 2)

    flight_dur_sec = dist_m / safe_speed
    speed_kmh = round(safe_speed * 3.6, 1)

    model_features = {
        "speed": safe_speed,
        "altitude": safe_alt,
        "payload": payload_kg,
        "temperature_c": temp,
        "dew_point_c": dew_point,
        "humidity_pct": hum,
        "wind_speed_ms": wind_spd,
        "wind_gust_ms": wind_gust,
        "wind_dir_deg": wind_dir,
        "precipitation_mm": precip,
        "pressure_hpa": press,
    }

    feature_dict = {
        **model_features,
        "flight_duration": flight_dur_sec,
        "distance": dist_m,
        "avg_wind_speed": wind_spd,
        "cloud_cover_pct": cloud,
        "relative_wind_angle": rel_angle,
        "planned_relative_wind_angle": rel_angle,
        "planned_headwind_component": headwind_comp,
        "planned_crosswind_component": round(math.sin(math.radians(rel_angle)) * wind_spd, 2),
    }

    ml_out = _compute_catboost_treeshap(model_features, compute_shap=compute_shap)

    if ml_out is not None and not compute_shap:
        pred_eff = ml_out["pred_eff"]
        energy_wh = round(dist_m / pred_eff, 2)
        return {
            "energy_wh": energy_wh,
            "base_value": energy_wh,
            "model_version": MODEL_VERSION,
            "prediction_method": "CatBoostRegressor_Fast",
            "predicted_efficiency_m_per_wh": round(pred_eff, 3),
            "base_efficiency_m_per_wh": round(pred_eff, 3),
            "shap_values": {},
            "features": feature_dict,
            "ai_explanation": None,
        }

    if ml_out is not None:
        pred_eff = ml_out["pred_eff"]
        base_eff = ml_out["base_eff"]
        phi_eff = ml_out["phi_eff"]

        base_energy_wh = round(dist_m / base_eff, 2)
        energy_wh = round(dist_m / pred_eff, 2)
        delta_eff = pred_eff - base_eff
        delta_wh = energy_wh - base_energy_wh

        # Quy đổi tuyến tính bảo toàn tiên đề cộng tính Exact TreeSHAP từ m/Wh sang Wh:
        # base_energy_wh + sum(phi_wh_i) == energy_wh
        if abs(delta_eff) > 1e-9:
            scale_wh_per_eff = delta_wh / delta_eff
        else:
            scale_wh_per_eff = -dist_m / (base_eff * base_eff)

        shap_vals_wh = {feat: round(val * scale_wh_per_eff, 2) for feat, val in phi_eff.items()}
        # Điều chỉnh sai số làm tròn <= 0.02 Wh trên đặc trưng có |SHAP| lớn nhất để giữ chính xác bất biến cộng tính
        drift = round(energy_wh - (base_energy_wh + sum(shap_vals_wh.values())), 2)
        if shap_vals_wh and drift != 0.0:
            max_feat = max(shap_vals_wh.keys(), key=lambda k: abs(shap_vals_wh[k]))
            shap_vals_wh[max_feat] = round(shap_vals_wh[max_feat] + drift, 2)

        prediction_method = "CatBoostRegressor_TreeSHAP"
        feature_contributions = []
        # Sắp xếp đặc trưng theo mức độ ảnh hưởng |SHAP| giảm dần để Operator dễ đọc
        ordered_feats = sorted(ml_out["features"], key=lambda f: abs(shap_vals_wh[f]), reverse=True)
        for feat in ordered_feats:
            val_num = float(model_features[feat])
            phi_e = phi_eff[feat]
            phi_w = shap_vals_wh[feat]
            direction_text = "increases energy demand" if phi_w > 0 else ("reduces energy demand" if phi_w < 0 else "has neutral energy impact")
            extra_note = ""
            if feat == "speed":
                extra_note = (
                    " (Note: this is the marginal TreeSHAP effect of cruise speed vs the training baseline, "
                    "separate from altitude or route-length differences between routes.)"
                )
            elif feat in ("wind_speed_ms", "wind_gust_ms", "wind_dir_deg"):
                extra_note = (
                    f" (Relative wind angle {rel_angle:.0f}° where 0°=headwind, 180°=tailwind; "
                    f"headwind component = cos({rel_angle:.0f}°) × {wind_spd:.1f} = {headwind_comp:.2f} m/s.)"
                )
            feature_contributions.append(
                {
                    "feature": feat,
                    "label": _FEATURE_LABELS.get(feat, feat),
                    "value": _format_feature_value(feat, val_num, rel_angle),
                    "shap_contribution_wh": phi_w,
                    "shap_contribution_m_per_wh": round(phi_e, 4),
                    "impact": (
                        f"TreeSHAP ({MODEL_VERSION}): {_FEATURE_LABELS.get(feat, feat)} = {_format_feature_value(feat, val_num, rel_angle)} "
                        f"shifts predicted efficiency by {phi_e:+.3f} m/Wh, which {direction_text} by {phi_w:+.2f} Wh over {dist_km:.2f} km.{extra_note}"
                    ),
                }
            )

        shap_sum_wh = round(sum(shap_vals_wh.values()), 2)
        top_3 = ordered_feats[:3]
        top_3_str = ", ".join(f"{_FEATURE_LABELS.get(f, f)} ({shap_vals_wh[f]:+.2f} Wh)" for f in top_3)
        ai_explanation = {
            "model_version": MODEL_VERSION,
            "prediction_method": prediction_method,
            "base_value_wh": base_energy_wh,
            "base_efficiency_m_per_wh": round(base_eff, 3),
            "predicted_efficiency_m_per_wh": round(pred_eff, 3),
            "shap_sum_wh": shap_sum_wh,
            "additivity_verified": abs((base_energy_wh + shap_sum_wh) - energy_wh) <= 0.02,
            "flight_speed_mps": safe_speed,
            "flight_speed_kmh": speed_kmh,
            "flight_altitude_m": safe_alt,
            "total_energy_wh": energy_wh,
            "formula": (
                f"Exact TreeSHAP: base_value({base_energy_wh:.2f} Wh @ {base_eff:.2f} m/Wh) "
                f"+ sum(SHAP)({shap_sum_wh:+.2f} Wh) = {energy_wh:.2f} Wh ({pred_eff:.2f} m/Wh over {dist_km:.2f} km)"
            ),
            "feature_contributions": feature_contributions,
            "legs_breakdown": [
                {
                    "leg": 1,
                    "from_hub_code": "",
                    "to_hub_code": "",
                    "distance_km": round(dist_km, 2),
                    "energy_wh": energy_wh,
                    "speed_mps": safe_speed,
                    "speed_kmh": speed_kmh,
                    "action": f"Cruise flight {dist_km:.2f} km at {safe_speed:.1f} m/s (altitude {safe_alt:.0f}m, {pred_eff:.2f} m/Wh)",
                }
            ],
            "summary": (
                f"CatBoost research model ({MODEL_VERSION}) predicts {pred_eff:.2f} m/Wh efficiency "
                f"(baseline {base_eff:.2f} m/Wh -> {base_energy_wh:.2f} Wh) for {dist_km:.2f} km with {payload_kg:.2f} kg payload "
                f"at {safe_speed:.1f} m/s ({speed_kmh:.1f} km/h) and {safe_alt:.0f}m altitude. "
                f"Exact TreeSHAP additivity: {base_energy_wh:.2f} + ({shap_sum_wh:+.2f}) = {energy_wh:.2f} Wh. "
                f"Top drivers: {top_3_str}."
            ),
        }

        return {
            "energy_wh": energy_wh,
            "base_value": base_energy_wh,
            "model_version": MODEL_VERSION,
            "prediction_method": prediction_method,
            "predicted_efficiency_m_per_wh": round(pred_eff, 3),
            "base_efficiency_m_per_wh": round(base_eff, 3),
            "shap_values": shap_vals_wh,
            "features": feature_dict,
            "ai_explanation": ai_explanation,
        }

    # Fallback an toàn chỉ khi không nạp được file model (vẫn giữ tính cộng tính base_value + sum(SHAP) == energy_wh)
    fallback_eff = 33.0
    base_energy_wh = round(dist_m / fallback_eff, 2)
    energy_wh = base_energy_wh
    shap_vals_fallback = {k: 0.0 for k in model_features}
    ai_explanation = {
        "model_version": f"{MODEL_VERSION}_fallback",
        "prediction_method": "Fallback_Constant_Efficiency",
        "base_value_wh": base_energy_wh,
        "base_efficiency_m_per_wh": fallback_eff,
        "predicted_efficiency_m_per_wh": fallback_eff,
        "shap_sum_wh": 0.0,
        "additivity_verified": True,
        "flight_speed_mps": safe_speed,
        "flight_speed_kmh": speed_kmh,
        "flight_altitude_m": safe_alt,
        "total_energy_wh": energy_wh,
        "formula": f"Fallback: {dist_m:.0f} m / {fallback_eff:.1f} m/Wh = {energy_wh:.2f} Wh (model load error: {_model_load_error})",
        "feature_contributions": [],
        "legs_breakdown": [
            {
                "leg": 1,
                "from_hub_code": "",
                "to_hub_code": "",
                "distance_km": round(dist_km, 2),
                "energy_wh": energy_wh,
                "speed_mps": safe_speed,
                "speed_kmh": speed_kmh,
                "action": f"Cruise flight {dist_km:.2f} km at {safe_speed:.1f} m/s (altitude {safe_alt:.0f}m)",
            }
        ],
        "summary": f"Fallback efficiency estimate ({fallback_eff:.1f} m/Wh): {energy_wh:.2f} Wh over {dist_km:.2f} km.",
    }
    return {
        "energy_wh": energy_wh,
        "base_value": base_energy_wh,
        "model_version": f"{MODEL_VERSION}_fallback",
        "prediction_method": "Fallback_Constant_Efficiency",
        "predicted_efficiency_m_per_wh": fallback_eff,
        "base_efficiency_m_per_wh": fallback_eff,
        "shap_values": shap_vals_fallback,
        "features": feature_dict,
        "ai_explanation": ai_explanation,
    }
