"""Specmob API for the new database. Everything is answered from memory (see catalog.py)."""
from __future__ import annotations

import difflib
import hashlib
import hmac
import logging
import re
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import data
from .catalog import Catalog, market_for, step, steps
from .categories import ALIASES, CATEGORIES, GROUPS, category_path, price_band
from .ranking import cap_brands, order
from .config import settings
from .tradein import estimate_trade_in

log = logging.getLogger("specmob")
_catalog: Catalog | None = None
_events: list[tuple] = []
_lock = threading.Lock()
_stop = threading.Event()
FLUSH_SECONDS, FLUSH_ROWS, MAX_ROWS = 600, 500, 5000


def cat() -> Catalog:
    if _catalog is None:
        raise HTTPException(503, "Catalogue is loading.")
    return _catalog


PAGE_DATE = """INSERT INTO page_dates (path, hash, changed_at) VALUES (%s, %s, %s)
ON CONFLICT (path) DO UPDATE SET hash = EXCLUDED.hash, changed_at = EXCLUDED.changed_at"""
RATE = """INSERT INTO exchange_rates (day, currency, per_eur) VALUES (%s, %s, %s)
ON CONFLICT (day, currency) DO UPDATE SET per_eur = EXCLUDED.per_eur, saved_at = now()"""
MAX_DAILY_MOVE = 0.25


def reload() -> None:
    global _catalog
    _catalog = Catalog(data.load())
    log.info("catalogue loaded: %d phones", len(_catalog.phones))
    if _catalog.changed and not settings.preview:
        try:
            data.write(PAGE_DATE, _catalog.changed)
        except Exception:
            log.exception("page dates not saved")


def flush() -> None:
    with _lock:
        rows, _events[:] = _events[:], []
    try:
        data.write("INSERT INTO events (session_key, type, path, phone_id, market) VALUES (%s, %s, %s, %s, %s)", rows)
    except Exception:
        log.exception("events not saved")


def background() -> None:
    """Saves events in batches and reloads the catalogue now and then, so Neon can sleep in between."""
    while not _stop.wait(FLUSH_SECONDS if _catalog else 15):
        if _events:
            flush()
        if _catalog is None or time.time() - _catalog.loaded_at > settings.reload_hours * 3600:
            try:
                reload()
            except Exception:
                log.exception("reload failed; keeping the previous catalogue")


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        reload()
    except Exception:
        log.exception("first load failed; retrying in the background")
    worker = threading.Thread(target=background, daemon=True)
    worker.start()
    yield
    _stop.set()
    if _events:
        flush()


app = FastAPI(title="Specmob API", version="5.1.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
_hits: dict[str, deque] = defaultdict(deque)
OPEN_PATHS = {"/", "/health", "/health/db"}


def _same(a: str | None, b: str) -> bool:
    return bool(a and b) and hmac.compare_digest(a.encode(), b.encode())


@app.middleware("http")
async def guard(request: Request, call_next):
    """Only the site's own server (shared key) and its pages (allowed origin) may read the API."""
    path = request.url.path
    if path in OPEN_PATHS or path.startswith("/admin/") or _same(request.headers.get("x-internal-key"), settings.internal_api_key):
        return await call_next(request)
    origin = (request.headers.get("origin") or "").lower().rstrip("/")
    if origin not in settings.cors_origins and (origin or settings.internal_api_key):
        return JSONResponse({"detail": "Forbidden"}, 403)
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "?")).split(",")[-1].strip()
    now, hits = time.monotonic(), _hits[ip]
    while hits and hits[0] < now - 60:
        hits.popleft()
    if len(hits) >= settings.rate_limit_per_minute:
        return JSONResponse({"detail": "Too many requests"}, 429, {"Retry-After": "60"})
    hits.append(now)
    if len(_hits) > 20_000:
        for k in [k for k, v in _hits.items() if not v or v[-1] < now - 60]:
            del _hits[k]
    response = await call_next(request)
    if request.method == "GET" and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=300")
    return response


app.add_middleware(GZipMiddleware, minimum_size=1000)
# Added last so it wraps the guard: refused requests still get CORS headers for allowed origins.
app.add_middleware(CORSMiddleware, allow_origins=sorted(settings.cors_origins), allow_methods=["GET", "POST"], allow_headers=["Content-Type"])


@app.get("/")
def root():
    return {"service": "Specmob API", "version": app.version, "preview": settings.preview}


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/db")
def health_db():
    if _catalog is None:
        return JSONResponse({"status": "loading"}, 503)
    return {"status": "ok", "phones": len(_catalog.phones), "loaded_at": int(_catalog.loaded_at)}


@app.post("/admin/reload")
def admin_reload(x_admin_key: Optional[str] = Header(None)):
    if not _same(x_admin_key, settings.admin_api_key):
        raise HTTPException(403, "Forbidden")
    reload()
    return {"phones": len(cat().phones)}


class Rates(BaseModel):
    day: date
    per_eur: dict[str, float] = Field(min_length=5, max_length=200)


@app.post("/admin/rates")
def save_rates(body: Rates, x_admin_key: Optional[str] = Header(None)):
    """Called once a day by the worker. Anything suspicious is refused, so the last good day stays in use."""
    if not _same(x_admin_key, settings.admin_api_key):
        raise HTTPException(403, "Forbidden")
    if body.day > datetime.now(timezone.utc).date() + timedelta(days=1):
        raise HTTPException(422, "The day is in the future.")
    if not {"USD", "GBP", "CAD", "AUD"} <= set(body.per_eur) or not all(
            re.fullmatch("[A-Z]{3}", c) and 0 < v < 1e7 for c, v in body.per_eur.items()):
        raise HTTPException(422, "The rates are incomplete or not valid.")
    old = cat().rates
    if old["day"] and str(body.day) < old["day"]:
        return {"saved": 0, "day": old["day"]}
    usd = body.per_eur["USD"]
    for c in ("EUR", "GBP", "CAD", "AUD"):
        was, now = old["rates"].get(c), body.per_eur.get(c, 1.0) / usd
        if was and abs(now / was - 1) > MAX_DAILY_MOVE:
            raise HTTPException(422, f"{c} moved more than {MAX_DAILY_MOVE:.0%}. Not saved.")
    rows = [{"day": str(body.day), "currency": c, "per_eur": v} for c, v in body.per_eur.items() if c != "EUR"]
    data.write(RATE, [(r["day"], r["currency"], r["per_eur"]) for r in rows])
    cat().rates = cat()._rates(rows)
    return {"saved": len(rows), "day": str(body.day)}


@app.get("/rates")
def rates():
    return cat().rates


# ── phones ──────────────────────────────────────────────────────────────────

def _ids(raw: str, limit: int) -> list[int]:
    ids = list(dict.fromkeys(int(x) for x in raw.split(",") if x.strip().isdigit()))
    if not ids or len(ids) > limit:
        raise HTTPException(422, f"Pass 1 to {limit} phone ids.")
    return ids


def _phone(pid: int) -> dict:
    p = cat().phones.get(pid)
    if not p:
        raise HTTPException(404, "Phone not found.")
    return p


def _slugged(brand: str, slug: str) -> dict:
    p = cat().by_slug.get((brand.lower(), slug.lower()))
    if not p:
        raise HTTPException(404, "Phone not found.")
    return p


TIERS = {"upper_mid": ["upper_mid_range"], "mid": ["upper_mid_range"], "entry": ["mid_range", "budget"]}
SORTS = {"price": "price_usd", "price_usd": "price_usd", "overall_score": "overall_score", "score": "overall_score", "battery": "battery_capacity",
         "battery_capacity": "battery_capacity", "camera": "camera_score", "camera_score": "camera_score", "weight": "weight_g", "weight_g": "weight_g",
         "screen_size": "screen_size", "name": "display_name", "fast_charging_w": "fast_charging_w", "performance_score": "performance_score",
         "battery_score": "battery_score", "display_score": "display_score", "main_camera_mp": "main_camera_mp"}
RANGES = {"min_price": ("price_usd", 1), "max_price": ("price_usd", -1), "min_ram": ("ram_max_gb", 1), "min_battery": ("battery_capacity", 1),
          "min_camera_mp": ("main_camera_mp", 1), "min_screen_size": ("screen_size", 1), "max_screen_size": ("screen_size", -1),
          "min_year": ("release_year", 1), "max_year": ("release_year", -1), "max_weight": ("weight_g", -1),
          "min_charging_w": ("fast_charging_w", 1), "min_refresh_rate": ("refresh_rate_hz", 1), "min_antutu": ("antutu_score", 1)}
FLAGS = {"has_nfc": "has_nfc", "has_ois": "has_ois", "has_wireless_charging": "has_wireless_charging", "has_headphone_jack": "has_headphone_jack",
         "is_foldable": "is_foldable", "is_premium_gaming": "is_premium_gaming", "water_resistant": "is_water_resistant"}
FEATURES = {"nfc": "has_nfc", "ois": "has_ois", "wireless_charging": "has_wireless_charging", "headphone_jack": "has_headphone_jack",
            "foldable": "is_foldable", "water_resistant": "is_water_resistant", "telephoto": "has_telephoto"}


def _search(params: dict[str, str], phones: list[dict], default_sort: str) -> dict:
    page = max(1, int(params.get("page") or 1))
    size = min(100, max(1, int(params.get("page_size") or 24)))
    rows = phones
    brands = {b.strip().lower() for b in f"{params.get('brands', '')},{params.get('brand', '')}".split(",") if b.strip()}
    if brands:
        rows = [p for p in rows if p["brand_slug"] in brands]
    for key, (field, sign) in RANGES.items():
        if params.get(key):
            limit = float(params[key])
            rows = [p for p in rows if p[field] is not None and (p[field] - limit) * sign >= 0]
    if params.get("min_storage"):
        rows = [p for p in rows if (p["_detail"]["storage_max_gb"] or 0) >= float(params["min_storage"])]
    for key, field in FLAGS.items():
        if params.get(key):
            want = params[key].lower() in ("true", "1")
            rows = [p for p in rows if bool(p[field]) is want]
    for key in filter(None, (params.get("features") or "").split(",")):
        if key in FEATURES:
            rows = [p for p in rows if p[FEATURES[key]]]
    if params.get("tier"):
        tiers = TIERS.get(params["tier"], [params["tier"]])
        rows = [p for p in rows if p["tier"] in tiers]

    q = " ".join((params.get("q") or "").lower().split())
    rank: dict[int, float] = {}
    if q:
        tokens = re.findall(r"[a-z0-9+]+", q)[:6]
        found = [p for p in rows if all(t in p["_hay"] for t in tokens)]
        if not found and len(q) >= 4:
            names = {p["display_name"].lower(): p for p in rows}
            found = [names[n] for n in difflib.get_close_matches(q, names, 12, 0.6)]
        rows = found
        for p in rows:
            name, short = p["display_name"].lower(), p["name"].lower()
            rank[p["id"]] = 3 if q in (name, short) else 2 if name.startswith(q) or short.startswith(q) else 1 if q in name else 0

    sort = params.get("sort_by") or default_sort
    down = (params.get("sort_order") or "desc").lower() != "asc"
    if sort == "relevance" and q:
        rows = sorted(rows, key=lambda p: (-rank[p["id"]], -(p["release_ts"] or 0), p["id"]))
    else:
        field = SORTS.get(sort, "release_ts")
        known = sorted((p for p in rows if p[field] is not None), key=lambda p: p["id"])
        known.sort(key=lambda p: p[field], reverse=down)
        rows = known + [p for p in rows if p[field] is None]
    c = cat()
    total = len(rows)
    out = {"total": total, "page": page, "page_size": size, "total_pages": max(1, -(-total // size)),
           "results": [c.card(p) for p in rows[(page - 1) * size: page * size]], "has_more": page * size < total}
    if not total:
        out["empty"] = {"closest": [c.mini(p) for p in c.top[:4]],
                        "categories": [{"slug": s, "title": CATEGORIES[s]["title"], "path": category_path(s)} for s in GROUPS[0]["slugs"][:4]]}
    return out


@app.get("/phones/search")
def search(request: Request):
    try:
        return _search(dict(request.query_params), list(cat().phones.values()), "relevance" if request.query_params.get("q") else "release_ts")
    except ValueError:
        raise HTTPException(422, "A filter has an invalid value.")


@app.get("/phones/by-slug/{brand}/{slug}")
def by_slug(brand: str, slug: str, region: Optional[str] = None):
    return cat().detail(_slugged(brand, slug), region)


@app.get("/phones/page/{full_slug}")
def phone_page(full_slug: str):
    p = cat().by_full.get(full_slug.lower())
    if not p:
        raise HTTPException(404, "Phone not found.")
    return {"phone": cat().detail(p), "related": cat().related(p, 14), "full_specifications": p["_specs"]}


@app.get("/phones/by-ids")
def by_ids(ids: str):
    c = cat()
    return {"phones": [c.mini(c.phones[i]) for i in _ids(ids, 50) if i in c.phones]}


@app.get("/phones/resolve/{full_slug}")
def resolve(full_slug: str):
    c, slug = cat(), full_slug.lower()
    renamed = {r["old_full_slug"]: r["full_slug"] for r in c.redirects}
    p = c.by_full.get(renamed.get(slug, slug))
    if not p:
        raise HTTPException(404, "Phone not found.")
    return {k: p[k] for k in ("id", "brand_slug", "slug", "path")}


@app.get("/phones/slugs")
def slugs():
    return {"phones": [{"id": p["id"], "brand_slug": p["brand_slug"], "slug": p["slug"], "full_slug": p["full_slug"], "display_name": p["display_name"],
                        "status": p["status"], "is_regional_edition": False, "updated_at": p["_lastmod"]} for p in cat().newest]}


@app.get("/phones/redirects")
def redirects():
    return {"redirects": cat().redirects}


@app.get("/phones/search-index")
def search_index():
    return {"phones": [{"id": p["id"], "n": p["display_name"], "b": p["brand"], "p": p["path"], "u": p["price_usd"], "i": p["main_image_url"]}
                       for p in cat().newest]}


def _cards(rows: list[dict], limit: int) -> dict:
    return {"phones": [cat().card(p) for p in rows[:max(1, min(limit, 50))]]}


@app.get("/phones/latest")
def latest(limit: int = 20):
    now = time.time()
    return _cards([p for p in cat().newest if p["_publishable"] and p["release_ts"] and p["release_ts"] <= now], limit)


@app.get("/phones/upcoming")
def upcoming(limit: int = 20):
    return _cards([p for p in reversed(cat().newest) if p["stage"]], limit)


@app.get("/phones/trending")
def trending(limit: int = 10):
    return {"phones": cat().most_viewed(min(limit, 50))}


@app.get("/phones/top-rated")
def top_rated(limit: int = 10):
    return _cards([p for p in cat().top if p["_buyable"]], limit)


@app.get("/phones/compare")
def compare(ids: str, region: Optional[str] = None):
    return cat().compare([_phone(i) for i in _ids(ids, 4)], region)


@app.get("/phones/compare/verdict")
def compare_verdict(ids: str):
    r = cat().compare([_phone(i) for i in _ids(ids, 4)])
    return {"winner_id": r["winner_id"], "verdict": r["verdict"]}


HARD = {"foldable": "is_foldable", "headphone_jack": "has_headphone_jack", "nfc": "has_nfc"}
SOFT = {
    "camera": lambda p: p["camera_score"], "battery": lambda p: p["battery_score"], "performance": lambda p: p["performance_score"],
    "gaming": lambda p: p["performance_score"], "display": lambda p: p["display_score"], "value": lambda p: p["overall_score"],
    "durability": lambda p: p["build_score"],
    "compact": lambda p: max(0, 10 - (p["screen_size"] - 5.5) * 4) if p["screen_size"] else None,
    "lightweight": lambda p: max(0, 10 - (p["weight_g"] - 140) / 8) if p["weight_g"] else None,
    "smooth_display": lambda p: min(10, (p["refresh_rate_hz"] or 60) / 12),
    "fast_charging": lambda p: min(10, (p["fast_charging_w"] or 0) / 10),
    "wireless_charging": lambda p: min(10, (p["_detail"]["wireless_charging_w"] or 0) / 5),
}
REASONS = {"camera": "camera-phones", "battery": "battery-life-phones", "performance": "gaming-phones", "gaming": "gaming-phones"}


def _why(p: dict, soft: list[str]) -> str | None:
    """One fact about the first priority that has one."""
    return next(filter(None, (CATEGORIES[REASONS[s]]["reason"](p) for s in soft if s in REASONS)), None)


PICK_TIERS = {"s": (1000, None), "a": (700, 1000), "b": (400, 700), "c": (200, 400), "d": (0, 200)}


@app.get("/phones/recommend")
def recommend(priorities: str = "", tier: Optional[str] = None, budget: Optional[float] = None, min_price: Optional[float] = None,
              max_price: Optional[float] = None, limit: int = Query(5, ge=1, le=20)):
    """Only phones with a checked price and a working store link. The bounds mirror lib/priceTiers.ts."""
    c = cat()
    wanted = [x.strip() for x in priorities.split(",") if x.strip()]
    hard, soft = [x for x in wanted if x in HARD], [x for x in wanted if x in SOFT]
    below = None
    if tier in PICK_TIERS:
        mode, budget, max_price = "tier", None, None
        min_price, below = PICK_TIERS[tier]
    elif budget is not None:
        mode, tier = "dial", None
        min_price, max_price = int(budget * 0.9 + 0.5), None if budget >= 2000 else int(budget * 1.05 + 0.5)
    else:
        mode, tier = "range", None

    def run(low: float | None) -> list[tuple[float, dict]]:
        fit: dict[int, float] = {}
        for p in c.top:
            price = p["price_usd"]
            if not p["_buyable"] or price is None or price < (low or 0) or (max_price and price > max_price) or (below and price >= below):
                continue
            if any(not p[HARD[h]] for h in hard):
                continue
            values = [SOFT[s](p) for s in soft]
            if any(v is None for v in values):
                continue
            fit[p["id"]] = sum(values) / len(values) if values else p["overall_score"]
        ranked = order([p for p in c.top if p["id"] in fit], lambda p: (fit[p["id"]],))
        return [(fit[p["id"]], p) for p in cap_brands(ranked)[:limit]]

    rows, low = run(min_price), min_price
    widened = False
    if not rows and mode == "dial":
        rows, low = run(budget * 0.85), budget * 0.85
        widened = bool(rows)
    phones = []
    for value, p in rows:
        # A score of 7 or more is not a weakness.
        weak = min(((p[f"{a}_score"], a) for a in ("camera", "performance", "battery", "display", "build")
                    if p[f"{a}_score"] is not None and p[f"{a}_score"] < 7), default=None)
        over = mode == "dial" and budget < 2000 and p["price_usd"] > budget
        lines = {"battery": "battery life", "build": "durability", "display": "the screen"}
        phones.append({
            **c.card(p), "match_score": round(min(value, 10), 1) if soft else None, "over_budget": over,
            "in_requested_budget": not widened, "reason": _why(p, soft),
            "tradeoff_line": f"Costs ${p['price_usd'] - budget:,.0f} more than your budget." if over
            else f"Its weakest area is {lines.get(weak[1], weak[1])}, at {weak[0]:.1f}/10." if weak else None,
        })
    top = None if below is None else below - 1
    return {
        "phones": phones, "priorities": hard + soft, "hard_filters": hard, "mode": mode, "tier": tier, "budget": budget,
        "requested_price_range": {"min": min_price, "max": max_price or top}, "effective_price_range": {"min": low, "max": max_price or top},
        "budget_widened": widened, "insufficient_matches": len(phones) < limit,
        "next_steps": steps([
            step("pick.compare_top", "compare", "Compare the top two", "/compare/" + "-vs-".join(sorted(p["full_slug"] for p in phones[:2]))) if len(phones) > 1 else None,
            step("pick.hub", "hub", "All best-of lists", "/best"),
        ]),
    }


@app.get("/phones/{pid}")
def by_id(pid: int, region: Optional[str] = None):
    return cat().detail(_phone(pid), region)


@app.get("/phones/{pid}/variants")
def variants(pid: int):
    return {"phone_id": pid, "variants": _phone(pid)["_variants"]}


@app.get("/phones/{pid}/offers")
def offers(pid: int, region: Optional[str] = None):
    return cat().offers(_phone(pid), region)


@app.get("/phones/{pid}/related")
def related(pid: int, limit: int = Query(14, ge=1, le=30)):
    return cat().related(_phone(pid), limit)


@app.get("/phones/{pid}/similar")
def similar(pid: int, limit: int = Query(12, ge=1, le=30)):
    return {"phones": [cat().card(p) for p in cat().similar(_phone(pid), limit)]}


@app.get("/phones/{pid}/price-history")
def price_history(pid: int):
    _phone(pid)
    return {"phone_id": pid, "series": [], "lowest": []}


@app.get("/phones/{pid}/full-specs")
def full_specs(pid: int):
    return {"phone_id": pid, "full_specifications": _phone(pid)["_specs"]}


@app.get("/compare/pair/{pair}")
def compare_pair(pair: str, region: Optional[str] = None):
    found = cat().resolve_pair(pair)
    if not found:
        raise HTTPException(404, "One or more phones were not found.")
    phones, canonical = found
    return cat().compare(phones, region) if pair == canonical else {"redirect": f"/compare/{canonical}"}


# ── brands, lists, hubs ─────────────────────────────────────────────────────

def _brand_row(b: dict) -> dict:
    return {k: v for k, v in b.items() if k[0] != "_"}


def _brand_link(b: dict) -> dict:
    return {k: b[k] for k in ("brand", "brand_slug", "path", "phone_count")}


def _brand(slug: str) -> dict:
    b = next((b for b in cat().brands if b["brand_slug"] == slug.lower()), None)
    if not b:
        raise HTTPException(404, "Brand not found.")
    return b


@app.get("/brands")
def brands(compact: bool = False, featured: int = Query(0, ge=0, le=24), per_brand: int = Query(4, ge=1, le=8)):
    c = cat()
    if compact:
        return {"brands": [_brand_link(b) for b in c.brands]}
    return {"brands": [{**_brand_row(b), **({"phones": [c.mini(p) for p in b["_phones"][:per_brand]]} if n < featured else {})}
                       for n, b in enumerate(c.brands)]}


@app.get("/brands/{slug}")
def brand(slug: str):
    c, b = cat(), _brand(slug)
    phones = b["_phones"]
    ranked = order([p for p in phones if p["overall_score"] is not None], lambda p: (p["overall_score"],))
    lists = []
    for s, rows in c.ranked.items():
        mine = [r["position"] for r in rows if r["brand_slug"] == b["brand_slug"]]
        if mine and "cap" not in CATEGORIES[s]:
            lists.append({"slug": s, "ranked": len(mine), "best_rank": min(mine), "title": CATEGORIES[s]["title"], "path": category_path(s)})
    lists.sort(key=lambda x: x["best_rank"])
    others = [x for x in c.brands if x is not b]
    near = sorted(others, key=lambda x: abs(x["phone_count"] - b["phone_count"]))[:3]
    return {
        **_brand_link(b), "total_phones": len(phones), "price_range": {"min": b["min_price"], "max": b["max_price"], "avg": b["avg_price"]},
        "avg_battery": b["avg_battery"], "latest_year": b["latest_year"], "updated_at": b["updated_at"], "latest_phone": c.card(phones[0]),
        "top_phones": [c.card(p) for p in ranked[:6]], "categories": lists, "similar_brands": [_brand_link(x) for x in near],
        "next_steps": steps([
            step("brand.top_category", "category", f"{b['brand']} in {lists[0]['title']}", lists[0]["path"]) if lists else None,
            step("brand.top_phone", "phone", f"Top rated: {ranked[0]['display_name']}", ranked[0]["path"], c.mini(ranked[0])) if ranked else None,
            step("brand.pick", "pick", "Help me pick a phone", "/phone-finder"), step("brand.hub", "hub", "All best-of lists", "/best"),
        ]),
        "indexable": b["_indexable"], "upcoming": [c.card(p) for p in phones if p["stage"]], "phones": [c.card(p) for p in phones[:12]],
        "phones_total": len(phones),
    }


@app.get("/brands/{slug}/phones")
def brand_phones(slug: str, request: Request):
    b = _brand(slug)
    params = {k: v for k, v in request.query_params.items() if k not in ("brand", "brands")}
    try:
        return {"brand_slug": b["brand_slug"], **_search(params, b["_phones"], "release_ts")}
    except ValueError:
        raise HTTPException(422, "A filter has an invalid value.")


@app.get("/categories")
def categories():
    c = cat()
    return {"categories": [{"slug": s, "title": CATEGORIES[s]["title"], "description": CATEGORIES[s]["description"], "path": category_path(s),
                            "ranked_count": len(rows), "indexable": c.category_indexable(s), "parent": CATEGORIES[s].get("parent")}
                           for s, rows in c.ranked.items()],
            "groups": GROUPS}


@app.get("/categories/{slug}")
def category(slug: str, limit: int = Query(10, ge=1, le=100)):
    real = ALIASES.get(slug, slug)
    if real not in cat().ranked:
        raise HTTPException(404, "Category not found.")
    return cat().category(real, limit, slug if real != slug else None)


@app.get("/discover/home")
def home():
    c = cat()
    blocks = {
        "categories": [t for t in map(c.tile, CATEGORIES) if t][:6], "most_compared": c.pairs[:6], "most_viewed": c.most_viewed(8),
        "new_releases": latest(8)["phones"], "coming_soon": upcoming(8)["phones"], "brands": [_brand_link(b) for b in c.brands[:12]],
    }
    return {"blocks": [{"id": k, "slot": f"home.{k}", "items": v} for k, v in blocks.items() if v]}


@app.get("/discover/best-hub")
def best_hub():
    return {"groups": cat().hub_groups(), "next_steps": [step("hub.pick", "pick", "Help me pick a phone", "/phone-finder"),
                                                         step("hub.compare", "compare", "Compare two phones", "/compare"),
                                                         step("hub.brands", "hub", "Browse by brand", "/brands")]}


@app.get("/discover/compare-landing")
def compare_landing():
    c, matchups, groups = cat(), [], []
    for s, top in c.ranked.items():
        if "cap" in CATEGORIES[s]:
            continue
        head = {"slug": s, "title": CATEGORIES[s]["title"]}
        if len(top) >= 3:
            groups.append({"category": head, "phones": top[:4]})
        if len(top) >= 2:
            matchups.append({"category": head, "path": "/compare/" + "-vs-".join(sorted(p["full_slug"] for p in top[:2])), "phones": top[:2]})
    return {"most_compared": c.pairs[:9], "category_matchups": matchups, "category_groups": groups,
            "next_steps": [step("compare_landing.pick", "pick", "Not sure what to compare? Help me pick", "/phone-finder"),
                           step("compare_landing.hub", "hub", "Browse best-of lists", "/best")]}


@app.get("/seo/sitemap")
def sitemap(section: str, page: int = Query(1, ge=1), page_size: int = Query(5000, ge=1, le=50000)):
    c = cat()
    if section == "phones":
        rows = [{"path": p["path"], "lastmod": p["_lastmod"], "image": p["main_image_url"]} for p in c.newest if p["_indexable"]]
    elif section == "brands":
        rows = [{"path": b["path"], "lastmod": b["updated_at"]} for b in c.brands if b["_indexable"]]
    elif section == "categories":
        rows = [{"path": category_path(s), "lastmod": c.category(s, 1, None)["updated_at"]} for s in c.ranked if c.category_indexable(s)]
    elif section == "compares":
        rows = [] if settings.preview else [{"path": path, "lastmod": c.dates[path]}
                                            for path in (c.pair([c.phones[a], c.phones[b]], "curated")["path"] for a, b in c.curated)]
    else:
        raise HTTPException(404, "Unknown section.")
    total = len(rows)
    return {"section": section, "page": page, "page_size": page_size, "total": total, "pages": max(1, -(-total // page_size)),
            "entries": rows[(page - 1) * page_size: page * page_size]}


@app.get("/filters/stats")
def filter_stats():
    phones = list(cat().phones.values())

    def edge(key: str, fn) -> Any:
        return fn((p[key] for p in phones if p[key] is not None), default=None)

    tiers = {p["tier"] for p in phones}
    return {
        "total_phones": len(phones), "total_brands": len(cat().brands), "min_price": edge("price_usd", min), "max_price": edge("price_usd", max),
        "min_year": edge("release_year", min), "max_year": edge("release_year", max), "max_battery": edge("battery_capacity", max),
        "max_ram": edge("ram_max_gb", max), "max_storage": max((p["_detail"]["storage_max_gb"] or 0 for p in phones), default=None),
        "max_charging_w": edge("fast_charging_w", max), "max_refresh_rate": edge("refresh_rate_hz", max), "max_camera_mp": edge("main_camera_mp", max),
        "min_screen": edge("screen_size", min), "max_screen": edge("screen_size", max), "min_weight": edge("weight_g", min),
        "max_weight": edge("weight_g", max),
        "tiers": [t for t in ("ultra_flagship", "flagship", "upper_mid_range", "mid_range", "budget") if t in tiers],
    }


# ── writes ──────────────────────────────────────────────────────────────────

class TradeIn(BaseModel):
    phone_id: int
    variant_id: Optional[int] = None
    screen_condition: str
    body_condition: str
    battery_health: int = Field(ge=1, le=10)
    battery_non_original: bool = False
    screen_non_original: bool = False
    broken_components: list[str] = []


@app.post("/tradein/estimate")
def tradein(body: TradeIn):
    p = _phone(body.phone_id)
    chosen = next((v for v in p["_variants"] if v["id"] == body.variant_id and v["price_usd"]), None)
    price = chosen["price_usd"] if chosen else p["price_usd"]
    if not price:
        raise HTTPException(422, "We have no checked price for this phone yet, so we cannot estimate its trade-in value.")
    tier = next(k for k, (low, _) in PICK_TIERS.items() if price >= low)
    band = price_band(price) or "phones-under-700"
    band = band if band in cat().ranked else "phones-under-700"
    return {
        "phone_id": p["id"], "brand": p["brand"], "name": p["name"], "display_name": p["display_name"], "baseline_price": price,
        "baseline_variant": {k: chosen[k] for k in ("id", "ram_gb", "storage_gb")} if chosen else None, "price_basis": p["price_basis"],
        "price_tier_id": tier,
        **estimate_trade_in(baseline_price=price, brand=p["brand"], model_name=p["name"], price_tier_id=tier,
                            **body.model_dump(exclude={"phone_id", "variant_id"})),
        "next_steps": [step("tradein.pick", "pick", "Find your next phone", f"/phone-finder?budget={int(price)}"),
                       step("tradein.best", "category", CATEGORIES[band]["title"], category_path(band)),
                       step("tradein.phone", "phone", f"View the {p['display_name']}", p["path"])],
    }


class Event(BaseModel):
    type: str = Field(max_length=40)
    path: Optional[str] = Field(None, max_length=300)
    phone_id: Optional[int] = None


class Events(BaseModel):
    client_id: Optional[str] = Field(None, max_length=64)
    region: Optional[str] = Field(None, max_length=2)
    events: list[Event] = Field([], max_length=25)


class Compared(BaseModel):
    client_id: Optional[str] = Field(None, max_length=64)
    phone_ids: list[int] = Field(min_length=2, max_length=4)


def _session(request: Request, client: str | None) -> str:
    """A one-day key. It cannot be traced back to a visitor, and changes every day."""
    who = client or (request.headers.get("x-forwarded-for") or "") + (request.headers.get("user-agent") or "")
    return hashlib.sha256(f"{settings.analytics_salt}|{datetime.now(timezone.utc):%Y%m%d}|{who}".encode()).hexdigest()[:24]


def _record(rows: list[tuple]) -> Response:
    if settings.analytics_salt and not settings.preview:
        with _lock:
            _events.extend(rows[:max(0, MAX_ROWS - len(_events))])
        if len(_events) >= FLUSH_ROWS:
            threading.Thread(target=flush, daemon=True).start()
    return Response(status_code=202)


@app.post("/events", status_code=202)
def events(body: Events, request: Request):
    key, market, known = _session(request, body.client_id), market_for(body.region), cat().phones
    return _record([(key, e.type, e.path, e.phone_id if e.phone_id in known else None, market) for e in body.events])


@app.post("/events/compare", status_code=202)
def compared(body: Compared, request: Request):
    phones = [cat().phones.get(i) for i in set(body.phone_ids)]
    if len(phones) != 2 or not all(phones):
        return Response(status_code=202)
    path = cat().pair(phones, "popular")["path"]
    return _record([(_session(request, body.client_id), "compare", path, None, "us")])


class Feedback(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    email: Optional[str] = Field(None, max_length=255)
    page_url: Optional[str] = Field(None, max_length=2048)
    website: Optional[str] = None


@app.post("/feedback", status_code=201)
def feedback(body: Feedback):
    # `website` is a hidden field: only bots fill it in.
    if not body.website and body.message.strip():
        data.write("INSERT INTO feedback (message, email, page_url) VALUES (%s, %s, %s)",
                   [(body.message.strip(), (body.email or "").strip() or None, body.page_url)])
    return {"status": "ok"}
