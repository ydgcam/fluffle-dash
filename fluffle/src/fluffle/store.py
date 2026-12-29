"""SQLite persistence for fluffles, members, messages and standing rules."""
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

KINDS = ("status", "request", "outcome", "system")
STATES = ("pending-delivery", "held", "delivered", "dropped")
NO_FLUFFLE = 0  # fluffle_id of messages that belong to no fluffle (switchboard notices)


class FluffleError(Exception):
    pass


class NotAMember(FluffleError):
    pass


class MemberElsewhere(FluffleError):
    pass


class UnknownRecipient(FluffleError):
    pass


class NotHeld(FluffleError):
    pass


@dataclass
class Fluffle:
    id: int
    name: str
    deleted: float | None = None


@dataclass
class Member:
    session_id: str
    name: str
    fluffle_id: int
    joined: float
    left: float | None
    away: float | None = None  # session gone; waiting for the operator to rejoin it (#4)
    cwd: str | None = None  # where the session ran when invited
    pid: int | None = None  # the Claude process the operator invited or rejoined


@dataclass
class Message:
    id: int
    fluffle_id: int
    sender: str
    recipient: str
    kind: str
    body: str
    state: str
    edited_body: str | None
    created: float
    decided: float | None
    reply_to: int | None = None  # the message this one answers (#6)
    decided_by: str | None = None  # None = the operator, "Big Bun" = its delegate (#15)


@dataclass
class Rule:
    id: int
    fluffle_id: int
    sender: str
    recipient: str
    created: float
    revoked: float | None


_SCHEMA = """
CREATE TABLE IF NOT EXISTS crews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    deleted REAL
);
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    name TEXT NOT NULL,
    crew_id INTEGER NOT NULL REFERENCES crews(id),
    joined REAL NOT NULL,
    left REAL,
    away REAL,
    cwd TEXT,
    pid INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS members_active
    ON members(session_id) WHERE left IS NULL;
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    crew_id INTEGER NOT NULL,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    kind TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL,
    edited_body TEXT,
    created REAL NOT NULL,
    decided REAL,
    reply_to INTEGER,
    decided_by TEXT
);
CREATE INDEX IF NOT EXISTS messages_recipient_state ON messages(recipient, state);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    crew_id INTEGER NOT NULL,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    created REAL NOT NULL,
    revoked REAL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

# Tables whose schema name differs from what they hold (the schema predates
# the rename and is kept as is).
_PRUNE_LABELS = {"crews": "fluffles"}
_MEMBER_COLS = "session_id, name, crew_id, joined, left, away, cwd, pid"
_MSG_COLS = "id, crew_id, sender, recipient, kind, body, state, edited_body, created, decided, reply_to, decided_by"
_RULE_COLS = "id, crew_id, sender, recipient, created, revoked"


class Store:
    def __init__(self, path: Path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(str(path))
        self._db.execute("PRAGMA journal_mode=WAL")
        # Message bodies may be sensitive: what an UPDATE or DELETE replaces is
        # overwritten, not left behind in free space (#7).
        self._db.execute("PRAGMA secure_delete=ON")
        self._db.executescript(_SCHEMA)
        self._migrate()
        self._db.commit()
        self._scrub_once()

    def _scrub_once(self) -> None:
        """A db written before secure_delete still holds stale copies of
        replaced bodies in free space: rewrite it once. Runs when fluffled opens
        the db, before it serves. If another process holds the db, try again
        next time."""
        if self._db.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        try:
            self._db.execute("VACUUM")
            self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError:
            return
        self._db.execute("PRAGMA user_version=1")
        self._db.commit()

    def _migrate(self) -> None:
        """Bring a database made by an older fluffled up to the current schema."""
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(crews)")}
        if "deleted" not in cols:
            self._db.execute("ALTER TABLE crews ADD COLUMN deleted REAL")
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(messages)")}
        if "reply_to" not in cols:
            self._db.execute("ALTER TABLE messages ADD COLUMN reply_to INTEGER")
        if "decided_by" not in cols:
            self._db.execute("ALTER TABLE messages ADD COLUMN decided_by TEXT")
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(members)")}
        for col, kind in (("away", "REAL"), ("cwd", "TEXT"), ("pid", "INTEGER")):
            if col not in cols:
                self._db.execute(f"ALTER TABLE members ADD COLUMN {col} {kind}")
        self._rename_legacy_values()

    def _rename_legacy_values(self) -> None:
        """Rows written before the switchboard was renamed carry its old names
        as data: the settings keys for the Big Bun, and the senders recorded for
        the Big Bun and the daemon. Rename them; message bodies stay as written.
        The schema keeps its original table and column names."""
        for old, new in (("bigdog", "bigbun"), ("bigdog_past", "bigbun_past"), ("bigdog_pid", "bigbun_pid")):
            self._db.execute("UPDATE OR IGNORE settings SET key=? WHERE key=?", (new, old))
        for old, new in (("big dog", "Big Bun"), ("crewd", "fluffled")):
            self._db.execute("UPDATE messages SET sender=? WHERE sender=?", (new, old))
            self._db.execute("UPDATE messages SET decided_by=? WHERE decided_by=?", (new, old))

    def close(self) -> None:
        self._db.close()

    # the Big Bun (#13)

    def bigbun(self) -> str | None:
        """The registered Big Bun's session id, or None."""
        row = self._db.execute("SELECT value FROM settings WHERE key='bigbun'").fetchone()
        return row[0] if row else None

    def bigbun_past(self) -> list[str]:
        """Every session id ever registered as the Big Bun, oldest first (the
        current one included). For naming old mail only, never for authorization."""
        row = self._db.execute("SELECT value FROM settings WHERE key='bigbun_past'").fetchone()
        return json.loads(row[0]) if row else []

    def set_bigbun(self, session_id: str) -> None:
        """Register the Big Bun; forgets the pinned process (re-pinned on sight)."""
        past = self.bigbun_past()
        with self._db:
            self._db.execute("INSERT INTO settings(key, value) VALUES ('bigbun', ?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (session_id,))
            self._db.execute("DELETE FROM settings WHERE key='bigbun_pid'")
            if session_id not in past:
                self._db.execute("INSERT INTO settings(key, value) VALUES ('bigbun_past', ?) "
                                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                 (json.dumps(past + [session_id]),))

    def bigbun_pid(self) -> int | None:
        row = self._db.execute("SELECT value FROM settings WHERE key='bigbun_pid'").fetchone()
        return int(row[0]) if row else None

    def set_bigbun_pid(self, pid: int) -> None:
        with self._db:
            self._db.execute("INSERT INTO settings(key, value) VALUES ('bigbun_pid', ?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(pid),))

    def pending_to(self, session_id: str) -> list[Message]:
        """Undelivered messages to `session_id` from any fluffle (the Big Bun is in none)."""
        rows = self._db.execute(
            f"SELECT {_MSG_COLS} FROM messages WHERE recipient=? AND state='pending-delivery' "
            "ORDER BY id", (session_id,)).fetchall()
        return [Message(*r) for r in rows]

    def latest_pending_digest(self, recipient: str, sender: str) -> int | None:
        """The id of the newest undelivered digest from `sender`, in no fluffle, to
        `recipient`, or None."""
        row = self._db.execute(
            "SELECT id FROM messages WHERE recipient=? AND crew_id=? AND sender=? "
            "AND state='pending-delivery' AND substr(body, 1, 15)='[fluffle digest' "
            "ORDER BY id DESC LIMIT 1", (recipient, NO_FLUFFLE, sender)).fetchone()
        return row[0] if row else None

    def move_pending(self, old: str, new: str) -> None:
        with self._db:
            self._db.execute("UPDATE messages SET recipient=? WHERE recipient=? "
                             "AND state='pending-delivery'", (new, old))

    # retention (#7)

    _PRUNE = (
        ("messages", "state IN ('delivered', 'dropped') AND COALESCE(decided, created) < ?"),
        # Notices in no fluffle (a deleted fluffle's) that their session never came
        # back for; the Big Bun's mail is kept.
        ("messages", f"crew_id={NO_FLUFFLE} AND state='pending-delivery' AND created < ? "
                     "AND recipient NOT IN (SELECT value FROM settings WHERE key='bigbun')"),
        ("members", "left IS NOT NULL AND left < ?"),
        ("rules", "revoked IS NOT NULL AND revoked < ?"),
        ("crews", "deleted IS NOT NULL AND deleted < ? "
                  "AND NOT EXISTS (SELECT 1 FROM messages WHERE messages.crew_id = crews.id) "
                  "AND NOT EXISTS (SELECT 1 FROM members WHERE members.crew_id = crews.id)"),
    )

    def prune(self, cutoff: float, batch: int = 500) -> dict[str, int]:
        """Delete finished rows older than `cutoff` (epoch seconds): delivered and
        dropped messages, undelivered notices in no fluffle to anyone but the Big
        Bun, departed members, revoked rules, then deleted fluffles nothing refers
        to any more. Held and other undelivered messages and away members are
        never touched.

        Pruned bodies must not stay readable on disk: secure_delete overwrites
        what is deleted, and a TRUNCATE checkpoint moves those pages into the
        main file and empties the WAL (old page images included). No VACUUM: it
        rewrites the whole db under one lock, and fluffled's own writes would wait
        behind it on the event loop. Every lock here lasts one batch.

        Uses its own connection, so it can run in a worker thread while fluffled's
        connection stays on the event loop's thread.
        """
        counts = {table: 0 for table, _ in self._PRUNE}
        db = sqlite3.connect(str(self.path), timeout=5.0)
        try:
            db.execute("PRAGMA secure_delete=ON")
            for table, where in self._PRUNE:
                while True:
                    with db:
                        cur = db.execute(
                            f"DELETE FROM {table} WHERE id IN "
                            f"(SELECT id FROM {table} WHERE {where} LIMIT ?)", (cutoff, batch))
                    counts[table] += cur.rowcount
                    if cur.rowcount < batch:
                        break
            # Every run, so pages a busy checkpoint left behind last time go too.
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            db.close()
        # The schema keeps its original table name; report it by what it holds.
        return {_PRUNE_LABELS.get(table, table): n for table, n in counts.items()}

    # fluffles

    def create_fluffle(self, name: str) -> Fluffle:
        with self._db:
            cur = self._db.execute("INSERT INTO crews(name) VALUES (?)", (name,))
        return Fluffle(cur.lastrowid, name)

    def fluffles(self) -> list[Fluffle]:
        """Fluffles that have not been deleted."""
        rows = self._db.execute(
            "SELECT id, name, deleted FROM crews WHERE deleted IS NULL ORDER BY id").fetchall()
        return [Fluffle(*r) for r in rows]

    def fluffle(self, fluffle_id: int) -> Fluffle:
        """Any fluffle, deleted ones included (message history still names them)."""
        row = self._db.execute("SELECT id, name, deleted FROM crews WHERE id=?",
                               (fluffle_id,)).fetchone()
        if row is None:
            raise FluffleError(f"no such fluffle: {fluffle_id}")
        return Fluffle(*row)

    def rename_fluffle(self, fluffle_id: int, name: str) -> None:
        with self._db:
            self._db.execute("UPDATE crews SET name=? WHERE id=?", (name, fluffle_id))

    def delete_fluffle(self, fluffle_id: int) -> None:
        """Mark the fluffle deleted: its members leave, its undelivered and held
        messages are dropped, its standing rules are revoked."""
        now = time.time()
        with self._db:
            self._db.execute("UPDATE crews SET deleted=? WHERE id=? AND deleted IS NULL",
                             (now, fluffle_id))
            self._db.execute("UPDATE members SET left=? WHERE crew_id=? AND left IS NULL",
                             (now, fluffle_id))
            self._db.execute(
                "UPDATE messages SET state='dropped', decided=? "
                "WHERE crew_id=? AND state IN ('pending-delivery', 'held')", (now, fluffle_id))
            self._db.execute("UPDATE rules SET revoked=? WHERE crew_id=? AND revoked IS NULL",
                             (now, fluffle_id))

    # members

    def add_member(self, fluffle_id: int, session_id: str, name: str,
                   cwd: str | None = None, pid: int | None = None) -> Member:
        self.fluffle(fluffle_id)
        if self._db.execute(
            "SELECT 1 FROM members WHERE session_id=? AND left IS NULL", (session_id,)
        ).fetchone():
            raise MemberElsewhere(f"session {session_id} is already in a fluffle")
        now = time.time()
        with self._db:
            self._db.execute(
                "INSERT INTO members(session_id, name, crew_id, joined, cwd, pid) "
                "VALUES (?,?,?,?,?,?)",
                (session_id, name, fluffle_id, now, cwd, pid),
            )
        return Member(session_id, name, fluffle_id, now, None, None, cwd, pid)

    def remove_member(self, session_id: str) -> None:
        now = time.time()
        with self._db:
            self._db.execute(
                "UPDATE members SET left=? WHERE session_id=? AND left IS NULL",
                (now, session_id),
            )
            # Also drops undelivered notices in no fluffle to this sid (accepted).
            self._db.execute(
                "UPDATE messages SET state='dropped', decided=? "
                "WHERE (recipient=? OR sender=?) "
                "AND state IN ('pending-delivery', 'held')",
                (now, session_id, session_id),
            )
            self._db.execute(
                "UPDATE rules SET revoked=? "
                "WHERE revoked IS NULL AND (sender=? OR recipient=?)",
                (now, session_id, session_id),
            )

    def rename_member(self, session_id: str, name: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE members SET name=? WHERE session_id=? AND left IS NULL",
                (name, session_id),
            )

    def member(self, session_id: str) -> Member | None:
        """The active membership, else the most recent past one, else None."""
        row = self._db.execute(
            f"SELECT {_MEMBER_COLS} FROM members WHERE session_id=? "
            "ORDER BY left IS NOT NULL, id DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return Member(*row) if row else None

    def members(self, fluffle_id: int) -> list[Member]:
        rows = self._db.execute(
            f"SELECT {_MEMBER_COLS} FROM members WHERE crew_id=? AND left IS NULL ORDER BY id",
            (fluffle_id,),
        ).fetchall()
        return [Member(*r) for r in rows]

    def removed_pairs(self, away_ttl: float | None = None) -> list[tuple[int, str]]:
        """(fluffle id, session id) of every departed membership in a fluffle that has not been deleted. Given the away
        TTL, a member that left only because it stayed away that long (left - away >= away_ttl) is not counted."""
        timed_out = "" if away_ttl is None else " AND NOT (m.away IS NOT NULL AND m.left - m.away >= ?)"
        rows = self._db.execute(
            "SELECT DISTINCT m.crew_id, m.session_id FROM members m JOIN crews c ON c.id=m.crew_id "
            f"WHERE m.left IS NOT NULL AND c.deleted IS NULL{timed_out} ORDER BY m.crew_id, m.session_id",
            () if away_ttl is None else (away_ttl,)).fetchall()
        return [(r[0], r[1]) for r in rows]

    def active_session_ids(self) -> set[str]:
        """Sessions in a fluffle and present (not away)."""
        rows = self._db.execute(
            "SELECT session_id FROM members WHERE left IS NULL AND away IS NULL").fetchall()
        return {r[0] for r in rows}

    def away_members(self) -> list[Member]:
        rows = self._db.execute(
            f"SELECT {_MEMBER_COLS} FROM members WHERE left IS NULL AND away IS NOT NULL "
            "ORDER BY id").fetchall()
        return [Member(*r) for r in rows]

    def mark_away(self, session_id: str) -> None:
        with self._db:
            self._db.execute("UPDATE members SET away=? WHERE session_id=? AND left IS NULL "
                             "AND away IS NULL", (time.time(), session_id))

    def set_pid(self, session_id: str, pid: int | None) -> None:
        with self._db:
            self._db.execute("UPDATE members SET pid=? WHERE session_id=? AND left IS NULL",
                             (pid, session_id))

    def clear_away(self, session_id: str) -> None:
        with self._db:
            self._db.execute("UPDATE members SET away=NULL WHERE session_id=? AND left IS NULL",
                             (session_id,))

    def rebind(self, old: str, new: str) -> None:
        """Move `old`'s active membership, its undelivered and held messages, and
        its live rules to session `new`. Delivered history keeps the old id."""
        with self._db:
            if self._db.execute("SELECT 1 FROM members WHERE session_id=? AND left IS NULL",
                                (new,)).fetchone():
                raise MemberElsewhere(f"session {new} is already in a fluffle")
            self._db.execute("UPDATE members SET session_id=? WHERE session_id=? AND left IS NULL",
                             (new, old))
            for col in ("recipient", "sender"):
                self._db.execute(
                    f"UPDATE messages SET {col}=? WHERE {col}=? "
                    "AND state IN ('pending-delivery', 'held')", (new, old))
            for col in ("sender", "recipient"):
                self._db.execute(f"UPDATE rules SET {col}=? WHERE {col}=? AND revoked IS NULL",
                                 (new, old))

    # messages

    def insert_message(
        self, fluffle_id: int, sender: str, recipient: str, kind: str, body: str, state: str,
        reply_to: int | None = None,
    ) -> Message:
        if kind not in KINDS:
            raise FluffleError(f"bad kind: {kind}")
        if state not in STATES:
            raise FluffleError(f"bad state: {state}")
        now = time.time()
        with self._db:
            cur = self._db.execute(
                "INSERT INTO messages(crew_id, sender, recipient, kind, body, state, created, "
                "reply_to) VALUES (?,?,?,?,?,?,?,?)",
                (fluffle_id, sender, recipient, kind, body, state, now, reply_to),
            )
        return Message(cur.lastrowid, fluffle_id, sender, recipient, kind, body, state, None, now, None,
                       reply_to)

    def message(self, msg_id: int) -> Message:
        row = self._db.execute(
            f"SELECT {_MSG_COLS} FROM messages WHERE id=?", (msg_id,)
        ).fetchone()
        if row is None:
            raise FluffleError(f"no such message: {msg_id}")
        return Message(*row)

    def pending_for(self, session_id: str) -> list[Message]:
        """Undelivered messages to `session_id` from its fluffle while it is present,
        plus notices in no fluffle (e.g. that its fluffle was deleted), which reach it
        whether or not it is in a fluffle."""
        rows = self._db.execute(
            f"SELECT {_MSG_COLS} FROM messages "
            "WHERE recipient=? AND state='pending-delivery' "
            "AND (crew_id=? OR crew_id=(SELECT crew_id FROM members WHERE session_id=? "
            "AND left IS NULL AND away IS NULL)) "
            "ORDER BY id",
            (session_id, NO_FLUFFLE, session_id),
        ).fetchall()
        return [Message(*r) for r in rows]

    def notice_recipients(self) -> set[str]:
        """Sessions with an undelivered notice in no fluffle."""
        rows = self._db.execute(
            "SELECT DISTINCT recipient FROM messages WHERE crew_id=? AND state='pending-delivery'",
            (NO_FLUFFLE,)).fetchall()
        return {r[0] for r in rows}

    def sent_after(self, sender: str, recipient: str, after_id: int) -> bool:
        """Whether `sender` has sent `recipient` any message with an id above `after_id`."""
        row = self._db.execute(
            "SELECT 1 FROM messages WHERE sender=? AND recipient=? AND id>? LIMIT 1",
            (sender, recipient, after_id),
        ).fetchone()
        return row is not None

    def last_notice(self, recipient: str, sender: str, texts: tuple[str, ...]) -> str | None:
        """The body of the latest pending or delivered no-fluffle message from `sender`
        to `recipient` that contains any of `texts`; None when there is none."""
        if not texts:
            return None
        match = " OR ".join("instr(body, ?) > 0" for _ in texts)
        row = self._db.execute(
            "SELECT body FROM messages WHERE recipient=? AND sender=? AND crew_id=? "
            f"AND state IN ('pending-delivery', 'delivered') AND ({match}) ORDER BY id DESC LIMIT 1",
            (recipient, sender, NO_FLUFFLE, *texts),
        ).fetchone()
        return row[0] if row else None

    def mark_delivered(self, ids: list[int]) -> None:
        now = time.time()
        with self._db:
            self._db.executemany(
                "UPDATE messages SET state='delivered', decided=? WHERE id=?",
                [(now, i) for i in ids],
            )

    def held(self) -> list[Message]:
        rows = self._db.execute(
            f"SELECT {_MSG_COLS} FROM messages WHERE state='held' ORDER BY id"
        ).fetchall()
        return [Message(*r) for r in rows]

    def set_state(self, msg_id: int, state: str, edited_body: str | None = None,
                  *, decided_by: str | None) -> Message:
        """Record a decision; `decided_by` (who decided) is written on every call."""
        if state not in STATES:
            raise FluffleError(f"bad state: {state}")
        self.message(msg_id)
        with self._db:
            self._db.execute(
                "UPDATE messages SET state=?, decided=?, decided_by=?, "
                "edited_body=COALESCE(?, edited_body) WHERE id=?",
                (state, time.time(), decided_by, edited_body, msg_id),
            )
        return self.message(msg_id)

    def log(self, fluffle_id: int, limit: int = 200,
            kinds: tuple[str, ...] | None = None) -> list[Message]:
        """The fluffle's last `limit` messages, oldest first; only `kinds` when given."""
        where, args = "crew_id=?", [fluffle_id]
        if kinds is not None:
            where += f" AND kind IN ({','.join('?' * len(kinds))})"
            args.extend(kinds)
        rows = self._db.execute(
            f"SELECT {_MSG_COLS} FROM messages WHERE {where} ORDER BY id DESC LIMIT ?",
            (*args, limit),
        ).fetchall()
        return [Message(*r) for r in reversed(rows)]

    def waiting_count(self) -> int:
        return self._db.execute("SELECT COUNT(*) FROM messages WHERE state='held'").fetchone()[0]

    # rules

    def add_rule(self, fluffle_id: int, sender: str, recipient: str) -> Rule:
        now = time.time()
        with self._db:
            cur = self._db.execute(
                "INSERT INTO rules(crew_id, sender, recipient, created) VALUES (?,?,?,?)",
                (fluffle_id, sender, recipient, now),
            )
        return Rule(cur.lastrowid, fluffle_id, sender, recipient, now, None)

    def revoke_rule(self, rule_id: int) -> None:
        with self._db:
            self._db.execute(
                "UPDATE rules SET revoked=? WHERE id=? AND revoked IS NULL",
                (time.time(), rule_id),
            )

    def rules(self) -> list[Rule]:
        rows = self._db.execute(
            f"SELECT {_RULE_COLS} FROM rules WHERE revoked IS NULL ORDER BY id"
        ).fetchall()
        return [Rule(*r) for r in rows]

    def rule_allows(self, fluffle_id: int, sender: str, recipient: str) -> bool:
        return self._db.execute(
            "SELECT 1 FROM rules WHERE crew_id=? AND sender=? AND recipient=? "
            "AND revoked IS NULL LIMIT 1",
            (fluffle_id, sender, recipient),
        ).fetchone() is not None
