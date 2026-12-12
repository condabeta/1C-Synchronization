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
import sys, os, ssl, socket, imaplib, email, email.header, datetime

# The server (EOL Debian) has stale CA certs and apt can't refresh them, so TLS
# verification fails and the connect hangs. Relax verification and cap the timeout.
socket.setdefaulttimeout(30)
_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE

HERE  = os.path.dirname(os.path.abspath(__file__))
CFG   = os.environ.get("EMAIL_CFG", os.path.join(HERE, "email_capture.cfg"))
LOG   = os.environ.get("EMAIL_LOG", os.path.join(HERE, "email_capture.log"))
DRY   = "--dry-run" in sys.argv

# (substring matched in From OR Subject, lowercased) -> inbox folder to save .xlsx into.
# ADJUST these once we know the real sender/subject of each supplier's price email.
RULES = [
    ("arlight",  os.path.join(HERE, "arlight_inbox")),
    ("арлайт",   os.path.join(HERE, "arlight_inbox")),
    ("jazzway",  os.path.join(HERE, "jazzway_inbox")),
    ("джазвей",  os.path.join(HERE, "jazzway_inbox")),
    ("остатки",  os.path.join(HERE, "jazzway_inbox")),
]


def cfg():
    d = {}
    for line in open(CFG, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1); d[k.strip()] = v.strip()
    return d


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


def main():
    c = cfg()
    M = imaplib.IMAP4_SSL(c.get("IMAP_HOST"), int(c.get("IMAP_PORT", "993")), ssl_context=_SSL)
    M.login(c["IMAP_USER"], c["IMAP_PASS"])
    M.select(c.get("IMAP_FOLDER", "INBOX"))
    typ, data = M.search(None, "UNSEEN")
    ids = data[0].split()
    saved = 0; scanned = 0
    for i in ids:
        typ, md = M.fetch(i, "(RFC822)")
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
        if got and not DRY:
            M.store(i, "+FLAGS", "\\Seen")
    M.logout()
    line = "[%s] %sunseen=%d saved_attachments=%d\n" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "DRY-RUN " if DRY else "", scanned, saved)
    open(LOG, "a", encoding="utf-8").write(line); sys.stdout.write(line)


if __name__ == "__main__":
    main()
