"""The best-of lists. `score` orders the phones that `match`; `reason` is the one-line fact shown on the card.
`show_overall`: the order is not a rating, so the card shows the Specmob score.

A published row in best_pages replaces the computed order with your own picks.
"""
from __future__ import annotations

from typing import Any


def _get(p: dict, key: str) -> float:
    return p.get(key) or 0


def _price(low: float, high: float) -> dict[str, Any]:
    return {
        "title": f"Best Phones Under ${high:.0f}",
        "description": f"Phones priced {'up to' if not low else f'from ${low:.0f} to'} ${high:.0f}, ranked by Specmob score.",
        "match": lambda p: p["price_usd"] is not None and low < p["price_usd"] <= high,
        "score": lambda p: p["_value"], "reason": lambda p: f"From ${p['price_usd']:,.0f}",
    }


def _battery_reason(p: dict) -> str | None:
    hours = p["_detail"]["eu_battery_hours"]
    return f"{hours} h on the EU energy label" if hours else f"{p['battery_capacity']:,} mAh battery" if p["battery_capacity"] else None


def _camera_reason(p: dict) -> str | None:
    parts = ["optical stabilisation" if p["has_ois"] else None,
             f"{p['_detail']['optical_zoom_x']}x optical zoom" if p["_detail"]["optical_zoom_x"] else None,
             "ultrawide" if p["_detail"]["has_ultrawide"] else None]
    text = ", ".join(x for x in parts if x)
    return text[:1].upper() + text[1:] or None


CATEGORIES: dict[str, dict[str, Any]] = {
    "camera-phones": {
        "title": "Best Camera Phones",
        "description": "Ranked by camera hardware: light reaching the main sensor, stabilisation, zoom, ultrawide and video. "
                       "Megapixels are not used, and we do not run our own photo tests.",
        "match": lambda p: p["camera_score"] is not None, "score": lambda p: p["camera_score"] * 10, "reason": _camera_reason,
    },
    "battery-life-phones": {
        "title": "Best Battery Life Phones",
        "description": "Ranked by official EU energy label battery life where a phone has it, otherwise an estimate from battery "
                       "and screen size, plus charging speed. We do not run our own battery tests.",
        "match": lambda p: p["battery_score"] is not None, "score": lambda p: p["battery_score"] * 10, "reason": _battery_reason,
    },
    "gaming-phones": {
        "title": "Best Gaming Phones",
        "description": "Ranked by chip class first, then battery and screen. Heat and sustained speed are not measured.",
        "match": lambda p: p["performance_score"] is not None and p["performance_score"] >= 7.5 and not p["is_foldable"],
        "score": lambda p: 6 * p["performance_score"] + 2 * _get(p, "battery_score") + 2 * _get(p, "display_score"),
        "reason": lambda p: ", ".join(x for x in [p["chipset"], f"{p['refresh_rate_hz']} Hz" if p["refresh_rate_hz"] else None] if x) or None,
    },
    "fast-charging-phones": {
        "title": "Fastest Charging Phones",
        "description": "Phones with 45 W wired charging or more, fastest first. Makers' figures, not our own timings.",
        "match": lambda p: _get(p, "fast_charging_w") >= 45, "score": lambda p: _get(p, "fast_charging_w"), "show_overall": True,
        "reason": lambda p: f"{p['fast_charging_w']} W wired charging",
    },
    "lightweight-phones": {
        "title": "Lightest Phones",
        "description": "Phones up to 180 g, grouped in 5 g steps and ordered by Specmob score within each step.",
        "match": lambda p: 80 <= _get(p, "weight_g") <= 180,
        "score": lambda p: 100 - 5 * max(0, (int(p["weight_g"]) - 120) // 5), "show_overall": True,
        "reason": lambda p: f"{p['weight_g']} g",
    },
    "compact-phones": {
        "title": "Best Compact Phones",
        "description": "Phones with a screen of 6.3 inches or less that do not fold, ranked by Specmob score.",
        "match": lambda p: 5 <= _get(p, "screen_size") <= 6.3 and not p["is_foldable"], "score": lambda p: p["_value"],
        "reason": lambda p: f"{p['screen_size']} inch screen",
    },
    "foldable-phones": {
        "title": "Best Foldable Phones",
        "description": "Flip and book-style folding phones, ranked by Specmob score.",
        "match": lambda p: bool(p["is_foldable"]), "score": lambda p: p["_value"],
        "reason": lambda p: {"flip": "Flip phone", "fold": "Opens like a book", "trifold": "Folds twice"}.get(p["_detail"]["design_form"]),
    },
    "water-resistant-phones": {
        "title": "Best Water-Resistant Phones",
        "description": "Phones with a listed rating of IP67 or better, ranked by Specmob score.",
        "match": lambda p: bool(p["is_water_resistant"]) and "IP6" in (p["water_resistance"] or ""), "score": lambda p: p["_value"],
        "reason": lambda p: p["water_resistance"],
    },
    "phones-under-300": _price(0, 300),
    "phones-under-500": _price(300, 500),
    "phones-under-700": _price(500, 700),
}

ALIASES = {"camera": "camera-phones", "battery": "battery-life-phones", "gaming": "gaming-phones", "compact": "compact-phones",
           "charging": "fast-charging-phones", "foldable": "foldable-phones", "waterproof": "water-resistant-phones"}

GROUPS = [
    {"id": "by_use", "title": "By what matters to you",
     "slugs": ["camera-phones", "battery-life-phones", "gaming-phones", "fast-charging-phones", "lightweight-phones", "compact-phones",
               "foldable-phones", "water-resistant-phones"]},
    {"id": "by_price", "title": "By budget", "slugs": ["phones-under-300", "phones-under-500", "phones-under-700"]},
]


def category_path(slug: str) -> str:
    return f"/best/{slug}"


def price_band(price: float | None) -> str | None:
    if not price:
        return None
    return next((s for s, top in (("phones-under-300", 300), ("phones-under-500", 500), ("phones-under-700", 700)) if price <= top), None)
