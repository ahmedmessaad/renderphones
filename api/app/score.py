"""The Specmob score, formula v1. One scale for every phone, whatever it costs.

Everything here is computed from listed specifications and official EU label figures.
No AI rating, no price, no brand bonus. DOCUMENT is what gets stored in formula_versions,
and the database refuses scores until that version is approved.
"""
from __future__ import annotations

import math
from statistics import median
from typing import Any

VERSION = "v1"
WEIGHTS = {"camera": 0.25, "performance": 0.25, "battery": 0.22, "display": 0.16, "build": 0.12}
CHIP_TIER = {1: 25, 2: 42, 3: 60, 4: 80, 5: 95}

DOCUMENT = """Specmob score v1 (0 to 100, the same scale for every phone)
Overall = camera 25%, performance 25%, battery 22%, display 16%, build and support 12%.

Camera: light reaching the main sensor (sensor area over aperture squared) 45, optical stabilisation 10,
  telephoto 20 (optical zoom, and its resolution), ultrawide 10, 4K video 10, selfie 5.
  Megapixels of the main camera are not used. An unknown sensor size counts as the middle value of phones
  with the same chip tier.
Performance: chip tier 1 to 5 = 25, 42, 60, 80, 95. On Android, the smallest memory version adds or removes
  up to 5 points (4 GB -5, 6 GB -2, 12 GB or more +3).
Battery: 80% endurance, 20% charging. Endurance is the official EU label figure (30 h = 30, 75 h = 100).
  Without a label it is estimated from battery size and screen area, using the ratio seen on labelled phones
  of the same brand, or of all brands when there are fewer than three.
Display: OLED 35 or LCD 10, refresh rate up to 25, peak brightness up to 25, sharpness up to 15.
  Unknown brightness is left out and the rest is scaled up. An unknown refresh rate counts as 60 Hz.
Build and support: water and dust rating 50, EU drop class 20, EU repair class 10, promised updates 20.
  Parts with no published figure are left out and the rest is scaled up. An unknown water rating counts as half.
A phone gets no score when its chip tier, battery, screen size or main camera is unknown.
A difference under 3 points (0.3 on the site) is a tie."""

EU_CLASS = {"A": 1.0, "B": 0.8, "C": 0.55, "D": 0.3, "E": 0.1}


def scale(v: float | None, lo: float, hi: float) -> float:
    return 0.0 if v is None else max(0.0, min(1.0, (v - lo) / (hi - lo)))


def log_scale(v: float | None, lo: float, hi: float) -> float:
    return 0.0 if not v or v <= 0 else scale(math.log(v), math.log(lo), math.log(hi))


def area_cm2(s: dict[str, Any]) -> float | None:
    d, w, h = s.get("display_in"), s.get("res_w"), s.get("res_h")
    if not (d and w and h):
        return None
    diag = d * 2.54
    ratio = w / h
    height = diag / math.sqrt(1 + ratio * ratio)
    return height * height * ratio


def _light(s: dict) -> float | None:
    return s["main_sensor_mm2"] / s["main_aperture"] ** 2 if s.get("main_sensor_mm2") and s.get("main_aperture") else None


def _camera(s: dict, ctx: dict) -> float:
    light = _light(s) or ctx["light"].get(s["chip_tier"], 12.0)
    tele = 0.0
    if s.get("tele_zoom_x"):
        tele = 0.3 + 0.45 * log_scale(s["tele_zoom_x"], 1.8, 5) + 0.25 * scale(s.get("tele_mp"), 8, 50)
    ultra = 0.4 + 0.6 * scale(s["ultrawide_mp"], 5, 50) if s.get("ultrawide_mp") else 0.0
    video = {24: 0.4, 30: 0.5, 60: 0.8, 120: 1.0, 240: 1.0}.get(s.get("video_4k_fps") or 0, 0.0)
    return (45 * log_scale(light, 5, 50) + 10 * bool(s.get("ois")) + 20 * tele + 10 * ultra + 10 * video
            + 5 * scale(s.get("selfie_mp"), 5, 32))


def _performance(s: dict, brand: str) -> float:
    base = CHIP_TIER[s["chip_tier"]]
    ram = s.get("base_ram_gb")
    if brand != "Apple" and ram:
        base += -5 if ram <= 4 else -2 if ram <= 6 else 3 if ram >= 12 else 0
    return min(100, base)


def _estimated_hours(s: dict, brand: str, ratios: dict[str, float]) -> float | None:
    a = area_cm2(s)
    return s["battery_mah"] / a * ratios.get(brand, ratios["*"]) if a and s.get("battery_mah") else None


def _battery(s: dict, brand: str, eu: dict | None, ratios: dict[str, float]) -> tuple[float, float, bool]:
    labelled = bool(eu and eu.get("endurance_min"))
    hours = eu["endurance_min"] / 60 if labelled else _estimated_hours(s, brand, ratios)
    endurance = 30 + 70 * (hours - 30) / 45
    charging = 80 * log_scale(s.get("wired_w"), 10, 100) + 20 * min(1, (s.get("wireless_w") or 0) / 25)
    return 0.8 * max(0, min(100, endurance)) + 0.2 * charging, hours, labelled


def _display(s: dict) -> float:
    ppi = math.hypot(s["res_w"], s["res_h"]) / s["display_in"] if s.get("res_w") and s.get("res_h") else None
    # Peak figures are makers' best case, so they count on a log scale and stop at 4,500.
    known = (35 if s.get("panel") == "oled" else 10) + 25 * scale(s.get("refresh_hz") or 60, 50, 120) + 15 * scale(ppi, 240, 440)
    return known + 25 * log_scale(s["peak_nits"], 500, 4500) if s.get("peak_nits") else known / 0.75


def _build(s: dict, eu: dict | None) -> float:
    ip = s.get("ip_codes") or []
    solid = max([{"6": 1.0, "5": 0.7}.get(c[2], 0.4) for c in ip], default=0)
    water = max([{"9": 1.0, "8": 1.0, "7": 0.85, "6": 0.7, "5": 0.6, "4": 0.45}.get(c[3], 0.25) for c in ip], default=0)
    parts = [(50, 0.4 * solid + 0.6 * water if ip else 0.5)]
    if eu and eu.get("drop_class"): parts.append((20, EU_CLASS[eu["drop_class"]]))
    if eu and eu.get("repair_class"): parts.append((10, EU_CLASS[eu["repair_class"]]))
    if s.get("os_updates_promised") is not None: parts.append((20, scale(s["os_updates_promised"], 0, 7)))
    return 100 * sum(w * v for w, v in parts) / sum(w for w, _ in parts)


def context(rows: list[tuple[dict, str, dict | None]]) -> dict[str, Any]:
    """Middle values, used where a phone has no figure of its own.
    hours: label hours per (mAh / cm2 of screen), by brand. light: main sensor light, by chip tier."""
    by: dict[str, list[float]] = {}
    light: dict[int, list[float]] = {}
    for s, brand, eu in rows:
        if s.get("chip_tier") and _light(s):
            light.setdefault(s["chip_tier"], []).append(_light(s))
        a = area_cm2(s)
        if eu and eu.get("endurance_min") and a and s.get("battery_mah"):
            r = eu["endurance_min"] / 60 / (s["battery_mah"] / a)
            by.setdefault("*", []).append(r)
            by.setdefault(brand, []).append(r)
    return {
        "hours": {b: median(v) for b, v in by.items() if b == "*" or len(v) >= 3} or {"*": 1.0},
        "light": {t: median(v) for t, v in light.items()},
    }


def score(s: dict, brand: str, eu: dict | None, ctx: dict[str, Any]) -> dict[str, Any] | None:
    ratios = ctx["hours"]
    if not s.get("chip_tier") or not s.get("display_in") or not s.get("main_mp"):
        return None
    if not (eu and eu.get("endurance_min")) and _estimated_hours(s, brand, ratios) is None:
        return None
    battery, hours, labelled = _battery(s, brand, eu, ratios)
    axes = {"camera": _camera(s, ctx), "performance": _performance(s, brand), "battery": battery, "display": _display(s), "build": _build(s, eu)}
    axes = {k: round(max(0, min(100, v)), 1) for k, v in axes.items()}
    return {
        "value": round(sum(WEIGHTS[k] * v for k, v in axes.items()), 1),
        "inputs": {**axes, "hours": round(hours, 1), "hours_from_label": labelled,
                   "sensor_size_known": bool(s.get("main_sensor_mm2")),
                   "water_rating_known": bool(s.get("ip_codes"))},
    }
