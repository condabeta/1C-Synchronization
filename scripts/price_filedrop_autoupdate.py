#!/usr/bin/env python3
"""
price_filedrop_autoupdate.py — generic, config-driven direct-to-site price update for
the "supplier sends a file" vendors (LED Crystal, Salux, ViaSvet, ...). STDLIB ONLY
(no pip): parses xlsx with zipfile+xml, applies via the `mysql` CLI.

Each supplier drops its latest price .xlsx into its own inbox folder under
/root/price_automation/<supplier>_inbox/. This reads the NEWEST .xlsx there, finds the
article + price columns by header name, applies that supplier's markup, matches the live
site by oc_product.sku, and updates oc_product.price for changed items.

  python3 price_filedrop_autoupdate.py <supplier> --dry-run
  python3 price_filedrop_autoupdate.py <supplier>

supplier is one of the keys in SUPPLIERS below.

SAFETY: changes >2x with a non-zero current price are NOT applied — they go to the
review CSV. Products at price 0 get the new price. Idempotent; made for a daily cron.

!! VALIDATE ON FIRST REAL FILE !! The article/price header candidates and (for LED
Crystal) the ленты detection are best-guesses until a real file is seen. Run --dry-run
against the first delivered file and confirm `items=` is a sane count before enabling
the cron. Adjust ARTICLE_HEADERS / PRICE_HEADERS / lenta_* in the config to match.

DB credentials come from the site's OpenCart config.php (via php); nothing secret here.
"""
import sys, os, re, zipfile, glob, tempfile, subprocess, datetime
import xml.etree.ElementTree as ET

# ---------------------------------------------------------------------------
# Per-supplier config. markup: {"default": x} flat, or {"default": x, "lenta": y}
# to charge ленты a different multiplier (needs a name column + lenta_match).
# Markups come from docs/pricing_rules.md «Действующие правила» (authoritative).
# ---------------------------------------------------------------------------
# "manufacturers": the exact oc_manufacturer.name(s) for this supplier's brand. The job
# ONLY updates products of these manufacturers — site skus are NOT unique across brands,
# so matching on sku alone would mis-price other brands. Confirm against the site list.
SUPPLIERS = {
    "ledcrystal": {
        "manufacturers":   ("Led-Crystal",),
        "article_headers": ("Артикул", "Код", "Артикул товара", "Код товара"),
        "price_headers":   ("Цена", "Цена, руб.", "Цена розничная", "РРЦ", "Розница"),
        "name_headers":    ("Наименование", "Название", "Номенклатура", "Товар"),
        "markup":          {"default": 1.5, "lenta": 2.0},  # ленты ×2.0, rest ×1.5
        "lenta_match":     "лент",   # substring (lowercased) in the name column => ленты
    },
    "salux": {
        "manufacturers":   ("Salux",),
        "article_headers": ("Артикул", "Код", "Артикул товара"),
        "price_headers":   ("Дистрибьютор", "Цена дистрибьютор", "Цена, руб.", "Цена"),
        "name_headers":    ("Наименование", "Название", "Номенклатура"),
        "markup":          {"default": 1.6},
    },
    "viasvet": {
        # Two variants exist on the site (Виа Свет / ВиаСвет); confirm with Анна which is live.
        "manufacturers":   ("Виа Свет", "ВиаСвет"),
        "article_headers": ("Артикул", "Код", "Артикул товара"),
        "price_headers":   ("РРЦ", "Розница", "Цена, руб.", "Цена"),
        "name_headers":    ("Наименование", "Название", "Номенклатура"),
        "markup":          {"default": 1.0},
    },
    "jazzway": {
        # Jazzway's «Остатки для клиента» xlsx. Its articles carry a leading dot
        # (.5032989) that the site sku drops, so strip_dot is required.
        "manufacturers":   ("Jazzway", "ФАZA"),
        "article_headers": ("Артикул",),
        "price_headers":   ("Цена клиента",),
        "name_headers":    ("Номенклатура",),
        "markup":          {"default": 1.5},
        "strip_dot":       True,
    },
}

SITE_DIR  = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
HERE      = os.path.dirname(os.path.abspath(__file__))
MYSQL     = os.environ.get("MYSQL_BIN", "mysql")
MAX_RATIO = 2.0
# Some vendors list an article twice with a "(1)"/"(2)" section marker; site sku is the
# base article, so strip a trailing "(digits)".
_SUFFIX = re.compile(r"\(\d+\)$")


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


def newest_xlsx(inbox):
    files = [f for f in glob.glob(os.path.join(inbox, "*.xlsx")) if not os.path.basename(f).startswith("~$")]
    if not files:
        sys.stderr.write("no .xlsx in inbox %s\n" % inbox); sys.exit(1)
    return max(files, key=os.path.getmtime)


def read_items(cfg, inbox):
    """Return {article: marked_up_rounded_price}. Applies the supplier markup, and the
    ленты multiplier when the config defines one and a name column is present."""
    path = newest_xlsx(inbox)
    rows = read_xlsx_rows(path)
    hidx = acol = pcol = ncol = None
    for i, r in enumerate(rows):
        vals = {clean(v): j for j, v in enumerate(r) if clean(v)}
        acol_c = next((vals[h] for h in cfg["article_headers"] if h in vals), None)
        if acol_c is not None:
            hidx, acol = i, acol_c
            pcol = next((vals[h] for h in cfg["price_headers"] if h in vals), None)
            ncol = next((vals[h] for h in cfg.get("name_headers", ()) if h in vals), None)
            break
    if hidx is None or pcol is None:
        sys.stderr.write("could not find article/price header in %s\n" % os.path.basename(path)); sys.exit(1)
    mk = cfg["markup"]; lenta_mk = mk.get("lenta"); lenta_sub = cfg.get("lenta_match", "")
    items, lenta_n = {}, 0
    strip_dot = cfg.get("strip_dot", False)
    for r in rows[hidx + 1:]:
        art = _SUFFIX.sub("", clean(r[acol])) if acol < len(r) else ""
        if strip_dot:
            art = art.lstrip(".")
        p = num(r[pcol]) if pcol < len(r) else None
        if not (art and p): continue
        factor = mk["default"]
        if lenta_mk and ncol is not None and ncol < len(r):
            nm = clean(r[ncol]).lower()
            if lenta_sub and lenta_sub in nm:
                factor = lenta_mk; lenta_n += 1
        items[art] = round(p * factor)
    sys.stderr.write("parsed %s: %d items (ленты matched: %d)\n" % (os.path.basename(path), len(items), lenta_n))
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
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    dry = "--dry-run" in sys.argv
    if not args or args[0] not in SUPPLIERS:
        sys.stderr.write("usage: price_filedrop_autoupdate.py <%s> [--dry-run]\n" % "|".join(SUPPLIERS)); sys.exit(2)
    supplier = args[0]; cfg = SUPPLIERS[supplier]
    inbox  = os.environ.get("INBOX", os.path.join(HERE, supplier + "_inbox"))
    log    = os.path.join(HERE, "price_%s.log" % supplier)
    review = os.path.join(HERE, "price_%s_review.csv" % supplier)

    items = read_items(cfg, inbox)
    if not items: sys.stderr.write("no %s items parsed\n" % supplier); sys.exit(1)
    host, user, pw, dbn = db_creds()
    ids = mfr_ids(host, user, pw, dbn, cfg["manufacturers"])
    in_mid = ",".join(ids)
    in_sql = ",".join("'" + s.replace("'", "''") + "'" for s in items.keys())
    # Scope to this supplier's brand(s) only; match on sku within that brand.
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
    bak = "oc_product_price_bak_" + supplier
    if not dry and apply_rows:
        pids = ",".join(pid for pid, _ in apply_rows)
        sql = ["DROP TABLE IF EXISTS %s;" % bak,
               "CREATE TABLE %s AS SELECT product_id,price FROM oc_product WHERE product_id IN (%s);" % (bak, pids)]
        sql += ["UPDATE oc_product SET price=%d WHERE product_id=%s;" % (new, pid) for pid, new in apply_rows]
        run_sql(host, user, pw, dbn, "\n".join(sql))
    if held:
        open(review, "w", encoding="utf-8").write("sku;current;new\n" + "".join("%s;%s;%s\n" % h for h in held))
    msg = "[%s] %s%s items=%d applied=%d held=%d\n" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "DRY-RUN " if dry else "",
        supplier, len(items), len(apply_rows), len(held))
    open(log, "a", encoding="utf-8").write(msg); sys.stdout.write(msg)
    if held: sys.stdout.write("  held big jumps -> %s (%d)\n" % (review, len(held)))


if __name__ == "__main__":
    main()
