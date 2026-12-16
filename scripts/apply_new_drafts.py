#!/usr/bin/env python3
"""Create NEW supplier products on svetoyar.pro as HIDDEN drafts (status=0).

Runs ON THE SERVER (stdlib only, applies through the `mysql` CLI, DB creds from
the site's config.php - exactly like the price jobs). Reads a compact feed built
by scripts/publish_new_products.py (--feed-out):

    article <TAB> name <TAB> category_id <TAB> stock_status_id <TAB> price <TAB> quantity

It re-checks the LIVE catalogue itself and skips any article already present under
this manufacturer, so it is idempotent and safe to re-run. Each new product is
created across five tables (oc_product, oc_product_description, oc_product_to_store,
oc_product_to_category, oc_url_alias) and logged in oc_product_new_drafts_log so a
whole batch can be rolled back.

    python3 apply_new_drafts.py --feed arlight_feed.tsv.gz            # DRY RUN
    python3 apply_new_drafts.py --feed arlight_feed.tsv.gz --apply    # writes drafts

Nothing is published: a manager reviews each draft in the OpenCart admin and sets
status=1. Rollback a batch (default tag <manufacturer>_<YYYYMMDD>):

    DELETE t FROM oc_url_alias t JOIN oc_product_new_drafts_log l
      ON t.query=CONCAT('product_id=',l.product_id) WHERE l.batch='...';
    -- then oc_product_to_category / _to_store / _description / oc_product by the log, then the log.
"""
import sys, os, re, gzip, argparse, tempfile, subprocess, datetime

SITE_DIR = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
MYSQL = os.environ.get("MYSQL_BIN", "mysql")

LANGUAGE_ID = 2
STORE_ID = 0
TAX_CLASS_ID = 1
DRAFT_STATUS = 0
_SUFFIX = re.compile(r"\s*[\(\[].*$")


def parse_args():
    p = argparse.ArgumentParser(description="Create new supplier products as site drafts (status=0)")
    p.add_argument("--feed", required=True, help="Feed TSV (.gz ok) from publish_new_products.py --feed-out")
    p.add_argument("--manufacturer", default="Arlight", help="oc_manufacturer.name for the new products")
    p.add_argument("--batch", default="", help="Rollback tag (default: <manufacturer>_<YYYYMMDD>)")
    p.add_argument("--limit", type=int, default=0, help="Cap drafts created (0 = all)")
    p.add_argument("--apply", action="store_true", help="Actually write (default is a dry run)")
    return p.parse_args()


def norm(v):
    return (v or "").strip().lstrip(".").upper().replace(" ", "")


def sql_str(v):
    if v is None:
        return "NULL"
    return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'") + "'"


def db_creds():
    php = ("error_reporting(0); include '%s/config.php'; "
           "echo DB_HOSTNAME.\"\\t\".DB_USERNAME.\"\\t\".DB_PASSWORD.\"\\t\".DB_DATABASE;" % SITE_DIR)
    r = subprocess.run(["php", "-r", php], capture_output=True, text=True)
    parts = (r.stdout or "").split("\t")
    if len(parts) < 4 or not parts[3]:
        sys.stderr.write("could not read DB creds: %s\n" % r.stderr); sys.exit(1)
    return parts[0], parts[1], parts[2], parts[3]


def run_sql(creds, sql_text):
    host, user, pw, dbn = creds
    with tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False, encoding="utf-8") as cf:
        cf.write("[client]\nhost=%s\nuser=%s\npassword=\"%s\"\n" % (host, user, pw)); cnf = cf.name
    os.chmod(cnf, 0o600)
    try:
        p = subprocess.run([MYSQL, "--defaults-extra-file=" + cnf, "-N", "-B", dbn],
                           input=sql_text, text=True, capture_output=True)
        if p.returncode != 0:
            sys.stderr.write(p.stderr); sys.exit(1)
        return p.stdout
    finally:
        os.remove(cnf)


def read_feed(path):
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        header = fh.readline().rstrip("\n").split("\t")
        idx = {name: i for i, name in enumerate(header)}
        need = ("article", "name", "category_id", "stock_status_id", "price", "quantity")
        if any(k not in idx for k in need):
            sys.stderr.write("feed is missing columns; header=%r\n" % header); sys.exit(1)
        has_mid = "manufacturer_id" in idx
        rows = []
        for line in fh:
            line = line.rstrip("\n")
            if not line:
                continue
            f = line.split("\t")
            row = {k: f[idx[k]] for k in need}
            row["manufacturer_id"] = f[idx["manufacturer_id"]] if has_mid else None
            rows.append(row)
    return rows


def main():
    args = parse_args()
    creds = db_creds()
    feed = read_feed(args.feed)

    # Each feed row may name its own manufacturer_id (multi-brand supplier). Fall
    # back to --manufacturer for an old feed that has no such column.
    fallback_mid = ""
    if any(r["manufacturer_id"] is None for r in feed):
        out = run_sql(creds, "SELECT manufacturer_id FROM oc_manufacturer WHERE name=%s LIMIT 1;"
                      % sql_str(args.manufacturer))
        fallback_mid = (out.strip().splitlines() or [""])[0].strip()
        if not fallback_mid.isdigit():
            sys.stderr.write("manufacturer %r not found on the site\n" % args.manufacturer); sys.exit(1)
    for r in feed:
        r["mid"] = (r["manufacturer_id"] or fallback_mid).strip()
    mids = sorted({r["mid"] for r in feed if r["mid"].isdigit()})
    if not mids:
        sys.stderr.write("no valid manufacturer_id in feed/args\n"); sys.exit(1)

    # Existing (manufacturer, sku) pairs so a sku is only a duplicate under the
    # SAME manufacturer (skus are not unique across brands on this site).
    existing = set()
    out = run_sql(creds, "SELECT manufacturer_id, sku FROM oc_product WHERE manufacturer_id IN (%s);"
                  % ",".join(mids))
    for line in out.splitlines():
        p = line.split("\t")
        if len(p) == 2:
            existing.add((p[0], norm(p[1])))

    todo, skip_existing = [], 0
    for r in feed:
        if not r["mid"].isdigit():
            continue
        art = r["article"]
        if (r["mid"], norm(art)) in existing or (r["mid"], norm(_SUFFIX.sub("", art))) in existing:
            skip_existing += 1
            continue
        todo.append(r)
    if args.limit:
        todo = todo[: args.limit]

    batch = args.batch or "%s_%s" % (args.manufacturer.lower(), datetime.date.today().strftime("%Y%m%d"))
    print("feed=%d | manufacturers=%s | already on site=%d | to create=%d | batch=%s"
          % (len(feed), ",".join(mids), skip_existing, len(todo), batch))
    for r in todo[:8]:
        print("  + [mfr %s] %-10s %s" % (r["mid"], r["article"], r["name"][:52]))
    if not todo:
        print("nothing to do."); return 0
    if not args.apply:
        print("\nDRY RUN - re-run with --apply to create these %d drafts." % len(todo)); return 0

    out = ["SET NAMES utf8mb4;",
           "CREATE TABLE IF NOT EXISTS oc_product_new_drafts_log "
           "(product_id INT PRIMARY KEY, batch VARCHAR(64), created DATETIME);"]
    for r in todo:
        name = sql_str(r["name"][:255])
        out.append(
            "INSERT INTO oc_product (model,sku,upc,ean,jan,isbn,mpn,location,quantity,stock_status_id,"
            "manufacturer_id,shipping,price,points,tax_class_id,date_available,weight,weight_class_id,"
            "length,width,height,length_class_id,subtract,minimum,sort_order,status,viewed,date_added,"
            "date_modified,mfilter_tags,sale_price) VALUES (%s,%s,'','','','','','',%s,%s,%s,1,%s,0,%d,"
            "CURDATE(),0,0,0,0,0,0,1,0,1000,%d,0,NOW(),NOW(),'',0);" % (
                name, sql_str(r["article"]), r["quantity"], r["stock_status_id"], r["mid"],
                r["price"], TAX_CLASS_ID, DRAFT_STATUS))
        out.append("SET @pid := LAST_INSERT_ID();")
        out.append("INSERT INTO oc_product_description (product_id,language_id,name,description,"
                   "description2,attr,tag,meta_title,meta_description,meta_keyword) "
                   "VALUES (@pid,%d,%s,'','','','',%s,'','');" % (LANGUAGE_ID, name, name))
        out.append("INSERT INTO oc_product_to_store (product_id,store_id) VALUES (@pid,%d);" % STORE_ID)
        out.append("INSERT INTO oc_product_to_category (product_id,category_id,main_category) "
                   "VALUES (@pid,%s,1);" % str(int(r["category_id"])))
        out.append("INSERT INTO oc_url_alias (query,keyword) "
                   "VALUES (CONCAT('product_id=',@pid),CONCAT('goods/',@pid));")
        out.append("INSERT INTO oc_product_new_drafts_log VALUES (@pid,%s,NOW());" % sql_str(batch))
    run_sql(creds, "\n".join(out))
    n = run_sql(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log WHERE batch=%s;" % sql_str(batch))
    print("APPLIED. drafts in batch %s now: %s" % (batch, n.strip()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
