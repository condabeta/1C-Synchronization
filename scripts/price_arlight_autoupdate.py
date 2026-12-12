#!/usr/bin/env python3
"""
price_arlight_autoupdate.py — server-side, direct-to-site Arlight price update.
STDLIB ONLY (no pip): parses xlsx with zipfile+xml, applies via the `mysql` CLI.

Arlight's price arrives by email. Drop the latest price .xlsx into the inbox folder
(/root/price_automation/arlight_inbox/) — this reads the NEWEST .xlsx there, takes
Артикул + «Цена (руб.)» (no markup — Arlight site price = list price directly),
matches the live site by oc_product.sku, and updates oc_product.price.

SAFETY: changes >2x with a non-zero current price are NOT applied — they go to the
review CSV. Idempotent; made for a daily cron.

  python3 price_arlight_autoupdate.py --dry-run
  python3 price_arlight_autoupdate.py

DB credentials come from the site's OpenCart config.php (via php); nothing secret here.
"""
import sys, os, re, zipfile, glob, tempfile, subprocess, datetime
import xml.etree.ElementTree as ET

# Arlight lists some articles twice with a "(1)"/"(2)" section marker; the site sku is
# the base article, so strip a trailing "(digits)".
_SUFFIX = re.compile(r"\(\d+\)$")

SITE_DIR  = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
HERE      = os.path.dirname(os.path.abspath(__file__))
INBOX     = os.environ.get("ARLIGHT_INBOX", os.path.join(HERE, "arlight_inbox"))
LOG       = os.environ.get("ARLIGHT_LOG", os.path.join(HERE, "price_arlight.log"))
REVIEW    = os.environ.get("ARLIGHT_REVIEW", os.path.join(HERE, "price_arlight_review.csv"))
MYSQL     = os.environ.get("MYSQL_BIN", "mysql")
MAX_RATIO = 2.0
# Only ever touch Arlight-brand products — site skus are NOT unique across brands, so
# matching on sku alone would mis-price other manufacturers that share a code.
MANUFACTURERS = ("Arlight",)
ARTICLE_HEADERS = ("Артикул",)
PRICE_HEADERS   = ("Цена (руб.)", "Цена, руб.", "Цена, руб", "Цена руб.", "Цена")
DRY = "--dry-run" in sys.argv


def ln(t): return t.rsplit("}", 1)[-1]
def clean(v):
    if v is None: return ""
    if isinstance(v, float) and v == int(v): v = int(v)
    return str(v).strip()
def num(v):
    try: return float(str(v).replace(",", ".").replace(" ", ""))
    except Exception: return None
def col_idx(ref):
    s = "".join(c for c in ref if c.isalpha()); n = 0
    for c in s: n = n * 26 + (ord(c.upper()) - 64)
    return n - 1


def read_xlsx_rows(path):
    z = zipfile.ZipFile(path)
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
            shared.append("".join(t.text or "" for t in si.iter() if ln(t.tag) == "t"))
    sheets = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/") and n.endswith(".xml"))
    root = ET.fromstring(z.read(sheets[0]))
    rows = []
    for row in root.iter():
        if ln(row.tag) != "row": continue
        cells, maxc = {}, -1
        for c in row:
            if ln(c.tag) != "c": continue
            ci = col_idx(c.get("r") or "A1")
            v = None
            for ch in c:
                if ln(ch.tag) == "v": v = ch.text
                elif ln(ch.tag) == "is": v = "".join(x.text or "" for x in ch.iter() if ln(x.tag) == "t")
            if c.get("t") == "s" and v is not None:
                try: v = shared[int(v)]
                except Exception: pass
            cells[ci] = v; maxc = max(maxc, ci)
        rows.append([cells.get(i) for i in range(maxc + 1)])
    return rows


def newest_xlsx():
    files = [f for f in glob.glob(os.path.join(INBOX, "*.xlsx")) if not os.path.basename(f).startswith("~$")]
    if not files:
        sys.stderr.write("no .xlsx in inbox %s\n" % INBOX); sys.exit(1)
    return max(files, key=os.path.getmtime)


def read_items():
    rows = read_xlsx_rows(newest_xlsx())
    hidx = acol = pcol = None
    for i, r in enumerate(rows):
        vals = {clean(v): j for j, v in enumerate(r) if clean(v)}
        if any(h in vals for h in ARTICLE_HEADERS):
            hidx = i
            acol = next(vals[h] for h in ARTICLE_HEADERS if h in vals)
            for ph in PRICE_HEADERS:
                if ph in vals: pcol = vals[ph]; break
            break
    if hidx is None or pcol is None:
        sys.stderr.write("could not find Артикул/Цена header in the inbox file\n"); sys.exit(1)
    items = {}
    for r in rows[hidx + 1:]:
        art = _SUFFIX.sub("", clean(r[acol])) if acol < len(r) else ""
        p = num(r[pcol]) if pcol < len(r) else None
        if art and p: items[art] = round(p)
    return items


def db_creds():
    php = ("error_reporting(0); include '%s/config.php'; "
           "echo DB_HOSTNAME.\"\\t\".DB_USERNAME.\"\\t\".DB_PASSWORD.\"\\t\".DB_DATABASE;" % SITE_DIR)
    r = subprocess.run(["php", "-r", php], capture_output=True, text=True)
    parts = (r.stdout or "").split("\t")
    if len(parts) < 4 or not parts[3]:
        sys.stderr.write("could not read DB creds: %s\n" % r.stderr); sys.exit(1)
    return parts[0], parts[1], parts[2], parts[3]


def run_sql(host, user, pw, dbn, sql_text):
    with tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False, encoding="utf-8") as cf:
        cf.write("[client]\nhost=%s\nuser=%s\npassword=\"%s\"\n" % (host, user, pw)); cnf = cf.name
    os.chmod(cnf, 0o600)
    try:
        p = subprocess.run([MYSQL, "--defaults-extra-file=" + cnf, dbn], input=sql_text, text=True, capture_output=True)
        if p.returncode != 0: sys.stderr.write(p.stderr); sys.exit(1)
        return p.stdout
    finally:
        os.remove(cnf)


def mfr_ids(host, user, pw, dbn, names):
    inl = ",".join("'" + n.replace("'", "''") + "'" for n in names)
    out = run_sql(host, user, pw, dbn, "SELECT manufacturer_id, name FROM oc_manufacturer WHERE name IN (%s);" % inl)
    ids, found = [], set()
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0] != "manufacturer_id": ids.append(parts[0]); found.add(parts[1])
    missing = [n for n in names if n not in found]
    if missing: sys.stderr.write("WARNING: manufacturers not found on site: %s\n" % missing)
    if not ids: sys.stderr.write("no manufacturer ids resolved for %s\n" % (names,)); sys.exit(1)
    return ids


def main():
    items = read_items()
    if not items: sys.stderr.write("no Arlight items parsed\n"); sys.exit(1)
    host, user, pw, dbn = db_creds()
    ids = mfr_ids(host, user, pw, dbn, MANUFACTURERS)
    in_mid = ",".join(ids)
    in_sql = ",".join("'" + s.replace("'", "''") + "'" for s in items.keys())
    # Scope to Arlight-brand products only; match on sku within that brand.
    out = run_sql(host, user, pw, dbn, "SELECT product_id, sku, price FROM oc_product "
                  "WHERE manufacturer_id IN (%s) AND sku IN (%s);" % (in_mid, in_sql))
    apply_rows, held = [], []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3 or parts[0] == "product_id": continue
        pid, sku, price = parts
        if sku not in items: continue
        new = items[sku]; cur_r = round(float(price))
        if cur_r == new: continue
        if cur_r == 0 or max(cur_r, new) / max(1, min(cur_r, new)) <= MAX_RATIO:
            apply_rows.append((pid, new))
        else:
            held.append((sku, cur_r, new))
    if not DRY and apply_rows:
        pids = ",".join(pid for pid, _ in apply_rows)
        sql = ["DROP TABLE IF EXISTS oc_product_price_bak_arlight;",
               "CREATE TABLE oc_product_price_bak_arlight AS SELECT product_id,price FROM oc_product WHERE product_id IN (%s);" % pids]
        sql += ["UPDATE oc_product SET price=%d WHERE product_id=%s;" % (new, pid) for pid, new in apply_rows]
        run_sql(host, user, pw, dbn, "\n".join(sql))
    if held:
        open(REVIEW, "w", encoding="utf-8").write("sku;current;new\n" + "".join("%s;%s;%s\n" % h for h in held))
    msg = "[%s] %sitems=%d applied=%d held=%d\n" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "DRY-RUN " if DRY else "",
        len(items), len(apply_rows), len(held))
    open(LOG, "a", encoding="utf-8").write(msg); sys.stdout.write(msg)
    if held: sys.stdout.write("  held big jumps -> %s (%d)\n" % (REVIEW, len(held)))


if __name__ == "__main__":
    main()
