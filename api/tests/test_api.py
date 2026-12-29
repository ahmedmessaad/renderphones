"""Runs every endpoint against an offline copy: DATA_FILE=copy.json [PREVIEW=1] python tests/test_api.py"""
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
os.environ.setdefault("INTERNAL_API_KEY", "test-key")
os.environ.setdefault("ADMIN_API_KEY", "test-admin")
from fastapi.testclient import TestClient  # noqa: E402

from app.catalog import MARKETS  # noqa: E402
from app.main import app, cat  # noqa: E402

KEY = {"X-Internal-Key": os.environ["INTERNAL_API_KEY"]}
PREVIEW = os.environ.get("PREVIEW") == "1"


def main() -> None:
    with TestClient(app) as c:
        def get(path: str, code: int = 200):
            r = c.get(path, headers=KEY)
            assert r.status_code == code, (path, r.status_code, r.text[:300])
            return r.json()

        assert c.get("/phones/slugs").status_code == 403
        assert c.get("/phones/slugs", headers={"Origin": "https://evil.example"}).status_code == 403
        ok = c.get("/phones/latest", headers={"Origin": "https://specmob.com"})
        assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "https://specmob.com"
        assert c.post("/admin/reload").status_code == 403

        rows = get("/phones/slugs")["phones"]
        assert len({r["full_slug"] for r in rows}) == len({(r["brand_slug"], r["slug"]) for r in rows}) == len(rows) >= 600
        indexable = set()
        for r in rows:
            page = get(f"/phones/page/{r['full_slug']}")
            assert page["phone"]["path"] == f"/phones/{r['full_slug']}" and page["phone"]["brand_path"] == f"/brands/{r['brand_slug']}"
            p = page["phone"]
            assert not any(k.startswith("_") for k in p)
            assert p["id"] == r["id"] and len(page["related"]["similar"]) == 14 and page["full_specifications"]
            assert all(q["id"] != p["id"] for q in page["related"]["similar"])
            for o in p["offers"]["offers"]:
                assert o["url"].startswith(f"https://www.{o['domain']}/dp/") and o["url"].endswith("?tag=specmob-20")
                assert o["scope"] in MARKETS
            for a in ("overall", "camera", "performance", "battery", "display", "build"):
                assert p[f"{a}_score"] is None or 0 <= p[f"{a}_score"] <= 10
            if p["seo"]["indexable"]:
                indexable.add(p["path"])
                assert p["analysis"]["reasoning"] and p["overall_score"] is not None
            for q in page["related"]["compare_with"]:
                assert get(f"/compare/pair/{q['pair_slug']}")["phones"]
        listed = {e["path"] for e in get("/seo/sitemap?section=phones")["entries"]}
        assert listed == indexable
        if PREVIEW:
            assert not indexable
            assert not any(get(f"/seo/sitemap?section={s}")["total"] for s in ("phones", "brands", "categories", "compares"))

        for cat_row in get("/categories")["categories"]:
            d = get(f"/categories/{cat_row['slug']}?limit=20")
            assert len(d["phones"]) == min(20, d["ranked_count"])
            ids = [p["id"] for p in d["phones"]]
            assert len(set(ids)) == len(ids)
            for p in d["phones"]:
                assert PREVIEW or any(o["status"] == "ok" for o in get(f"/phones/{p['id']}/offers")["offers"])
        get("/categories/nope", 404)
        for b in get("/brands?featured=4")["brands"]:
            d = get(f"/brands/{b['brand_slug']}")
            assert d["phones_total"] == b["phone_count"] == get(f"/brands/{b['brand_slug']}/phones?page_size=5")["total"]
        for path in ("/discover/home", "/discover/best-hub", "/discover/compare-landing", "/filters/stats", "/phones/trending", "/phones/upcoming",
                     "/phones/top-rated", "/phones/latest", "/phones/search-index", "/phones/redirects", "/brands?compact=true", "/health/db"):
            get(path)

        for page in ("/discover/home", "/discover/best-hub", "/brands/samsung", "/categories/camera-phones", "/phones/page/samsung-galaxy-s25"):
            text = c.get(page, headers=KEY).text
            assert not any(x in text for x in ('"/brand/', '"/pick', '"/guide/', '"/best/under-', '"/best/foldables"')), page

        # Exchange rates: only with the key, only sane values, and the last good day stays.
        good = {"day": "2026-12-29", "per_eur": {"USD": 1.0662, "GBP": 0.83415, "CAD": 1.46, "AUD": 1.6385, "JPY": 173.57}}
        admin = {"X-Admin-Key": os.environ["ADMIN_API_KEY"]}
        assert c.post("/admin/rates", json=good).status_code == 403
        assert c.post("/admin/rates", json=good, headers=admin).json() == {"saved": 5, "day": "2026-12-29"}
        r = get("/rates")
        assert r["day"] == "2026-12-29" and r["rates"]["USD"] == 1 and abs(r["rates"]["GBP"] - 0.7824) < 0.001
        bad = [{**good, "day": "2099-01-01"}, {**good, "day": "2026-12-29", "per_eur": {**good["per_eur"], "GBP": 8.3}},
               {**good, "per_eur": {"USD": 1, "GBP": 1, "CAD": 1, "JPY": 1, "CHF": 1}}, {**good, "per_eur": {**good["per_eur"], "JPY": -1}}]
        assert [c.post("/admin/rates", json=b, headers=admin).status_code for b in bad] == [422] * 4
        assert c.post("/admin/rates", json={**good, "day": "2026-12-01"}, headers=admin).json()["saved"] == 0
        assert get("/rates") == r

        # Dates: loading the same data again changes nothing, changing one phone changes only its own pages.
        import copy
        from app import data
        from app.catalog import Catalog
        raw = data.load()
        first = Catalog(raw)
        raw["page_dates"] = [{"path": a, "hash": b, "changed_at": "2026-01-01T00:00:00+00:00"} for a, b, _ in first.changed] or raw["page_dates"]
        again = Catalog(copy.deepcopy(raw))
        assert not again.changed and set(again.dates.values()) == {"2026-01-01T00:00:00+00:00"}
        next(x for x in raw["specs"] if x["phone_id"] == get("/phones/resolve/samsung-galaxy-s25")["id"])["weight_g"] = 299
        moved = {x[0] for x in Catalog(raw).changed}
        assert "/phones/samsung-galaxy-s25" in moved and sum(x.startswith("/phones/") for x in moved) == 1, moved

        s25, old = (get(f"/phones/resolve/{x}")["id"] for x in ("samsung-galaxy-s25", "apple-iphone-13-pro"))
        r = get(f"/phones/compare?ids={old},{s25}")
        assert r["winner_id"] in (s25, None), "Galaxy S25 must beat the iPhone 13 Pro"
        assert get("/compare/pair/samsung-galaxy-s25-vs-apple-iphone-13-pro") == {"redirect": "/compare/apple-iphone-13-pro-vs-samsung-galaxy-s25"}
        get("/compare/pair/nope-vs-apple-iphone-13-pro", 404)
        assert get("/phones/search?q=galaxy s25")["results"][0]["id"] == s25
        assert get("/phones/search?q=galxy s25 ultra")["total"] > 0
        assert get("/phones/search?q=zzzzzz")["empty"]["closest"] is not None
        for q in ("min_battery=6000&sort_by=battery&sort_order=desc", "is_foldable=true", "max_weight=170", "brands=apple,google", "page=3"):
            get(f"/phones/search?{q}")
        get("/phones/search?min_price=abc", 422)
        for budget in (200, 350, 600, 900, 1300, 2000):
            for want in ("", "camera", "battery,compact", "foldable", "value"):
                r = get(f"/phones/recommend?budget={budget}&priorities={want}")
                for p in r["phones"]:
                    assert p["price_usd"] >= budget * 0.85 and (budget >= 2000 or p["price_usd"] <= budget * 1.06)
        get("/phones/recommend?tier=a")
        body = {"phone_id": s25, "screen_condition": "perfect", "body_condition": "flawless", "battery_health": 9}
        r = c.post("/tradein/estimate", json=body, headers=KEY)
        assert r.status_code == (200 if cat().phones[s25]["price_usd"] else 422), r.text
        assert c.post("/events", json={"client_id": "x", "events": [{"type": "page_view", "phone_id": s25}]}, headers=KEY).status_code == 202
        assert c.post("/events/compare", json={"phone_ids": [s25, old]}, headers=KEY).status_code == 202
        assert c.post("/feedback", json={"message": "hello"}, headers=KEY).status_code == 201
        print(f"ok: {len(rows)} phones, {len(indexable)} indexable, lists:",
              {k: len(v) for k, v in cat().ranked.items()})


if __name__ == "__main__":
    main()
