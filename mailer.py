"""Optional e-mail via SMTP. Everything works without it (links are shown in the UI)."""
import logging
import os
import smtplib
import ssl
import threading
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid, parseaddr

log = logging.getLogger("wichtel.mail")


def configured():
    return bool(os.environ.get("SMTP_HOST"))


def sender_header():
    """From header. SMTP_FROM is "addr" or "Name <addr>"; SMTP_FROM_NAME overrides the displayed name."""
    name, addr = parseaddr(os.environ.get("SMTP_FROM") or os.environ.get("SMTP_USER") or "")
    name = os.environ.get("SMTP_FROM_NAME") or name
    return formataddr((name, addr)) if name else addr


def send_test(to):
    """Send one mail synchronously. Returns None on success, else the error text."""
    if not configured():
        return "SMTP_HOST is not set"
    return _send_now([(to, "Wichtel test e-mail", "If you can read this, SMTP works. 🎁\n")], raise_errors=True)


def _send_now(batch, raise_errors=False):
    host = os.environ["SMTP_HOST"]
    port = int(os.environ.get("SMTP_PORT", "587"))
    security = os.environ.get("SMTP_SECURITY", "starttls").lower()  # starttls | ssl | none
    user = os.environ.get("SMTP_USER")
    sender = sender_header()
    ctx = ssl.create_default_context()
    try:
        if security == "ssl":
            s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            if security == "starttls":
                s.starttls(context=ctx)
        if user:
            s.login(user, os.environ.get("SMTP_PASSWORD", ""))
        for to, subject, body in batch:
            msg = EmailMessage()
            msg["From"] = sender
            msg["To"] = to
            msg["Subject"] = subject
            # headers spam filters expect from well-behaved automated mail
            msg["Date"] = formatdate(localtime=True)
            msg["Message-ID"] = make_msgid(domain=parseaddr(sender)[1].rpartition("@")[2] or None)
            msg["Auto-Submitted"] = "auto-generated"
            msg.set_content(body)
            try:
                s.send_message(msg)
            except Exception as e:  # keep going for the other recipients
                if raise_errors:
                    raise
                log.exception("sending to %s failed", to)
        s.quit()
    except Exception as e:
        log.exception("SMTP failed")
        return f"{type(e).__name__}: {e}"
    return None


def send_many(batch):
    """batch: list of (to, subject, body). Sent in a background thread."""
    batch = [b for b in batch if b[0]]
    if not configured() or not batch:
        return False
    threading.Thread(target=_send_now, args=(batch,), daemon=True).start()
    return True


def send(to, subject, body):
    return send_many([(to, subject, body)])
