#!/usr/bin/env python3
"""
arlight_download.py — log into the Arlight asset portal (assets.transistor.ru) and
download the current price list into the Arlight inbox, so price_arlight_autoupdate.py
can run fully hands-off on a nightly cron. STDLIB ONLY (no pip).

The portal login is a plain POST to "/" (fields loginUser/loginPass, hidden action=POST),
no captcha; a successful login sets an authToken cookie. The price export is a direct
authenticated GET of /price/v3/sites/price.xlsx.

Credentials are read from arlight_portal.cfg next to this script (NOT committed), key=value:
    USER=kontent@svetoyar.pro
    PASS=<portal password>

  python3 arlight_download.py

The server has stale CA certs and apt can't refresh them, so TLS verification is relaxed
(this only downloads a public-ish price file; the price job's >2x guard catches tampering).
"""
import ssl, os, sys, zipfile, http.cookiejar, urllib.request, urllib.parse, datetime

BASE  = "https://assets.transistor.ru"
PRICE = "/price/v3/sites/price.xlsx"
HERE  = os.path.dirname(os.path.abspath(__file__))
CFG   = os.environ.get("ARLIGHT_PORTAL_CFG", os.path.join(HERE, "arlight_portal.cfg"))
INBOX = os.environ.get("ARLIGHT_INBOX", os.path.join(HERE, "arlight_inbox"))
LOG   = os.path.join(HERE, "arlight_download.log")
DL_DEADLINE = int(os.environ.get("DL_DEADLINE", "180"))

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def creds():
    user = os.environ.get("ARLIGHT_PORTAL_USER", "")
    pw = os.environ.get("ARLIGHT_PORTAL_PASS", "")
    if os.path.exists(CFG):
        for line in open(CFG, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if k.strip() == "USER": user = v.strip()
                elif k.strip() == "PASS": pw = v.strip()
    if not (user and pw):
        sys.stderr.write("missing portal creds (set %s with USER=/PASS=)\n" % CFG); sys.exit(1)
    return user, pw


def main():
    user, pw = creds()
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj),
                                     urllib.request.HTTPSHandler(context=_SSL))
    op.addheaders = [("User-Agent", _UA), ("Accept", "*/*"), ("Accept-Language", "ru-RU,ru;q=0.9")]
    op.open(BASE + "/", timeout=60).read()  # establish PHPSESSID
    op.open(urllib.request.Request(BASE + "/", data=urllib.parse.urlencode(
        {"action": "POST", "loginUser": user, "loginPass": pw}).encode()), timeout=60)
    if not any(c.name == "authToken" for c in cj):
        sys.stderr.write("arlight portal login failed (no authToken)\n"); sys.exit(1)
    # Download to a temp file in chunks with a hard deadline; validate; atomic replace.
    os.makedirs(INBOX, exist_ok=True)
    tmp = os.path.join(INBOX, "arlight_price.xlsx.part")
    dst = os.path.join(INBOX, "arlight_price.xlsx")
    start = datetime.datetime.now()
    try:
        with op.open(BASE + PRICE, timeout=60) as resp, open(tmp, "wb") as f:
            while True:
                if (datetime.datetime.now() - start).total_seconds() > DL_DEADLINE:
                    raise TimeoutError("download exceeded %ds" % DL_DEADLINE)
                chunk = resp.read(65536)
                if not chunk: break
                f.write(chunk)
        zipfile.ZipFile(tmp).close()  # must be a valid xlsx
        os.replace(tmp, dst)
    except Exception as e:
        try: os.remove(tmp)
        except Exception: pass
        sys.stderr.write("arlight price download failed: %s\n" % e); sys.exit(1)
    msg = "[%s] downloaded arlight price.xlsx %d bytes\n" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), os.path.getsize(dst))
    open(LOG, "a", encoding="utf-8").write(msg); sys.stdout.write(msg)


if __name__ == "__main__":
    main()
