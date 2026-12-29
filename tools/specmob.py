"""Everything you run against the new database.

    python specmob.py apply     1. run the data updates in db/ that are not saved yet
    python specmob.py scores    2. read and approve the score formula, then store the scores
    python specmob.py export    3. write the three check sheets into tools/sheets
    python specmob.py import    4. save what you filled in

Each command asks for the Neon link. It stays hidden, is kept in memory only, and is never saved.
Every command is one transaction: if anything fails, nothing is changed.
"""
from __future__ import annotations

import csv
import getpass
import hashlib
import json
import os
import pathlib
import re
import sys

HERE = pathlib.Path(__file__).resolve().parent
SHEETS = HERE / "sheets"
MIGRATIONS = sorted((HERE.parent / "db").glob("0*.sql"))
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "api"))

NEEDED = "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_name IN ('fact_sources', 'market_listings', 'formula_versions', 'schema_migrations')"
RECORD = "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s) ON CONFLICT (version) DO UPDATE SET checksum = EXCLUDED.checksum"
FORMULA = """INSERT INTO formula_versions (version, document, approved_at) VALUES (%s, %s, now())
  ON CONFLICT (version) DO UPDATE SET document = EXCLUDED.document, approved_at = now()"""
SCORE = """INSERT INTO scores (phone_id, market, formula_version, kind, value, inputs, computed_at)
  VALUES (%s, %s, %s, 'absolute', %s, %s::jsonb, now())
  ON CONFLICT (phone_id, market, formula_version, kind)
  DO UPDATE SET value = EXCLUDED.value, inputs = EXCLUDED.inputs, computed_at = now()"""
OLD_SCORES = "DELETE FROM scores WHERE formula_version = %s"

LINKS = """SELECT l.id AS listing_id, l.market, b.name || ' ' || p.name AS phone, v.ram_gb || '/' || v.storage_gb || ' GB' AS version,
       'https://www.' || m.amazon_domain || '/dp/' || l.asin AS link, l.status AS last_check, l.checked_at::date::text AS checked_on,
       r.amount AS saved_price, m.currency
  FROM listing_current l JOIN variants v ON v.id = l.variant_id JOIN phones p ON p.id = v.phone_id JOIN brands b ON b.id = p.brand_id
  JOIN markets m ON m.code = l.market LEFT JOIN price_current r ON r.variant_id = v.id AND r.market = l.market
 WHERE m.enabled AND l.asin IS NOT NULL AND p.quarantine_reason IS NULL AND NOT p.is_reference
 ORDER BY (SELECT max(s.value) FROM scores s WHERE s.phone_id = p.id) DESC NULLS LAST, p.id, l.market, v.storage_gb, v.ram_gb"""
FACTS = """SELECT p.id AS phone_id, b.name || ' ' || p.name AS phone,
       string_agg(DISTINCT CASE WHEN f.value IS NOT NULL THEN f.field || CASE WHEN x.n > 1 THEN ' (' || f.market || ')' ELSE '' END || '=' ||
         CASE WHEN f.field = 'chipset_id' THEN (SELECT name FROM chipsets WHERE id = f.value::int) ELSE f.value END END, ' | ') AS facts,
       string_agg(DISTINCT CASE WHEN f.value IS NULL AND f.required THEN f.field END, ' | ') AS missing,
       bool_and(f.verified) AS done
  FROM fact_status f JOIN phones p ON p.id = f.phone_id JOIN brands b ON b.id = p.brand_id JOIN markets m ON m.code = f.market
  JOIN (SELECT phone_id, field, count(DISTINCT coalesce(value, '')) AS n FROM fact_status GROUP BY phone_id, field) x
    ON x.phone_id = f.phone_id AND x.field = f.field
 WHERE m.enabled AND f.scoring AND p.quarantine_reason IS NULL AND NOT p.is_reference
   AND EXISTS (SELECT 1 FROM variants v JOIN market_listings l ON l.variant_id = v.id WHERE v.phone_id = p.id)
 GROUP BY p.id, b.name, p.name
 ORDER BY (SELECT max(s.value) FROM scores s WHERE s.phone_id = p.id) DESC NULLS LAST, p.id"""
VERDICTS = """SELECT p.id AS phone_id, m.code AS market, b.name || ' ' || p.name AS phone, d.verdict, d.skip_if, d.give_up, d.status
  FROM phones p JOIN brands b ON b.id = p.brand_id CROSS JOIN markets m LEFT JOIN verdicts d ON d.phone_id = p.id AND d.market = m.code
 WHERE m.enabled AND p.quarantine_reason IS NULL AND NOT p.is_reference
   AND EXISTS (SELECT 1 FROM variants v JOIN market_listings l ON l.variant_id = v.id WHERE v.phone_id = p.id AND l.market = m.code)
 ORDER BY (SELECT max(s.value) FROM scores s WHERE s.phone_id = p.id) DESC NULLS LAST, p.id, m.code"""

SOURCE = "INSERT INTO sources (kind, url, retrieved_at) VALUES ('maker', %s, now()) ON CONFLICT (kind, url) DO NOTHING"
CHECK_LINK = "INSERT INTO listing_checks (listing_id, status, checked_at, checked_by) VALUES (%s, %s, now(), %s)"
PRICE = """INSERT INTO reference_prices (variant_id, market, amount, currency, source_id, checked_at, checked_by)
SELECT l.variant_id, l.market, %s::numeric, m.currency, (SELECT id FROM sources WHERE kind = 'maker' AND url = %s), now(), %s
  FROM market_listings l JOIN markets m ON m.code = l.market WHERE l.id = %s"""
# Records a check for every scoring fact of one phone, empty optional ones included. Values that differ
# by country are recorded per country. An empty required fact stays unchecked, so the phone cannot be indexed.
CHECK_FACTS = """INSERT INTO fact_sources (phone_id, market, field, value, source_id, checked_at, checked_by)
SELECT DISTINCT f.phone_id, CASE WHEN o.field IS NOT NULL THEN f.market END, f.field, f.value,
       (SELECT id FROM sources WHERE kind = 'maker' AND url = %s), now(), %s
  FROM fact_status f JOIN markets m ON m.code = f.market AND m.enabled
  LEFT JOIN (SELECT DISTINCT s.phone_id, j.key AS field FROM specs_market s CROSS JOIN LATERAL jsonb_each_text(to_jsonb(s.*)) j(key, value)
              WHERE j.value IS NOT NULL AND j.key NOT IN ('phone_id', 'market')) o ON o.phone_id = f.phone_id AND o.field = f.field
 WHERE f.phone_id = %s AND f.scoring AND NOT f.verified AND (f.value IS NOT NULL OR NOT f.required)"""
VERDICT = """INSERT INTO verdicts (phone_id, market, verdict, skip_if, give_up, status, published_at, updated_at)
VALUES (%s, %s, %s, %s, %s, %s, CASE WHEN %s = 'published' THEN now() END, now())
ON CONFLICT (phone_id, market) DO UPDATE SET verdict = EXCLUDED.verdict, skip_if = EXCLUDED.skip_if, give_up = EXCLUDED.give_up,
  status = EXCLUDED.status, published_at = coalesce(verdicts.published_at, EXCLUDED.published_at), updated_at = now()"""
SUMMARY = """SELECT r.market, count(*) FILTER (WHERE r.publishable) AS phones, count(*) FILTER (WHERE r.has_fresh_listing) AS checked_link,
       count(*) FILTER (WHERE r.has_price) AS price, count(*) FILTER (WHERE r.specs_verified) AS facts_checked,
       count(*) FILTER (WHERE r.has_verdict) AS verdict, (SELECT count(*) FROM indexable_phones i WHERE i.market = r.market) AS can_be_indexed
  FROM phone_readiness r GROUP BY r.market ORDER BY r.market"""

FILL = {
    "links": ["link_ok (yes/no)", "price", "price_page (maker's own page)"],
    "facts": ["facts_match (yes)", "maker_page"],
    "verdicts": ["publish (yes)"],
}


def ask_link() -> str:
    print("Paste the Neon link and press Enter. Nothing shows while you paste.")
    link = getpass.getpass("Neon link: ").strip().strip("'\"")
    if link.startswith("psql "):
        link = link[5:].strip().strip("'\"")
    if not re.match(r"postgres(ql)?://", link):
        raise SystemExit("That is not a Neon link. It starts with postgresql://")
    return link


def connect(link: str):
    import psycopg

    try:
        conn = psycopg.connect(link, connect_timeout=30)
    except psycopg.OperationalError:
        raise SystemExit("Could not connect. Check the link and your internet, then try again.") from None
    if conn.execute(NEEDED).fetchone()[0] != 4:
        raise SystemExit("This is not the new Specmob database. Nothing was changed.")
    print(f"Connected to {conn.info.host.split('.')[0]}")
    return conn


def show(cur) -> None:
    names = [c.name for c in cur.description]
    rows = [[str(v) for v in r] for r in cur.fetchall()]
    wide = [max(len(x) for x in col) for col in zip(names, *rows)]
    for r in [names, *rows]:
        print("  " + "  ".join(v.ljust(w) for v, w in zip(r, wide)))


def apply(link: str) -> None:
    with connect(link) as conn:
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    todo = [f for f in MIGRATIONS if f.stem not in done]
    if not todo:
        print("Everything is already saved. Nothing to do.")
    for file in todo:
        body, _, report = file.read_text("utf-8").partition("\nCOMMIT;")
        with connect(link) as conn:
            conn.execute(body.replace("\nBEGIN;", "", 1))
            rows = conn.execute(report).fetchall()
            if rows[-1][1] != 0:
                raise SystemExit(f"{rows[-1][1]} values have no source. {file.name} was not saved.")
            conn.execute(RECORD, (file.stem, hashlib.sha256(file.read_bytes()).hexdigest()))
        print(f"{file.name}: saved")
        for name, n in rows:
            print(f"  {name}: {n}")
    print("Done.")


def scores(link: str) -> None:
    connect(link).close()
    os.environ.update(DATABASE_URL=link, PREVIEW="")
    from app import data, score
    from app.catalog import Catalog, compute_scores  # noqa: F401

    raw = data.load()
    chips = {c["id"]: c["tier"] for c in raw["chipsets"]}
    special = {(s["phone_id"], s["market"]): s for s in raw["specs_market"]}
    general = {s["phone_id"]: s for s in raw["specs"]}
    facts = {}
    for p in raw["phones"]:
        for m in ("us", "uk", "de"):
            s = {**(general.get(p["id"]) or {}), **{k: v for k, v in (special.get((p["id"], m)) or {}).items() if v is not None}}
            s["chip_tier"] = chips.get(s.get("chipset_id"))
            facts[p["id"], m] = s
    result = compute_scores(raw["phones"], facts, {e["phone_id"]: e for e in raw["eu_label"]})
    if len(result) < 1000:
        raise SystemExit("Fewer scores than expected. Run 'apply' first. Nothing was changed.")
    print("\n" + score.DOCUMENT + "\n\nUS results, highest 15 and some you know:")
    name = {p["id"]: f"{p['brand']} {p['name']}" for p in raw["phones"]}
    us = sorted(((r["value"], name[i]) for (i, m), r in result.items() if m == "us"), reverse=True)
    known = ("iPhone 18 Pro Max", "iPhone 17", "iPhone 13 Pro", "Galaxy S26 Ultra", "Galaxy S25", "Pixel 11", "Galaxy A57", "Moto G57")
    for v, n in us[:15] + [x for x in us[15:] if x[1].endswith(known)]:
        print(f"  {v / 10:.1f}  {n}")
    if input("\nType approve to accept this formula and store the scores: ").strip().lower() != "approve":
        raise SystemExit("Not approved. Nothing was changed.")
    with connect(link) as conn, conn.cursor() as cur:
        cur.execute(FORMULA, (score.VERSION, score.DOCUMENT))
        cur.execute(OLD_SCORES, (score.VERSION,))
        cur.executemany(SCORE, [(i, m, score.VERSION, r["value"], json.dumps(r["inputs"])) for (i, m), r in result.items()])
    print(f"Done. {len(result)} scores stored.")


def export(link: str) -> None:
    SHEETS.mkdir(exist_ok=True)
    busy = [f for f in FILL if (SHEETS / f"{f}.csv").exists() and filled(f)]
    if busy:
        raise SystemExit(f"{', '.join(busy)}.csv has entries that may not be saved yet. Run import, then delete the file and export again.")
    with connect(link) as conn:
        for name, sql in (("links", LINKS), ("facts", FACTS), ("verdicts", VERDICTS)):
            cur = conn.execute(sql)
            cols = [c.name for c in cur.description]
            rows = cur.fetchall()
            # Semicolons and the marker at the start make Excel open it correctly in French and German too.
            with open(SHEETS / f"{name}.csv", "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(cols + FILL[name])
                w.writerows([["" if v is None else v for v in r] + [""] * len(FILL[name]) for r in rows])
            print(f"  sheets/{name}.csv: {len(rows)} rows")
        show(conn.execute(SUMMARY))


def read(name: str) -> list[dict[str, str]]:
    path = SHEETS / f"{name}.csv"
    if not path.exists():
        return []
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")  # how Excel saves a plain CSV on Windows
    lines = text.splitlines(keepends=True)
    delimiter = max(";,\t", key=lines[0].count) if lines else ";"
    return [{(k or "").split(" (")[0]: (v or "").strip() for k, v in r.items() if isinstance(v, str)} for r in csv.DictReader(lines, delimiter=delimiter)]


def filled(name: str) -> list[dict[str, str]]:
    keys = [k.split(" (")[0] for k in FILL[name]]
    return [r for r in read(name) if any(r.get(k) for k in keys)]


YES, NO = {"yes", "y", "oui", "ja", "1"}, {"no", "n", "non", "nein", "0"}


def amount(text: str) -> str:
    """Reads 1099, 1,099.00 and 1.099,00 the same way."""
    t = re.sub(r"[^\d.,]", "", text)
    if re.search(r"[.,]\d{1,2}$", t):
        whole, cents = re.split(r"[.,](?=\d{1,2}$)", t)
        t = re.sub(r"[.,]", "", whole) + "." + cents
    else:
        t = re.sub(r"[.,]", "", t)
    if not t or not 30 <= float(t) <= 5000:
        raise ValueError(f"price '{text}' looks wrong")
    return t


def url(text: str) -> str:
    if not re.fullmatch(r"https?://[^\s/]+\.[^\s]+", text) or re.search(r"amazon\.|gsmarena\.", text):
        raise ValueError("the page must be the maker's own website")
    return text


def plan(by: str) -> tuple[list[tuple[str, tuple]], list[str]]:
    """Turns the filled sheets into statements. Any mistake is listed and stops the whole import."""
    todo, bad = [], []
    for name in FILL:
        for r in filled(name):
            try:
                if name == "links":
                    if r["link_ok"]:
                        answer = r["link_ok"].lower()
                        if answer not in YES | NO:
                            raise ValueError("link_ok must be yes or no")
                        todo.append((CHECK_LINK, (int(r["listing_id"]), "listed" if answer in YES else "not_listed", by)))
                    if r["price"]:
                        page = url(r["price_page"])
                        todo += [(SOURCE, (page,)), (PRICE, (amount(r["price"]), page, by, int(r["listing_id"])))]
                elif name == "facts":
                    if r["facts_match"].lower() not in YES:
                        raise ValueError("write yes in facts_match, or leave both columns empty")
                    page = url(r["maker_page"])
                    todo += [(SOURCE, (page,)), (CHECK_FACTS, (page, by, int(r["phone_id"])))]
                else:
                    if r["publish"].lower() not in YES:
                        raise ValueError("write yes in publish, or leave it empty")
                    if not (r["verdict"] and r["skip_if"] and r["give_up"]):
                        raise ValueError("verdict, skip_if and give_up are all needed")
                    todo.append((VERDICT, (int(r["phone_id"]), r["market"], r["verdict"], r["skip_if"], r["give_up"], "published", "published")))
            except (ValueError, KeyError) as e:
                bad.append(f"{name}.csv, {r.get('phone', '?')} {r.get('market', '')}: {e}")
    return todo, bad


def save(link: str) -> None:
    by = input("Your name (saved with each check): ").strip()
    if not by:
        raise SystemExit("A name is needed.")
    todo, bad = plan(by)
    if bad:
        raise SystemExit("Fix these first. Nothing was changed.\n  " + "\n  ".join(bad[:40]))
    if not todo:
        raise SystemExit("The sheets are empty. Nothing to save.")
    with connect(link) as conn:
        for sql, args in todo:
            conn.execute(sql, args)
        show(conn.execute(SUMMARY))
    done = SHEETS / "saved"
    done.mkdir(exist_ok=True)
    for name in FILL:
        path = SHEETS / f"{name}.csv"
        if path.exists() and filled(name):
            n = len(list(done.glob(f"{name}-*.csv"))) + 1
            path.replace(done / f"{name}-{n}.csv")
    print("Saved. The filled sheets moved to sheets/saved. Run export for new ones.")


COMMANDS = {"apply": apply, "scores": scores, "export": export, "import": save}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        raise SystemExit(__doc__)
    COMMANDS[sys.argv[1]](ask_link())
