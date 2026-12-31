"""The catalogue in memory: joins the raw rows once and shapes phones the way the site expects."""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any

from . import score as formula
from .categories import BUDGETS, CATEGORIES, GROUPS, MIN_BUDGET_PHONES, MIN_NEW_IN_TOP_FIVE, category_path, price_band
from .config import MIN_COMPARE_SESSIONS, MIN_RANKED_INDEXABLE, MIN_VIEW_SESSIONS, settings
from .ranking import cap_brands, mark_newer, order

MARKETS = ("us", "uk", "de")
REGION_OF = {"us": "US", "uk": "GB", "de": "DE"}
# Visitors from the rest of Europe are sent to amazon.de, everyone else to amazon.com. Mirrors lib/stores.ts.
EUROPE = frozenset("DE AT BE BG CH CY CZ DK EE ES FI FR GR HR HU IE IS IT LI LT LU LV MC MT NL NO PL PT RO SE SI SK".split())
MARKET_OF = {"GB": "uk", "UK": "uk", **{c: "de" for c in EUROPE}}
SEP = "-vs-"
MAX_COMPARE = 4
AXES = ("camera", "performance", "battery", "display", "build")
MARGIN = 0.3
STRONG, WEAK, GAP = 7.5, 5.5, 1.5
CLEARED = ("owned", "licensed", "maker_press")
BEST_FOR = {"camera": "strong camera hardware", "performance": "fast performance and gaming", "battery": "long battery life",
            "display": "a bright, smooth screen", "build": "good water, dust and drop protection"}
NOT_FOR = {"camera": "camera quality is your top priority", "performance": "you want heavy gaming or the fastest chip",
           "battery": "you need long battery life", "display": "you want a bright, smooth, high-end screen",
           "build": "you need strong water and drop protection"}


def num(v: Any) -> Any:
    """12.0 -> 12, so the site never prints '12.0 MP'."""
    return int(v) if isinstance(v, float) and v.is_integer() else v


def ten(v: float | None) -> float | None:
    return None if v is None else round(v / 10, 1)


def join(items: list[str]) -> str:
    return "".join(items) if len(items) < 2 else ", ".join(items[:-1]) + " and " + items[-1]


def compare_path(full_slugs: list[str]) -> str:
    return "/compare/" + SEP.join(sorted(set(full_slugs)))


def step(slot: str, kind: str, label: str, href: str, phone: dict | None = None) -> dict:
    return {"slot": slot, "kind": kind, "label": label, "href": href, **({"phone": phone} if phone else {})}


def steps(items: list[dict | None], limit: int = 6) -> list[dict]:
    out, seen = [], set()
    for s in items:
        if s and s["href"] not in seen:
            seen.add(s["href"])
            out.append(s)
    return out[:limit]


def tier_for(price: float | None) -> str | None:
    if not price:
        return None
    for limit, name in ((200, "budget"), (400, "mid_range"), (700, "upper_mid_range"), (1000, "flagship")):
        if price < limit:
            return name
    return "ultra_flagship"


def market_for(region: str | None) -> str:
    return MARKET_OF.get((region or "").upper(), "us")


class Catalog:
    def __init__(self, raw: dict[str, list[dict]]):
        self.loaded_at = time.time()
        self.markets = {m["code"]: m for m in raw["markets"]}
        self.codes = [m for m in MARKETS if m in self.markets]
        chips = {c["id"]: c for c in raw["chipsets"]}
        specs = {s["phone_id"]: s for s in raw["specs"]}
        by_market = {(s["phone_id"], s["market"]): s for s in raw["specs_market"]}
        eu = {e["phone_id"]: e for e in raw["eu_label"]}
        self.verdicts = {(v["phone_id"], v["market"]): v for v in raw["verdicts"]}
        self.ready = {(r["phone_id"], r["market"]): r for r in raw["readiness"]}
        self.texts = {t["phone_id"]: t for t in raw.get("texts") or []}
        self.views = {v["phone_id"]: v["sessions"] for v in raw["views"]}
        self.scored_at = max((s["computed_at"] for s in raw["scores"]), default=None)
        hints = {h["phone_id"]: h["usd"] for h in raw["price_hints"]} if settings.preview else {}

        variants, images = defaultdict(list), defaultdict(list)
        for v in raw["variants"]:
            variants[v["phone_id"]].append(v)
        for i in raw["images"]:
            if i["rights"] in CLEARED or settings.show_unreviewed_photos:
                images[i["phone_id"]].append(i)
        prices = {(p["variant_id"], p["market"]): p for p in raw["prices"]}
        listings = defaultdict(list)
        for x in raw["listings"]:
            if x["market"] in self.markets and x["status"] != "not_listed":
                listings[x["variant_id"]].append(x)

        # Facts per phone and market: a value for one country replaces the general one there.
        facts: dict[tuple[int, str], dict] = {}
        for p in raw["phones"]:
            for m in MARKETS:
                s = dict(specs.get(p["id"]) or {})
                s.update({k: v for k, v in (by_market.get((p["id"], m)) or {}).items() if v is not None})
                s["chip_tier"] = (chips.get(s.get("chipset_id")) or {}).get("tier")
                facts[p["id"], m] = s

        scores = {(s["phone_id"], s["market"]): {"value": s["value"], "inputs": s["inputs"]} for s in raw["scores"]}
        if settings.preview and not scores:
            scores = compute_scores(raw["phones"], facts, eu)

        self.phones: dict[int, dict] = {}
        for p in raw["phones"]:
            self.phones[p["id"]] = self._phone(p, facts, chips, eu.get(p["id"]), variants[p["id"]], images[p["id"]],
                                               listings, prices, scores, hints.get(p["id"]))
        self.by_slug = {(p["brand_slug"], p["slug"]): p for p in self.phones.values()}
        self.by_full = {p["full_slug"]: p for p in self.phones.values()}
        self.newest = sorted(self.phones.values(), key=lambda p: (-(p["release_ts"] or 0), p["id"]))
        mark_newer(list(self.phones.values()))
        self.top = order([p for p in self.phones.values() if p["overall_score"] is not None], lambda p: (p["overall_score"],))

        self.curated = {tuple(sorted((c["phone_a"], c["phone_b"]))): c for c in raw["curated"]
                        if c["phone_a"] in self.phones and c["phone_b"] in self.phones}
        self.pairs = self._pairs(raw["compares"])
        self.redirects = self._redirects(raw["redirects"])
        self.pages = defaultdict(list)
        for b in raw["best_pages"]:
            if b["market"] == "us" and b["phone_id"] in self.phones:
                self.pages[b["slug"]].append(b)
        self.ranked = self._lists()
        self.ranks_of = defaultdict(list)
        for slug, rows in self.ranked.items():
            for r in rows if "cap" not in CATEGORIES[slug] else []:
                self.ranks_of[r["id"]].append({"slug": slug, "rank": r["position"], "score": r["category_score"],
                                               "title": CATEGORIES[slug]["title"], "path": category_path(slug)})
        for v in self.ranks_of.values():
            v.sort(key=lambda c: c["rank"])
        self._date_pages(raw.get("page_dates") or [])
        self.rates = self._rates(raw.get("rates") or [])
        self.brands = self._brands()

    def _date_pages(self, saved: list[dict]) -> None:
        """A page gets a new date only when something a visitor reads on it has changed. A rebuild or restart changes nothing."""
        known = {r["path"]: r for r in saved}
        now = datetime.now(timezone.utc).isoformat()
        seen: dict[str, Any] = {}
        for p in self.phones.values():
            v = p["_verdict"]
            seen[p["path"]] = [p["display_name"], p["status"], p["_specs"], p["price_usd"], [p[f"{a}_score"] for a in ("overall", *AXES)],
                               [v["verdict"], v["skip_if"], v["give_up"]] if v else None, self.texts.get(p["id"])]
        for slug, rows in self.ranked.items():
            seen[category_path(slug)] = [[r["id"], r["reason"], r["category_score"], r["tradeoff_line"]] for r in rows]
        for (a, b), c in self.curated.items():
            pair = [self.phones[a], self.phones[b]]
            seen[compare_path([p["full_slug"] for p in pair])] = [c["verdict"], *(seen[p["path"]] for p in pair)]
        self.dates, self.changed = {}, []
        for path, content in seen.items():
            digest = hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode()).hexdigest()[:32]
            old = known.get(path)
            if old and old["hash"] == digest:
                self.dates[path] = old["changed_at"]
            else:
                self.dates[path] = now
                self.changed.append((path, digest, now))
        for p in self.phones.values():
            p["_lastmod"] = p["_detail"]["updated_at"] = self.dates[p["path"]]

    @staticmethod
    def _rates(rows: list[dict]) -> dict:
        """What one US dollar is worth, from the latest saved day."""
        per_eur = {r["currency"]: float(r["per_eur"]) for r in rows} | {"EUR": 1.0}
        usd = per_eur.get("USD")
        if not usd:
            return {"day": None, "base": "USD", "rates": {}}
        return {"day": str(rows[0]["day"])[:10], "base": "USD", "rates": {c: round(v / usd, 6) for c, v in sorted(per_eur.items())}}

    # ── building one phone ──────────────────────────────────────────────────

    def _phone(self, p: dict, facts: dict, chips: dict, eu: dict | None, variants: list, images: list,
               listings: dict, prices: dict, scores: dict, hint: float | None) -> dict:
        pid = p["id"]
        home = next((m for m in MARKETS if facts[pid, m].get("battery_mah")), "us")
        s = facts[pid, home]
        chip = chips.get(facts[pid, "us"].get("chipset_id")) or {}
        sc = next((scores[pid, m] for m in MARKETS if (pid, m) in scores), None)
        axes = {a: ten(sc["inputs"].get(a)) for a in AXES} if sc else {}

        offers = []
        for v in variants:
            for x in listings.get(v["id"], []):
                m = self.markets[x["market"]]
                price = prices.get((v["id"], x["market"]))
                tag = f"?tag={m['affiliate_tag']}" if m["affiliate_tag"] else ""
                offers.append({
                    "id": x["id"], "variant_id": v["id"], "ram_gb": v["ram_gb"], "storage_gb": v["storage_gb"],
                    "retailer_key": "amazon", "retailer_name": "Amazon", "domain": m["amazon_domain"], "scope": x["market"],
                    "region": REGION_OF[x["market"]], "usd": price["amount"] if price and x["market"] == "us" else None,
                    "url": f"https://www.{m['amazon_domain']}/dp/{x['asin']}{tag}",
                    "is_available": True, "status": "ok" if x["fresh"] else "unchecked", "is_placeholder": False,
                    "price_source": "retailer", "updated_at": x["checked_at"], "checked_at": x["checked_at"],
                    "price_checked_at": price["checked_at"] if price else None,
                    "local": {"currency": price["currency"], "amount": price["amount"], "rate": 1}
                    if price and x["market"] != "us" else None,
                    "_fresh": bool(x["fresh"] or settings.preview),
                })
        us_prices = {v["id"]: prices[v["id"], "us"]["amount"] for v in variants if (v["id"], "us") in prices}
        price = min(us_prices.values()) if us_prices else hint
        released = p["released_on"] or p["announced_on"]
        day = date.fromisoformat(released) if released else None
        exact = p["date_precision"] == "day"
        ram = sorted({v["ram_gb"] for v in variants})
        storage = sorted({v["storage_gb"] for v in variants})
        full = p["slug"] if p["slug"].startswith(p["brand_slug"] + "-") else f"{p['brand_slug']}-{p['slug']}"
        name = p["name"] if p["name"].lower().startswith(p["brand"].lower() + " ") else f"{p['brand']} {p['name']}"
        ip = " / ".join(s.get("ip_codes") or []) or None
        mp = [f"{num(s['main_mp'])} MP main" if s.get("main_mp") else None,
              f"{num(s['tele_mp'])} MP telephoto" if s.get("tele_mp") else None,
              f"{num(s['ultrawide_mp'])} MP ultrawide" if s.get("ultrawide_mp") else None]
        publishable = not p["is_reference"]
        verdict = next((self.verdicts[pid, m] for m in MARKETS if (pid, m) in self.verdicts), None)
        ready = [self.ready.get((pid, m)) for m in self.codes]
        out = {
            "id": pid, "brand": p["brand"], "brand_slug": p["brand_slug"], "name": p["name"], "slug": p["slug"],
            "full_slug": full, "display_name": name, "path": f"/phones/{full}",
            "main_image_url": images[0]["url"] if images else None,
            "price_usd": price, "price_basis": "offer" if us_prices else "placeholder" if price else None,
            "price_region": "US" if us_prices else None, "price_local": None,
            "tier": tier_for(price), "tier_label": None, "status": p["status"],
            "release_year": day.year if day else None, "release_month": day.month if day else None,
            "release_day": day.day if day and exact else None,
            "release_ts": int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp()) if day else None,
            "release_date_full": (released if exact else released[:7]) if released else None,
            "stage": {"announced": "announced", "rumored": "rumored"}.get(p["status"] or ""),
            "overall_score": ten(sc["value"]) if sc else None, "_value": sc["value"] if sc else 0,
            **{f"{a}_score": axes.get(a) for a in AXES}, "value_score": None, "durability_score": None,
            "battery_capacity": s.get("battery_mah"), "chipset": chip.get("name"), "screen_size": num(s.get("display_in")),
            "weight_g": num(s.get("weight_g")), "fast_charging_w": num(s.get("wired_w")), "antutu_score": None,
            "main_camera_mp": num(s.get("main_mp")), "ram_max_gb": max(ram) if ram else None, "ram_options": ram or None,
            "refresh_rate_hz": s.get("refresh_hz"), "has_nfc": s.get("nfc"), "has_ois": s.get("ois"),
            "has_telephoto": bool(s.get("tele_zoom_x")) if s else None,
            "has_wireless_charging": bool(s.get("wireless_w")) if s else None,
            "is_foldable": p["form_factor"] in ("flip", "fold", "trifold") if p["form_factor"] else None,
            "is_water_resistant": any(c[3] in "789" for c in s["ip_codes"]) if s.get("ip_codes") else None,
            "has_headphone_jack": s.get("headphone_jack"), "is_premium_gaming": None, "water_resistance": ip,
            "views_7d": self.views.get(pid),
        }
        out["best_for"], worst = self._fit(axes)
        thickness = s.get("thickness_folded_mm") or s.get("thickness_mm")
        out["_detail"] = {
            "price_updated_at": max((prices[v["id"], "us"]["checked_at"] for v in variants if (v["id"], "us") in prices), default=None), "catalog_price_usd": None, "price_retailer": None, "price_url": None,
            "scored_at": self.scored_at, "created_at": None, "updated_at": p["updated_at"],
            "thickness_mm": num(thickness),
            "screen_resolution": f"{s['res_w']} x {s['res_h']}" if s.get("res_w") and s.get("res_h") else None,
            "display_type": {"oled": "OLED", "lcd": "LCD"}.get(s.get("panel") or ""),
            "peak_brightness_nits": s.get("peak_nits"), "measured_brightness_nits": None, "battery_material": None,
            "wireless_charging_w": num(s.get("wireless_w")) or None, "has_reverse_wireless": s.get("has_reverse_wireless"),
            "antutu_version": None, "geekbench_single": None, "geekbench_multi": None, "gpu_score": None,
            "storage_options": storage or None, "storage_max_gb": max(storage) if storage else None,
            "build_material": None, "design_form": p["form_factor"], "sim_layout": None, "network_generation": None,
            "main_sensor_format": None, "main_sensor_area_mm2": s.get("main_sensor_mm2"),
            "main_aperture": f"f/{num(s['main_aperture'])}" if s.get("main_aperture") else None,
            "optical_zoom_x": num(s.get("tele_zoom_x")), "has_optical_zoom": bool(s.get("tele_zoom_x")) if s else None,
            "telephoto_mp": num(s.get("tele_mp")), "is_periscope": s.get("periscope"),
            "has_ultrawide": bool(s.get("ultrawide_mp")) if s else None, "ultrawide_mp": num(s.get("ultrawide_mp")),
            "video_max_4k_fps": s.get("video_4k_fps"), "has_8k": None, "has_dolby_vision": None, "has_log_video": None,
            "selfie_mp": num(s.get("selfie_mp")), "camera_setup_type": None,
            "camera_summary": " + ".join(x for x in mp if x) or None, "video_resolution": None, "compares_30d": None,
            "features": [], "price_history_points": 0, "brand_path": f"/brands/{p['brand_slug']}",
            "compare_score": out["overall_score"], "compare_axes": axes,
            "eu_battery_hours": round(eu["endurance_min"] / 60) if eu and eu.get("endurance_min") else None,
            "images": [{"id": i["id"], "url": i["url"], "kind": None, "alt": name, "width": None, "height": None,
                        "sort_order": i["sort_order"]} for i in images],
        }
        out["_variants"] = [{
            "id": v["id"], "ram_gb": v["ram_gb"], "storage_gb": v["storage_gb"], "is_default": n == 0,
            "price_usd": us_prices.get(v["id"]), "url": None, "retailer_key": None, "region": None, "is_placeholder": None,
            "offer_count": sum(o["variant_id"] == v["id"] for o in offers), "local": None,
        } for n, v in enumerate(variants)]
        out["_offers"] = offers
        out["_buyable"] = publishable and p["status"] == "available" and any(o["_fresh"] for o in offers)
        out["_publishable"] = publishable
        out["_indexable"] = not settings.preview and sc is not None and any(
            r and r["publishable"] and r["specs_verified"] and r["has_verdict"] for r in ready)
        out["_verdict"] = verdict
        out["_not_for"] = (verdict["skip_if"].strip().rstrip(".") if verdict else None) or worst
        out["_text"] = self.texts.get(pid) or {}
        out["_specs"] = self._sheet(p, facts, chips, eu, variants)
        out["_hay"] = f"{name} {out['chipset'] or ''}".lower()
        return out

    @staticmethod
    def _fit(axes: dict[str, float | None]) -> tuple[list[str], str | None]:
        known = sorted(((v, a) for a, v in axes.items() if v is not None), reverse=True)
        if not known:
            return [], None
        good = [BEST_FOR[a] for v, a in known if v >= STRONG][:2]
        low, axis = known[-1]
        return good, NOT_FOR[axis] if low <= WEAK and known[0][0] - low >= GAP else None

    def _sheet(self, p: dict, facts: dict, chips: dict, eu: dict | None, variants: list) -> dict | None:
        """The full spec table, written from our own typed values. Differences between countries are spelled out."""
        pid = p["id"]
        s = facts[pid, "us"]
        if len(s) <= 1:
            return None

        def each(field: str, show) -> str | None:
            seen: dict[Any, list[str]] = {}
            for m in MARKETS:
                if facts[pid, m].get(field) is not None:
                    seen.setdefault(facts[pid, m][field], []).append({"us": "US", "uk": "UK", "de": "Germany"}[m])
            if len(seen) == 1 and sum(map(len, seen.values())) == 3:
                return show(next(iter(seen)))
            return "; ".join(f"{show(v)} ({', '.join(where)})" for v, where in seen.items()) or None

        yes = lambda v: None if v is None else "Yes" if v else "No"  # noqa: E731
        w = lambda v: f"{num(v)} W" if v else None  # noqa: E731
        body = {
            "Weight": f"{num(s['weight_g'])} g" if s.get("weight_g") else None,
            "Thickness": f"{num(s['thickness_mm'])} mm" if s.get("thickness_mm") else None,
            "Thickness folded": f"{num(s['thickness_folded_mm'])} mm" if s.get("thickness_folded_mm") else None,
            "Water and dust rating": ", ".join(s.get("ip_codes") or []) or None,
        }
        video = s.get("video_4k_fps")
        groups = {
            "Launch": {"Announced": p["announced_on"], "Released": p["released_on"]},
            "Body": body,
            "Display": {
                "Size": f"{num(s['display_in'])} inches" if s.get("display_in") else None,
                "Type": {"oled": "OLED", "lcd": "LCD"}.get(s.get("panel") or ""),
                "Resolution": f"{s['res_w']} x {s['res_h']} pixels" if s.get("res_w") and s.get("res_h") else None,
                "Refresh rate": f"{s['refresh_hz']} Hz" if s.get("refresh_hz") else None,
                "Peak brightness": f"{s['peak_nits']:,} nits (maker's figure)" if s.get("peak_nits") else None,
            },
            "Platform": {
                "Chipset": each("chipset_id", lambda c: chips[c]["name"]),
                "Promised Android updates" if p["brand"] != "Apple" else "Promised iOS updates":
                    str(s["os_updates_promised"]) if s.get("os_updates_promised") is not None else None,
            },
            "Memory": {"Versions": ", ".join(
                f"{v['storage_gb'] // 1024} TB" * (v["storage_gb"] >= 1024) + f"{v['storage_gb']} GB" * (v["storage_gb"] < 1024)
                + f" with {v['ram_gb']} GB RAM" for v in variants) or None},
            "Main Camera": {
                "Main": " ".join(x for x in [f"{num(s['main_mp'])} MP" if s.get("main_mp") else "",
                                             f"f/{num(s['main_aperture'])}" if s.get("main_aperture") else "",
                                             "with optical stabilisation" if s.get("ois") else ""] if x) or None,
                "Telephoto": " ".join(x for x in [f"{num(s['tele_mp'])} MP" if s.get("tele_mp") else "",
                                                  f"{num(s['tele_zoom_x'])}x optical zoom" if s.get("tele_zoom_x") else ""] if x) or None,
                "Ultrawide": f"{num(s['ultrawide_mp'])} MP" if s.get("ultrawide_mp") else None,
                "4K video": f"Up to {video} fps" if video else None,
            },
            "Selfie Camera": {"Single": f"{num(s['selfie_mp'])} MP" if s.get("selfie_mp") else None},
            "Battery": {
                "Capacity": each("battery_mah", lambda v: f"{v:,} mAh"),
                "Wired charging": each("wired_w", w),
                "Wireless charging": w(s.get("wireless_w")),
                "Reverse wireless charging": yes(s.get("has_reverse_wireless")),
            },
            "Features": {"NFC": yes(s.get("nfc")), "Headphone jack": yes(s.get("headphone_jack"))},
            "EU energy label": {
                "Battery life": f"{eu['endurance_min'] // 60} h {eu['endurance_min'] % 60:02d} min" if eu.get("endurance_min") else None,
                "Battery cycles": f"{eu['cycles']:,}" if eu.get("cycles") else None,
                "Energy class": eu.get("energy_class"), "Drop resistance class": eu.get("drop_class"),
                "Repair class": eu.get("repair_class"),
            } if eu else {},
        }
        clean = {g: {k: v for k, v in rows.items() if v} for g, rows in groups.items()}
        return {"specifications": {g: rows for g, rows in clean.items() if rows}}

    # ── lists ───────────────────────────────────────────────────────────────

    def _lists(self) -> dict[str, list[dict]]:
        """Every published list. A budget list that repeats its parent, or is too short, is left out."""
        ranked: dict[str, list[dict]] = {}
        for slug, cfg in CATEGORIES.items():
            rows = self._rank(slug)
            if cfg.get("optional") and len(rows) < MIN_BUDGET_PHONES:
                continue
            parent = cfg.get("parent")
            if parent and len({r["id"] for r in rows[:5]} - {r["id"] for r in ranked[parent][:5]}) < MIN_NEW_IN_TOP_FIVE:
                continue
            ranked[slug] = rows
        return ranked

    def _rank(self, slug: str) -> list[dict]:
        cfg = CATEGORIES[slug]
        if self.pages.get(slug):
            rows = [(self.phones[b["phone_id"]], b) for b in self.pages[slug]]
        else:
            oldest = time.time() - 3 * 31_557_600
            found = [p for p in self.phones.values()
                     if p["_buyable"] and p["overall_score"] is not None and (p["release_ts"] or 0) >= oldest and cfg["match"](p)]
            rows = [(p, None) for p in cap_brands(order(found, cfg["score"]))]
        out = []
        for n, (p, pick) in enumerate(rows, 1):
            out.append({**self.card(p), "category_score": p[cfg["shows"]], "category_rank": n, "position": n,
                        "metric": cfg["reason"](p), "reason": cfg["reason"](p), "breakdown": None,
                        "tradeoff_line": pick["give_up"] if pick else None, "summary": self._summary(p)})
        return out

    def budgets(self, slug: str) -> list[dict]:
        """The budget buttons of a list: its own published price versions, with the list itself marked."""
        parent = CATEGORIES[slug].get("parent", slug)
        rows = [{"cap": cap, "path": category_path(f"{parent}-under-{cap}"), "current": slug == f"{parent}-under-{cap}"}
                for cap in BUDGETS if f"{parent}-under-{cap}" in self.ranked]
        return [{"cap": None, "path": category_path(parent), "current": slug == parent}, *rows] if rows else []

    @staticmethod
    def _summary(p: dict) -> str | None:
        return p["_verdict"]["verdict"] if p["_verdict"] else p["_text"].get("verdict") or None

    def category_indexable(self, slug: str) -> bool:
        return not settings.preview and len(self.ranked.get(slug, [])) >= MIN_RANKED_INDEXABLE

    def _pairs(self, compares: list[dict]) -> list[dict]:
        """Pairs people really compared, then the ones with a written verdict. Never filled with guesses."""
        out, seen = [], set()
        for c in sorted(compares, key=lambda c: -c["sessions"]):
            phones = [self.by_full.get(s) for s in c["path"].removeprefix("/compare/").split(SEP)]
            if c["sessions"] >= MIN_COMPARE_SESSIONS and len(phones) == 2 and all(phones):
                out.append(self.pair(phones, "popular", c["sessions"]))
        for a, b in self.curated:
            out.append(self.pair([self.phones[a], self.phones[b]], "curated"))
        return [p for p in out if not (p["path"] in seen or seen.add(p["path"]))]

    def pair(self, phones: list[dict], source: str, sessions: int | None = None) -> dict:
        path = compare_path([p["full_slug"] for p in phones])
        return {"pair_slug": path.split("/")[-1], "path": path, "phones": [self.mini(p) for p in phones],
                "sessions_30d": sessions, "source": source}

    def _redirects(self, rows: list[dict]) -> list[dict]:
        out = []
        for r in rows:
            m = re.fullmatch(r"/brand/([^/]+)/([^/]+)", r["new_path"] or "")
            old = re.fullmatch(r"/brand/([^/]+)/([^/]+)", r["old_path"])
            target = self.by_slug.get(m.groups()) if m else None
            if target and old:
                brand, slug = old.groups()
                out.append({"old_path": r["old_path"], "path": target["path"], "full_slug": target["full_slug"],
                            "old_full_slug": slug if slug.startswith(brand + "-") else f"{brand}-{slug}"})
        return out

    def _brands(self) -> list[dict]:
        groups = defaultdict(list)
        for p in self.newest:
            groups[p["brand_slug"]].append(p)
        out = []
        for slug, phones in groups.items():
            prices = [p["price_usd"] for p in phones if p["price_usd"]]
            batteries = [p["battery_capacity"] for p in phones if p["battery_capacity"]]
            best = next(iter(order([p for p in phones if p["overall_score"] is not None], lambda p: (p["overall_score"],))), None)
            out.append({
                "brand": phones[0]["brand"], "brand_slug": slug, "path": f"/brands/{slug}", "phone_count": len(phones),
                "min_price": min(prices, default=None), "max_price": max(prices, default=None),
                "avg_price": round(sum(prices) / len(prices)) if prices else None,
                "avg_battery": round(sum(batteries) / len(batteries)) if batteries else None,
                "latest_year": phones[0]["release_year"], "updated_at": max(p["_lastmod"] for p in phones),
                "top_phone": self.mini(best) if best else None, "upcoming": [],
                "_phones": phones, "_indexable": sum(p["_indexable"] for p in phones) >= 3,
            })
        return sorted(out, key=lambda b: (-b["phone_count"], b["brand"]))

    # ── shapes ──────────────────────────────────────────────────────────────

    MINI = ("id", "brand", "brand_slug", "name", "slug", "full_slug", "display_name", "main_image_url", "price_usd", "newer_ids",
            "price_basis", "price_region", "price_local", "tier", "tier_label", "overall_score", "path", "stage", "release_date_full")

    def mini(self, p: dict) -> dict:
        return {k: p[k] for k in self.MINI}

    def card(self, p: dict) -> dict:
        return {k: v for k, v in p.items() if k[0] != "_"}

    def offers(self, p: dict, region: str | None = None) -> dict:
        first = market_for(region)
        rows = sorted(p["_offers"], key=lambda o: (o["scope"] != first, MARKETS.index(o["scope"]), not o["_fresh"], o["storage_gb"], o["id"]))
        return {"offers": [{k: v for k, v in o.items() if k[0] != "_"} for o in rows],
                "regions_available": sorted({o["region"] for o in rows}), "is_region_exclusive": False}

    def detail(self, p: dict, region: str | None = None) -> dict:
        v = p["_verdict"]
        live = [o for o in p["_offers"] if o["_fresh"] and o["usd"]] if not settings.preview else []
        return {
            **self.card(p), **p["_detail"], "variants": p["_variants"], "offers": self.offers(p, region),
            "analysis": {"reasoning": v["verdict"], "strengths": [], "weaknesses": [v["give_up"]], "model_version": None,
                         "scored_at": v["updated_at"]} if v else None,
            "categories": self.ranks_of.get(p["id"], []),
            "insights": {"best_for": p["best_for"], "not_for_if": p["_not_for"], "tags": [], "summary": p["_text"].get("verdict") or None,
                         "buy_if": p["_text"].get("buy_if") or [], "skip_if": p["_text"].get("skip_if") or []},
            "seo": {"indexable": p["_indexable"], "allow_rating_markup": False, "aggregate_offer": {
                "@type": "Offer", "priceCurrency": "USD", "price": min(o["usd"] for o in live),
                "availability": "https://schema.org/InStock"} if live else None},
        }

    # ── related phones ──────────────────────────────────────────────────────

    def similar(self, p: dict, limit: int) -> list[dict]:
        """Closest phones a visitor could buy instead: price when known, otherwise score, then size and age."""
        def distance(q: dict) -> float:
            d = 1.2 * abs((p["_value"] or 50) - (q["_value"] or 50)) / 20
            if p["price_usd"] and q["price_usd"]:
                d += 2 * abs(p["price_usd"] - q["price_usd"]) / p["price_usd"]
            if p["screen_size"] and q["screen_size"]:
                d += abs(p["screen_size"] - q["screen_size"])
            d += abs((p["release_ts"] or 0) - (q["release_ts"] or 0)) / 31_557_600 * 0.5
            d += 1.5 if bool(p["is_foldable"]) != bool(q["is_foldable"]) else 0
            # Rivals the target buyers can order come first: a US link, then any link.
            sold = {o["scope"] for o in q["_offers"]}
            return d + (0 if q["_buyable"] else 0.5) + (0 if "us" in sold else 0.7 if sold else 1.5)

        pool = sorted((q for q in self.phones.values() if q["id"] != p["id"] and q["_publishable"]), key=lambda q: (distance(q), q["id"]))
        out, seen = [], defaultdict(int)
        for q in pool:
            seen[q["brand_slug"]] += 1
            if seen[q["brand_slug"]] <= 3:
                out.append(q)
            if len(out) == limit:
                break
        return out

    def related(self, p: dict, limit: int) -> dict:
        similar = self.similar(p, max(limit, 6))
        known = [q for q in self.pairs if any(x["id"] == p["id"] for x in q["phones"])]
        rivals = [q for q in similar if q["overall_score"] is not None][:4]
        pairs = known + [self.pair([p, q], "rival") for q in rivals]
        pairs = list({q["path"]: q for q in pairs}.values())[:4]
        ranks = self.ranks_of.get(p["id"], [])
        siblings = [q for q in self.newest if q["brand_slug"] == p["brand_slug"] and q["id"] != p["id"]]
        newer = [q for q in siblings if (q["release_ts"] or 0) > (p["release_ts"] or 0) and q["is_foldable"] == p["is_foldable"]]
        price = p["price_usd"]
        budget = round(price / 50) * 50 if price else None
        return {
            "similar": [self.card(q) for q in similar[:limit]], "compare_with": pairs,
            "next_steps": steps([
                *(step("phone.rival", "compare", f"Compare with {q['display_name']}", compare_path([p["full_slug"], q["full_slug"]]), self.mini(q)) for q in rivals[:2]),
                step("phone.category", "category", f"#{ranks[0]['rank']} in {ranks[0]['title']}", ranks[0]["path"]) if ranks else None,
                step("phone.newer_model", "phone", f"Newer: {newer[-1]['display_name']}", newer[-1]["path"], self.mini(newer[-1])) if newer else None,
                step("phone.pick", "pick", f"Find a phone around ${budget}" if budget else "Help me pick a phone", f"/phone-finder?budget={budget}" if budget else "/phone-finder"),
                step("phone.brand", "brand", f"More {p['brand']} phones", f"/brands/{p['brand_slug']}"),
            ]),
        }

    # ── compare ─────────────────────────────────────────────────────────────

    def winner(self, phones: list[dict]) -> int | None:
        scored = [p for p in phones if p["overall_score"] is not None]
        if len(phones) < 2 or len(scored) < len(phones):
            return None
        here = {p["id"] for p in phones}
        return min(scored, key=lambda p: (-p["overall_score"], bool(here & set(p["newer_ids"])), p["price_usd"] or float("inf"), p["id"]))["id"]

    def compare(self, phones: list[dict], region: str | None = None) -> dict:
        def lead(values: list[float | None], margin: float) -> int | None:
            if len(values) < 2 or any(v is None for v in values):
                return None
            order = sorted(range(len(values)), key=lambda i: -values[i])
            return phones[order[0]]["id"] if round(values[order[0]] - values[order[1]], 4) >= margin else None

        winners = {a: lead([p[f"{a}_score"] for p in phones], MARGIN) for a in AXES}
        winners |= {"value": None, "durability": None}
        wins = [{"phone_id": p["id"], "display_name": p["display_name"], "wins": [a for a, i in winners.items() if i == p["id"]]} for p in phones]
        wins = sorted((w for w in wins if w["wins"]), key=lambda w: -len(w["wins"]))
        text = "; ".join(f"{w['display_name']} wins {join(w['wins'])}" for w in wins)
        winner_id = self.winner(phones)
        winner = self.phones.get(winner_id) if winner_id else None
        written = self.curated.get(tuple(sorted(p["id"] for p in phones)))
        path = compare_path([p["full_slug"] for p in phones])
        rank = next(iter(self.ranks_of.get(winner["id"], [])), None) if winner else None
        rivals = [q for q in self.similar(winner, 6) if q["id"] not in {p["id"] for p in phones}] if winner else []
        return {
            "phones": [self.detail(p, region) for p in phones], "winner_id": winner_id, "axis_winners": winners,
            "summary": {"items": wins, "text": text + "." if text else None},
            "verdict": {"verdict": written["verdict"], "picks": [], "winner_id": winner_id} if written else None,
            "canonical": {"slug": path.split("/")[-1], "path": path},
            "indexable": bool(written) and not settings.preview and all(p["_publishable"] for p in phones),
            "next_steps": steps([
                step("compare.winner", "phone", f"See the {winner['display_name']} in detail", winner["path"], self.mini(winner)) if winner else None,
                *(step("compare.rival_of_winner", "compare", f"{winner['display_name']} vs {q['display_name']}",
                       compare_path([winner["full_slug"], q["full_slug"]]), self.mini(q)) for q in rivals[:2]),
                step("compare.category", "category", f"{winner['display_name']} is #{rank['rank']} in {rank['title']}", rank["path"]) if rank else None,
                step("compare.pick", "pick", "Help me pick the right one", "/phone-finder"),
            ]),
        }

    def resolve_pair(self, pair: str) -> tuple[list[dict], str] | None:
        renamed = {r["old_full_slug"]: r["full_slug"] for r in self.redirects}
        wanted = [renamed.get(s, s) for s in pair.strip().lower().split(SEP) if s]
        phones = [self.by_full.get(s) for s in sorted(set(wanted))]
        if not 1 <= len(phones) <= MAX_COMPARE or not all(phones):
            return None
        return phones, SEP.join(p["full_slug"] for p in phones)

    # ── hub pages ───────────────────────────────────────────────────────────

    def tile(self, slug: str) -> dict | None:
        rows = self.ranked.get(slug)
        return {"slug": slug, "title": CATEGORIES[slug]["title"], "path": category_path(slug), "ranked_count": len(rows),
                "indexable": self.category_indexable(slug), "top_phone": rows[0]} if rows else None

    def most_viewed(self, limit: int) -> list[dict]:
        rows = sorted((p for p in self.phones.values() if (p["views_7d"] or 0) >= MIN_VIEW_SESSIONS), key=lambda p: (-p["views_7d"], p["id"]))
        return [self.card(p) for p in rows[:limit]]

    def category(self, slug: str, limit: int, alias: str | None) -> dict:
        cfg, rows = CATEGORIES[slug], self.ranked[slug][:limit]
        page = self.pages.get(slug)
        buy = {}
        for r in rows:
            offers = self.offers(self.phones[r["id"]])["offers"]
            if offers:
                first: dict[str, dict] = {}
                for o in offers:
                    first.setdefault(o["region"], {"url": o["url"], "retailer": o["domain"]})
                buy[str(r["id"])] = {**next(iter(first.values())), "stores": first}
        band = price_band(rows[0]["price_usd"]) if rows else None
        return {
            "slug": slug, "title": page[0]["title"] if page else cfg["title"],
            "description": page[0]["intro"] if page else cfg["description"], "path": category_path(slug),
            "ranked_count": len(self.ranked[slug]), "shown": len(rows), "indexable": self.category_indexable(slug), "crowded": False,
            "parent": cfg.get("parent"), "budgets": self.budgets(slug),
            "phones": rows, "buy": buy, "top_weakness": rows[0]["tradeoff_line"] if rows else None, "alias_of": alias,
            "updated_at": self.dates[category_path(slug)],
            "next_steps": steps([
                step("category.compare_top", "compare", f"Compare #1 {rows[0]['display_name']} vs #2 {rows[1]['display_name']}",
                     compare_path([rows[0]["full_slug"], rows[1]["full_slug"]]), self.mini(self.phones[rows[0]["id"]])) if len(rows) > 1 else None,
                step("category.price_cap", "category", CATEGORIES[band]["title"], category_path(band))
                if band and band != slug and band in self.ranked and "cap" not in cfg else None,
                step("category.top_brand", "brand", f"More from {rows[0]['brand']}", f"/brands/{rows[0]['brand_slug']}") if rows else None,
                step("category.pick", "pick", "Not sure? Help me pick", "/phone-finder"),
                step("category.hub", "hub", "All best-of lists", "/best"),
            ]),
        }

    def hub_groups(self) -> list[dict]:
        out = []
        for g in GROUPS:
            tiles = [t for t in map(self.tile, g["slugs"]) if t]
            if tiles:
                out.append({"id": g["id"], "title": g["title"], "categories": tiles})
        return out


def compute_scores(phones: list[dict], facts: dict[tuple[int, str], dict], eu: dict[int, dict]) -> dict:
    """Scores for every phone and market. Also used by tools/score.py, which stores them."""
    ctx = formula.context([(facts[p["id"], "de"], p["brand"], eu.get(p["id"])) for p in phones])
    out = {}
    for p in phones:
        for m in MARKETS:
            r = formula.score(facts[p["id"], m], p["brand"], eu.get(p["id"]), ctx)
            if r:
                out[p["id"], m] = r
    return out
