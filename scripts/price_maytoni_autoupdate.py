#!/usr/bin/env python3
"""
price_maytoni_autoupdate.py — server-side, direct-to-site Maytoni price update.
STDLIB ONLY (no pip): parses xlsx with zipfile+xml, applies via the `mysql` CLI.

Pulls Maytoni's 7 brand РРЦ files from shared.maytoni.ru, reads Артикул + РРЦ
(no markup; ленты use the per-metre price per Анна 25.09), matches the live site by
oc_product.sku, and updates oc_product.price for changed items.

SAFETY: changes >2x with a non-zero current price are NOT applied — they go to the
review CSV. Products at price 0 get their РРЦ. Idempotent; made for a daily cron.

  python3 price_maytoni_autoupdate.py --dry-run
  python3 price_maytoni_autoupdate.py

DB credentials come from the site's OpenCart config.php; nothing secret is stored here.
"""
import sys, os, re, ssl, zipfile, tempfile, subprocess, urllib.request, urllib.parse, datetime
import xml.etree.ElementTree as ET

# The server (EOL Debian) has stale CA certs and apt can't refresh them, so TLS
# verification fails. These are PUBLIC price files and the >2x safety threshold would
# catch a tampered price, so we fetch with verification relaxed.
_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE

SITE_DIR  = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
BASE      = "https://shared.maytoni.ru/files/PRICE_RRC/"
HERE      = os.path.dirname(os.path.abspath(__file__))
WORK      = os.environ.get("MAYTONI_WORK", os.path.join(HERE, "maytoni_files"))
LOG       = os.environ.get("MAYTONI_LOG", os.path.join(HERE, "price_maytoni.log"))
REVIEW    = os.environ.get("MAYTONI_REVIEW", os.path.join(HERE, "price_maytoni_review.csv"))
MYSQL     = os.environ.get("MYSQL_BIN", "mysql")
MAX_RATIO = 2.0
# Ledstrip is EXCLUDED on purpose: its file gives only the reel price («РРЦ, шт»),
# and the site carries the per-metre price (reel ÷ reel-length, per Анна 25.09). That
# division needs the reel length and is handled separately — auto-updating ленты from
# the reel price would push a ~50x wrong value. Re-add only with correct metre logic.
FILES = ["РРЦ_Freya_2026 NEW.xlsx", "РРЦ_Lighting_control_2026 NEW.xlsx",
         "РРЦ_Maytoni_2026 NEW.xlsx", "РРЦ_Outdoor_2026 NEW.xlsx", "РРЦ_Technical_2026 NEW.xlsx",
         "РРЦ_Voltega_2026 NEW.xlsx"]
PRICE_HEADERS = ("РРЦ, руб.", "РРЦ, шт", "РРЦ", "РРЦ, м")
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


def pull_items():
    os.makedirs(WORK, exist_ok=True)
    items = {}
    for fn in FILES:
        dst = os.path.join(WORK, fn)
        if not ("--no-fetch" in sys.argv and os.path.exists(dst)):
            with urllib.request.urlopen(BASE + urllib.parse.quote(fn), context=_SSL, timeout=180) as resp:
                open(dst, "wb").write(resp.read())
        brand = fn.split("_")[1]
        pref = ("РРЦ, м", "РРЦ, шт", "РРЦ", "РРЦ, руб.") if brand == "Ledstrip" else PRICE_HEADERS
        rows = read_xlsx_rows(dst)
        hidx = acol = pcol = None
        for i, r in enumerate(rows):
            vals = {clean(v): j for j, v in enumerate(r) if clean(v)}
            if "Артикул" in vals:
                hidx, acol = i, vals["Артикул"]
                for ph in pref:
                    if ph in vals: pcol = vals[ph]; break
                break
        if hidx is None or pcol is None: continue
        for r in rows[hidx + 1:]:
            art = clean(r[acol]) if acol < len(r) else ""
            p = num(r[pcol]) if pcol < len(r) else None
            if art and p: items[art] = round(p)
    return items


def db_creds():
    # Read via PHP so it works regardless of how config.php is written.
    php = ("error_reporting(0); include '%s/config.php'; "
           "echo DB_HOSTNAME.\"\\t\".DB_USERNAME.\"\\t\".DB_PASSWORD.\"\\t\".DB_DATABASE;" % SITE_DIR)
    r = subprocess.run(["php", "-r", php], capture_output=True, text=True)
    parts = (r.stdout or "").split("\t")
    if len(parts) < 4 or not parts[3]:
        sys.stderr.write("could not read DB creds from config.php via php: %s\n" % r.stderr)
        sys.exit(1)
    return parts[0], parts[1], parts[2], parts[3]


def run_sql(host, user, pw, dbn, sql_text):
    with tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False, encoding="utf-8") as cf:
        cf.write("[client]\nhost=%s\nuser=%s\npassword=\"%s\"\n" % (host, user, pw)); cnf = cf.name
    os.chmod(cnf, 0o600)
    try:
        p = subprocess.run([MYSQL, "--defaults-extra-file=" + cnf, dbn], input=sql_text,
                           text=True, capture_output=True)
        if p.returncode != 0: sys.stderr.write(p.stderr); sys.exit(1)
        return p.stdout
    finally:
        os.remove(cnf)


def main():
    items = pull_items()
    if not items: sys.stderr.write("no Maytoni items parsed\n"); sys.exit(1)
    host, user, pw, dbn = db_creds()
    # current prices for the feed skus
    sku_list = list(items.keys())
    in_sql = ",".join("'" + s.replace("'", "''") + "'" for s in sku_list)
    out = run_sql(host, user, pw, dbn,
                  "SELECT product_id, sku, price FROM oc_product WHERE sku IN (%s);" % in_sql)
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
        sql = ["DROP TABLE IF EXISTS oc_product_price_bak_maytoni;",
               "CREATE TABLE oc_product_price_bak_maytoni AS SELECT product_id,price FROM oc_product WHERE product_id IN (%s);" % pids]
        sql += ["UPDATE oc_product SET price=%d WHERE product_id=%s;" % (new, pid) for pid, new in apply_rows]
        run_sql(host, user, pw, dbn, "\n".join(sql))
    if held:
        open(REVIEW, "w", encoding="utf-8").write("sku;current;new\n" + "".join("%s;%s;%s\n" % h for h in held))
    msg = "[%s] %sitems=%d applied=%d held=%d\n" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "DRY-RUN " if DRY else "", len(items), len(apply_rows), len(held))
    open(LOG, "a", encoding="utf-8").write(msg)
    sys.stdout.write(msg)
    if held: sys.stdout.write("  held big jumps -> %s (%d)\n" % (REVIEW, len(held)))


if __name__ == "__main__":
    main()
