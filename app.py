"""Wichtel – a small self-hosted secret santa app (Flask + SQLite)."""
import functools
import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone

from flask import (Flask, abort, flash, g, make_response, redirect, render_template, request,
                   session, url_for)
from markupsafe import Markup, escape
from werkzeug.security import check_password_hash, generate_password_hash

import db as dbm
import mailer
import reminders
from draw import DrawError, draw_assignments
from i18n import LANGS, translate

logging.basicConfig(level=logging.INFO)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "wichtel.db")


def _secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    path = os.path.join(DATA_DIR, "secret_key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=60),
    MAX_CONTENT_LENGTH=512 * 1024,
)
if os.environ.get("BEHIND_PROXY", "0") == "1":
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

dbm.init(DB_PATH)
reminders.start_scheduler(DB_PATH)

MEMBER_SQL = dbm.MEMBER_SQL
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# --------------------------------------------------------------------------- basics

def get_db():
    if "db" not in g:
        g.db = dbm.connect(DB_PATH)
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def _(text, **kw):
    return translate(text, getattr(g, "lang", "en"), **kw)


def tr(member, text, **kw):
    """Translate into the recipient's language (for e-mails)."""
    return translate(text, reminders.member_lang(member), **kw)


def client_ip():
    header = os.environ.get("REAL_IP_HEADER")  # e.g. CF-Connecting-IP behind Cloudflare
    return (header and request.headers.get(header)) or request.remote_addr or "?"


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def base_url():
    return (os.environ.get("BASE_URL") or request.url_root).rstrip("/")


def personal_link(token):
    return base_url() + url_for("personal", token=token)


def new_token():
    return secrets.token_urlsafe(18)


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def safe_next(default):
    nxt = request.form.get("next") or request.args.get("next") or ""
    if nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return default


@app.before_request
def _load_context():
    conn = get_db()
    g.settings = dbm.get_settings(conn)
    g.user = None
    uid = session.get("uid")
    if uid:
        g.user = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
        if g.user is None:
            session.pop("uid", None)
    lang = session.get("lang") or (g.user["lang"] if g.user and g.user["lang"] else None)
    if lang not in LANGS:
        lang = request.accept_languages.best_match(list(LANGS)) or os.environ.get("DEFAULT_LANG", "de")
    g.lang = lang if lang in LANGS else "de"

    if request.method == "POST":
        token = session.get("csrf")
        if not token or not secrets.compare_digest(token, request.form.get("csrf", "")):
            abort(400, "CSRF token invalid – please reload the page and try again.")


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")  # never leak secret links
    return resp


def _asset_version():
    """Changes whenever a static file changes, so browsers fetch fresh CSS/JS after an update."""
    folder = os.path.join(BASE_DIR, "static")
    return str(int(max(os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder))))


ASSET_V = _asset_version()


@app.context_processor
def _inject():
    return dict(_=_, csrf_token=csrf_token, settings=g.settings, user=g.user,
                lang=g.lang, LANGS=LANGS, mail_enabled=mailer.configured(), asset_v=ASSET_V)


@app.template_filter("linkify")
def linkify(text):
    """Escape text, turn URLs into links and newlines into <br>."""
    out = str(escape(text or ""))
    out = re.sub(r"(https?://[^\s<]+)",
                 r'<a href="\1" target="_blank" rel="noopener noreferrer nofollow">\1</a>', out)
    return Markup(out.replace("\n", "<br>"))


def login_required(view):
    @functools.wraps(view)
    def wrapped(*a, **kw):
        if g.user is None:
            return redirect(url_for("login", next=request.full_path))
        return view(*a, **kw)
    return wrapped


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*a, **kw):
        if g.user is None or not g.user["is_admin"]:
            abort(403)
        return view(*a, **kw)
    return wrapped


# --------------------------------------------------------------------------- data helpers

def get_group(gid):
    grp = get_db().execute("SELECT * FROM groups WHERE id = ?", (gid,)).fetchone()
    if grp is None:
        abort(404)
    return grp


def get_member(mid):
    return get_db().execute(MEMBER_SQL + " WHERE m.id = ?", (mid,)).fetchone()


def my_membership(gid):
    if g.user is None:
        return None
    return get_db().execute(MEMBER_SQL + " WHERE m.group_id = ? AND m.user_id = ?",
                            (gid, g.user["id"])).fetchone()


def can_manage(grp, mem=None):
    if g.user is None:
        return False
    if g.user["is_admin"]:
        return True
    mem = mem or my_membership(grp["id"])
    return bool(mem and mem["role"] == "master" and mem["status"] == "active")


def can_view(grp, mem=None):
    if grp["listed"] or can_manage(grp, mem):
        return True
    if mem is not None:
        return True
    return grp["id"] in session.get("invited", [])


def members_of(gid, status=None):
    sql = MEMBER_SQL + " WHERE m.group_id = ?"
    args = [gid]
    if status:
        sql += " AND m.status = ?"
        args.append(status)
    return get_db().execute(sql + " ORDER BY name COLLATE NOCASE", args).fetchall()


def masters_of(gid):
    return [m for m in members_of(gid, "active") if m["role"] == "master"]


def previous_wishlists(user_id, exclude_mid=None):
    rows = get_db().execute(
        """SELECT m.id, m.wishlist, gr.name AS group_name FROM memberships m
           JOIN groups gr ON gr.id = m.group_id
           WHERE m.user_id = ? AND TRIM(m.wishlist) != '' AND m.id != COALESCE(?, -1)
           ORDER BY m.created_at DESC""", (user_id, exclude_mid)).fetchall()
    return [{"label": r["group_name"], "text": r["wishlist"]} for r in rows]


def membership_context(mem):
    """Everything the personal box (_membership.html) needs."""
    conn = get_db()
    grp = get_group(mem["group_id"])
    a = conn.execute("SELECT * FROM assignments WHERE giver_id = ?", (mem["id"],)).fetchone()
    receiver = get_member(a["receiver_id"]) if a else None
    santa = conn.execute("SELECT * FROM assignments WHERE receiver_id = ?", (mem["id"],)).fetchone()
    msgs_santa = conn.execute("SELECT * FROM messages WHERE giver_id = ? ORDER BY id", (mem["id"],)).fetchall() if a else []
    msgs_giftee = conn.execute("SELECT * FROM messages WHERE giver_id = ? ORDER BY id",
                               (santa["giver_id"],)).fetchall() if santa else []
    prev = previous_wishlists(mem["user_id"], mem["id"]) if mem["user_id"] else []
    return dict(mem=mem, grp=grp, assignment=a, receiver=receiver, has_santa=santa is not None,
                msgs_santa=msgs_santa, msgs_giftee=msgs_giftee, prev_wishlists=prev,
                link=personal_link(mem["token"]))


def notify_masters(grp, subject, body, **kw):
    mailer.send_many([(m["email"], tr(m, subject, **kw), tr(m, body, **kw)) for m in masters_of(grp["id"])])


# --------------------------------------------------------------------------- public pages

@app.route("/lang/<code>")
def set_lang(code):
    if code in LANGS:
        session["lang"] = code
        if g.user:
            get_db().execute("UPDATE users SET lang = ? WHERE id = ?", (code, g.user["id"]))
            get_db().commit()
    return redirect(safe_next(url_for("index")))


@app.route("/")
def index():
    conn = get_db()
    mine = []
    if g.user:
        mine = conn.execute(
            """SELECT gr.*, m.role, m.status AS my_status FROM groups gr
               JOIN memberships m ON m.group_id = gr.id
               WHERE m.user_id = ? ORDER BY gr.created_at DESC""", (g.user["id"],)).fetchall()
    groups = []
    if g.user or g.settings["public_list"] == "1":
        groups = conn.execute(
            """SELECT gr.*, (SELECT COUNT(*) FROM memberships m
                              WHERE m.group_id = gr.id AND m.status = 'active') AS n_members
               FROM groups gr WHERE gr.listed = 1 ORDER BY gr.status, gr.created_at DESC""").fetchall()
    mine_ids = {r["id"] for r in mine}
    return render_template("index.html", mine=mine, groups=groups, mine_ids=mine_ids)


# --------------------------------------------------------------------------- auth

_failed_logins = {}


def _too_many_attempts(key):
    count, first = _failed_logins.get(key, (0, time.time()))
    if time.time() - first > 900:
        _failed_logins.pop(key, None)
        return False
    return count >= 10


def _register_failure(key):
    count, first = _failed_logins.get(key, (0, time.time()))
    _failed_logins[key] = (count + 1, first)


def _login(user):
    session.clear()
    session.permanent = True
    session["uid"] = user["id"]


@app.route("/register", methods=["GET", "POST"])
def register():
    conn = get_db()
    first_user = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    if g.settings["registration_open"] != "1" and not first_user:
        flash(_("Registration is currently closed."), "error")
        return redirect(url_for("index"))
    form = request.form
    if request.method == "POST":
        email = form.get("email", "").strip().lower()
        name = form.get("name", "").strip()
        pw = form.get("password", "")
        err = None
        if not EMAIL_RE.match(email):
            err = _("Please enter a valid e-mail address.")
        elif not name:
            err = _("Please enter your name.")
        elif len(pw) < 8:
            err = _("The password must be at least 8 characters long.")
        elif pw != form.get("password2", ""):
            err = _("The passwords do not match.")
        if err:
            flash(err, "error")
        else:
            is_admin = 1 if first_user or email == os.environ.get("ADMIN_EMAIL", "").lower() else 0
            try:
                cur = conn.execute(
                    "INSERT INTO users(email, name, password_hash, is_admin, lang) VALUES (?, ?, ?, ?, ?)",
                    (email, name, generate_password_hash(pw), is_admin, g.lang))
                conn.commit()
            except sqlite3.IntegrityError:
                flash(_("An account with this e-mail address already exists."), "error")
            else:
                _login(conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone())
                flash(_("Welcome, %(name)s!", name=name), "success")
                if is_admin and first_user:
                    flash(_("You are the first user and have been made site administrator."), "info")
                return redirect(safe_next(url_for("index")))
    return render_template("register.html", form=form, first_user=first_user)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        key = client_ip()
        email = request.form.get("email", "").strip().lower()
        if _too_many_attempts(key):
            flash(_("Too many failed attempts. Please wait a few minutes."), "error")
        else:
            user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
            if user and check_password_hash(user["password_hash"], request.form.get("password", "")):
                _failed_logins.pop(key, None)
                _login(user)
                return redirect(safe_next(url_for("index")))
            _register_failure(key)
            flash(_("E-mail or password is wrong."), "error")
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    lang = session.get("lang")
    session.clear()
    if lang:
        session["lang"] = lang
    return redirect(url_for("index"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        conn = get_db()
        email = request.form.get("email", "").strip().lower()
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user and mailer.configured():
            token = secrets.token_urlsafe(32)
            expires = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
            conn.execute("INSERT INTO password_resets(token, user_id, expires_at) VALUES (?, ?, ?)",
                         (token, user["id"], expires))
            conn.commit()
            link = base_url() + url_for("reset_password", token=token)
            ul = {"pref_lang": user["lang"]}
            mailer.send(user["email"], tr(ul, "Reset your password"),
                        tr(ul, "Hello %(name)s,\n\nopen this link to choose a new password (valid for 2 hours):\n%(link)s\n",
                          name=user["name"], link=link))
        flash(_("If an account with this address exists, we have sent a reset link."), "info")
        return redirect(url_for("login"))
    return render_template("forgot.html")


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    conn = get_db()
    row = conn.execute("SELECT * FROM password_resets WHERE token = ? AND expires_at > ?",
                       (token, now_iso())).fetchone()
    if row is None:
        flash(_("This link is invalid or has expired."), "error")
        return redirect(url_for("forgot"))
    if request.method == "POST":
        pw = request.form.get("password", "")
        if len(pw) < 8:
            flash(_("The password must be at least 8 characters long."), "error")
        elif pw != request.form.get("password2", ""):
            flash(_("The passwords do not match."), "error")
        else:
            conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                         (generate_password_hash(pw), row["user_id"]))
            conn.execute("DELETE FROM password_resets WHERE user_id = ?", (row["user_id"],))
            conn.commit()
            flash(_("Your password has been changed. You can log in now."), "success")
            return redirect(url_for("login"))
    return render_template("reset.html")


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    conn = get_db()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "profile":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            if not name or not EMAIL_RE.match(email):
                flash(_("Please enter a valid name and e-mail address."), "error")
            else:
                try:
                    conn.execute("UPDATE users SET name = ?, email = ? WHERE id = ?", (name, email, g.user["id"]))
                    conn.commit()
                    flash(_("Saved."), "success")
                except sqlite3.IntegrityError:
                    flash(_("An account with this e-mail address already exists."), "error")
        elif action == "password":
            if not check_password_hash(g.user["password_hash"], request.form.get("current", "")):
                flash(_("The current password is wrong."), "error")
            elif len(request.form.get("password", "")) < 8:
                flash(_("The password must be at least 8 characters long."), "error")
            elif request.form.get("password") != request.form.get("password2"):
                flash(_("The passwords do not match."), "error")
            else:
                conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                             (generate_password_hash(request.form["password"]), g.user["id"]))
                conn.commit()
                flash(_("Your password has been changed."), "success")
        elif action == "delete":
            if not check_password_hash(g.user["password_hash"], request.form.get("current", "")):
                flash(_("The current password is wrong."), "error")
            else:
                delete_user(g.user["id"])
                session.clear()
                flash(_("Your account has been deleted."), "info")
                return redirect(url_for("index"))
        return redirect(url_for("account"))
    return render_template("account.html")


def delete_user(uid):
    """Delete a user but keep their memberships as guest entries so draws stay intact."""
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if not u:
        return
    conn.execute("UPDATE memberships SET guest_name = ?, guest_email = NULL, user_id = NULL WHERE user_id = ?",
                 (u["name"], uid))
    conn.execute("DELETE FROM users WHERE id = ?", (uid,))
    conn.commit()


# --------------------------------------------------------------------------- groups

def _group_form_values(form):
    jm = form.get("join_mode", "approval")
    return dict(
        name=form.get("name", "").strip()[:120],
        description=form.get("description", "").strip()[:4000],
        budget=form.get("budget", "").strip()[:60],
        exchange_date=form.get("exchange_date", "").strip()[:40],
        join_mode=jm if jm in ("open", "approval", "closed") else "approval",
        listed=1 if form.get("listed") else 0,
        guest_join=1 if form.get("guest_join") else 0,
        single_cycle=1 if form.get("single_cycle") else 0,
        remind_days=",".join(str(d) for d in reminders.parse_days(
            form.get("remind_days") or f"{form.get('remind_1', '')},{form.get('remind_2', '')}")[:2]),
        auto_nudge=1 if form.get("auto_nudge") else 0,
    )


@app.route("/groups/new", methods=["GET", "POST"])
@login_required
def group_new():
    if g.settings["group_creation"] == "admins" and not g.user["is_admin"]:
        flash(_("Only administrators can create groups."), "error")
        return redirect(url_for("index"))
    if request.method == "POST":
        v = _group_form_values(request.form)
        if not v["name"]:
            flash(_("Please enter a name for the group."), "error")
            return render_template("group_new.html", grp=v)
        conn = get_db()
        cur = conn.execute(
            """INSERT INTO groups(name, description, budget, exchange_date, join_mode, listed,
                                  guest_join, single_cycle, remind_days, auto_nudge, invite_code)
               VALUES (:name, :description, :budget, :exchange_date, :join_mode, :listed,
                       :guest_join, :single_cycle, :remind_days, :auto_nudge, :invite_code)""",
            dict(v, invite_code=secrets.token_urlsafe(9)))
        gid = cur.lastrowid
        conn.execute(
            "INSERT INTO memberships(group_id, user_id, role, status, participates, token) VALUES (?, ?, 'master', 'active', ?, ?)",
            (gid, g.user["id"], 1 if request.form.get("participate") else 0, new_token()))
        conn.commit()
        flash(_("Group created. You are the Wichtelmaster."), "success")
        return redirect(url_for("group_manage", gid=gid))
    defaults = dict(name="", description="", budget="", exchange_date="", join_mode="approval",
                    listed=1, guest_join=0, single_cycle=0, remind_days="7,1", auto_nudge=1)
    return render_template("group_new.html", grp=defaults)


@app.route("/i/<code>")
def invite(code):
    grp = get_db().execute("SELECT * FROM groups WHERE invite_code = ?", (code,)).fetchone()
    if grp is None:
        abort(404)
    invited = session.get("invited", [])
    if grp["id"] not in invited:
        session["invited"] = (invited + [grp["id"]])[-50:]
    return redirect(url_for("group_view", gid=grp["id"]))


@app.route("/groups/<int:gid>")
def group_view(gid):
    grp = get_group(gid)
    mem = my_membership(gid)
    if not can_view(grp, mem):
        abort(404)
    members = members_of(gid, "active")
    show_names = mem is not None and mem["status"] == "active" or can_manage(grp, mem)
    ctx = membership_context(mem) if mem and mem["status"] == "active" else None
    prev = previous_wishlists(g.user["id"]) if g.user and not mem else []
    return render_template("group.html", grp=grp, mem=mem, members=members, show_names=show_names,
                           manage=can_manage(grp, mem), ctx=ctx, prev_wishlists=prev,
                           masters=masters_of(gid))


def _join_allowed(grp):
    if grp["status"] != "open":
        flash(_("The draw has already happened – joining is no longer possible."), "error")
        return False
    if grp["join_mode"] == "closed":
        flash(_("This group does not accept new members."), "error")
        return False
    return True


def _after_join(grp, mem_id, name, email):
    status = "active" if grp["join_mode"] == "open" else "pending"
    if status == "pending":
        notify_masters(grp, "New join request for %(group)s",
                       "%(name)s would like to join %(group)s.\n\nManage the group: %(link)s\n",
                       name=name, group=grp["name"], link=base_url() + url_for("group_manage", gid=grp["id"]))
        flash(_("Your request has been sent to the Wichtelmaster."), "info")
    else:
        flash(_("You joined the group!"), "success")
    return status


@app.route("/groups/<int:gid>/join", methods=["POST"])
@login_required
def group_join(gid):
    grp = get_group(gid)
    if not can_view(grp) or my_membership(gid):
        return redirect(url_for("group_view", gid=gid))
    if _join_allowed(grp):
        status = _after_join(grp, None, g.user["name"], g.user["email"])
        get_db().execute(
            "INSERT INTO memberships(group_id, user_id, status, wishlist, token) VALUES (?, ?, ?, ?, ?)",
            (gid, g.user["id"], status, request.form.get("wishlist", "")[:5000], new_token()))
        get_db().commit()
    return redirect(url_for("group_view", gid=gid))


@app.route("/groups/<int:gid>/join-guest", methods=["POST"])
def group_join_guest(gid):
    grp = get_group(gid)
    if not can_view(grp) or not grp["guest_join"]:
        abort(404)
    name = request.form.get("name", "").strip()[:80]
    email = request.form.get("email", "").strip().lower()[:200]
    if not name:
        flash(_("Please enter your name."), "error")
        return redirect(url_for("group_view", gid=gid))
    if email and not EMAIL_RE.match(email):
        flash(_("Please enter a valid e-mail address."), "error")
        return redirect(url_for("group_view", gid=gid))
    if not _join_allowed(grp):
        return redirect(url_for("group_view", gid=gid))
    status = _after_join(grp, None, name, email)
    token = new_token()
    get_db().execute(
        "INSERT INTO memberships(group_id, guest_name, guest_email, status, wishlist, token, lang) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (gid, name, email or None, status, request.form.get("wishlist", "")[:5000], token, g.lang))
    get_db().commit()
    if email:
        mailer.send(email, _("Your personal link for %(group)s", group=grp["name"]),
                    _("Hello %(name)s,\n\nthis is your personal, secret link for the Wichtel group \"%(group)s\". "
                      "Keep it safe – you will see whom you have drawn here:\n%(link)s\n",
                      name=name, group=grp["name"], link=personal_link(token)))
    session.setdefault("my_tokens", [])
    session["my_tokens"] = (session["my_tokens"] + [token])[-20:]
    if email and mailer.configured():
        flash(_("Bookmark this page! It is your personal secret link – we have also sent it to %(email)s.", email=email), "info")
    else:
        flash(_("Bookmark this page! It is your personal secret link."), "info")
    return redirect(url_for("personal", token=token))


@app.route("/groups/<int:gid>/leave", methods=["POST"])
@login_required
def group_leave(gid):
    grp = get_group(gid)
    mem = my_membership(gid)
    if mem:
        if grp["status"] == "drawn":
            flash(_("You cannot leave after the draw. Ask the Wichtelmaster to reset the draw."), "error")
        elif mem["role"] == "master" and len(masters_of(gid)) <= 1:
            flash(_("You are the only Wichtelmaster. Appoint another one first or delete the group."), "error")
        else:
            get_db().execute("DELETE FROM memberships WHERE id = ?", (mem["id"],))
            get_db().commit()
            flash(_("You left the group."), "info")
    return redirect(url_for("group_view", gid=gid) if grp["listed"] else url_for("index"))


# --------------------------------------------------------------------------- personal (secret link) pages

def _mem_by_token(token):
    mem = get_db().execute(MEMBER_SQL + " WHERE m.token = ?", (token,)).fetchone()
    if mem is None:
        gone = get_db().execute("SELECT * FROM removed_links WHERE token = ?", (token,)).fetchone()
        if gone is not None:
            if request.method != "GET" or request.path.endswith("/messages"):
                abort(410)
            abort(make_response(render_template("removed.html", gone=gone, grp=get_group(gone["group_id"])), 410))
        abort(404)
    return mem


@app.route("/p/<token>")
def personal(token):
    mem = _mem_by_token(token)
    return render_template("personal.html", ctx=membership_context(mem))


@app.route("/p/<token>/wishlist", methods=["POST"])
def personal_wishlist(token):
    mem = _mem_by_token(token)
    get_db().execute("UPDATE memberships SET wishlist = ? WHERE id = ?",
                     (request.form.get("wishlist", "")[:5000], mem["id"]))
    get_db().commit()
    if request.form.get("autosave"):  # background save from app.js (fetch / sendBeacon)
        return {"ok": True}
    flash(_("Wishlist saved."), "success")
    return redirect(safe_next(url_for("personal", token=token)))


@app.route("/p/<token>/reveal", methods=["POST"])
def personal_reveal(token):
    mem = _mem_by_token(token)
    get_db().execute("UPDATE assignments SET viewed_at = COALESCE(viewed_at, ?) WHERE giver_id = ?",
                     (now_iso(), mem["id"]))
    get_db().commit()
    return redirect(safe_next(url_for("personal", token=token)) + "#draw")


@app.route("/p/<token>/message", methods=["POST"])
def personal_message(token):
    mem = _mem_by_token(token)
    conn = get_db()
    body = request.form.get("body", "").strip()[:2000]
    role = request.form.get("as")
    if body and role in ("santa", "giftee"):
        if role == "santa":
            a = conn.execute("SELECT * FROM assignments WHERE giver_id = ?", (mem["id"],)).fetchone()
            other_id = a["receiver_id"] if a else None
        else:
            a = conn.execute("SELECT * FROM assignments WHERE receiver_id = ?", (mem["id"],)).fetchone()
            other_id = a["giver_id"] if a else None
        if a:
            # one notification per burst: skip it if this sender already wrote the last message < 15 min ago
            prev = conn.execute(
                """SELECT sender, created_at > datetime('now', '-15 minutes') AS recent
                   FROM messages WHERE giver_id = ? ORDER BY id DESC LIMIT 1""", (a["giver_id"],)).fetchone()
            notify = not (prev and prev["sender"] == role and prev["recent"])
            conn.execute("INSERT INTO messages(giver_id, sender, body) VALUES (?, ?, ?)",
                         (a["giver_id"], role, body))
            conn.commit()
            other = get_member(other_id)
            if notify and other["email"]:
                grp = get_group(mem["group_id"])
                who = tr(other, "your Wichtel") if role == "santa" else tr(other, "the person you are gifting")
                # no message text in the mail: keeps it private and avoids user-written links that trip spam filters
                mailer.send(other["email"], tr(other, "New message in %(group)s", group=grp["name"]),
                            tr(other, "Hello %(name)s,\n\nyou have a new anonymous message from %(who)s in the Wichtel group \"%(group)s\".\n\nRead and reply here:\n%(link)s\n",
                               name=other["name"], who=who, group=grp["name"], link=personal_link(other["token"])))
            if request.form.get("ajax"):
                return {"ok": True}
            flash(_("Message sent."), "success")
    if request.form.get("ajax"):
        return {"ok": False}, 400
    return redirect(safe_next(url_for("personal", token=token)) + "#chat")


@app.route("/p/<token>/messages")
def personal_messages(token):
    """Both anonymous conversations as JSON, polled by app.js so new messages appear without reloading."""
    ctx = membership_context(_mem_by_token(token))

    def pack(rows, me):
        return [dict(id=r["id"], mine=r["sender"] == me, html=str(linkify(r["body"])), time=r["created_at"][:16])
                for r in rows]
    return {"santa": pack(ctx["msgs_santa"], "santa"), "giftee": pack(ctx["msgs_giftee"], "giftee")}


# --------------------------------------------------------------------------- group management (wichtelmaster)

def _manage_guard(gid):
    grp = get_group(gid)
    if not can_manage(grp):
        abort(403)
    return grp


@app.route("/groups/<int:gid>/manage")
@login_required
def group_manage(gid):
    grp = _manage_guard(gid)
    conn = get_db()
    members = members_of(gid)
    active = [m for m in members if m["status"] == "active"]
    pending = [m for m in members if m["status"] == "pending"]
    forbidden = conn.execute(
        """SELECT f.id, COALESCE(ug.name, mg.guest_name) AS giver, COALESCE(ur.name, mr.guest_name) AS receiver
           FROM forbidden_pairs f
           JOIN memberships mg ON mg.id = f.giver_id LEFT JOIN users ug ON ug.id = mg.user_id
           JOIN memberships mr ON mr.id = f.receiver_id LEFT JOIN users ur ON ur.id = mr.user_id
           WHERE f.group_id = ? ORDER BY giver, receiver""", (gid,)).fetchall()
    viewed = {r["giver_id"]: r["viewed_at"] for r in
              conn.execute("SELECT giver_id, viewed_at FROM assignments WHERE group_id = ?", (gid,))}
    invite_link = base_url() + url_for("invite", code=grp["invite_code"])
    links = {m["id"]: personal_link(m["token"]) for m in members}
    return render_template("manage.html", grp=grp, active=active, pending=pending, forbidden=forbidden,
                           viewed=viewed, invite_link=invite_link, links=links,
                           n_participants=sum(1 for m in active if m["participates"]),
                           n_unviewed=sum(1 for m in reminders.unviewed_members(conn, gid) if m["email"]),
                           n_nowish=sum(1 for m in reminders.empty_wishlist_members(conn, gid) if m["email"]))


@app.route("/groups/<int:gid>/settings", methods=["POST"])
@login_required
def group_settings(gid):
    grp = _manage_guard(gid)
    v = _group_form_values(request.form)
    if not v["name"]:
        flash(_("Please enter a name for the group."), "error")
    else:
        get_db().execute(
            """UPDATE groups SET name=:name, description=:description, budget=:budget,
               exchange_date=:exchange_date, join_mode=:join_mode, listed=:listed,
               guest_join=:guest_join, single_cycle=:single_cycle, remind_days=:remind_days,
               auto_nudge=:auto_nudge WHERE id=:id""", dict(v, id=gid))
        if request.form.get("new_invite"):
            get_db().execute("UPDATE groups SET invite_code = ? WHERE id = ?", (secrets.token_urlsafe(9), gid))
        get_db().commit()
        flash(_("Settings saved."), "success")
    return redirect(url_for("group_manage", gid=grp["id"]))


@app.route("/groups/<int:gid>/members/<int:mid>/<action>", methods=["POST"])
@login_required
def member_action(gid, mid, action):
    grp = _manage_guard(gid)
    conn = get_db()
    m = get_member(mid)
    if m is None or m["group_id"] != gid:
        abort(404)
    locked = grp["status"] == "drawn"
    if action in ("approve", "reject", "remove", "participates") and locked:
        flash(_("Not possible after the draw. Reset the draw first."), "error")
    elif action == "approve":
        conn.execute("UPDATE memberships SET status = 'active' WHERE id = ?", (mid,))
        mailer.send(m["email"], tr(m, "You have been accepted into %(group)s", group=grp["name"]),
                    tr(m, "Hello %(name)s,\n\nthe Wichtelmaster accepted you into \"%(group)s\".\n\n%(link)s\n",
                      name=m["name"], group=grp["name"], link=personal_link(m["token"])))
        flash(_("%(name)s has been accepted.", name=m["name"]), "success")
    elif action in ("reject", "remove"):
        if m["role"] == "master" and len(masters_of(gid)) <= 1:
            flash(_("The last Wichtelmaster cannot be removed."), "error")
        else:
            reason = "declined" if m["status"] == "pending" else "removed"
            conn.execute("INSERT OR REPLACE INTO removed_links(token, group_id, name, reason) VALUES (?, ?, ?, ?)",
                         (m["token"], gid, m["name"], reason))
            conn.execute("DELETE FROM memberships WHERE id = ?", (mid,))
            flash(_("%(name)s has been removed.", name=m["name"]), "info")
    elif action == "participates":
        conn.execute("UPDATE memberships SET participates = 1 - participates WHERE id = ?", (mid,))
    elif action == "promote":
        if m["user_id"] is None:
            flash(_("Only members with an account can become Wichtelmaster."), "error")
        else:
            conn.execute("UPDATE memberships SET role = 'master', status = 'active' WHERE id = ?", (mid,))
    elif action == "demote":
        if len(masters_of(gid)) <= 1:
            flash(_("The last Wichtelmaster cannot be removed."), "error")
        else:
            conn.execute("UPDATE memberships SET role = 'member' WHERE id = ?", (mid,))
    elif action == "newlink":
        conn.execute("UPDATE memberships SET token = ? WHERE id = ?", (new_token(), mid))
        flash(_("A new personal link was created; the old one no longer works."), "info")
    else:
        abort(400)
    conn.commit()
    return redirect(url_for("group_manage", gid=gid) + "#members")


@app.route("/groups/<int:gid>/guests", methods=["POST"])
@login_required
def add_guest(gid):
    grp = _manage_guard(gid)
    if grp["status"] == "drawn":
        flash(_("Not possible after the draw. Reset the draw first."), "error")
        return redirect(url_for("group_manage", gid=gid))
    names = [n.strip()[:80] for n in request.form.get("names", "").splitlines() if n.strip()]
    conn = get_db()
    for line in names:
        # "Name <mail@example.com>" or "Name, mail@example.com" or just "Name"
        email = None
        mt = re.search(r"[<,;]\s*([^<>,;\s]+@[^<>,;\s]+)\s*>?\s*$", line)
        if mt:
            email = mt.group(1).lower()
            line = line[:mt.start()].strip()
        conn.execute(
            "INSERT INTO memberships(group_id, guest_name, guest_email, status, token) VALUES (?, ?, ?, 'active', ?)",
            (gid, line, email, new_token()))
    conn.commit()
    if names:
        flash(_("%(n)s participant(s) added.", n=len(names)), "success")
    return redirect(url_for("group_manage", gid=gid) + "#members")


@app.route("/groups/<int:gid>/forbidden", methods=["POST"])
@login_required
def add_forbidden(gid):
    _manage_guard(gid)
    conn = get_db()
    try:
        a, b = int(request.form["giver"]), int(request.form["receiver"])
    except (KeyError, ValueError):
        abort(400)
    ids = {m["id"] for m in members_of(gid)}
    if a == b or a not in ids or b not in ids:
        flash(_("Please choose two different people."), "error")
    else:
        pairs = [(a, b), (b, a)] if request.form.get("mutual") else [(a, b)]
        for x, y in pairs:
            conn.execute("INSERT OR IGNORE INTO forbidden_pairs(group_id, giver_id, receiver_id) VALUES (?, ?, ?)",
                         (gid, x, y))
        conn.commit()
        flash(_("Exclusion saved. It applies to the next draw."), "success")
    return redirect(url_for("group_manage", gid=gid) + "#forbidden")


@app.route("/groups/<int:gid>/forbidden/<int:fid>/delete", methods=["POST"])
@login_required
def delete_forbidden(gid, fid):
    _manage_guard(gid)
    get_db().execute("DELETE FROM forbidden_pairs WHERE id = ? AND group_id = ?", (fid, gid))
    get_db().commit()
    return redirect(url_for("group_manage", gid=gid) + "#forbidden")


def _draw_mails(grp, participants):
    batch = []
    for m in participants:
        batch.append((m["email"], tr(m, "The Wichtel draw for %(group)s is done!", group=grp["name"]),
                      tr(m, "Hello %(name)s,\n\nthe names for \"%(group)s\" have been drawn. "
                        "Open your personal, secret link to see whom you will surprise:\n%(link)s\n\n"
                        "Budget: %(budget)s\nDate: %(date)s\n\nDo not share this link!\n",
                        name=m["name"], group=grp["name"], link=personal_link(m["token"]),
                        budget=grp["budget"] or "-",
                        date=reminders.fmt_date(grp["exchange_date"], reminders.member_lang(m)))))
    return mailer.send_many(batch)


@app.route("/groups/<int:gid>/draw", methods=["POST"])
@login_required
def group_draw(gid):
    grp = _manage_guard(gid)
    conn = get_db()
    if grp["status"] == "drawn":
        flash(_("The draw has already happened."), "error")
        return redirect(url_for("group_manage", gid=gid))
    participants = [m for m in members_of(gid, "active") if m["participates"]]
    ids = [m["id"] for m in participants]
    forbidden = {(r["giver_id"], r["receiver_id"]) for r in
                 conn.execute("SELECT giver_id, receiver_id FROM forbidden_pairs WHERE group_id = ?", (gid,))}
    try:
        result = draw_assignments(ids, forbidden, single_cycle=bool(grp["single_cycle"]))
    except DrawError as e:
        if str(e) == "not_enough":
            flash(_("At least 2 participants are needed (3 or more recommended)."), "error")
        else:
            flash(_("No valid draw is possible with these exclusions. Please remove some exclusions."), "error")
        return redirect(url_for("group_manage", gid=gid))
    conn.execute("DELETE FROM assignments WHERE group_id = ?", (gid,))
    conn.executemany("INSERT INTO assignments(giver_id, group_id, receiver_id) VALUES (?, ?, ?)",
                     [(a, gid, b) for a, b in result.items()])
    conn.execute("UPDATE groups SET status = 'drawn', drawn_at = ? WHERE id = ?", (now_iso(), gid))
    conn.commit()
    if _draw_mails(grp, participants):
        flash(_("Names drawn! Everyone with an e-mail address is being notified."), "success")
    else:
        flash(_("Names drawn! Now send everyone their personal link."), "success")
    return redirect(url_for("group_manage", gid=gid))


@app.route("/groups/<int:gid>/reset", methods=["POST"])
@login_required
def group_reset(gid):
    _manage_guard(gid)
    conn = get_db()
    conn.execute("DELETE FROM messages WHERE giver_id IN (SELECT id FROM memberships WHERE group_id = ?)", (gid,))
    conn.execute("DELETE FROM assignments WHERE group_id = ?", (gid,))
    conn.execute("UPDATE groups SET status = 'open', drawn_at = NULL WHERE id = ?", (gid,))
    conn.commit()
    flash(_("The draw has been reset."), "info")
    return redirect(url_for("group_manage", gid=gid))


@app.route("/groups/<int:gid>/notify", methods=["POST"])
@login_required
def group_notify(gid):
    grp = _manage_guard(gid)
    participants = [m for m in members_of(gid, "active") if m["participates"]]
    if grp["status"] == "drawn":
        ok = _draw_mails(grp, participants)
    else:
        ok = mailer.send_many([(m["email"], tr(m, "Your personal link for %(group)s", group=grp["name"]),
                                tr(m, "Hello %(name)s,\n\nthis is your personal, secret link for the Wichtel group \"%(group)s\". "
                                  "Keep it safe – you will see whom you have drawn here:\n%(link)s\n",
                                  name=m["name"], group=grp["name"], link=personal_link(m["token"])))
                               for m in participants])
    flash(_("E-mails are being sent.") if ok else _("E-mail is not configured or nobody has an address."),
          "success" if ok else "error")
    return redirect(url_for("group_manage", gid=gid))


@app.route("/groups/<int:gid>/remind/<kind>", methods=["POST"])
@login_required
def group_remind(gid, kind):
    grp = _manage_guard(gid)
    if kind not in ("unviewed", "wishlist"):
        abort(400)
    if not mailer.configured():
        flash(_("E-mail is not configured or nobody has an address."), "error")
    else:
        n = reminders.send_manual(get_db(), grp, kind, base_url())
        flash(_("%(n)s reminder(s) are being sent.", n=n), "success" if n else "info")
    return redirect(url_for("group_manage", gid=gid))


@app.route("/groups/<int:gid>/delete", methods=["POST"])
@login_required
def group_delete(gid):
    grp = _manage_guard(gid)
    if request.form.get("confirm_name", "").strip() != grp["name"]:
        flash(_("Please type the group name to confirm."), "error")
        return redirect(url_for("group_manage", gid=gid))
    get_db().execute("DELETE FROM groups WHERE id = ?", (gid,))
    get_db().commit()
    flash(_("Group deleted."), "info")
    return redirect(url_for("admin_groups") if g.user["is_admin"] else url_for("index"))


# --------------------------------------------------------------------------- site admin

@app.route("/admin", methods=["GET", "POST"])
@admin_required
def admin_index():
    conn = get_db()
    if request.method == "POST":
        dbm.set_setting(conn, "site_title", request.form.get("site_title", "Wichtel").strip()[:60] or "Wichtel")
        dbm.set_setting(conn, "registration_open", "1" if request.form.get("registration_open") else "0")
        dbm.set_setting(conn, "public_list", "1" if request.form.get("public_list") else "0")
        gc = request.form.get("group_creation")
        dbm.set_setting(conn, "group_creation", gc if gc in ("all", "admins") else "all")
        conn.commit()
        flash(_("Settings saved."), "success")
        return redirect(url_for("admin_index"))
    stats = dict(
        users=conn.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        groups=conn.execute("SELECT COUNT(*) FROM groups").fetchone()[0],
        drawn=conn.execute("SELECT COUNT(*) FROM groups WHERE status = 'drawn'").fetchone()[0],
        members=conn.execute("SELECT COUNT(*) FROM memberships WHERE status = 'active'").fetchone()[0],
    )
    return render_template("admin_index.html", stats=stats)


@app.route("/admin/users")
@admin_required
def admin_users():
    q = request.args.get("q", "").strip()
    sql = """SELECT u.*, (SELECT COUNT(*) FROM memberships m WHERE m.user_id = u.id) AS n_groups FROM users u"""
    args = []
    if q:
        sql += " WHERE u.name LIKE ? OR u.email LIKE ?"
        args = [f"%{q}%", f"%{q}%"]
    users = get_db().execute(sql + " ORDER BY u.name COLLATE NOCASE", args).fetchall()
    return render_template("admin_users.html", users=users, q=q)


@app.route("/admin/users/<int:uid>", methods=["GET", "POST"])
@admin_required
def admin_user_edit(uid):
    conn = get_db()
    u = conn.execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
    if u is None:
        abort(404)
    if request.method == "POST":
        if request.form.get("action") == "delete":
            if uid == g.user["id"]:
                flash(_("You cannot delete yourself here."), "error")
            else:
                delete_user(uid)
                flash(_("User deleted."), "info")
                return redirect(url_for("admin_users"))
        else:
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            is_admin = 1 if request.form.get("is_admin") else 0
            if uid == g.user["id"]:
                is_admin = 1  # do not lock yourself out
            if not name or not EMAIL_RE.match(email):
                flash(_("Please enter a valid name and e-mail address."), "error")
            else:
                try:
                    conn.execute("UPDATE users SET name = ?, email = ?, is_admin = ? WHERE id = ?",
                                 (name, email, is_admin, uid))
                    pw = request.form.get("new_password", "")
                    if pw:
                        if len(pw) < 8:
                            raise ValueError
                        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                                     (generate_password_hash(pw), uid))
                    conn.commit()
                    flash(_("Saved."), "success")
                except sqlite3.IntegrityError:
                    conn.rollback()
                    flash(_("An account with this e-mail address already exists."), "error")
                except ValueError:
                    conn.rollback()
                    flash(_("The password must be at least 8 characters long."), "error")
        return redirect(url_for("admin_user_edit", uid=uid))
    groups = conn.execute(
        """SELECT gr.id, gr.name, gr.status, m.role, m.status AS my_status FROM memberships m
           JOIN groups gr ON gr.id = m.group_id WHERE m.user_id = ? ORDER BY gr.name""", (uid,)).fetchall()
    return render_template("admin_user.html", u=u, groups=groups)


@app.route("/admin/groups")
@admin_required
def admin_groups():
    groups = get_db().execute(
        """SELECT gr.*,
             (SELECT COUNT(*) FROM memberships m WHERE m.group_id = gr.id AND m.status = 'active') AS n_members,
             (SELECT COUNT(*) FROM memberships m WHERE m.group_id = gr.id AND m.status = 'pending') AS n_pending,
             (SELECT GROUP_CONCAT(COALESCE(u.name, m.guest_name), ', ') FROM memberships m
                LEFT JOIN users u ON u.id = m.user_id WHERE m.group_id = gr.id AND m.role = 'master') AS masters
           FROM groups gr ORDER BY gr.created_at DESC""").fetchall()
    return render_template("admin_groups.html", groups=groups)


@app.route("/admin/test-mail", methods=["POST"])
@admin_required
def admin_test_mail():
    err = mailer.send_test(g.user["email"])
    if err:
        flash(_("Sending failed: %(error)s", error=err), "error")
    else:
        flash(_("Test e-mail sent to %(email)s.", email=g.user["email"]), "success")
    return redirect(url_for("admin_index"))


@app.route("/healthz")
def healthz():
    get_db().execute("SELECT 1")
    return "ok"


@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(400)
def _error(e):
    return render_template("error.html", error=e), e.code


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1", port=int(os.environ.get("PORT", "8000")))
