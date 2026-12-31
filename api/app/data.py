"""Reads the whole catalogue in one go. The API answers from memory, so Neon can sleep between loads.

Each query returns rows as JSON, which gives the same types from Postgres and from the offline
test copy (DATA_FILE).
"""
from __future__ import annotations

import json
import pathlib
from typing import Any

from .config import settings

QUERIES: dict[str, str] = {
    "markets": "SELECT code, currency, amazon_domain, affiliate_tag FROM markets WHERE enabled",
    "phones": """SELECT p.id, b.name AS brand, b.slug AS brand_slug, p.name, p.slug, p.announced_on, p.released_on,
                        p.date_precision, p.status, p.form_factor, p.is_reference, p.updated_at
                   FROM phones p JOIN brands b ON b.id = p.brand_id WHERE p.quarantine_reason IS NULL""",
    "specs": "SELECT * FROM specs",
    "specs_market": "SELECT * FROM specs_market",
    "chipsets": "SELECT id, name, vendor, tier FROM chipsets",
    "eu_label": "SELECT phone_id, endurance_min, cycles, energy_class, drop_class, repair_class FROM eu_label",
    "variants": "SELECT id, phone_id, ram_gb, storage_gb FROM variants ORDER BY phone_id, storage_gb, ram_gb",
    "listings": "SELECT id, variant_id, market, asin, status, checked_at, fresh FROM listing_current WHERE asin IS NOT NULL",
    "prices": "SELECT variant_id, market, amount, currency, checked_at FROM price_current",
    "price_hints": "SELECT phone_id, usd FROM price_hints",
    "images": "SELECT id, phone_id, url, rights, sort_order FROM images ORDER BY phone_id, sort_order, id",
    "verdicts": """SELECT phone_id, market, verdict, skip_if, give_up, cheaper_phone_id, published_at, updated_at
                     FROM verdicts WHERE status = 'published'""",
    "scores": """SELECT s.phone_id, s.market, s.value, s.inputs, s.computed_at FROM scores s
                  WHERE s.kind = 'absolute' AND s.formula_version =
                        (SELECT version FROM formula_versions WHERE approved_at IS NOT NULL ORDER BY approved_at DESC LIMIT 1)""",
    # The verdict and reasons written with the current scores.
    "texts": """SELECT phone_id, result->>'verdict' AS verdict, result->'buy_if' AS buy_if, result->'skip_if' AS skip_if
                  FROM ai_scores WHERE version =
                       (SELECT version FROM formula_versions WHERE approved_at IS NOT NULL ORDER BY approved_at DESC LIMIT 1)""",
    "readiness": "SELECT * FROM phone_readiness",
    "curated": "SELECT phone_a, phone_b, intro, verdict, updated_at FROM compare_curated WHERE status = 'published'",
    "best_pages": """SELECT b.slug, b.market, b.title, b.intro, b.updated_at, k.phone_id, k.position, k.give_up
                       FROM best_pages b JOIN best_picks k ON k.page_id = b.id
                      WHERE b.status = 'published' ORDER BY b.slug, b.market, k.position""",
    "redirects": "SELECT old_path, new_path, http_status FROM slug_redirects",
    "views": """SELECT phone_id, count(DISTINCT session_key)::int AS sessions FROM events
                 WHERE type = 'page_view' AND phone_id IS NOT NULL AND created_at > now() - interval '7 days'
                 GROUP BY phone_id""",
    "compares": """SELECT path, count(DISTINCT session_key)::int AS sessions FROM events
                    WHERE type = 'compare' AND created_at > now() - interval '30 days' GROUP BY path""",
    "rates": "SELECT day, currency, per_eur FROM exchange_rates WHERE day = (SELECT max(day) FROM exchange_rates)",
    "page_dates": "SELECT path, hash, changed_at FROM page_dates",
}


def as_json(query: str) -> str:
    return f"SELECT coalesce(json_agg(t), '[]')::text FROM ({query}) t"


def load() -> dict[str, list[dict[str, Any]]]:
    if settings.data_file:
        return json.loads(pathlib.Path(settings.data_file).read_text("utf-8"))
    import psycopg

    with psycopg.connect(settings.database_url, connect_timeout=30) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        return {name: json.loads(conn.execute(as_json(sql)).fetchone()[0]) for name, sql in QUERIES.items()}


def write(sql: str, rows: list[tuple]) -> None:
    """Used for visitor events, feedback, exchange rates and page dates only."""
    if settings.data_file or not rows:
        return
    import psycopg

    with psycopg.connect(settings.database_url, connect_timeout=30) as conn, conn.cursor() as cur:
        cur.executemany(sql, rows)
