"""SQLite storage for M+ sessions and signups."""
import os
import sqlite3
import time
from contextlib import contextmanager

ROLES = ("tank", "healer", "dps", "tentative")

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id    INTEGER NOT NULL,
    channel_id  INTEGER NOT NULL,
    message_id  INTEGER,
    creator_id  INTEGER NOT NULL,
    title       TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    key_level   TEXT,
    notes       TEXT,
    allowed_specs TEXT,
    reminded    INTEGER NOT NULL DEFAULT 0,
    cancelled   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS signups (
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL,
    role        TEXT NOT NULL,
    spec        TEXT,
    signed_at   REAL NOT NULL,
    PRIMARY KEY (session_id, user_id)
);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            cols = {r["name"] for r in c.execute("PRAGMA table_info(signups)")}
            if "spec" not in cols:  # upgrade databases made before specs existed
                c.execute("ALTER TABLE signups ADD COLUMN spec TEXT")
            cols = {r["name"] for r in c.execute("PRAGMA table_info(sessions)")}
            if "allowed_specs" not in cols:
                c.execute("ALTER TABLE sessions ADD COLUMN allowed_specs TEXT")

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    # ---- sessions -------------------------------------------------------
    def create_session(self, guild_id, channel_id, creator_id, title, start_ts, key_level, notes,
                       allowed_specs=None) -> int:
        """allowed_specs: list of spec keys, or None for every spec."""
        with self._conn() as c:
            cur = c.execute(
                "INSERT INTO sessions (guild_id, channel_id, creator_id, title, start_ts, key_level, notes,"
                " allowed_specs) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (guild_id, channel_id, creator_id, title, start_ts, key_level, notes,
                 ",".join(allowed_specs) if allowed_specs else None),
            )
            return cur.lastrowid

    def set_message(self, session_id, message_id):
        with self._conn() as c:
            c.execute("UPDATE sessions SET message_id = ? WHERE id = ?", (message_id, session_id))

    def get_session(self, session_id):
        with self._conn() as c:
            return c.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()

    def upcoming(self, guild_id):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM sessions WHERE guild_id = ? AND cancelled = 0 AND start_ts > ?"
                " ORDER BY start_ts",
                (guild_id, int(time.time()) - 3600),
            ).fetchall()

    def cancel(self, session_id):
        with self._conn() as c:
            c.execute("UPDATE sessions SET cancelled = 1 WHERE id = ?", (session_id,))

    def due_reminders(self, window_seconds):
        now = int(time.time())
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM sessions WHERE cancelled = 0 AND reminded = 0"
                " AND start_ts <= ? AND start_ts > ?",
                (now + window_seconds, now - 600),
            ).fetchall()

    def mark_reminded(self, session_id):
        with self._conn() as c:
            c.execute("UPDATE sessions SET reminded = 1 WHERE id = ?", (session_id,))

    # ---- signups --------------------------------------------------------
    def signup(self, session_id, user_id, role, spec=None):
        """Sign up or switch spec. Switching to a different role puts you at the back of that role's queue."""
        assert role in ROLES
        with self._conn() as c:
            c.execute(
                "INSERT INTO signups (session_id, user_id, role, spec, signed_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, user_id) DO UPDATE SET role = excluded.role, spec = excluded.spec,"
                " signed_at = CASE WHEN signups.role = excluded.role THEN signups.signed_at"
                " ELSE excluded.signed_at END",
                (session_id, user_id, role, spec, time.time()),
            )

    def withdraw(self, session_id, user_id) -> bool:
        with self._conn() as c:
            cur = c.execute("DELETE FROM signups WHERE session_id = ? AND user_id = ?", (session_id, user_id))
            return cur.rowcount > 0

    def signups(self, session_id):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM signups WHERE session_id = ? ORDER BY signed_at", (session_id,)
            ).fetchall()
