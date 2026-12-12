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
DL_DEADLINE = int(os.environ.get("DL_DEADLINE", "150"))  # hard per-file download cap (s)
# Ledstrip is EXCLUDED on purpose: its file gives only the reel price («РРЦ, шт»),
# and the site carries the per-metre price (reel ÷ reel-length, per Анна 25.09). That
# division needs the reel length and is handled separately — auto-updating ленты from
# the reel price would push a ~50x wrong value. Re-add only with correct metre logic.
# filename -> the exact oc_manufacturer.name of that file's brand. Each file's prices
# may ONLY touch products of its own manufacturer — site skus are NOT unique across
# brands (e.g. Voltega "7771" also exists for Mantra/Nowodvorski), so matching on sku
# alone silently mis-prices other brands. Match is on (manufacturer_id, sku).
FILES = {
    "РРЦ_Freya_2026 NEW.xlsx":            "Freya",
    "РРЦ_Lighting_control_2026 NEW.xlsx": "Lighting control",
    "РРЦ_Maytoni_2026 NEW.xlsx":          "Maytoni",
    "РРЦ_Outdoor_2026 NEW.xlsx":          "Outdoor",
    "РРЦ_Technical_2026 NEW.xlsx":        "Technical",
    "РРЦ_Voltega_2026 NEW.xlsx":          "Voltega",
}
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
    """Return {(manufacturer_name, sku): rounded_price}. Keyed by brand so each price
    can only ever be matched to a product of that same brand."""
    os.makedirs(WORK, exist_ok=True)
    items = {}
    for fn, mfr in FILES.items():
        dst = os.path.join(WORK, fn)
        if not ("--no-fetch" in sys.argv and os.path.exists(dst)):
            # Download to a temp file in chunks with a hard wall-clock DEADLINE, validate
            # it's a real zip, then atomically replace the cache. A slow "trickle" that
            # never idle-times-out can otherwise hang the whole run forever, so the
            # deadline guarantees the job always finishes; a failed brand is skipped and
            # the others still update. A good cached copy is never clobbered by a bad fetch.
            tmp = dst + ".part"
            try:
                start = datetime.datetime.now()
                with urllib.request.urlopen(BASE + urllib.parse.quote(fn), context=_SSL, timeout=60) as resp, open(tmp, "wb") as out_f:
                    while True:
                        if (datetime.datetime.now() - start).total_seconds() > DL_DEADLINE:
                            raise TimeoutError("download exceeded %ds" % DL_DEADLINE)
                        chunk = resp.read(65536)
                        if not chunk: break
                        out_f.write(chunk)
                zipfile.ZipFile(tmp).close()
                os.replace(tmp, dst)
            except Exception as e:
                sys.stderr.write("fetch failed for %s: %s\n" % (fn, e))
                try: os.remove(tmp)
                except Exception: pass
                if not (os.path.exists(dst) and os.path.getsize(dst) > 0): continue
        try:
            rows = read_xlsx_rows(dst)
        except Exception as e:
            sys.stderr.write("read failed for %s: %s\n" % (fn, e)); continue
        hidx = acol = pcol = None
        for i, r in enumerate(rows):
            vals = {clean(v): j for j, v in enumerate(r) if clean(v)}
            if "Артикул" in vals:
                hidx, acol = i, vals["Артикул"]
                for ph in PRICE_HEADERS:
                    if ph in vals: pcol = vals[ph]; break
                break
        if hidx is None or pcol is None:
            sys.stderr.write("no Артикул/РРЦ header in %s\n" % fn); continue
        for r in rows[hidx + 1:]:
            art = clean(r[acol]) if acol < len(r) else ""
            p = num(r[pcol]) if pcol < len(r) else None
            if art and p: items[(mfr, art)] = round(p)
    return items


def mfr_name_to_id(host, user, pw, dbn, names):
    """Resolve exact manufacturer names to ids; warn on any not found."""
    inl = ",".join("'" + n.replace("'", "''") + "'" for n in names)
    out = run_sql(host, user, pw, dbn, "SELECT manufacturer_id, name FROM oc_manufacturer WHERE name IN (%s);" % inl)
    m = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) == 2 and parts[0] != "manufacturer_id": m[parts[1]] = parts[0]
    missing = [n for n in names if n not in m]
    if missing: sys.stderr.write("WARNING: manufacturers not found on site: %s\n" % missing)
    if not m: sys.stderr.write("no manufacturer ids resolved\n"); sys.exit(1)
    return m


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
    items = pull_items()  # {(mfr_name, sku): price}
    if not items: sys.stderr.write("no Maytoni items parsed\n"); sys.exit(1)
    host, user, pw, dbn = db_creds()
    # Resolve the feed's brands to manufacturer ids, and re-key items by (mid, sku).
    name2id = mfr_name_to_id(host, user, pw, dbn, sorted(set(FILES.values())))
    items_by_mid = {}
    for (mname, sku), price in items.items():
        mid = name2id.get(mname)
        if mid: items_by_mid[(mid, sku)] = price
    if not items_by_mid: sys.stderr.write("no items matched a known manufacturer id\n"); sys.exit(1)
    mids = sorted(set(mid for mid, _ in items_by_mid))
    skus = sorted(set(sku for _, sku in items_by_mid))
    in_mid = ",".join(mids)
    in_sku = ",".join("'" + s.replace("'", "''") + "'" for s in skus)
    # Scope the SELECT to the feed's own brands AND skus; match on (manufacturer_id, sku)
    # so a price only ever lands on a product of the same brand.
    out = run_sql(host, user, pw, dbn,
                  "SELECT product_id, manufacturer_id, sku, price FROM oc_product "
                  "WHERE manufacturer_id IN (%s) AND sku IN (%s);" % (in_mid, in_sku))
    apply_rows, held = [], []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or parts[0] == "product_id": continue
        pid, mid, sku, price = parts
        new = items_by_mid.get((mid, sku))
        if new is None: continue
        cur_r = round(float(price))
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
