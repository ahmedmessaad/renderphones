"""The best-of lists.

match: which phones qualify. score: what orders them, main figure first. reason: the one-line fact on the card.
shows: which of the phone's scores is printed beside it (the one that orders the list, or the overall score).

A published row in best_pages replaces the computed order with your own picks.
"""
from __future__ import annotations

from typing import Any

BUDGETS = (300, 500, 700, 1000)
# A combined list such as "camera phones under $500" is published only when it says something new.
MIN_BUDGET_PHONES = 5
MIN_NEW_IN_TOP_FIVE = 2


def _overall(p: dict) -> tuple[float, ...]:
    return (p["overall_score"],)


def _battery_reason(p: dict) -> str | None:
    hours = p["_detail"]["eu_battery_hours"]
    return f"{hours} h on the EU energy label" if hours else f"{p['battery_capacity']:,} mAh battery" if p["battery_capacity"] else None


def _camera_reason(p: dict) -> str | None:
    parts = ["optical stabilisation" if p["has_ois"] else None,
             f"{p['_detail']['optical_zoom_x']}x optical zoom" if p["_detail"]["optical_zoom_x"] else None,
             "ultrawide" if p["_detail"]["has_ultrawide"] else None]
    text = ", ".join(x for x in parts if x)
    return text[:1].upper() + text[1:] or None


def _gaming_reason(p: dict) -> str | None:
    return ", ".join(x for x in [p["chipset"], f"{p['refresh_rate_hz']} Hz" if p["refresh_rate_hz"] else None] if x) or None


CATEGORIES: dict[str, dict[str, Any]] = {
    "camera-phones": {
        "title": "Best Camera Phones",
        "description": "Ranked by camera score. We do not run our own photo tests.",
        "match": lambda p: p["camera_score"] is not None, "score": lambda p: (p["camera_score"],),
        "shows": "camera_score", "reason": _camera_reason,
    },
    "battery-life-phones": {
        "title": "Best Battery Life Phones",
        "description": "Ranked by battery score, using official EU energy label hours where a phone has them. "
                       "We do not run our own battery tests.",
        "match": lambda p: p["battery_score"] is not None, "score": lambda p: (p["battery_score"],),
        "shows": "battery_score", "reason": _battery_reason,
    },
    "gaming-phones": {
        "title": "Best Gaming Phones",
        "description": "Ranked by performance score, then screen. Heat and sustained speed are not measured.",
        "match": lambda p: p["performance_score"] is not None and p["performance_score"] >= 7.5 and not p["is_foldable"],
        "any_match": lambda p: p["performance_score"] is not None and not p["is_foldable"],
        "score": lambda p: (p["performance_score"], p["display_score"] or 0), "shows": "performance_score", "reason": _gaming_reason,
    },
    "fast-charging-phones": {
        "title": "Fastest Charging Phones",
        "description": "Phones with 45 W wired charging or more, fastest first. Makers' figures, not our own timings.",
        "match": lambda p: (p["fast_charging_w"] or 0) >= 45, "score": lambda p: (p["fast_charging_w"],),
        "shows": "overall_score", "reason": lambda p: f"{p['fast_charging_w']} W wired charging",
    },
    "lightweight-phones": {
        "title": "Best Lightweight Phones",
        "description": "Phones weighing 180 g or less, ranked by Specmob score.",
        "match": lambda p: 80 <= (p["weight_g"] or 0) <= 180, "score": _overall,
        "shows": "overall_score", "reason": lambda p: f"{p['weight_g']} g",
    },
    "compact-phones": {
        "title": "Best Compact Phones",
        "description": "Phones with a screen of 6.3 inches or less that do not fold, ranked by Specmob score.",
        "match": lambda p: 5 <= (p["screen_size"] or 0) <= 6.3 and not p["is_foldable"], "score": _overall,
        "shows": "overall_score", "reason": lambda p: f"{p['screen_size']} inch screen",
    },
    "foldable-phones": {
        "title": "Best Foldable Phones",
        "description": "Flip and book-style folding phones, ranked by Specmob score.",
        "match": lambda p: bool(p["is_foldable"]), "score": _overall, "shows": "overall_score",
        "reason": lambda p: {"flip": "Flip phone", "fold": "Opens like a book", "trifold": "Folds twice"}.get(p["_detail"]["design_form"]),
    },
    "water-resistant-phones": {
        "title": "Best Water-Resistant Phones",
        "description": "Phones with a listed rating of IP67 or better, ranked by Specmob score.",
        "match": lambda p: bool(p["is_water_resistant"]) and "IP6" in (p["water_resistance"] or ""), "score": _overall,
        "shows": "overall_score", "reason": lambda p: p["water_resistance"],
    },
}

WITH_BUDGETS = ("camera-phones", "battery-life-phones", "gaming-phones", "compact-phones")
PRICE_LISTS = {cap: f"phones-under-{cap}" for cap in BUDGETS}


def _within(match, cap: int):
    return lambda p: p["price_usd"] is not None and p["price_usd"] <= cap and match(p)


for cap, slug in PRICE_LISTS.items():
    CATEGORIES[slug] = {
        "title": f"Best Phones Under ${cap:,}", "description": f"Phones priced at ${cap:,} or less, ranked by Specmob score.",
        "match": _within(lambda p: True, cap), "score": _overall, "shows": "overall_score",
        "reason": lambda p: f"From ${p['price_usd']:,.0f}", "cap": cap, "optional": cap == 1000,
    }
for parent in WITH_BUDGETS:
    base = CATEGORIES[parent]
    for cap in BUDGETS:
        CATEGORIES[f"{parent}-under-{cap}"] = {
            **base, "title": f"{base['title']} Under ${cap:,}",
            "description": f"Phones priced at ${cap:,} or less. {base['description']}",
            "match": _within(base.get("any_match", base["match"]), cap), "cap": cap, "parent": parent, "optional": True,
        }

ALIASES = {"camera": "camera-phones", "battery": "battery-life-phones", "gaming": "gaming-phones", "compact": "compact-phones",
           "charging": "fast-charging-phones", "foldable": "foldable-phones", "waterproof": "water-resistant-phones"}

GROUPS = [
    {"id": "by_use", "title": "By what matters to you",
     "slugs": ["camera-phones", "battery-life-phones", "gaming-phones", "fast-charging-phones", "lightweight-phones", "compact-phones",
               "foldable-phones", "water-resistant-phones"]},
    {"id": "by_price", "title": "By budget", "slugs": list(PRICE_LISTS.values())},
]


def category_path(slug: str) -> str:
    return f"/best/{slug}"


def price_band(price: float | None) -> str | None:
    """The tightest price list a phone belongs to."""
    return next((slug for cap, slug in PRICE_LISTS.items() if price and price <= cap), None)
