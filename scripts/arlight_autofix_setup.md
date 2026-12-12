# Arlight characteristics auto-fix — setup

Keeps the site's Arlight «Технические характеристики» decoded (labels, not codes)
automatically, so the fix never has to be redone by hand after an Arlight import.

**What it does:** [arlight_attr_autofix.php](arlight_attr_autofix.php) reads
`oc_product_description.attr`, replaces each parameter code with its label from
`parameters.xml` (keyed by *parameter name + code*), drops empty `..` ranges, and
updates only the rows that changed. It is **idempotent** — running it when nothing
needs fixing simply reports `fixed=0`.

## Files to deploy

- `arlight_attr_autofix.php` — the script
- `parameters.xml` — Arlight's parameter dictionary (the decode map). Use the
  current one from the Arlight feed (we deployed `parameters_corrected.xml` renamed
  to `parameters.xml`). Refresh it only if Arlight adds/renames parameters — rare.

Put both together in a **non-web** directory so it can't be hit from a browser:
`/root/arlight_autofix/`.

## Install

```bash
# 1. on the server
mkdir -p /root/arlight_autofix

# 2. from your PC (PowerShell) — upload both files
scp "$env:USERPROFILE\Downloads\arlight_attr_autofix.php" `
    "$env:USERPROFILE\Downloads\parameters.xml" `
    root@77.222.36.11:/root/arlight_autofix/

# 3. on the server — dry run first (changes nothing)
php /root/arlight_autofix/arlight_attr_autofix.php --dry-run
#   -> prints e.g. "DRY-RUN params=292 scanned=123431 fixed=0"
#   (fixed=0 is expected right now — everything is already decoded)

# 4. schedule it nightly at 03:00
( crontab -l 2>/dev/null; \
  echo "0 3 * * * php /root/arlight_autofix/arlight_attr_autofix.php >> /root/arlight_autofix/cron.log 2>&1" ) | crontab -
crontab -l   # confirm the line is there
```

## How it behaves

- Runs every night; if an Arlight import re-introduced codes, they're decoded within
  24 h. Change the cron time/frequency as needed, or run it manually right after an
  import: `php /root/arlight_autofix/arlight_attr_autofix.php`.
- Logs each run to `/root/arlight_autofix/arlight_attr_autofix.log`
  (`[date] params=.. scanned=.. fixed=..`).
- The script reads DB credentials from the site's `config.php`, so nothing secret is
  stored in it.

## If characteristics ever show codes again

1. Check the log — did the job run? (`tail /root/arlight_autofix/arlight_attr_autofix.log`)
2. Run it by hand: `php /root/arlight_autofix/arlight_attr_autofix.php`
3. If a *new* parameter shows a code, Arlight added it — refresh `parameters.xml`
   from the latest feed and run again.
