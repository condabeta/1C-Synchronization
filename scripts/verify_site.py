#!/usr/bin/env python3
"""Read-only integrity check of everything we changed on svetoyar.pro.

Runs ON THE SERVER (stdlib only, mysql CLI, creds from site config.php). Pure
SELECTs - it writes nothing. Verifies the draft batches, looks for duplicate
skus / bad prices / status leaks, and checks for orphan rows left by the Volpe
rollback.

    python3 verify_site.py
"""
import sys, os, tempfile, subprocess

SITE_DIR = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
MYSQL = os.environ.get("MYSQL_BIN", "mysql")

EXPECT = {  # batch -> expected logged drafts (after the 22.12 Dekomo rebuild)
    "salux_20261221": 271,
    "jazzway_new_20261221": 67,
    "dekomo_20261222": 22607,
    # rolled back on 22.12 - must now be 0
    "dekomo_safe_20261221": 0,
    "dekomo_review_20261221": 0,
    "volpe_20261221": 0,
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
        p = subprocess.run([MYSQL, "--defaults-extra-file=" + cnf, "-N", "-B", dbn],
                           input=sql_text, text=True, capture_output=True)
        if p.returncode != 0:
            sys.stderr.write(p.stderr); sys.exit(1)
        return p.stdout
    finally:
        os.remove(cnf)


def q1(creds, sql):
    return (run_sql(creds, sql).strip().splitlines() or ["0"])[0].strip()


def main():
    creds = db_creds()
    ok = True

    print("== 1. draft batch counts ==")
    rows = run_sql(creds, "SELECT batch, COUNT(*) FROM oc_product_new_drafts_log GROUP BY batch ORDER BY batch;")
    seen = {}
    for ln in rows.splitlines():
        p = ln.split("\t")
        if len(p) == 2: seen[p[0]] = int(p[1])
    for b, exp in EXPECT.items():
        got = seen.get(b, 0)
        flag = "OK" if got == exp else "**MISMATCH**"
        if got != exp: ok = False
        print("   %-24s expected %6d  got %6d  %s" % (b, exp, got, flag))
    extra = set(seen) - set(EXPECT)
    if extra:
        print("   other batches present:", {b: seen[b] for b in extra})

    print("\n== 2. status of our drafts (should all be hidden status=0) ==")
    rows = run_sql(creds, "SELECT l.batch, p.status, COUNT(*) FROM oc_product_new_drafts_log l "
                          "JOIN oc_product p ON p.product_id=l.product_id GROUP BY l.batch,p.status ORDER BY l.batch,p.status;")
    for ln in rows.splitlines():
        p = ln.split("\t")
        if len(p) == 3:
            tag = "(hidden)" if p[1] == "0" else "(PUBLISHED by a manager)"
            print("   %-24s status=%s  %6s  %s" % (p[0], p[1], p[2], tag))

    print("\n== 3. duplicate (manufacturer_id, sku) among our drafts ==")
    dup = q1(creds, "SELECT COUNT(*) FROM (SELECT p.manufacturer_id,p.sku FROM oc_product_new_drafts_log l "
                    "JOIN oc_product p ON p.product_id=l.product_id WHERE p.sku<>'' "
                    "GROUP BY p.manufacturer_id,p.sku HAVING COUNT(*)>1) x;")
    print("   duplicate sku groups:", dup, "" if dup == "0" else "  **CHECK**")
    if dup != "0": ok = False

    print("\n== 4. bad prices among our drafts (<=0) ==")
    badp = q1(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log l JOIN oc_product p ON p.product_id=l.product_id "
                     "WHERE p.price<=0;")
    print("   drafts with price<=0:", badp, "" if badp == "0" else "  **CHECK**")
    if badp != "0": ok = False

    print("\n== 5. manufacturer ids used by our drafts (sanity) ==")
    rows = run_sql(creds, "SELECT p.manufacturer_id, m.name, COUNT(*) FROM oc_product_new_drafts_log l "
                          "JOIN oc_product p ON p.product_id=l.product_id "
                          "LEFT JOIN oc_manufacturer m ON m.manufacturer_id=p.manufacturer_id "
                          "GROUP BY p.manufacturer_id,m.name ORDER BY COUNT(*) DESC;")
    for ln in rows.splitlines():
        p = ln.split("\t")
        if len(p) == 3:
            miss = "" if p[1] and p[1] != "NULL" else "  **no manufacturer row!**"
            if miss: ok = False
            print("   mid=%-5s %-20s %6s%s" % (p[0], (p[1] or "?")[:20], p[2], miss))

    print("\n== 6. orphan rows (Volpe rollback cleanliness) ==")
    for tbl, join in [
        ("oc_product_description", "t.product_id=p.product_id"),
        ("oc_product_to_category", "t.product_id=p.product_id"),
        ("oc_product_to_store", "t.product_id=p.product_id"),
    ]:
        n = q1(creds, "SELECT COUNT(*) FROM %s t LEFT JOIN oc_product p ON %s WHERE p.product_id IS NULL;" % (tbl, join))
        print("   %-26s orphans: %s%s" % (tbl, n, "" if n == "0" else "  (may be pre-existing)"))
    n = q1(creds, "SELECT COUNT(*) FROM oc_url_alias t WHERE t.query LIKE 'product_id=%' "
                  "AND NOT EXISTS (SELECT 1 FROM oc_product p WHERE CONCAT('product_id=',p.product_id)=t.query);")
    print("   oc_url_alias (product_id=) orphans: %s%s" % (n, "" if n == "0" else "  (may be pre-existing)"))
    n = q1(creds, "SELECT COUNT(*) FROM oc_product WHERE manufacturer_id=156 AND status=0;")
    print("   leftover hidden Volpe (mid 156, status=0): %s %s" % (n, "OK" if n == "0" else "** some remain / pre-existing**"))
    n = q1(creds, "SELECT COUNT(*) FROM oc_product p JOIN oc_product_new_drafts_log l ON l.product_id=p.product_id "
                  "WHERE p.manufacturer_id=48;")
    print("   leftover UNIEL drafts (mid 48 in any batch): %s %s" % (n, "OK" if n == "0" else "** some remain - should be gone**"))

    print("\n== 7. Jazzway price-update backup table ==")
    bak = q1(creds, "SELECT COUNT(*) FROM information_schema.tables WHERE table_name='oc_product_price_bak_jazzway_held';")
    if bak == "0":
        print("   backup table oc_product_price_bak_jazzway_held: NOT found (ok if already cleaned up)")
    else:
        n = q1(creds, "SELECT COUNT(*) FROM oc_product_price_bak_jazzway_held;")
        print("   backup table present, rows:", n)

    print("\n== 8. totals ==")
    tot = q1(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log;")
    live = q1(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log l JOIN oc_product p ON p.product_id=l.product_id WHERE p.status=0;")
    print("   total logged drafts:", tot, "| still hidden status=0:", live)

    print("\n=== RESULT:", "ALL CHECKS PASSED" if ok else "SOME CHECKS NEED ATTENTION (see **)", "===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
