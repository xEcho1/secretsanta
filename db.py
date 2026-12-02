"""SQLite schema and small helpers."""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE NOT NULL COLLATE NOCASE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    lang TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS groups(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    budget TEXT NOT NULL DEFAULT '',
    exchange_date TEXT NOT NULL DEFAULT '',
    join_mode TEXT NOT NULL DEFAULT 'approval',   -- open | approval | closed
    listed INTEGER NOT NULL DEFAULT 1,             -- shown in the public group list
    guest_join INTEGER NOT NULL DEFAULT 0,         -- people may join without an account
    single_cycle INTEGER NOT NULL DEFAULT 0,       -- draw one big circle A->B->C->A
    status TEXT NOT NULL DEFAULT 'open',           -- open | drawn
    invite_code TEXT UNIQUE NOT NULL,
    drawn_at TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS memberships(
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    guest_name TEXT,
    guest_email TEXT,
    role TEXT NOT NULL DEFAULT 'member',           -- member | master
    status TEXT NOT NULL DEFAULT 'pending',        -- pending | active
    participates INTEGER NOT NULL DEFAULT 1,
    wishlist TEXT NOT NULL DEFAULT '',
    token TEXT UNIQUE NOT NULL,                    -- secret personal link
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_membership_user
    ON memberships(group_id, user_id) WHERE user_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS forbidden_pairs(
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    giver_id INTEGER NOT NULL REFERENCES memberships(id) ON DELETE CASCADE,
    receiver_id INTEGER NOT NULL REFERENCES memberships(id) ON DELETE CASCADE,
    UNIQUE(giver_id, receiver_id)
);

CREATE TABLE IF NOT EXISTS assignments(
    giver_id INTEGER PRIMARY KEY REFERENCES memberships(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    receiver_id INTEGER NOT NULL REFERENCES memberships(id) ON DELETE CASCADE,
    viewed_at TEXT
);

-- anonymous chat between a santa (giver) and their giftee, keyed by the giver
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY,
    giver_id INTEGER NOT NULL REFERENCES memberships(id) ON DELETE CASCADE,
    sender TEXT NOT NULL,                          -- santa | giftee
    body TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- e-mail reminders already sent (prevents duplicates)
CREATE TABLE IF NOT EXISTS reminder_log(
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    member_id INTEGER NOT NULL REFERENCES memberships(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                            -- exchange:<days> | unviewed | wishlist
    sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_reminder_member ON reminder_log(member_id, kind);

-- personal links of people the Wichtelmaster declined/removed, so the link explains what happened instead of a 404
CREATE TABLE IF NOT EXISTS removed_links(
    token TEXT PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    reason TEXT NOT NULL,                          -- declined | removed
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS password_resets(
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "site_title": "Wichtel",
    "registration_open": "1",
    "group_creation": "all",      # all | admins
    "public_list": "1",           # group list visible without login
}


# columns added after the first release: (table, column, definition)
MIGRATIONS = [
    ("groups", "remind_days", "TEXT NOT NULL DEFAULT '7,1'"),
    ("groups", "auto_nudge", "INTEGER NOT NULL DEFAULT 1"),
    ("memberships", "lang", "TEXT"),
]

MEMBER_SQL = """
SELECT m.*, COALESCE(u.name, m.guest_name) AS name,
       COALESCE(u.email, m.guest_email) AS email,
       COALESCE(u.lang, m.lang) AS pref_lang
FROM memberships m LEFT JOIN users u ON u.id = m.user_id
"""


def connect(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init(path):
    conn = connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    for table, col, definition in MIGRATIONS:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {definition}")
    for k, v in DEFAULT_SETTINGS.items():
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    conn.commit()
    conn.close()


def get_settings(conn):
    s = dict(DEFAULT_SETTINGS)
    s.update({r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings")})
    return s


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
