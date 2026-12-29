import time

import pytest

from fluffle import paths
from fluffle.store import MemberElsewhere, Store


def test_member_in_one_fluffle_only(store):
    a = store.create_fluffle("a")
    b = store.create_fluffle("b")
    store.add_member(a.id, "s1", "one")
    with pytest.raises(MemberElsewhere):
        store.add_member(b.id, "s1", "one")
    store.remove_member("s1")
    assert store.add_member(b.id, "s1", "one").fluffle_id == b.id


def test_remove_member_drops_pending_and_rules(store):
    c = store.create_fluffle("c")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    m = store.insert_message(c.id, "s1", "s2", "request", "hi", "pending-delivery")
    store.add_rule(c.id, "s2", "s1")
    store.add_rule(c.id, "s1", "s2")
    store.remove_member("s2")
    assert store.message(m.id).state == "dropped"
    assert store.rules() == []
    assert store.member("s2").left is not None
    assert "s2" not in store.active_session_ids()


def test_rename_member_changes_active_membership_only(store):
    c = store.create_fluffle("c")
    store.add_member(c.id, "s1", "one")
    store.remove_member("s1")
    store.add_member(c.id, "s1", "again")
    store.rename_member("s1", "renamed")
    assert store.member("s1").name == "renamed"
    assert [m.name for m in store.members(c.id)] == ["renamed"]
    old = store._db.execute("SELECT name FROM members WHERE left IS NOT NULL").fetchall()
    assert old == [("one",)]


def test_pending_for_returns_only_undelivered_for_recipient(store):
    c = store.create_fluffle("c")
    for sid in ("s1", "s2", "s3"):
        store.add_member(c.id, sid, sid)
    m1 = store.insert_message(c.id, "s1", "s2", "status", "a", "pending-delivery")
    store.insert_message(c.id, "s1", "s3", "status", "b", "pending-delivery")
    store.insert_message(c.id, "s1", "s2", "request", "c", "held")
    assert [m.id for m in store.pending_for("s2")] == [m1.id]
    store.mark_delivered([m1.id])
    assert store.pending_for("s2") == []
    assert store.message(m1.id).state == "delivered"


def test_rule_allows_exact_pair_only(store):
    c = store.create_fluffle("c")
    d = store.create_fluffle("d")
    r = store.add_rule(c.id, "s1", "s2")
    assert store.rule_allows(c.id, "s1", "s2")
    assert not store.rule_allows(c.id, "s2", "s1")
    assert not store.rule_allows(c.id, "s1", "s3")
    assert not store.rule_allows(d.id, "s1", "s2")
    store.revoke_rule(r.id)
    assert not store.rule_allows(c.id, "s1", "s2")


def test_waiting_count_counts_held(store):
    c = store.create_fluffle("c")
    assert store.waiting_count() == 0
    m = store.insert_message(c.id, "s1", "s2", "request", "x", "held")
    store.insert_message(c.id, "s1", "s2", "status", "y", "pending-delivery")
    assert store.waiting_count() == 1
    store.set_state(m.id, "pending-delivery", edited_body="x2", decided_by=None)
    assert store.waiting_count() == 0
    assert store.message(m.id).edited_body == "x2"


def test_db_created_under_state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUFFLE_STATE_DIR", str(tmp_path / "st"))
    p = paths.db_path()
    assert p == tmp_path / "st" / "fluffle.db"
    Store(p)
    assert p.exists()


def test_runtime_dir_override_and_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUFFLE_RUNTIME_DIR", str(tmp_path / "rt"))
    d = paths.runtime_dir()
    assert d.is_dir() and (d.stat().st_mode & 0o777) == 0o700
    assert paths.socket_path() == d / "fluffled.sock"
    assert paths.members_file() == d / "members"
    assert paths.count_file() == d / "waiting"


def test_enabled_flag(tmp_path, monkeypatch):
    f = tmp_path / "fluffle.enabled"
    monkeypatch.setenv("FLUFFLE_ENABLED_FILE", str(f))
    assert not paths.enabled()
    f.touch()
    assert paths.enabled()


def test_remove_member_drops_held_to_and_from_leaver(store):
    c = store.create_fluffle("c")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    store.add_member(c.id, "s3", "three")
    to_leaver = store.insert_message(c.id, "s2", "s1", "request", "a", "held")
    from_leaver = store.insert_message(c.id, "s1", "s2", "request", "b", "held")
    unrelated = store.insert_message(c.id, "s2", "s3", "request", "c", "held")
    store.remove_member("s1")
    assert store.message(to_leaver.id).state == "dropped"
    assert store.message(from_leaver.id).state == "dropped"
    assert store.message(unrelated.id).state == "held"
    assert store.waiting_count() == 1


def test_pending_for_ignores_other_fluffle_messages(store):
    a = store.create_fluffle("a")
    b = store.create_fluffle("b")
    store.add_member(a.id, "s1", "one")
    stale = store.insert_message(a.id, "s2", "s1", "request", "old", "held")
    store.remove_member("s1")
    store.add_member(b.id, "s1", "one")
    # even if stale state is forced back to pending, it must not reach s1 in fluffle b
    store.set_state(stale.id, "pending-delivery", decided_by=None)
    fresh = store.insert_message(b.id, "s3", "s1", "status", "new", "pending-delivery")
    assert [m.id for m in store.pending_for("s1")] == [fresh.id]


def test_runtime_dir_default_ignores_xdg(tmp_path, monkeypatch):
    monkeypatch.delenv("FLUFFLE_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "xdg"))
    d = paths.runtime_dir()
    assert d == tmp_path / ".local" / "state" / "fluffle" / "run"
    assert (d.stat().st_mode & 0o777) == 0o700


def test_state_dir_is_private(tmp_path, monkeypatch):
    monkeypatch.delenv("FLUFFLE_STATE_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    pre = tmp_path / ".local" / "state" / "fluffle"
    pre.mkdir(parents=True, mode=0o755)
    pre.chmod(0o755)
    assert paths.db_path() == pre / "fluffle.db"
    assert (pre.stat().st_mode & 0o777) == 0o700


# ---- rename and delete fluffles (#3)

def test_rename_fluffle(store):
    c = store.create_fluffle("tooling")
    store.rename_fluffle(c.id, "infra")
    assert store.fluffle(c.id).name == "infra"


def test_deleted_fluffle_hidden_but_still_resolvable(store):
    a, b = store.create_fluffle("a"), store.create_fluffle("b")
    store.delete_fluffle(a.id)
    assert [c.name for c in store.fluffles()] == ["b"]
    assert store.fluffle(a.id).name == "a"  # history still frames
    assert store.fluffle(a.id).deleted is not None
    assert store.fluffle(b.id).deleted is None


def test_delete_fluffle_drops_fluffle_messages_and_rules(store):
    c = store.create_fluffle("a")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    m = store.insert_message(c.id, "s1", "s2", "request", "do it", "held")
    store.add_rule(c.id, "s1", "s2")
    store.delete_fluffle(c.id)
    assert store.message(m.id).state == "dropped"
    assert store.rules() == []
    assert store.members(c.id) == []
    assert store.waiting_count() == 0


def test_store_migrates_fluffles_without_deleted_column(tmp_path):
    import sqlite3
    from fluffle.store import Store
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE crews (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)")
    con.execute("INSERT INTO crews(name) VALUES ('legacy')")
    con.commit()
    con.close()
    s = Store(db)
    assert [c.name for c in s.fluffles()] == ["legacy"]
    s.delete_fluffle(1)
    assert s.fluffles() == []
    s.close()


def test_store_renames_pre_fluffle_names_in_data(tmp_path):
    db = tmp_path / "old.db"
    s = Store(db)
    with s._db:
        s._db.execute("INSERT INTO settings(key, value) VALUES ('bigdog', 'sid-b'), "
                      "('bigdog_past', '[\"sid-a\", \"sid-b\"]'), ('bigdog_pid', '42')")
    a = s.insert_message(0, "big dog", "s1", "status", "x", "delivered")
    b = s.insert_message(0, "crewd", "s1", "system", "y", "pending-delivery")
    s.set_state(a.id, "delivered", decided_by="big dog")
    s.close()
    s = Store(db)
    assert s.bigbun() == "sid-b"
    assert s.bigbun_past() == ["sid-a", "sid-b"]
    assert s.bigbun_pid() == 42
    rows = {m.id: m for m in s.pending_to("s1")}
    assert rows[b.id].sender == "fluffled"
    sender, decided_by = s._db.execute("SELECT sender, decided_by FROM messages WHERE id=?", (a.id,)).fetchone()
    assert (sender, decided_by) == ("Big Bun", "Big Bun")
    s.close()
    assert Store(db).bigbun() == "sid-b"  # idempotent


# ---- away and rejoin (#4)

def test_mark_away_hides_from_active_but_keeps_membership(store):
    c = store.create_fluffle("a")
    store.add_member(c.id, "s1", "one", cwd="/w/one")
    store.mark_away("s1")
    assert store.active_session_ids() == set()
    m = store.member("s1")
    assert m.away is not None and m.left is None and m.cwd == "/w/one"
    assert [x.session_id for x in store.away_members()] == ["s1"]
    assert [x.name for x in store.members(c.id)] == ["one"]  # still in the fluffle
    store.clear_away("s1")
    assert store.active_session_ids() == {"s1"}
    assert store.member("s1").away is None


def test_rebind_moves_membership_messages_and_rules(store):
    c = store.create_fluffle("a")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    to_one = store.insert_message(c.id, "s2", "s1", "status", "hi", "pending-delivery")
    from_one = store.insert_message(c.id, "s1", "s2", "request", "do", "held")
    done = store.insert_message(c.id, "s2", "s1", "status", "old", "delivered")
    store.add_rule(c.id, "s1", "s2")
    store.mark_away("s1")
    store.rebind("s1", "s9")
    m = store.member("s9")
    assert m.name == "one" and m.fluffle_id == c.id and m.away is not None
    assert store.message(to_one.id).recipient == "s9"
    assert store.message(from_one.id).sender == "s9"
    assert store.message(done.id).recipient == "s1"  # history stays as it was
    assert store.rule_allows(c.id, "s9", "s2")
    assert store.member("s1") is None or store.member("s1").left is not None


def test_store_migrates_members_without_away_and_cwd(tmp_path):
    import sqlite3
    from fluffle.store import Store
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE members (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, "
                "name TEXT NOT NULL, crew_id INTEGER NOT NULL, joined REAL NOT NULL, left REAL)")
    con.execute("INSERT INTO members(session_id, name, crew_id, joined) VALUES ('s1','one',1,0)")
    con.commit()
    con.close()
    s = Store(db)
    s.mark_away("s1")
    assert s.member("s1").away is not None and s.member("s1").cwd is None
    s.close()


# ---- reply ids (#6)

def test_insert_message_with_reply_to(store):
    c = store.create_fluffle("a")
    first = store.insert_message(c.id, "s1", "s2", "status", "q", "delivered")
    reply = store.insert_message(c.id, "s2", "s1", "status", "a", "pending-delivery",
                                 reply_to=first.id)
    assert store.message(reply.id).reply_to == first.id
    assert store.message(first.id).reply_to is None


def test_store_migrates_messages_without_reply_to(tmp_path):
    import sqlite3
    from fluffle.store import Store
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, crew_id INTEGER NOT NULL, "
                "sender TEXT NOT NULL, recipient TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, "
                "state TEXT NOT NULL, edited_body TEXT, created REAL NOT NULL, decided REAL)")
    con.execute("INSERT INTO messages(crew_id, sender, recipient, kind, body, state, created) "
                "VALUES (1, 'a', 'b', 'status', 'from before', 'delivered', 0)")
    con.commit()
    con.close()
    s = Store(db)
    old = s.message(1)
    assert old.body == "from before" and old.reply_to is None  # existing rows survive
    m = s.insert_message(1, "b", "a", "status", "x", "delivered", reply_to=1)
    assert s.message(m.id).reply_to == 1
    s.close()


# ---- pruning (#7)

def _age(store, table, col, row_id, when):
    with store._db:
        store._db.execute(f"UPDATE {table} SET {col}=? WHERE id=?", (when, row_id))


def test_prune_removes_only_old_finished_rows(store):
    c = store.create_fluffle("a")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    old_done = store.insert_message(c.id, "s1", "s2", "status", "old", "delivered")
    _age(store, "messages", "created", old_done.id, 10)
    _age(store, "messages", "decided", old_done.id, 10)
    old_dropped = store.insert_message(c.id, "s1", "s2", "request", "x", "dropped")
    _age(store, "messages", "created", old_dropped.id, 10)
    late_done = store.insert_message(c.id, "s1", "s2", "status", "sent long ago, delivered now",
                                     "delivered")
    _age(store, "messages", "created", late_done.id, 10)
    _age(store, "messages", "decided", late_done.id, 10_000)
    old_held = store.insert_message(c.id, "s1", "s2", "request", "still held", "held")
    _age(store, "messages", "created", old_held.id, 10)
    old_pending = store.insert_message(c.id, "s1", "s2", "status", "queued", "pending-delivery")
    _age(store, "messages", "created", old_pending.id, 10)
    new_done = store.insert_message(c.id, "s1", "s2", "status", "new", "delivered")

    counts = store.prune(cutoff=1000)
    assert counts["messages"] == 2
    remaining = {m.id for m in store.log(c.id)}
    assert remaining == {late_done.id, old_held.id, old_pending.id, new_done.id}


def test_prune_members_rules_and_deleted_fluffles(store):
    keep = store.create_fluffle("keep")
    gone = store.create_fluffle("gone")
    store.add_member(gone.id, "s1", "one")
    store.add_member(keep.id, "s2", "two")
    store.add_member(keep.id, "s3", "three")
    store.mark_away("s3")
    rule_old = store.add_rule(keep.id, "s2", "s9")
    rule_live = store.add_rule(keep.id, "s9", "s2")
    store.revoke_rule(rule_old.id)
    store.delete_fluffle(gone.id)  # s1 leaves
    with store._db:
        store._db.execute("UPDATE members SET left=10 WHERE left IS NOT NULL")
        store._db.execute("UPDATE rules SET revoked=10 WHERE revoked IS NOT NULL")
        store._db.execute("UPDATE crews SET deleted=10 WHERE deleted IS NOT NULL")
        store._db.execute("UPDATE members SET away=10 WHERE away IS NOT NULL")
    counts = store.prune(cutoff=1000)
    assert counts == {"messages": 0, "members": 1, "rules": 1, "fluffles": 1}
    assert store.member("s1") is None
    assert store.member("s3").away == 10  # away is not left: kept
    assert [r.id for r in store.rules()] == [rule_live.id]
    assert {c.id for c in store.fluffles()} == {keep.id}
    import pytest as _pt
    from fluffle.store import FluffleError
    with _pt.raises(FluffleError):
        store.fluffle(gone.id)


def test_prune_keeps_deleted_fluffle_that_still_has_messages(store):
    c = store.create_fluffle("gone")
    store.add_member(c.id, "s1", "one")
    m = store.insert_message(c.id, "s1", "s1", "status", "recent", "delivered")
    store.delete_fluffle(c.id)
    with store._db:
        store._db.execute("UPDATE crews SET deleted=10")
        store._db.execute("UPDATE members SET left=10")
    counts = store.prune(cutoff=1000)
    assert counts["fluffles"] == 0 and store.fluffle(c.id).name == "gone"
    assert store.message(m.id).body == "recent"


def test_prune_batches(store):
    c = store.create_fluffle("a")
    for i in range(23):
        m = store.insert_message(c.id, "s1", "s2", "status", "x" * 1000, "delivered")
        _age(store, "messages", "decided", m.id, 10)
    counts = store.prune(cutoff=1000, batch=5)
    assert counts["messages"] == 23
    assert store.log(c.id) == []


def test_prune_while_another_connection_writes(store):
    import threading
    c = store.create_fluffle("a")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    old = []
    for i in range(300):
        m = store.insert_message(c.id, "s1", "s2", "status", f"old {i}", "delivered")
        _age(store, "messages", "created", m.id, 10)
        _age(store, "messages", "decided", m.id, 10)
        old.append(m.id)
    held_old = store.insert_message(c.id, "s1", "s2", "request", "held", "held")
    _age(store, "messages", "created", held_old.id, 10)

    result = {}

    def run_prune():
        try:
            result["counts"] = store.prune(cutoff=1000, batch=5)
        except Exception as e:  # noqa: BLE001
            result["error"] = e

    t = threading.Thread(target=run_prune)
    new_ids = []
    t.start()
    while t.is_alive() or len(new_ids) < 20:  # keep writing for as long as prune runs
        m = store.insert_message(c.id, "s1", "s2", "status", f"new {len(new_ids)}", "pending-delivery")
        store.mark_delivered([m.id])
        store.set_state(m.id, "delivered", decided_by=None)
        new_ids.append(m.id)
        time.sleep(0.002)  # a realistic writer; a 100% duty cycle starves sqlite's busy handler
    t.join()

    assert "error" not in result, result.get("error")
    assert result["counts"]["messages"] == len(old)
    remaining = {m.id for m in store.log(c.id, limit=1000)}
    assert set(new_ids) <= remaining
    assert held_old.id in remaining
    assert not remaining & set(old)


def test_prune_nothing_to_do(store):
    assert store.prune(cutoff=1000) == {"messages": 0, "members": 0, "rules": 0, "fluffles": 0}


def _bytes_on_disk(store):
    out = b""
    for suffix in ("", "-wal"):
        p = store.path.with_name(store.path.name + suffix)
        if p.exists():
            out += p.read_bytes()
    return out


def test_pruned_bodies_leave_the_files_while_fluffled_is_running(store):
    # Privacy (#7): a pruned body must not be recoverable from fluffle.db or its WAL,
    # with fluffled's own connection still open.
    c = store.create_fluffle("a")
    for i in range(300):
        m = store.insert_message(c.id, "s1", "s2", "status", f"SECRETMARKER-{i:04d}", "delivered")
        _age(store, "messages", "decided", m.id, 10)
    store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")  # bodies now sit in the main file
    store.insert_message(c.id, "s1", "s2", "status", "kept", "delivered")
    assert b"SECRETMARKER" in _bytes_on_disk(store)
    store.prune(cutoff=1000, batch=50)
    assert b"SECRETMARKER" not in _bytes_on_disk(store)
    assert [m.body for m in store.log(c.id)] == ["kept"]


def test_prune_never_vacuums(store, monkeypatch):
    # VACUUM rewrites the whole db under one lock; fluffled's writes would stall behind it.
    import sqlite3
    from fluffle import store as store_mod
    seen = []
    real = sqlite3.connect

    def traced(*a, **kw):
        con = real(*a, **kw)
        con.set_trace_callback(seen.append)
        return con
    monkeypatch.setattr(store_mod.sqlite3, "connect", traced)
    c = store.create_fluffle("a")
    m = store.insert_message(c.id, "s1", "s2", "status", "x", "delivered")
    _age(store, "messages", "decided", m.id, 10)
    store.prune(cutoff=1000)
    assert not any("VACUUM" in s.upper() for s in seen)
    assert any("secure_delete" in s for s in seen)
    assert any("wal_checkpoint(TRUNCATE)" in s for s in seen)


def test_main_connection_overwrites_what_it_replaces(store):
    assert store._db.execute("PRAGMA secure_delete").fetchone()[0] == 1


def test_first_open_scrubs_an_existing_db_once(tmp_path):
    import sqlite3
    from fluffle.store import Store
    db = tmp_path / "old.db"
    s = Store(db)
    s.close()
    con = sqlite3.connect(db)  # an older fluffled: no secure_delete, stale copies in free space
    # Explicitly off: some SQLite builds (CI's Python 3.14) default secure_delete to on, which would
    # wipe the stale copies before the scrub under test ever runs.
    con.execute("PRAGMA secure_delete=OFF")
    con.execute("PRAGMA user_version=0")
    con.execute("INSERT INTO crews(name) VALUES ('a')")
    for i in range(50):
        con.execute("INSERT INTO messages(crew_id, sender, recipient, kind, body, state, created) "
                    "VALUES (1,'a','b','status',?,'pending-delivery',0)", (f"STALEMARK-{i:03d}",))
    con.execute("UPDATE messages SET body='replaced', state='delivered'")
    con.commit()
    con.close()
    assert b"STALEMARK" in db.read_bytes()
    s = Store(db)
    assert b"STALEMARK" not in db.read_bytes()
    assert s._db.execute("PRAGMA user_version").fetchone()[0] >= 1
    s.close()


# ---- the Big Bun (#13)

def test_bigbun_sid_round_trip(store):
    assert store.bigbun() is None
    store.set_bigbun("b1")
    assert store.bigbun() == "b1"
    store.set_bigbun("b2")
    assert store.bigbun() == "b2"


def test_pending_to_any_fluffle(store):
    a, b = store.create_fluffle("a"), store.create_fluffle("b")
    m1 = store.insert_message(a.id, "s1", "B", "status", "x", "pending-delivery")
    m2 = store.insert_message(b.id, "s2", "B", "request", "y", "pending-delivery")
    store.insert_message(a.id, "s1", "B", "status", "z", "delivered")
    assert [m.id for m in store.pending_to("B")] == [m1.id, m2.id]


def test_move_pending(store):
    c = store.create_fluffle("a")
    m = store.insert_message(c.id, "s1", "old", "status", "x", "pending-delivery")
    d = store.insert_message(c.id, "s1", "old", "status", "y", "delivered")
    store.move_pending("old", "new")
    assert store.message(m.id).recipient == "new" and store.message(d.id).recipient == "old"


# ---- Big Bun decisions (#15)

def test_decided_by_migrates_and_round_trips(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, crew_id INTEGER NOT NULL, "
                "sender TEXT NOT NULL, recipient TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL, "
                "state TEXT NOT NULL, edited_body TEXT, created REAL NOT NULL, decided REAL, reply_to INTEGER)")
    con.execute("INSERT INTO messages(crew_id, sender, recipient, kind, body, state, created) "
                "VALUES (1, 'a', 'b', 'request', 'old', 'held', 0)")
    con.commit()
    con.close()
    s = Store(db)
    cols = {r[1] for r in s._db.execute("PRAGMA table_info(messages)")}
    assert "decided_by" in cols
    assert s.message(1).decided_by is None
    s.set_state(1, "pending-delivery", decided_by="Big Bun")
    assert s.message(1).decided_by == "Big Bun"
    s.set_state(1, "delivered", decided_by=None)
    assert s.message(1).decided_by is None
    s.close()


def test_no_fluffle_message_reaches_pending_to_not_log(store):
    from fluffle.store import NO_FLUFFLE
    c = store.create_fluffle("a")
    m = store.insert_message(NO_FLUFFLE, "fluffled", "sB", "system", "x", "pending-delivery")
    assert [p.id for p in store.pending_to("sB")] == [m.id]
    assert m.id not in [x.id for x in store.log(c.id)]


def test_set_state_requires_decided_by(store):
    c = store.create_fluffle("a")
    m = store.insert_message(c.id, "s1", "s2", "request", "x", "held")
    with pytest.raises(TypeError):
        store.set_state(m.id, "dropped")


def test_pending_for_includes_no_fluffle_notices_after_leaving(store):
    from fluffle.store import NO_FLUFFLE
    c = store.create_fluffle("c")
    store.add_member(c.id, "s1", "one")
    notice = store.insert_message(NO_FLUFFLE, "fluffled", "s1", "system", "bye", "pending-delivery")
    store.delete_fluffle(c.id)
    assert [m.id for m in store.pending_for("s1")] == [notice.id]
    assert store.notice_recipients() == {"s1"}
    store.mark_delivered([notice.id])
    assert store.pending_for("s1") == [] and store.notice_recipients() == set()


def test_prune_drops_stale_no_fluffle_notices_except_the_big_buns(store):
    from fluffle.store import NO_FLUFFLE
    store.set_bigbun("sB")
    c = store.create_fluffle("a")
    stale = store.insert_message(NO_FLUFFLE, "fluffled", "s1", "system", "fluffle a was deleted", "pending-delivery")
    _age(store, "messages", "created", stale.id, 10)
    bun = store.insert_message(NO_FLUFFLE, "fluffled", "sB", "system", "[fluffle digest]", "pending-delivery")
    _age(store, "messages", "created", bun.id, 10)
    fresh = store.insert_message(NO_FLUFFLE, "fluffled", "s2", "system", "fluffle b was deleted", "pending-delivery")
    in_fluffle = store.insert_message(c.id, "s1", "s2", "status", "queued", "pending-delivery")
    _age(store, "messages", "created", in_fluffle.id, 10)

    counts = store.prune(cutoff=1000)
    assert counts["messages"] == 1
    assert store.notice_recipients() == {"sB", "s2"}
    assert {m.id for m in store.pending_to("sB")} == {bun.id}
    assert {m.id for m in store.pending_to("s2")} == {fresh.id, in_fluffle.id}


def test_removed_pairs_leaves_out_away_timeouts_when_given_the_ttl(store):
    c = store.create_fluffle("c")
    for sid in ("s1", "s2", "s3"):
        store.add_member(c.id, sid, sid)
    now = time.time()
    with store._db:  # s1 reaped by the away TTL; s2 removed by the operator while away; s3 removed while present
        store._db.execute("UPDATE members SET away=?, left=? WHERE session_id='s1'", (now - 200, now - 50))
        store._db.execute("UPDATE members SET away=?, left=? WHERE session_id='s2'", (now - 200, now - 190))
        store._db.execute("UPDATE members SET left=? WHERE session_id='s3'", (now - 10,))
    assert store.removed_pairs() == [(c.id, "s1"), (c.id, "s2"), (c.id, "s3")]
    assert store.removed_pairs(away_ttl=100.0) == [(c.id, "s2"), (c.id, "s3")]


def test_removed_pairs_lists_removed_members_of_live_fluffles(store):
    c = store.create_fluffle("c")
    store.add_member(c.id, "s1", "one")
    store.add_member(c.id, "s2", "two")
    assert store.removed_pairs() == []
    store.remove_member("s1")
    store.add_member(c.id, "s1", "again")
    store.remove_member("s1")  # removed twice: listed once
    assert store.removed_pairs() == [(c.id, "s1")]
    store.delete_fluffle(c.id)
    assert store.removed_pairs() == []

