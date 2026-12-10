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
    full_announced INTEGER NOT NULL DEFAULT 0,
    reminded    INTEGER NOT NULL DEFAULT 0,
    cancelled   INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS proposals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL,
    start_ts    INTEGER NOT NULL,
    UNIQUE (session_id, user_id)
);
CREATE TABLE IF NOT EXISTS proposal_votes (
    proposal_id INTEGER NOT NULL REFERENCES proposals(id) ON DELETE CASCADE,
    user_id     INTEGER NOT NULL,
    vote        INTEGER NOT NULL DEFAULT 1,  -- 1 = works for me, -1 = can't make it
    PRIMARY KEY (proposal_id, user_id)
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
            if "vote" not in {r["name"] for r in c.execute("PRAGMA table_info(proposal_votes)")}:
                c.execute("ALTER TABLE proposal_votes ADD COLUMN vote INTEGER NOT NULL DEFAULT 1")
            if "full_announced" not in cols:
                c.execute("ALTER TABLE sessions ADD COLUMN full_announced INTEGER NOT NULL DEFAULT 0")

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

    def move_message(self, session_id, channel_id, message_id):
        with self._conn() as c:
            c.execute("UPDATE sessions SET channel_id = ?, message_id = ? WHERE id = ?",
                      (channel_id, message_id, session_id))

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

    def set_full_announced(self, session_id, n):
        with self._conn() as c:
            c.execute("UPDATE sessions SET full_announced = ? WHERE id = ?", (n, session_id))

    def mark_reminded(self, session_id):
        with self._conn() as c:
            c.execute("UPDATE sessions SET reminded = 1 WHERE id = ?", (session_id,))

    def reschedule(self, session_id, start_ts):
        """Move a session; clears proposals and re-arms the reminder."""
        with self._conn() as c:
            c.execute("UPDATE sessions SET start_ts = ?, reminded = 0 WHERE id = ?", (start_ts, session_id))
            c.execute("DELETE FROM proposals WHERE session_id = ?", (session_id,))

    # ---- time proposals -------------------------------------------------
    def propose(self, session_id, user_id, start_ts) -> int:
        """One proposal per person per session; a new one replaces their old one (and its votes)."""
        with self._conn() as c:
            c.execute("DELETE FROM proposals WHERE session_id = ? AND user_id = ?", (session_id, user_id))
            pid = c.execute("INSERT INTO proposals (session_id, user_id, start_ts) VALUES (?, ?, ?)",
                            (session_id, user_id, start_ts)).lastrowid
            c.execute("INSERT INTO proposal_votes (proposal_id, user_id) VALUES (?, ?)", (pid, user_id))
            return pid

    def proposals(self, session_id):
        """Proposals in the order they were made, with yes/no counts and who voted what."""
        with self._conn() as c:
            return c.execute(
                "SELECT p.*,"
                " COALESCE(SUM(v.vote = 1), 0) AS yes, COALESCE(SUM(v.vote = -1), 0) AS no,"
                " GROUP_CONCAT(CASE WHEN v.vote = 1 THEN v.user_id END) AS yes_users,"
                " GROUP_CONCAT(CASE WHEN v.vote = -1 THEN v.user_id END) AS no_users"
                " FROM proposals p LEFT JOIN proposal_votes v ON v.proposal_id = p.id"
                " WHERE p.session_id = ? GROUP BY p.id ORDER BY p.id",
                (session_id,),
            ).fetchall()

    def delete_proposal(self, proposal_id):
        with self._conn() as c:
            c.execute("DELETE FROM proposals WHERE id = ?", (proposal_id,))

    def get_proposal(self, proposal_id):
        with self._conn() as c:
            return c.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()

    def set_vote(self, proposal_id, user_id, vote) -> str:
        """vote 1 (works) or -1 (can't). Picking the same vote again clears it.
        Returns 'set' or 'cleared'."""
        with self._conn() as c:
            row = c.execute("SELECT vote FROM proposal_votes WHERE proposal_id = ? AND user_id = ?",
                            (proposal_id, user_id)).fetchone()
            if row and row["vote"] == vote:
                c.execute("DELETE FROM proposal_votes WHERE proposal_id = ? AND user_id = ?", (proposal_id, user_id))
                return "cleared"
            c.execute("INSERT INTO proposal_votes (proposal_id, user_id, vote) VALUES (?, ?, ?)"
                      " ON CONFLICT(proposal_id, user_id) DO UPDATE SET vote = excluded.vote",
                      (proposal_id, user_id, vote))
            return "set"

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
