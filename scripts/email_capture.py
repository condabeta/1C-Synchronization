#!/usr/bin/env python3
"""
email_capture.py — save supplier price attachments from a mailbox into the per-supplier
inbox folders, so the price jobs run hands-off. STDLIB ONLY (imaplib + email).

How it works: connects to one IMAP mailbox, scans UNSEEN messages, and for each message
whose sender/subject matches a rule, saves its .xlsx/.xls attachment(s) into that rule's
folder and marks the message seen. Run it on a cron just BEFORE the price jobs.

Config file (email_capture.cfg next to this script), key=value:
    IMAP_HOST=imap.yandex.ru
    IMAP_PORT=993
    IMAP_USER=prices@svetoyar.pro
    IMAP_PASS=<app password>
    IMAP_FOLDER=INBOX

Routing rules below (RULES): (match-in-from-or-subject-lowercased, target folder).
Edit them to match how each supplier's email actually looks.

    python3 email_capture.py --dry-run
    python3 email_capture.py
"""
import sys, os, re, ssl, socket, imaplib, email, email.header, datetime

# The server (EOL Debian) has stale CA certs and apt can't refresh them, so TLS
# verification fails and the connect hangs. Relax verification and cap the timeout.
# 120s (not 30s): a multi-MB price attachment can take longer than 30s to fetch.
socket.setdefaulttimeout(120)
_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE

HERE  = os.path.dirname(os.path.abspath(__file__))
CFG   = os.environ.get("EMAIL_CFG", os.path.join(HERE, "email_capture.cfg"))
LOG   = os.environ.get("EMAIL_LOG", os.path.join(HERE, "email_capture.log"))
DRY   = "--dry-run" in sys.argv

# (substring matched in From OR Subject, lowercased) -> inbox folder to save .xlsx into.
# Folder names MUST equal the price job's "<supplier>_inbox" (price_filedrop_autoupdate.py
# keys: ledcrystal, salux, viasvet, jazzway), since it reads /root/<supplier>_inbox/.
# Supplier sender addresses confirmed by Анна 22.12.2026:
#   robot@pgptrade.com -> Jazzway   info@led-crystal.ru -> LED Crystal
#   Fumagalli-viasvet@yandex.ru -> Via Svet   m4@stz-salux.ru -> Salux
# First matching rule wins, so keep sender-domain needles (unambiguous) ahead of
# subject-word needles. Subject words («остатки», «прайс») are a fallback.
RULES = [
    ("arlight",      os.path.join(HERE, "arlight_inbox")),
    ("арлайт",       os.path.join(HERE, "arlight_inbox")),
    ("pgptrade",     os.path.join(HERE, "jazzway_inbox")),     # robot@pgptrade.com
    ("jazzway",      os.path.join(HERE, "jazzway_inbox")),
    ("джазвей",      os.path.join(HERE, "jazzway_inbox")),
    ("led-crystal",  os.path.join(HERE, "ledcrystal_inbox")),  # info@led-crystal.ru
    ("лед кристал",  os.path.join(HERE, "ledcrystal_inbox")),
    ("viasvet",      os.path.join(HERE, "viasvet_inbox")),     # Fumagalli-viasvet@yandex.ru
    ("виа свет",     os.path.join(HERE, "viasvet_inbox")),
    ("stz-salux",    os.path.join(HERE, "salux_inbox")),       # m4@stz-salux.ru
    ("salux",        os.path.join(HERE, "salux_inbox")),
    ("салюкс",       os.path.join(HERE, "salux_inbox")),
    ("остатки",      os.path.join(HERE, "jazzway_inbox")),     # Jazzway subject fallback
]


# Actual sender addresses to search for, server-side. it@ holds ~9,500 messages,
# so a blanket UNSEEN fetch drops the connection — we ask the server for only the
# unseen mail FROM these addresses, which is a tiny set. Routing to a folder is
# still decided by RULES (handles forwarded mail where From is the forwarder).
SENDERS = [
    "robot@pgptrade.com",          # Jazzway
    "info@led-crystal.ru",         # LED Crystal
    "Fumagalli-viasvet@yandex.ru", # Via Svet
    "m4@stz-salux.ru",             # Salux
]


def cfg():
    d = {}
    for line in open(CFG, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1); d[k.strip()] = v.strip()
    return d


def connect(c):
    M = imaplib.IMAP4_SSL(c.get("IMAP_HOST"), int(c.get("IMAP_PORT", "993")), ssl_context=_SSL)
    M.login(c["IMAP_USER"], c["IMAP_PASS"])
    M.select(c.get("IMAP_FOLDER", "INBOX"))
    return M


def list_folders(M):
    typ, data = M.list()
    fs = []
    for ln in data or []:
        s = ln.decode("utf-8", "replace") if isinstance(ln, bytes) else str(ln)
        m = re.search(r'"([^"]*)"\s*$', s) or re.search(r'([^ /]+)\s*$', s)
        fs.append(m.group(1) if m else s)
    return fs


def or_from(senders):
    """IMAP prefix-OR search expression matching any of the sender addresses."""
    expr = ["FROM", senders[0]]
    for s in senders[1:]:
        expr = ["OR"] + expr + ["FROM", s]
    return expr


def dec(s):
    if not s: return ""
    out = []
    for part, enc in email.header.decode_header(s):
        out.append(part.decode(enc or "utf-8", "replace") if isinstance(part, bytes) else part)
    return "".join(out)


def target_for(frm, subj):
    hay = (frm + " " + subj).lower()
    for needle, folder in RULES:
        if needle in hay:
            return folder
    return None


def recent(c, days=14, limit=40):
    """Read-only: list the last messages (From/Subject) so we can confirm supplier
    mail is actually arriving in this box and under which From. Yandex drops the
    connection after a dozen-odd rapid fetches, so headers are pulled in ONE
    batched UID FETCH command rather than one per message."""
    M = connect(c)
    since = (datetime.date.today() - datetime.timedelta(days=days)).strftime("%d-%b-%Y")
    typ, data = M.uid("SEARCH", "SINCE", since)
    uids = (data[0].split() if data and data[0] else [])[-limit:]
    print("last %d messages since %s (newest last):" % (len(uids), since))
    if not uids:
        try: M.logout()
        except Exception: pass
        return
    ids = b",".join(uids).decode()
    try:
        typ, md = M.uid("FETCH", ids, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    except (imaplib.IMAP4.abort, OSError):
        M = connect(c)
        typ, md = M.uid("FETCH", ids, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
    n = 0
    for item in md:
        if isinstance(item, tuple) and len(item) > 1:
            hdr = email.message_from_bytes(item[1])
            print("  FROM %-40s | %s" % (dec(hdr.get("From"))[:40], dec(hdr.get("Subject"))[:48]))
            n += 1
    print("listed %d" % n)
    try: M.logout()
    except Exception: pass


def probe(c):
    """Read-only: list every folder and, in each, count mail FROM each supplier
    sender across all time. Pinpoints where (if anywhere) supplier price mail is
    landing - INBOX, a «Прайсы» subfolder, or nowhere."""
    M = connect(c)
    typ, data = M.list()
    folders = []
    for ln in data or []:
        s = ln.decode("utf-8", "replace") if isinstance(ln, bytes) else str(ln)
        m = re.search(r'"([^"]*)"\s*$', s) or re.search(r'([^ /]+)\s*$', s)
        folders.append(m.group(1) if m else s)
    print("folders (%d): %s\n" % (len(folders), folders))
    for fol in folders:
        try:
            typ, _ = M.select('"%s"' % fol, readonly=True)
            if typ != "OK":
                continue
        except (imaplib.IMAP4.abort, OSError):
            M = connect(c)
            try: M.select('"%s"' % fol, readonly=True)
            except Exception: continue
        hits = []
        for snd in SENDERS:
            try:
                typ, d = M.uid("SEARCH", "FROM", snd)
            except (imaplib.IMAP4.abort, OSError):
                M = connect(c); M.select('"%s"' % fol, readonly=True)
                typ, d = M.uid("SEARCH", "FROM", snd)
            cnt = len(d[0].split()) if d and d[0] else 0
            if cnt:
                hits.append("%s=%d" % (snd, cnt))
        print("  [%-28s] %s" % (fol, ", ".join(hits) if hits else "(no supplier mail)"))
    try: M.logout()
    except Exception: pass


def main():
    c = cfg()
    if "--probe" in sys.argv:
        probe(c); return
    if "--recent" in sys.argv:
        recent(c); return
    M = connect(c)

    # it@ auto-files incoming mail by sender domain into per-domain folders, so a
    # supplier email can land in INBOX or in its own folder. Scan EVERY folder for
    # unseen mail from the supplier senders (one OR-search per folder - light), and
    # fetch only the matches. UIDs + reconnect-retry survive Yandex dropping a busy
    # connection. Routing to the local inbox is by From/Subject (RULES), not folder.
    expr = or_from(SENDERS)
    saved = 0; scanned = 0
    for fol in list_folders(M):
        try:
            typ, _ = M.select('"%s"' % fol)
        except (imaplib.IMAP4.abort, OSError):
            M = connect(c)
            try: typ, _ = M.select('"%s"' % fol)
            except Exception: continue
        if typ != "OK":
            continue
        try:
            typ, data = M.uid("SEARCH", "UNSEEN", *expr)
        except (imaplib.IMAP4.abort, OSError):
            M = connect(c); M.select('"%s"' % fol)
            typ, data = M.uid("SEARCH", "UNSEEN", *expr)
        uids = data[0].split() if data and data[0] else []
        for u in uids:
            try:
                typ, md = M.uid("FETCH", u, "(RFC822)")
            except (imaplib.IMAP4.abort, OSError):
                M = connect(c); M.select('"%s"' % fol)
                typ, md = M.uid("FETCH", u, "(RFC822)")
            if not md or not md[0]:
                continue
            msg = email.message_from_bytes(md[0][1])
            frm = dec(msg.get("From")); subj = dec(msg.get("Subject"))
            folder = target_for(frm, subj)
            scanned += 1
            if not folder:
                continue
            got = False
            for part in msg.walk():
                fn = dec(part.get_filename())
                if fn and fn.lower().endswith((".xlsx", ".xls")):
                    os.makedirs(folder, exist_ok=True)
                    dst = os.path.join(folder, os.path.basename(fn))
                    if not DRY:
                        open(dst, "wb").write(part.get_payload(decode=True))
                    saved += 1; got = True
                    sys.stdout.write("  [%s] -> %s  (%s)\n" % (fol, os.path.basename(fn), os.path.basename(folder)))
            if got and not DRY:
                M.uid("STORE", u, "+FLAGS", "\\Seen")
    try: M.logout()
    except Exception: pass
    line = "[%s] %smatched_sender=%d saved_attachments=%d\n" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "DRY-RUN " if DRY else "", scanned, saved)
    open(LOG, "a", encoding="utf-8").write(line); sys.stdout.write(line)


if __name__ == "__main__":
    main()
