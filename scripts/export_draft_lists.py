#!/usr/bin/env python3
"""Export the list of loaded draft products (from oc_product_new_drafts_log) so
managers can publish exactly the right cards per brand. Runs ON THE SERVER
(stdlib + mysql CLI, creds from config.php). Writes ONE CSV (UTF-8 with BOM,
semicolon - opens cleanly in Excel) with a Производитель column to filter by.

    python3 export_draft_lists.py          -> /root/draft_lists.csv
"""
import sys, os, csv, tempfile, subprocess, io

SITE_DIR = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
MYSQL = os.environ.get("MYSQL_BIN", "mysql")
OUT = os.environ.get("OUT", "/root/draft_lists.csv")

SQL = (
    "SELECT COALESCE(m.name,'') manuf, p.product_id, p.sku, "
    "COALESCE(pd.name,'') pname, "
    "CASE p.status WHEN 1 THEN 'Опубликован' ELSE 'Черновик (скрыт)' END st, "
    "COALESCE((SELECT cd.name FROM oc_product_to_category pc "
    "  JOIN oc_category_description cd ON cd.category_id=pc.category_id AND cd.language_id=2 "
    "  WHERE pc.product_id=p.product_id AND pc.main_category=1 LIMIT 1),'') cat, "
    "l.batch "
    "FROM oc_product_new_drafts_log l "
    "JOIN oc_product p ON p.product_id=l.product_id "
    "LEFT JOIN oc_product_description pd ON pd.product_id=p.product_id AND pd.language_id=2 "
    "LEFT JOIN oc_manufacturer m ON m.manufacturer_id=p.manufacturer_id "
    "ORDER BY m.name, p.product_id;"
)


def db_creds():
    php = ("error_reporting(0); include '%s/config.php'; "
           "echo DB_HOSTNAME.\"\\t\".DB_USERNAME.\"\\t\".DB_PASSWORD.\"\\t\".DB_DATABASE;" % SITE_DIR)
    r = subprocess.run(["php", "-r", php], capture_output=True, text=True)
    parts = (r.stdout or "").split("\t")
    if len(parts) < 4 or not parts[3]:
        sys.stderr.write("could not read DB creds: %s\n" % r.stderr); sys.exit(1)
    return parts


def run_sql(creds, sql):
    host, user, pw, dbn = creds
    with tempfile.NamedTemporaryFile("w", suffix=".cnf", delete=False, encoding="utf-8") as cf:
        cf.write("[client]\nhost=%s\nuser=%s\npassword=\"%s\"\n" % (host, user, pw)); cnf = cf.name
    os.chmod(cnf, 0o600)
    try:
        p = subprocess.run([MYSQL, "--defaults-extra-file=" + cnf, "-N", "-B",
                            "--default-character-set=utf8mb4", dbn],
                           input=sql, text=True, capture_output=True)
        if p.returncode != 0:
            sys.stderr.write(p.stderr); sys.exit(1)
        return p.stdout
    finally:
        os.remove(cnf)


def main():
    creds = db_creds()
    out = run_sql(creds, SQL)
    rows = [ln.split("\t") for ln in out.splitlines() if ln.strip()]
    # UTF-8 BOM so Excel shows Cyrillic correctly; ';' delimiter for RU Excel.
    with io.open(OUT, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["Производитель", "Номер (ID)", "Артикул", "Название", "Статус", "Категория", "Партия"])
        for r in rows:
            if len(r) >= 7:
                w.writerow([r[0], r[1], r[2], r[3], r[4], r[5], r[6]])
    # per-manufacturer summary
    from collections import Counter
    tot = Counter(); hidden = Counter()
    for r in rows:
        if len(r) >= 7:
            tot[r[0]] += 1
            if r[4].startswith("Черновик"): hidden[r[0]] += 1
    print("wrote %s  (%d rows)" % (OUT, len(rows)))
    print("per brand (всего / ещё скрыто):")
    for b, n in sorted(tot.items(), key=lambda x: -x[1]):
        print("  %-22s %6d / %d" % ((b or "?")[:22], n, hidden.get(b, 0)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
