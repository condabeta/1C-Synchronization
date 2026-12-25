#!/usr/bin/env python3
"""Dump a compact snapshot of the live catalogue for off-server dedup.

Runs ON THE SERVER (stdlib only, mysql CLI, creds from site config.php). Writes
four gzipped TSVs into the web root so they can be fetched over HTTPS, then
printed as URLs. DELETE them afterwards (they expose the catalogue listing).

    python3 make_snapshot.py
"""
import sys, os, gzip, time, random, tempfile, subprocess

SITE_DIR = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
MYSQL = os.environ.get("MYSQL_BIN", "mysql")
BASE_URL = os.environ.get("SNAP_URL", "https://svetoyar.pro")

QUERIES = {
    "prod": ("SELECT p.product_id, p.sku, p.status, p.manufacturer_id, "
             "COALESCE((SELECT pc.category_id FROM oc_product_to_category pc "
             "WHERE pc.product_id=p.product_id AND pc.main_category=1 LIMIT 1),0) "
             "FROM oc_product p;"),
    "desc": "SELECT product_id, name FROM oc_product_description WHERE language_id=2;",
    "manu": "SELECT manufacturer_id, name FROM oc_manufacturer;",
    "cats": ("SELECT c.category_id, c.parent_id, cd.name FROM oc_category c "
             "JOIN oc_category_description cd ON cd.category_id=c.category_id "
             "AND cd.language_id=2;"),
}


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
        p = subprocess.run([MYSQL, "--defaults-extra-file=" + cnf, "-N", "-B", "--default-character-set=utf8mb4", dbn],
                           input=sql_text, text=True, capture_output=True)
        if p.returncode != 0:
            sys.stderr.write(p.stderr); sys.exit(1)
        return p.stdout
    finally:
        os.remove(cnf)


def main():
    creds = db_creds()
    token = "exp_%d_%d" % (int(time.time()), random.randint(10000, 99999))
    urls = []
    for name, sql in QUERIES.items():
        data = run_sql(creds, sql)
        path = os.path.join(SITE_DIR, "%s_%s.dat" % (token, name))
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write(data)
        os.chmod(path, 0o644)
        lines = data.count("\n")
        urls.append("%s/%s_%s.dat" % (BASE_URL, token, name))
        print("  %-5s %7d rows -> %s" % (name, lines, path))
    print("\nTOKEN=%s" % token)
    print("URLS:")
    for u in urls:
        print("  " + u)
    print("\nDELETE AFTER FETCH:  rm -f %s/%s_*.dat" % (SITE_DIR, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
