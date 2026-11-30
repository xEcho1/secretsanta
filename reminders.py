"""E-mail reminders: before the gift exchange, and nudges for people who have not
revealed their draw or whose wishlist is still empty.

Runs in a background thread inside the app (one gunicorn worker), and can also be
triggered manually by the Wichtelmaster.
"""
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

import db as dbm
import mailer
from i18n import translate

log = logging.getLogger("wichtel.reminders")

DEFAULT_LANG = os.environ.get("DEFAULT_LANG", "de")
NUDGE_AFTER_DAYS = 2        # wait this long after draw/joining before the first nudge
UNVIEWED_MAX, UNVIEWED_EVERY = 3, 3
WISHLIST_MAX, WISHLIST_EVERY = 2, 4


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse(ts):
    return datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S") if ts else None


def member_lang(m):
    lang = m["pref_lang"] if "pref_lang" in m.keys() else None
    return lang if lang in ("de", "en") else DEFAULT_LANG


def fmt_date(iso, lang):
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or "-"
    return d.strftime("%d.%m.%Y") if lang == "de" else d.isoformat()


def parse_days(text):
    out = set()
    for part in (text or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit() and 0 <= int(part) <= 60:
            out.add(int(part))
    return sorted(out, reverse=True)


def link_for(base_url, m):
    return f"{base_url}/p/{m['token']}"


# --------------------------------------------------------------------------- mail texts

def mail_exchange(grp, m, days, base_url):
    lang = member_lang(m)
    t = lambda s, **kw: translate(s, lang, **kw)
    if days == 0:
        subject = t("Reminder: the gift exchange for %(group)s is today", group=grp["name"])
    elif days == 1:
        subject = t("Reminder: the gift exchange for %(group)s is tomorrow", group=grp["name"])
    else:
        subject = t("Reminder: gift exchange for %(group)s in %(days)s days", group=grp["name"], days=days)
    body = t("Hello %(name)s,\n\nthe gift exchange for \"%(group)s\" is on %(date)s. Do you have your gift yet?\n\n"
             "Whom you drew and their wishlist:\n%(link)s\n\nBudget: %(budget)s\n",
             name=m["name"], group=grp["name"], date=fmt_date(grp["exchange_date"], lang),
             link=link_for(base_url, m), budget=grp["budget"] or "-")
    return m["email"], subject, body


def mail_unviewed(grp, m, base_url):
    t = lambda s, **kw: translate(s, member_lang(m), **kw)
    return (m["email"],
            t("You have not revealed your Wichtel yet (%(group)s)", group=grp["name"]),
            t("Hello %(name)s,\n\nthe names for \"%(group)s\" have been drawn, but you have not looked "
              "whom you are gifting yet.\n\nOpen your personal, secret link:\n%(link)s\n",
              name=m["name"], group=grp["name"], link=link_for(base_url, m)))


def mail_wishlist(grp, m, base_url):
    t = lambda s, **kw: translate(s, member_lang(m), **kw)
    return (m["email"],
            t("Your wishlist for %(group)s is still empty", group=grp["name"]),
            t("Hello %(name)s,\n\nyour wishlist for \"%(group)s\" is still empty. "
              "Help your Wichtel and add a few ideas:\n%(link)s\n",
              name=m["name"], group=grp["name"], link=link_for(base_url, m)))


# --------------------------------------------------------------------------- selection

def unviewed_members(conn, gid):
    return conn.execute(dbm.MEMBER_SQL + """ JOIN assignments a ON a.giver_id = m.id
        WHERE m.group_id = ? AND a.viewed_at IS NULL""", (gid,)).fetchall()


def empty_wishlist_members(conn, gid):
    return conn.execute(dbm.MEMBER_SQL + """ WHERE m.group_id = ? AND m.status = 'active'
        AND m.participates = 1 AND TRIM(m.wishlist) = ''""", (gid,)).fetchall()


def _history(conn, mid, kind):
    row = conn.execute("SELECT COUNT(*) AS n, MAX(sent_at) AS last FROM reminder_log WHERE member_id = ? AND kind = ?",
                       (mid, kind)).fetchone()
    return row["n"], _parse(row["last"])


def _log(conn, gid, mid, kind):
    conn.execute("INSERT INTO reminder_log(group_id, member_id, kind) VALUES (?, ?, ?)", (gid, mid, kind))


def send_manual(conn, grp, kind, base_url):
    """Wichtelmaster pressed a button. Returns number of e-mails queued.
    Skips people reminded of the same thing within the last hour (double clicks)."""
    members = unviewed_members(conn, grp["id"]) if kind == "unviewed" else empty_wishlist_members(conn, grp["id"])
    make = mail_unviewed if kind == "unviewed" else mail_wishlist
    batch, now = [], _utcnow()
    for m in members:
        if not m["email"]:
            continue
        _, last = _history(conn, m["id"], kind)
        if last and now - last < timedelta(hours=1):
            continue
        batch.append(make(grp, m, base_url))
        _log(conn, grp["id"], m["id"], kind)
    conn.commit()
    mailer.send_many(batch)
    return len(batch)


def run_due(conn, base_url, today=None, now=None):
    """Send every automatic reminder that is due. Returns list of (to, subject, body)."""
    today = today or date.today()
    now = now or _utcnow()
    batch = []
    for grp in conn.execute("SELECT * FROM groups").fetchall():
        gid = grp["id"]
        exchange = None
        try:
            exchange = date.fromisoformat(grp["exchange_date"]) if grp["exchange_date"] else None
        except ValueError:
            pass
        if exchange and exchange < today:
            continue  # all over

        # 1) before the gift exchange (drawn groups only)
        if grp["status"] == "drawn" and exchange:
            days_left = (exchange - today).days
            if days_left in parse_days(grp["remind_days"]):
                kind = f"exchange:{days_left}"
                for m in conn.execute(dbm.MEMBER_SQL + " JOIN assignments a ON a.giver_id = m.id WHERE m.group_id = ?",
                                      (gid,)).fetchall():
                    if m["email"] and _history(conn, m["id"], kind)[0] == 0:
                        batch.append(mail_exchange(grp, m, days_left, base_url))
                        _log(conn, gid, m["id"], kind)

        if not grp["auto_nudge"]:
            continue

        # 2) drawn but not revealed
        drawn_at = _parse(grp["drawn_at"])
        if grp["status"] == "drawn" and drawn_at and now - drawn_at >= timedelta(days=NUDGE_AFTER_DAYS):
            for m in unviewed_members(conn, gid):
                n, last = _history(conn, m["id"], "unviewed")
                if m["email"] and n < UNVIEWED_MAX and (not last or now - last >= timedelta(days=UNVIEWED_EVERY)):
                    batch.append(mail_unviewed(grp, m, base_url))
                    _log(conn, gid, m["id"], "unviewed")

        # 3) empty wishlist
        for m in empty_wishlist_members(conn, gid):
            joined = _parse(m["created_at"])
            if not joined or now - joined < timedelta(days=NUDGE_AFTER_DAYS):
                continue
            n, last = _history(conn, m["id"], "wishlist")
            if m["email"] and n < WISHLIST_MAX and (not last or now - last >= timedelta(days=WISHLIST_EVERY)):
                batch.append(mail_wishlist(grp, m, base_url))
                _log(conn, gid, m["id"], "wishlist")
    conn.commit()
    return batch


# --------------------------------------------------------------------------- scheduler

def start_scheduler(db_path):
    if os.environ.get("REMINDERS", "1") != "1":
        log.info("automatic reminders disabled (REMINDERS=0)")
        return
    base_url = (os.environ.get("BASE_URL") or "").rstrip("/")
    if not base_url:
        log.warning("BASE_URL not set – automatic reminders disabled (links would be wrong)")
        return
    hour = int(os.environ.get("REMINDER_HOUR", "9"))
    interval = int(os.environ.get("REMINDER_INTERVAL", "1800"))

    def loop():
        time.sleep(30)
        while True:
            try:
                if mailer.configured() and datetime.now().hour >= hour:
                    conn = dbm.connect(db_path)
                    try:
                        batch = run_due(conn, base_url)
                    finally:
                        conn.close()
                    if batch:
                        log.info("sending %d reminder(s)", len(batch))
                        mailer.send_many(batch)
            except Exception:
                log.exception("reminder run failed")
            time.sleep(interval)

    threading.Thread(target=loop, name="reminders", daemon=True).start()
    log.info("reminder scheduler started (daily from %02d:00, every %ss)", hour, interval)
