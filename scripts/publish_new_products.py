#!/usr/bin/env python
"""Generate draft (status=0) product cards for products that are NEW to the site.

Phase 3 of the 1C/site integration: selected new supplier products are created on
svetoyar.pro as HIDDEN drafts (status=0). A manager reviews each card in the
OpenCart admin and publishes it (status->1). Nothing is auto-published.

This script WRITES NOTHING to the live site. It reads:

  * our staging base (local MySQL `svetoyar_staging`) - the master catalogue, and
  * a fresh snapshot of the live site, pulled over HTTP as four gzipped TSV files
    (see scripts/README / the export command), placed in --snapshot:
        <token>_prod.dat  product_id, sku, status, manufacturer_id, main_category_id
        <token>_desc.dat  product_id, name
        <token>_manu.dat  manufacturer_id, name
        <token>_cats.dat  category_id, parent_id, name

It classifies each staging product of the chosen supplier as EXISTING (already on
the site, brand-verified) or NEW, learns a staging-category -> site-category map
from the existing ones, and emits an idempotent .sql file that creates the NEW
ones as status=0 drafts (5 tables: oc_product, oc_product_description,
oc_product_to_store, oc_product_to_category, oc_url_alias) plus a log table so the
whole batch can be rolled back.

    python scripts/publish_new_products.py --supplier arlight --token exp_123_456 \
        --snapshot D:\\projects\\1C\\snapshot --out D:\\projects\\1C\\arlight_new_drafts.sql

Matching reuses the brand-verified logic of site_price_report.py: a short numeric
sku is not unique on this site, so a pair is accepted only when the brands agree
(or, for a brand-less site row, the names share a non-generic word).
"""

from __future__ import annotations

import argparse
import gzip
import re
import sys
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from staging.db import db_session, fetch_all
from scripts.site_price_report import norm

# Non-retail catalogue entries that must never be published: demo boards, samples,
# bags and packaging. Matched as whole words so "пакетный выключатель" is kept.
NON_RETAIL = re.compile(
    r"\b(стенд|образец|образцы|пакет|пакеты|демонстрац\w*|витрина|демо[- ]?стенд|"
    r"тестер|демоборд|каталог|брошюра|буклет)\b", re.IGNORECASE | re.UNICODE)

# A staging article may carry a disambiguating suffix like "000860(1)" where the
# site holds the base "000860" - strip it when checking whether the base exists.
_SUFFIX = re.compile(r"\s*[\(\[].*$")

# ---------------------------------------------------------------------------
# Live-site insert constants, verified on svetoyar_pro 16.12.2026.
LANGUAGE_ID = 2            # Русский - the only storefront language
STORE_ID = 0
TAX_CLASS_ID = 1          # house default (115,300 products use 1 vs 8,189 use 0)
STOCK_IN = 7             # В наличие
STOCK_PREORDER = 8      # Под заказ (no stock tracked / zero stock)
DRAFT_STATUS = 0        # hidden until a manager publishes

# How each supplier's products map to a live oc_manufacturer. A product carries a
# brand; the site stores it under a manufacturer. For a single-manufacturer supplier
# the two differ (Arlight sells ANR/Ardecoled all under "Arlight"), so "fixed" pins
# one manufacturer for every product. A multi-brand supplier like Maytoni spans
# several site manufacturers (Technical, Voltega, Freya, ...), so there the product's
# own brand IS the manufacturer name - "fixed" is None and `aliases` only patches
# any brand whose spelling differs from the site's.
SUPPLIER_CONFIG = {
    "arlight": {"fixed": "Arlight"},
    "maytoni": {"fixed": None, "aliases": {}},   # by brand; staging brand == site name
    "jazzway": {"fixed": "Jazzway"},
    "crystal": {"fixed": "Led-Crystal"},
    "salux": {"fixed": "Salux"},
    "viasvet": {"fixed": "Виа Свет"},
    # Dekomo is a 270-brand distributor spanning the whole catalogue, so each
    # product's own brand is the site manufacturer (like Maytoni). Most of those
    # brands are not yet on the site; the client picks which SECTIONS to load
    # (--sections, by the top slug of categories.path), not which brands.
    "dekomo": {"fixed": None, "aliases": {}},
}


def manufacturer_name(supplier: str, brand: str) -> str:
    cfg = SUPPLIER_CONFIG[supplier]
    if cfg.get("fixed"):
        return cfg["fixed"]
    return cfg.get("aliases", {}).get(brand, brand or "")


def section_of(cat_path: str | None) -> str:
    """Top-level section slug of a staging category path, e.g.
    '/svetilniki/lyustry/' -> 'svetilniki'. Empty string when unknown."""
    parts = [p for p in (cat_path or "").strip("/").split("/") if p]
    return parts[0] if parts else ""


def _brand_key(s: str | None) -> str:
    """Normalise a brand for matching: lowercase, drop spaces/hyphens/underscores."""
    return re.sub(r"[\s\-_]+", "", (s or "").lower())


def brand_in(brand: str | None, wanted_keys: set[str]) -> bool:
    """True when a product's brand belongs to one of the wanted manufacturers.
    Matches sub-brands too: 'Maytoni Technical' -> 'Maytoni', 'ST-Luce' -> 'ST Luce'."""
    b = _brand_key(brand)
    if not b:
        return False
    for w in wanted_keys:
        if b == w or b.startswith(w) or (len(b) >= 4 and w.startswith(b)):
            return True
    return False


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Create NEW supplier products as site drafts (status=0)")
    p.add_argument("--supplier", required=True, choices=sorted(SUPPLIER_CONFIG))
    p.add_argument("--snapshot", type=Path, required=True, help="Folder holding the four <token>_*.dat files")
    p.add_argument("--token", required=True, help="Export token, e.g. exp_1734300000_12345")
    p.add_argument("--out", type=Path, help="SQL file to write (direct-apply form)")
    p.add_argument("--feed-out", type=Path, help="Compact feed TSV for the server-side applier")
    p.add_argument("--limit", type=int, default=0, help="Cap the number of drafts emitted (0 = all)")
    p.add_argument("--batch", default="", help="Batch tag for the rollback log (default: <supplier>_<date>)")
    p.add_argument("--sections", default="",
                   help="Comma-separated top-level category slugs to include "
                        "(e.g. svetilniki,lenta,lampy). Empty = all sections.")
    p.add_argument("--brands", default="",
                   help="Comma-separated manufacturer names to include. A product is "
                        "kept when its brand matches one of these (case/space/hyphen-"
                        "insensitive, incl. sub-brands like 'Maytoni Technical'). This "
                        "is the agreed Dekomo rule: only the site's «Производители».")
    return p.parse_args()


def _dec(value) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, TypeError):
        return None
    return d


def _unescape(field: str) -> str:
    # mysql -B escapes TAB/NL/backslash as \t \n \\. Only columns are real tabs.
    return field.replace("\\t", "\t").replace("\\n", "\n").replace("\\\\", "\\")


def read_tsv(path: Path, ncols: int) -> list[list[str]]:
    rows: list[list[str]] = []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) < ncols:
                parts += [""] * (ncols - len(parts))
            rows.append([_unescape(x) for x in parts[:ncols]])
    return rows


def sql_str(value) -> str:
    if value is None:
        return "NULL"
    s = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return "'" + s + "'"


class Site:
    """The live catalogue as needed for matching and category inference."""

    def __init__(self, snapshot: Path, token: str):
        self.brand_to_mid = {name: mid for mid, name in read_tsv(snapshot / f"{token}_manu.dat", 2)}
        self.mid_to_brand = {mid: name for name, mid in self.brand_to_mid.items()}
        self.by_sku: dict[str, list[dict]] = defaultdict(list)
        for pid, sku, status, mid, cat in read_tsv(snapshot / f"{token}_prod.dat", 5):
            key = norm(sku)
            if not key:
                continue
            self.by_sku[key].append({
                "product_id": pid, "status": status, "mid": mid,
                "category_id": int(cat) if cat and cat != "0" else None,
            })
        self.cat_name = {cid: name for cid, parent, name in read_tsv(snapshot / f"{token}_cats.dat", 3)}

    def match(self, article: str, supplier_mid: str) -> dict | None:
        """The site row for this supplier's product, scoped to its manufacturer.

        The product's own sub-brand is irrelevant (Arlight sells ANR, Ardecoled,
        etc. all under the Arlight manufacturer on the site) - what identifies a
        duplicate is the same sku under the SAME manufacturer, which is how the
        price jobs key too. Falls back to the base article when ours carries a
        "(1)" disambiguator the site does not.
        """
        for art in (article, _SUFFIX.sub("", article)):
            for c in self.by_sku.get(norm(art), ()):
                if c["mid"] == supplier_mid:
                    return c
        return None


def load_ours(supplier: str) -> list[dict]:
    with db_session() as conn:
        rows = fetch_all(
            conn,
            """
            SELECT p.internal_sku, p.name, p.brand, p.price_retail, p.stock_qty, p.unit,
                   c.path AS cat_path, c.name AS cat_name
            FROM products p
            JOIN suppliers s ON s.id = p.primary_supplier_id
            LEFT JOIN categories c ON c.id = p.category_id
            WHERE s.code = %s
            """,
            (supplier,),
        )
    for r in rows:
        isku = r["internal_sku"] or ""
        art = isku.split(":", 1)[1] if ":" in isku else isku
        # Jazzway articles carry a leading dot the site does not keep; strip it so
        # the stored sku matches the site (and future price jobs that key on sku).
        r["article"] = art.strip().lstrip(".")
    return rows


def build(args: argparse.Namespace) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)

    site = Site(args.snapshot, args.token)
    ours = load_ours(args.supplier)
    print(f"Supplier {args.supplier}: {len(ours):,} staging products; "
          f"site index {len(site.by_sku):,} skus")

    wanted = {s.strip() for s in args.sections.split(",") if s.strip()}
    if wanted:
        before = len(ours)
        ours = [r for r in ours if section_of(r["cat_path"]) in wanted]
        print(f"  --sections {','.join(sorted(wanted))}: kept {len(ours):,} of "
              f"{before:,} (dropped {before - len(ours):,} out-of-section)")

    brand_keys = {_brand_key(b) for b in args.brands.split(",") if b.strip()}
    if brand_keys:
        before = len(ours)
        ours = [r for r in ours if brand_in(r["brand"], brand_keys)]
        print(f"  --brands ({len(brand_keys)} names): kept {len(ours):,} of "
              f"{before:,} (dropped {before - len(ours):,} off-brand)")

    # Classify + learn the staging-path -> site-category map from existing products.
    # Each product is scoped to its OWN manufacturer (a multi-brand supplier spans
    # several), resolved from its brand.
    new_rows, existing, non_retail, skip_mfr = [], 0, 0, 0
    cat_votes: dict[str, Counter] = defaultdict(Counter)
    used_mids: Counter = Counter()
    for r in ours:
        if not r["article"]:
            continue
        mid = site.brand_to_mid.get(manufacturer_name(args.supplier, r["brand"] or ""))
        if not mid:
            skip_mfr += 1  # brand has no matching site manufacturer
            continue
        r["_mid"] = mid
        m = site.match(r["article"], mid)
        if m is not None:
            existing += 1
            if m["category_id"]:
                cat_votes[r["cat_path"] or ""][m["category_id"]] += 1
        elif NON_RETAIL.search(r["name"] or ""):
            non_retail += 1  # demo stand / sample / bag - never publish
        else:
            new_rows.append(r)
            used_mids[mid] += 1
    cat_map = {path: votes.most_common(1)[0][0] for path, votes in cat_votes.items() if votes}
    print(f"  existing on site: {existing:,} | new: {len(new_rows):,} | "
          f"non-retail skipped: {non_retail:,} | no-manufacturer skipped: {skip_mfr:,}")
    print("  manufacturers in 'new': " + ", ".join(
        "%s=%d" % (site.mid_to_brand.get(mid, mid), n) for mid, n in used_mids.most_common()))
    print(f"  category map learned for {len(cat_map)} staging paths")

    # Decide which new ones are publishable (have a price and a mapped category).
    emit, skip_price, skip_cat = [], 0, 0
    for r in new_rows:
        price = _dec(r["price_retail"])
        if price is None or price <= 0:
            skip_price += 1
            continue
        cid = cat_map.get(r["cat_path"] or "")
        if not cid:
            skip_cat += 1
            continue
        stock = _dec(r["stock_qty"]) or Decimal(0)
        r["_price"], r["_cat"] = price, cid
        r["_qty"], r["_ssid"] = stock, (STOCK_IN if stock > 0 else STOCK_PREORDER)
        emit.append(r)
    emit.sort(key=lambda r: r["article"])
    if args.limit:
        emit = emit[: args.limit]

    print(f"  publishable now: {len(emit):,} | skipped no-price: {skip_price:,} | "
          f"skipped no-category-map: {skip_cat:,}")
    print("  category targets:")
    for cid, n in Counter(r["_cat"] for r in emit).most_common(12):
        print(f"    [{cid}] {site.cat_name.get(str(cid), '?')}: {n}")

    if not args.out and not args.feed_out:
        print("\n(no --out / --feed-out given: dry-run only)")
        return 0
    if args.out:
        write_sql(args, emit)
        print(f"\nSQL written: {args.out}  ({len(emit):,} drafts)")
    if args.feed_out:
        write_feed(args, emit)
        print(f"Feed written: {args.feed_out}  ({len(emit):,} rows) -- upload for apply_new_drafts.py")
    return 0


def write_feed(args: argparse.Namespace, emit: list[dict]) -> None:
    """Compact TSV for the server-side applier: article, name, category_id,
    stock_status_id, price, quantity. One line per draft; tabs/newlines stripped
    from the name so the row stays single-line."""
    lines = ["article\tname\tmanufacturer_id\tcategory_id\tstock_status_id\tprice\tquantity"]
    for r in emit:
        name = " ".join((r["name"] or "").split())[:255]
        lines.append("\t".join([
            r["article"], name, str(r["_mid"]), str(r["_cat"]), str(r["_ssid"]),
            str(r["_price"]), str(r["_qty"]),
        ]))
    args.feed_out.parent.mkdir(parents=True, exist_ok=True)
    args.feed_out.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_sql(args: argparse.Namespace, emit: list[dict]) -> None:
    batch = args.batch or f"{args.supplier}_{__import__('datetime').date.today():%Y%m%d}"
    out = []
    out.append("-- NEW product drafts (status=0) for %s. Generated %s." % (
        args.supplier, __import__('datetime').datetime.now().isoformat(timespec="seconds")))
    out.append("-- Review before applying. Rollback: see the DELETE block at the end.")
    out.append("SET NAMES utf8mb4;")
    out.append("CREATE TABLE IF NOT EXISTS oc_product_new_drafts_log "
               "(product_id INT PRIMARY KEY, batch VARCHAR(64), created DATETIME);")
    for r in emit:
        name = (r["name"] or "")[:255]
        out.append(
            "INSERT INTO oc_product "
            "(model,sku,upc,ean,jan,isbn,mpn,location,quantity,stock_status_id,"
            "manufacturer_id,shipping,price,points,tax_class_id,date_available,"
            "weight,weight_class_id,length,width,height,length_class_id,subtract,"
            "minimum,sort_order,status,viewed,date_added,date_modified,mfilter_tags,sale_price) "
            "VALUES (%s,%s,'','','','','','',%s,%d,%s,1,%s,0,%d,CURDATE(),"
            "0,0,0,0,0,0,1,0,1000,%d,0,NOW(),NOW(),'',0);" % (
                sql_str(name), sql_str(r["article"]), str(r["_qty"]), r["_ssid"],
                str(r["_mid"]), str(r["_price"]), TAX_CLASS_ID, DRAFT_STATUS))
        out.append("SET @pid := LAST_INSERT_ID();")
        out.append("INSERT INTO oc_product_description "
                   "(product_id,language_id,name,description,description2,attr,tag,"
                   "meta_title,meta_description,meta_keyword) "
                   "VALUES (@pid,%d,%s,'','','','',%s,'','');" % (
                       LANGUAGE_ID, sql_str(name), sql_str(name)))
        out.append("INSERT INTO oc_product_to_store (product_id,store_id) VALUES (@pid,%d);" % STORE_ID)
        out.append("INSERT INTO oc_product_to_category (product_id,category_id,main_category) "
                   "VALUES (@pid,%d,1);" % r["_cat"])
        out.append("INSERT INTO oc_url_alias (query,keyword) "
                   "VALUES (CONCAT('product_id=',@pid),CONCAT('goods/',@pid));")
        out.append("INSERT INTO oc_product_new_drafts_log VALUES (@pid,%s,NOW());" % sql_str(batch))
    out.append("")
    out.append("-- ROLLBACK (uncomment to undo THIS batch):")
    out.append("-- DELETE u FROM oc_url_alias u JOIN oc_product_new_drafts_log l "
               "ON u.query=CONCAT('product_id=',l.product_id) WHERE l.batch=%s;" % sql_str(batch))
    for t in ("oc_product_to_category", "oc_product_to_store",
              "oc_product_description", "oc_product"):
        out.append("-- DELETE t FROM %s t JOIN oc_product_new_drafts_log l "
                   "ON t.product_id=l.product_id WHERE l.batch=%s;" % (t, sql_str(batch)))
    out.append("-- DELETE FROM oc_product_new_drafts_log WHERE batch=%s;" % sql_str(batch))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(out), encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(build(parse_args()))
