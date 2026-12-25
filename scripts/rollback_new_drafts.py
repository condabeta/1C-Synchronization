#!/usr/bin/env python3
"""Roll back a batch of hidden drafts created by apply_new_drafts.py.

Runs ON THE SERVER (stdlib only, mysql CLI, creds from the site config.php -
same as apply_new_drafts.py). Deletes every product logged under the given
--batch across the five draft tables + the log, but ONLY rows that are still
status=0 (hidden). Anything a manager already published (status<>0) is kept and
reported, so a rollback can never remove a live product.

    python3 rollback_new_drafts.py --batch volpe_20261221            # DRY RUN
    python3 rollback_new_drafts.py --batch volpe_20261221 --apply     # deletes
"""
import sys, os, argparse, tempfile, subprocess

SITE_DIR = os.environ.get("SITE_DIR", "/var/www/svetoyar/data/www/svetoyar.pro")
MYSQL = os.environ.get("MYSQL_BIN", "mysql")


def sql_str(v):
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


def one(creds, q):
    return (run_sql(creds, q).strip().splitlines() or ["0"])[0].strip()


def main():
    ap = argparse.ArgumentParser(description="Roll back a draft batch from apply_new_drafts.py")
    ap.add_argument("--batch", required=True)
    ap.add_argument("--apply", action="store_true", help="Actually delete (default is a dry run)")
    args = ap.parse_args()
    creds = db_creds()
    b = sql_str(args.batch)

    logged = one(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log WHERE batch=%s;" % b)
    hidden = one(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log l "
                        "JOIN oc_product p ON p.product_id=l.product_id "
                        "WHERE l.batch=%s AND p.status=0;" % b)
    published = one(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log l "
                           "JOIN oc_product p ON p.product_id=l.product_id "
                           "WHERE l.batch=%s AND p.status<>0;" % b)
    print("batch=%s | logged=%s | hidden status=0 (will delete)=%s | published status<>0 (keep)=%s"
          % (args.batch, logged, hidden, published))
    if logged == "0":
        print("nothing logged under that batch."); return 0
    if not args.apply:
        print("\nDRY RUN - re-run with --apply to delete the %s hidden drafts." % hidden); return 0

    stmts = [
        "DELETE t FROM oc_url_alias t "
        "JOIN oc_product_new_drafts_log l ON t.query=CONCAT('product_id=',l.product_id) "
        "JOIN oc_product p ON p.product_id=l.product_id WHERE l.batch=%s AND p.status=0;" % b,
        "DELETE t FROM oc_product_to_category t "
        "JOIN oc_product_new_drafts_log l ON t.product_id=l.product_id "
        "JOIN oc_product p ON p.product_id=l.product_id WHERE l.batch=%s AND p.status=0;" % b,
        "DELETE t FROM oc_product_to_store t "
        "JOIN oc_product_new_drafts_log l ON t.product_id=l.product_id "
        "JOIN oc_product p ON p.product_id=l.product_id WHERE l.batch=%s AND p.status=0;" % b,
        "DELETE t FROM oc_product_description t "
        "JOIN oc_product_new_drafts_log l ON t.product_id=l.product_id "
        "JOIN oc_product p ON p.product_id=l.product_id WHERE l.batch=%s AND p.status=0;" % b,
        "DELETE p FROM oc_product p "
        "JOIN oc_product_new_drafts_log l ON p.product_id=l.product_id WHERE l.batch=%s AND p.status=0;" % b,
        # drop log rows whose product is now gone; keep rows for still-published products
        "DELETE l FROM oc_product_new_drafts_log l "
        "LEFT JOIN oc_product p ON p.product_id=l.product_id WHERE l.batch=%s AND p.product_id IS NULL;" % b,
    ]
    run_sql(creds, "SET NAMES utf8mb4;\n" + "\n".join(stmts))
    left = one(creds, "SELECT COUNT(*) FROM oc_product_new_drafts_log WHERE batch=%s;" % b)
    print("ROLLED BACK. log rows remaining under batch %s: %s (any remainder = products a manager published)"
          % (args.batch, left))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
