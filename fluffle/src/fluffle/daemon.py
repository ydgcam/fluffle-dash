"""fluffled: owns fluffle state and serves a JSON-lines protocol on a Unix socket.

One JSON object per line; each request gets one response line, either
{"ok": true, ...} or {"ok": false, "error": "<text>"}.
"""
import asyncio
import fcntl
import inspect
import json
import os
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Awaitable, Callable

from fluffle import brief, compat, paths, peer
from fluffle.digest import DigestEvent, format_body
from fluffle.classify import looks_like_request
from fluffle.common import write_atomic
from fluffle.framing import (frame_bigbun, frame_delivery, frame_digest, frame_notice, frame_operator, frame_outcome,
                           frame_system, inline, strip_hidden)
from fluffle.naming import BIGBUN_NAMES, BIGBUN_SENDER, NAME_MAX, find_fluffle, is_bigbun, is_reserved, normalize_name
from fluffle.store import NO_FLUFFLE, Fluffle, FluffleError, Member, Message, Store

COURIER_MODE = "match-recipient"  # Task 1 finding; "dropped" disables the courier
DIGEST_INTERVAL = 300.0  # seconds between Big Bun digests (#16)
DIGEST_BUFFER_MAX = 2000  # buffered digest events; the oldest are dropped beyond this
TURN_STATUSES = ("busy", "idle")  # listing statuses whose changes the digest reports as turns
COURIER_DELAY = 10.0  # seconds a message waits before the courier may carry it
COURIER_TIMEOUT = 180.0
COURIER_MODEL = "haiku"  # a cheap relay
COURIER_RETRY_MIN = 30.0  # seconds before retrying a session after a failed courier run; doubles per failure
COURIER_RETRY_MAX = 300.0  # cap on that backoff
SYSTEM_SENDER = "fluffled"
OPERATOR_SENDER = "operator"  # messages the operator sends from the switchboard
# Fixed non-session sender ids stored on messages; no session may take one.
RESERVED_SIDS = frozenset({SYSTEM_SENDER, OPERATOR_SENDER, BIGBUN_SENDER})
HELD_NOTE = "held for the operator; keep working"
DELEGATE_ON_NOTICE = ("delegate mode is on: review every held request (bigbun_overview lists them, bigbun_log "
                      "shows full bodies). Approve with bigbun_decide each one you judge safe with reasonable "
                      "confidence, without asking. Leave the rest held and tell the operator, one line each, "
                      "why they should look. Drop a request only when the operator asks you to.")
DELEGATE_OFF_NOTICE = "delegate mode is off: approvals are with the operator."
DELEGATE_REFUSED = "approvals are with the operator (delegate mode is off)"
DELEGATE_LAUNDERED = "the requester messaged you about this request; the operator must decide it"
BIGBUN_ACTIONS = ("approve", "drop")


def held_for_review(msg_id: int, fluffle: str, sender: str, recipient: str) -> str:
    """The notice telling a delegate Big Bun a request was just held. Names only:
    the body is peer text and stays out of a system notice."""
    return (f"request #{msg_id} is held ({inline(fluffle)}: {inline(sender)} → {inline(recipient)}). "
            "Delegate mode is on: review it.")
ACTIONS = ("approve", "approve_always", "edit", "drop")
# Ops fluffle members use (hooks, MCP server). Every other op, unknown ones
# included, is for the operator and passes the peer check first (#9).
SESSION_OPS = frozenset({"info", "send", "wait", "drain",
                         "bigbun_overview", "bigbun_log", "bigbun_send",  # Big Bun only (#14)
                         "bigbun_decide"})  # Big Bun only, while delegate mode is on (#15)
Authorize = Callable[[asyncio.StreamWriter], Awaitable[str | None]]
# The pid of the Claude Code process a peer runs under (#10).
SessionPid = Callable[[asyncio.StreamWriter], Awaitable[int | None]]
# A session op re-lists sessions when the cached listing is older than this,
# so a pid freed by an exited session can't be reused to act as it.
SESSIONS_MAX_AGE = 15.0
AWAY_TTL = 24 * 3600.0  # an away member not rejoined by then is removed (#4)
BIGBUN_LOG_DEFAULT = 20  # bigbun_log's n when not given; clamped to 1..BIGBUN_LOG_MAX
BIGBUN_LOG_MAX = 200
RETENTION_DAYS = 30.0  # finished messages, departed members etc. kept this long (#7)
PRUNE_INTERVAL = 24 * 3600.0
FLUFFLE_NAME_MAX = 60
SQLITE_INT_MAX = 2**63 - 1
_retention_warned = False  # a bad FLUFFLE_RETENTION_DAYS is reported once per fluffled process


def retention_days() -> float:
    """FLUFFLE_RETENTION_DAYS if it is a positive, finite number of days, else 30."""
    global _retention_warned
    raw = os.environ.get("FLUFFLE_RETENTION_DAYS")
    if raw is None:
        return RETENTION_DAYS
    try:
        days = float(raw)
    except ValueError:
        days = -1.0
    if not (0 < days < float("inf")):
        if not _retention_warned:
            _retention_warned = True
            print(f"fluffled: FLUFFLE_RETENTION_DAYS={raw!r} is not a positive number of days; "
                  f"using {RETENTION_DAYS:g}", file=sys.stderr)
        return RETENTION_DAYS
    return days


async def pruner(store: Store, on_pruned: Callable[[], None] | None = None) -> None:
    """Prune fluffle.db at startup and every PRUNE_INTERVAL; never fails fluffled.
    `on_pruned` runs after a prune that removed messages: a pruned notice may
    have been the last thing keeping a session in the hooks' members file."""
    while True:
        cutoff = time.time() - retention_days() * 86400
        try:
            counts = await asyncio.to_thread(store.prune, cutoff)
            if counts.get("messages") and on_pruned is not None:
                on_pruned()
        except Exception as e:
            print(f"fluffled: prune failed: {e!r}", file=sys.stderr)
        else:
            if any(counts.values()):
                print("fluffled: pruned " + ", ".join(
                    f"{n} {t[:-1] if n == 1 else t}" for t, n in counts.items() if n),
                    file=sys.stderr)
        await asyncio.sleep(PRUNE_INTERVAL)
_STR_FIELDS = ("sid", "to", "kind", "body", "name", "action", "mode", "new_sid", "fluffle")
_SYSTEM_PREFIX = "[fluffle system"  # how every framed system row (frame_system, frame_notice) begins


class AlreadyRunning(Exception):
    pass


class OpError(Exception):
    pass


def claude_agents() -> list[dict]:
    """Live sessions from `claude agents --json` (fluffle.compat); raises on any failure."""
    return compat.list_agents()


GUARD = Path(__file__).resolve().with_name("courier_guard.py")
# Read once, at start: fluffled is long-lived, and fluffle being reinstalled or moved under it once left the guard's
# path pointing at a deleted file. The hook then could not start, Claude Code blocked every send, and each wake was
# retried for days. The guard imports nothing from fluffle (it runs under -I), so its source runs on its own.
GUARD_SRC = GUARD.read_text(encoding="utf-8")
PYTHON = sys.executable


def reads_like_request(body: str) -> bool:
    """Classify the text the recipient will actually get: framing drops
    hidden characters, so they must not split words the classifier looks for."""
    return looks_like_request(unicodedata.normalize("NFKC", strip_hidden(body)[0]))


def wake_text(count: int) -> str:
    """What the courier sends: a fixed wake line with only a count in it. The mail itself stays pending for the
    hooks to deliver, so no peer text passes through the courier's model, and the text is short enough to copy
    verbatim (a long digest once made every verbatim copy fail and blocked the whole queue).

    The wake arrives as a prompt, so the UserPromptSubmit drain usually shows the mail in the woken turn itself;
    the Stop hook delivers it only when that drain didn't. The line must not tell the session to end the turn
    regardless: sessions did, with the mail (a starter prompt, say) already shown, and sat idle."""
    noun = "message" if count == 1 else "messages"
    return (f"[fluffle] {count} new fluffle {noun} for you. If the mail is shown in this turn, act on it now; "
            f"otherwise reply in one line and end the turn to receive it.")


def courier_retry_delay(previous: float | None) -> float:
    """Backoff before the next courier attempt to a session whose last attempt failed."""
    if previous is None:
        return COURIER_RETRY_MIN
    return min(previous * 2, COURIER_RETRY_MAX)


def courier_settings(expect_path: str) -> str:
    """--settings JSON: a PreToolUse hook that pins SendMessage to one delivery."""
    # `|| exit 2`: any other exit (127 when the interpreter is gone, say) is a non-blocking hook error to Claude
    # Code, which would run the send unguarded. The guard itself exits only 0 (allow) or 2 (block).
    cmd = " ".join(shlex.quote(a) for a in (PYTHON, "-I", "-c", GUARD_SRC, expect_path)) + " || exit 2"
    return json.dumps({"hooks": {"PreToolUse": [
        {"matcher": "SendMessage", "hooks": [{"type": "command", "command": cmd}]}]}})


def courier_argv(name: str, text: str, expect_path: str) -> list[str]:
    # Default permission mode only: it is in the same mode class as every
    # non-bypass recipient, so Claude Code does not hold the message.
    # The courier sees untrusted peer text, so it gets nothing but SendMessage:
    # no other built-in tools, no MCP servers, no user/project settings, and a
    # guard hook that blocks any send other than this exact one.
    prompt = (f"Use the SendMessage tool once to send the text between the markers below "
              f"to the session named {name!r}, exactly as written, verbatim. Do nothing "
              f"else.\n\n--- begin ---\n{text}\n--- end ---")
    return ["claude", "-p", "--model", COURIER_MODEL,
            "--tools", "SendMessage", "--allowedTools", "SendMessage",
            "--strict-mcp-config", "--setting-sources", "",
            "--settings", courier_settings(expect_path),
            "--output-format", "stream-json", "--verbose",
            "--", prompt]


def courier_delivered(stream: str, name: str, text: str) -> bool:
    """True if the courier's stream-json output shows a SendMessage of exactly
    `text` to `name` that reported success. (Success can also mean the
    receiver accepted it into an inbox it has not read yet.)

    The stream shows the model's own tool input, before the courier guard
    rewrites it to the canonical input (`summary` included), so this checks
    `to` and `message` (which the guard requires to match exactly) and the
    tool's own success verdict; the guard is what pins the rest."""
    return courier_failure(stream, name, text) is None


FAILURE_DETAIL = 160  # characters of a tool error kept in the log line


def _result_text(content) -> str:
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return content if isinstance(content, str) else ""


def courier_failure(stream: str, name: str, text: str) -> str | None:
    """Why the courier's stream-json output shows no confirmed delivery of `text` to `name`, or None if it does:
    "no SendMessage call", "blocked: <tool error>" (a hook, the guard included, refused it), or "send failed:
    <result>" (SendMessage ran and said it could not deliver)."""
    sends: set = set()
    results: dict = {}
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        msg = event.get("message") if isinstance(event, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            args = block.get("input")
            if (event.get("type") == "assistant" and block.get("type") == "tool_use"
                    and block.get("name") == "SendMessage" and isinstance(args, dict)
                    and args.get("to") == name and args.get("message") == text):
                sends.add(block.get("id"))
            elif event.get("type") == "user" and block.get("type") == "tool_result":
                results[block.get("tool_use_id")] = block
    sends.discard(None)
    if not sends:
        return "no SendMessage call"
    seen = [results[i] for i in sends if i in results]
    for block in seen:
        if not block.get("is_error") and _send_succeeded(block.get("content")):
            return None
    for block in seen:
        detail = _log_safe_text(_result_text(block.get("content")), FAILURE_DETAIL)
        return f"blocked: {detail}" if block.get("is_error") else f"send failed: {detail}"
    return "no result for the SendMessage call"


def _send_succeeded(content) -> bool:
    """SendMessage reports {"success": false, ...} for an unreachable recipient
    without marking the result as an error, so read its own verdict."""
    if isinstance(content, list):
        content = "".join(b.get("text", "") for b in content
                          if isinstance(b, dict) and b.get("type") == "text")
    try:
        result = json.loads(content)
    except (TypeError, ValueError):
        return False
    return isinstance(result, dict) and result.get("success") is True


async def run_courier(name: str, text: str) -> None:
    """Carry `text` to the session `name`; raises unless delivery is confirmed."""
    if not os.path.exists(PYTHON):
        raise RuntimeError(f"fluffled's python ({PYTHON}) is gone: fluffle was reinstalled or moved; restart fluffled")
    fd, expect = tempfile.mkstemp(dir=paths.runtime_dir(), prefix="courier-", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"to": name, "message": text}, f)
        proc = await asyncio.create_subprocess_exec(
            *courier_argv(name, text, expect), cwd=paths.state_dir(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), COURIER_TIMEOUT)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode != 0:
            raise RuntimeError(f"courier exited {proc.returncode}")
        reason = courier_failure(out.decode(errors="replace"), name, text)
        if reason is not None:
            raise RuntimeError(f"courier did not confirm the delivery: {reason}")
    except asyncio.TimeoutError:
        raise RuntimeError("courier timed out") from None
    finally:
        Path(expect).unlink(missing_ok=True)


def _log_safe_text(text: str, limit: int) -> str:
    """Untrusted text (a tool error, say) made safe for one log line."""
    return " ".join(strip_hidden(text)[0].split())[:limit]


def _log_safe(op: str) -> str:
    """An op name from an untrusted peer, safe for one log line."""
    return " ".join(strip_hidden(op)[0].split())[:40]


class Fluffled:
    def __init__(self, store: Store, *, agents: Callable[[], list[dict]],
                 courier: Callable[[str, str], Awaitable[None]],
                 authorize: Authorize = peer.check,
                 session_pid: SessionPid = peer.session_pid,
                 clock: Callable[[], float] = time.time,
                 digest_interval: float = DIGEST_INTERVAL):
        self.store = store
        self.clock = clock  # wall clock for the digest window; injectable for tests
        self.digest_interval = digest_interval
        self.digest: list[DigestEvent] = []  # events since window_start, for the Big Bun (#16)
        self.digest_dropped = 0  # oldest events dropped to keep the buffer bounded
        # The last digest queued for the Big Bun; after a restart, any still undelivered.
        bun = store.bigbun()
        self.digest_msg_id: int | None = store.latest_pending_digest(bun, SYSTEM_SENDER) if bun else None
        self.window_start = clock()
        self.last_status: dict[str, str] = {}  # last busy/idle status seen per session
        self.authorize = authorize
        self.session_pid = session_pid
        self.agents = agents
        self.courier = courier
        self.waiters: dict[str, asyncio.Future] = {}
        self.modes: dict[str, str] = {}  # last permission_mode seen per session
        self.sessions: list[dict] = []  # last `agents()` rows
        self.sessions_at = float("-inf")  # time.monotonic() of that listing
        self._listing: asyncio.Future | None = None  # a session op's refresh in flight
        self._listing_running = False  # that refresh has begun listing
        self.couriering: set[str] = set()
        self.woken: dict[str, int] = {}  # sid -> newest message id its last successful wake covered
        self.courier_backoff: dict[str, tuple[float, float]] = {}  # sid -> (retry at, delay) after a failed wake
        self.carriers: dict[str, asyncio.Task] = {}  # sid -> its running courier task
        self.paused = False  # fluffle turned off; periodic work skipped
        self.delegate = False  # the Big Bun may decide held requests (#15); never persisted
        self.delegate_since_id: int | None = None  # id of the "on" notice while delegate is on
        self._tasks: set[asyncio.Task] = set()
        self.writers: set[asyncio.StreamWriter] = set()
        self.stop: asyncio.Future = asyncio.get_running_loop().create_future()
        self._announce_delegate_off()

    def _announce_delegate_off(self) -> None:
        """Delegate mode always starts off. If the Big Bun was last told it was on
        (by a fluffled that has since stopped), tell it that it is off now."""
        bun = self.store.bigbun()
        if not bun:
            return
        last = self.store.last_notice(bun, SYSTEM_SENDER, (DELEGATE_ON_NOTICE, DELEGATE_OFF_NOTICE))
        if last is not None and DELEGATE_ON_NOTICE in last:
            self._notify_bigbun(bun, frame_notice(body=DELEGATE_OFF_NOTICE))

    # ---- helpers

    def _active(self, sid: str):
        """The member `sid` while it is in a fluffle and present (not away)."""
        m = self.store.member(sid)
        return m if m and m.left is None and m.away is None else None

    def _name(self, sid: str) -> str:
        m = self.store.member(sid)
        return m.name if m else sid

    def _frame(self, m: Message) -> str:
        if m.kind == "outcome":
            return m.body  # framed when inserted
        if m.kind == "system":
            # A system row in a fluffle holds its raw body and is framed here, so the
            # header shows the fluffle's name at delivery. Rows in no fluffle, and rows
            # stored before that change (only fluffled writes system rows, so the
            # prefix cannot be forged), are already framed.
            if m.fluffle_id == NO_FLUFFLE or m.body.startswith(_SYSTEM_PREFIX):
                return m.body
            return frame_system(fluffle_name=self.store.fluffle(m.fluffle_id).name, body=m.body)
        if m.sender == OPERATOR_SENDER:
            return frame_operator(fluffle_name=self.store.fluffle(m.fluffle_id).name, body=m.body,
                                  msg_id=m.id)
        if m.sender == BIGBUN_SENDER:
            return frame_bigbun(fluffle_name=self.store.fluffle(m.fluffle_id).name, body=m.body,
                                msg_id=m.id, reply_to=m.reply_to)
        approved = m.decided is not None  # only decide() sets it on a pending message
        # Mail to the Big Bun is never held, so it carries no approval suffix.
        auto = (not approved and not self._is_bigbun(m.recipient)
                and (m.kind == "request" or reads_like_request(m.body)))
        return frame_delivery(
            sender_name=self._name(m.sender), fluffle_name=self.store.fluffle(m.fluffle_id).name,
            kind=m.kind, body=m.edited_body if m.edited_body is not None else m.body,
            approved=approved, edited=m.edited_body is not None, auto=auto,
            msg_id=m.id, reply_to=m.reply_to, by_bigbun=(m.decided_by == BIGBUN_SENDER))

    def _pin_bigbun(self, rows: list[dict]) -> None:
        """Pin the Big Bun to the first process seen under its sid after the
        operator registered it, the way members are pinned (#4): a later
        `claude --resume <its sid>` elsewhere is not the Big Bun."""
        bun = self.store.bigbun()
        if bun and self.store.bigbun_pid() is None:
            listed = self._session_pids_in(rows, bun)
            if len(listed) == 1 and listed[0] is not None:
                self.store.set_bigbun_pid(listed[0])

    def _is_bigbun(self, sid: str) -> bool:
        return bool(sid) and sid == self.store.bigbun()

    def _require_bigbun(self, sid: str) -> None:
        """Big Bun ops: the session-op pid check already ran; this checks the
        sid is the registered Big Bun (fails closed when none is set)."""
        if not self._is_bigbun(sid):
            raise OpError("only the Big Bun can use this")

    def _namer(self) -> Callable[[str], str]:
        """Names senders and recipients as the Big Bun's tools show them; one per
        op, so the Big Bun and each member are looked up once."""
        bun, past = self.store.bigbun(), self.store.bigbun_past()
        names: dict[str, str] = {}

        def who(sid: str) -> str:
            if sid == SYSTEM_SENDER:
                return "fluffle"
            if sid == OPERATOR_SENDER:
                return "operator"
            if is_bigbun(sid, bun, past):
                return "Big Bun"
            if sid not in names:
                m = self.store.member(sid)  # departed members included
                names[sid] = m.name if m else sid[:8]
            return names[sid]
        return who

    def _fluffle_ref(self, ref: str) -> Fluffle:
        """A live fluffle by `#<id>` or case-insensitive name (naming.find_fluffle);
        deleted fluffles never match."""
        fluffles = self.store.fluffles()
        try:
            want = find_fluffle([(c.id, c.name) for c in fluffles], ref)
        except ValueError as e:
            raise OpError(str(e)) from None
        return next(c for c in fluffles if c.id == want)

    @staticmethod
    def _member_status(m: Member, status: dict) -> str:
        return "away" if m.away is not None else status.get(m.session_id, "unknown")

    def _present(self, sid: str) -> bool:
        """Can receive mail: an active member, or the Big Bun."""
        return bool(self._active(sid)) or self._is_bigbun(sid)

    def _pending(self, sid: str) -> list[Message]:
        return self.store.pending_to(sid) if self._is_bigbun(sid) else self.store.pending_for(sid)

    def _mail_sids(self) -> list[str]:
        """Sessions fluffled delivers to: present members, the Big Bun, and any
        session with an undelivered notice in no fluffle (a deleted fluffle's members)."""
        sids = set(self.store.active_session_ids()) | self.store.notice_recipients()
        if self.store.bigbun():
            sids.add(self.store.bigbun())
        return sorted(sids)

    def _take(self, sid: str) -> str:
        """Frame and mark delivered everything pending for sid (no awaits: atomic)."""
        msgs = self._pending(sid)
        if not msgs:
            return ""
        text = "\n\n".join(self._frame(m) for m in msgs)
        self.store.mark_delivered([m.id for m in msgs])
        if not self._present(sid):
            self.changed()  # its last notice is out: the hooks may stop listening for it
        return text

    def _notify_bigbun(self, bun: str, framed: str) -> Message:
        """Queue already-framed switchboard text, in no fluffle, for Big Bun session
        `bun`; the caller frames it, wakes the Big Bun and calls changed()."""
        return self.store.insert_message(NO_FLUFFLE, SYSTEM_SENDER, bun, "system", framed, "pending-delivery")

    def _ask_bigbun_review(self, msg: Message, sender: str, recipient: str) -> None:
        """While delegate mode is on, tell the Big Bun at once that `msg` was held,
        so it can review it without waiting for the next digest."""
        bun = self.store.bigbun()
        if not self.delegate or not bun:
            return
        fluffle = self.store.fluffle(msg.fluffle_id).name
        self._notify_bigbun(bun, frame_notice(body=held_for_review(msg.id, fluffle, sender, recipient)))
        self._wake(bun)

    def _record(self, fluffle_id: int, text: str, *, sid: str | None = None,
                turn: str | None = None) -> None:
        """Buffer one event for the next Big Bun digest; fluffle name and text are
        inlined here. Beyond DIGEST_BUFFER_MAX turn events go first, so the rarer
        events (held requests, departures) outlive turns: the oldest turn's member
        loses all its turn events at once, so its collapsed line is never a partial
        count."""
        name = inline(self.store.fluffle(fluffle_id).name)
        self.digest.append(DigestEvent(self.clock(), fluffle_id, name, sid, inline(text), turn))
        while len(self.digest) > DIGEST_BUFFER_MAX:
            oldest = next((e for e in self.digest if e.turn is not None), None)
            if oldest is None:
                del self.digest[0]
                self.digest_dropped += 1
                continue
            kept = [e for e in self.digest if e.turn is None or e.sid != oldest.sid]
            self.digest_dropped += len(self.digest) - len(kept)
            self.digest = kept

    def _wake(self, sid: str) -> None:
        fut = self.waiters.get(sid)
        if fut and not fut.done():
            fut.set_result(None)

    def changed(self) -> None:
        """Rewrite the files the bash hooks and statusline read."""
        ids = self._mail_sids()
        write_atomic(paths.members_file(), "".join(f"{s}\n" for s in ids))
        write_atomic(paths.count_file(), f"{self.store.waiting_count()}\n")

    def _stop_courier(self, sid: str) -> None:
        """Cancel a courier still waking `sid` (run_courier kills its process), and forget its backoff."""
        self.courier_backoff.pop(sid, None)
        task = self.carriers.get(sid)
        if task is not None:
            task.cancel()

    def _away(self, sid: str) -> None:
        """The session is gone: keep its place and mail until the operator rejoins it."""
        m = self.store.member(sid)
        self.store.mark_away(sid)
        if m is not None and m.left is None and m.away is None:
            self._record(m.fluffle_id, f"{m.name} went away", sid=sid)
        self._stop_courier(sid)
        self._wake(sid)
        self.changed()

    def _record_drops(self, held: list[Message]) -> None:
        """One digest line per held request a removal or deletion is about to drop."""
        who = self._namer()
        for msg in held:
            self._record(msg.fluffle_id, f"#{msg.id} {who(msg.sender)} → {who(msg.recipient)} request dropped",
                         sid=msg.sender)

    def _remove(self, sid: str) -> None:
        m = self.store.member(sid)
        self._record_drops([h for h in self.store.held() if sid in (h.sender, h.recipient)])
        self.store.remove_member(sid)
        if m is not None and m.left is None:
            self._record(m.fluffle_id, f"{m.name} was removed", sid=sid)
        self._stop_courier(sid)
        self._wake(sid)  # its waiter answers "" and exits
        self.changed()

    # ---- ops

    def op_info(self, req):
        me = self._active(req["sid"])
        status = {r.get("sessionId"): r.get("status") for r in self.sessions}
        bun = self.store.bigbun()
        bigbun = {"name": "Big Bun", "status": status.get(bun, "not running")} if bun else None
        if not me:
            return {"fluffle": None, "members": [], "bigbun": bigbun}
        return {"fluffle": self.store.fluffle(me.fluffle_id).name,
                "members": [{"name": m.name, "status": self._member_status(m, status)}
                            for m in self.store.members(me.fluffle_id)],
                "bigbun": bigbun}

    def op_send(self, req):
        me = self._active(req["sid"])
        if not me:
            raise OpError("not in a fluffle")
        kind, to, body = req["kind"], req["to"], str(req["body"])
        if kind not in ("status", "request"):
            raise OpError("kind must be status or request")
        others = [m for m in self.store.members(me.fluffle_id) if m.session_id != me.session_id]
        to_bigbun = isinstance(to, str) and to.strip().lower() in BIGBUN_NAMES
        if to_bigbun:
            if not self.store.bigbun():
                raise OpError("no Big Bun is set up")
            targets = []
        elif to == "fluffle":
            targets = others
        elif to == me.name and not any(m.name == to for m in others):
            raise OpError("cannot send to yourself")
        else:
            targets = [m for m in others if m.name == to][:1]
            if not targets:
                raise OpError(f"unknown recipient {to}")
        reply_to = self._check_reply_to(req.get("reply_to"), me.session_id, me.fluffle_id)
        needs_ok = kind == "request" or reads_like_request(body)
        results = []
        if to_bigbun:
            # Never held: the Big Bun acts only on the operator's instructions (#8).
            bun = self.store.bigbun()
            m = self.store.insert_message(me.fluffle_id, me.session_id, bun, kind, body,
                                          "pending-delivery", reply_to=reply_to)
            results.append({"to": "Big Bun", "state": "pending-delivery", "id": m.id})
            self._wake(bun)
        for t in targets:
            free = not needs_ok or self.store.rule_allows(me.fluffle_id, me.session_id, t.session_id)
            state = "pending-delivery" if free else "held"
            m = self.store.insert_message(me.fluffle_id, me.session_id, t.session_id, kind, body, state,
                                          reply_to=reply_to)
            results.append({"to": t.name, "state": state, "id": m.id})
            if free:
                self._wake(t.session_id)
            else:
                self._record(me.fluffle_id, f"#{m.id} {me.name} → {t.name} request held",
                             sid=me.session_id)
                self._ask_bigbun_review(m, me.name, t.name)
        self.changed()
        resp = {"results": results}
        if any(r["state"] == "held" for r in results):
            resp["note"] = HELD_NOTE
        return resp

    def op_operator_send(self, req):
        """From the switchboard: never held, never classified, never a rule."""
        fluffle = self._live_fluffle(req["fluffle_id"])
        results = self._send_as(fluffle, OPERATOR_SENDER, req["to"], str(req["body"]))
        self.changed()
        return {"results": results}

    def _send_as(self, fluffle: Fluffle, sender: str, to: str, body: str,
                 reply_to: int | None = None) -> list[dict]:
        """Operator or Big Bun mail into `fluffle`: to one member (name matched
        case-insensitively) or every member with to="fluffle" (any case; no member
        may be named fluffle); delivered unheld."""
        if not body.strip():
            raise OpError("message needs a body")
        members = self.store.members(fluffle.id)
        if to.strip().lower() == "fluffle":
            targets = members
            if not targets:
                raise OpError(f"fluffle {fluffle.name} has no members")
        else:
            targets = [m for m in members if m.name.lower() == to.strip().lower()][:1]
            if not targets:
                raise OpError(f"unknown recipient {to}")
        results = []
        for t in targets:
            m = self.store.insert_message(fluffle.id, sender, t.session_id, "status", body,
                                          "pending-delivery", reply_to=reply_to)
            results.append({"to": t.name, "state": "pending-delivery", "id": m.id})
            self._wake(t.session_id)
        return results

    def _check_reply_to(self, raw, recipient_sid: str, fluffle_id: int, err_suffix: str = "") -> int | None:
        """A reply_to the caller may use: a message delivered to `recipient_sid`
        in fluffle `fluffle_id`."""
        if raw is None:
            return None
        if not isinstance(raw, int) or isinstance(raw, bool):
            raise OpError("reply_to must be a message id")
        try:
            # Outside SQLite's id range no message can match (and SQLite would raise).
            ref = self.store.message(raw) if 1 <= raw <= SQLITE_INT_MAX else None
        except FluffleError:
            ref = None
        # Only messages a session was shown as "[fluffle message #N ...]": outcome and
        # system rows carry no id of their own in what the session read.
        if (ref is None or ref.recipient != recipient_sid or ref.state != "delivered"
                or ref.fluffle_id != fluffle_id or ref.kind not in ("status", "request")):
            raise OpError(f"reply_to #{raw} is not a message you received{err_suffix}")
        return ref.id

    def op_drain(self, req):
        if req.get("mode"):
            self.modes[req["sid"]] = req["mode"]
        return {"text": self._take(req["sid"])}

    def _removed(self) -> list[dict]:
        # The away TTL's own removals don't count: a session resumed after it may go back to its old fluffle.
        return [{"fluffle_id": fid, "session_id": sid} for fid, sid in self.store.removed_pairs(AWAY_TTL)]

    def _sessions_age(self) -> float | None:
        """Seconds since the last good `agents()` listing, or None before the first. A failed listing keeps the old
        rows, so readers check this before trusting "sessions" (fluffle.orphans.SESSIONS_STALE_AFTER)."""
        return None if self.sessions_at == float("-inf") else time.monotonic() - self.sessions_at

    def op_state(self, req):
        fluffles = self.store.fluffles()
        return {
            "fluffles": [asdict(c) for c in fluffles],
            "members": [asdict(m) for c in fluffles for m in self.store.members(c.id)],
            "held": [asdict(m) for m in self.store.held()],
            "rules": [asdict(r) for r in self.store.rules()],
            "log": {str(c.id): [asdict(m) for m in self.store.log(c.id)] for c in fluffles},
            "sessions": self.sessions,
            "waiters": sorted(self.waiters),
            "bigbun": self.store.bigbun(),
            "bigbun_past": self.store.bigbun_past(),
            "delegate": self.delegate,
            "removed": self._removed(),
            "sessions_age": self._sessions_age(),
        }

    def op_roster(self, req):
        """Slim fluffle membership for read-only dashboards: live fluffles, live members, Big Bun, and how many
        messages are held for the operator (a count only: no bodies)."""
        fluffles = self.store.fluffles()
        return {
            "fluffles": [{"id": c.id, "name": c.name} for c in fluffles],
            "members": [{"fluffle_id": c.id, "name": m.name, "session_id": m.session_id,
                         "away": m.away is not None}
                        for c in fluffles for m in self.store.members(c.id)],
            "bigbun": self.store.bigbun(),
            "held": len(self.store.held()),
        }

    def op_bigbun_overview(self, req):
        self._require_bigbun(req["sid"])
        status = {r.get("sessionId"): r.get("status") for r in self.sessions}
        fluffles = self.store.fluffles()
        fluffle_names = {c.id: c.name for c in fluffles}
        who = self._namer()
        return {
            "fluffles": [{"id": c.id, "name": c.name,
                       "members": [{"name": m.name, "status": self._member_status(m, status),
                                    "session_id": m.session_id, "cwd": m.cwd}
                                   for m in self.store.members(c.id)]}
                      for c in fluffles],
            "held": [{"id": m.id,
                      "fluffle": (fluffle_names[m.fluffle_id] if m.fluffle_id in fluffle_names
                               else self.store.fluffle(m.fluffle_id).name),  # a deleted fluffle's
                      "from": who(m.sender), "to": who(m.recipient),
                      "kind": m.kind, "body": m.body}
                     for m in self.store.held()],
            "delegate": self.delegate,
            "removed": self._removed(),
            "sessions": [r for r in self.sessions if r.get("pid")],
            "sessions_age": self._sessions_age(),
            "bigbun": self.store.bigbun(),
        }

    def op_bigbun_log(self, req):
        self._require_bigbun(req["sid"])
        fluffle = self._fluffle_ref(req["fluffle"])
        n = req.get("n", BIGBUN_LOG_DEFAULT)
        if not isinstance(n, int) or isinstance(n, bool):
            raise OpError("bad request: n must be an integer")
        n = max(1, min(BIGBUN_LOG_MAX, n))
        # Only conversation rows: outcome/system rows are fluffled's own framing.
        rows = self.store.log(fluffle.id, limit=n, kinds=("status", "request"))
        who = self._namer()
        return {"fluffle": fluffle.name,
                "messages": [{"id": m.id, "reply_to": m.reply_to, "from": who(m.sender),
                              "to": who(m.recipient), "kind": m.kind, "state": m.state,
                              "body": m.edited_body if m.edited_body is not None else m.body,
                              "edited": m.edited_body is not None,
                              "decided_by": m.decided_by}
                             for m in rows]}

    def op_bigbun_send(self, req):
        """From the Big Bun: like operator_send, never held, never classified,
        never a rule; framed as the Big Bun's, which grants nothing."""
        self._require_bigbun(req["sid"])
        fluffle = self._fluffle_ref(req["fluffle"])
        reply_to = self._check_reply_to(req.get("reply_to"), self.store.bigbun(), fluffle.id,
                                        f" in fluffle {fluffle.name}")
        results = self._send_as(fluffle, BIGBUN_SENDER, req["to"], str(req["body"]), reply_to)
        self.changed()
        return {"results": results}

    @staticmethod
    def _check_fluffle_name_length(name: str) -> None:
        if len(name) > FLUFFLE_NAME_MAX:
            raise OpError(f"fluffle name is too long (max {FLUFFLE_NAME_MAX})")

    def op_new_fluffle(self, req):
        name = str(req["name"])
        self._check_fluffle_name_length(name)
        fluffle = self.store.create_fluffle(name)
        self._record(fluffle.id, "fluffle created")
        return {"fluffle_id": fluffle.id}

    def _live_fluffle(self, raw_id):
        """The fluffle an operator op targets; a deleted fluffle counts as missing."""
        fluffle = self.store.fluffle(int(raw_id))
        if fluffle.deleted is not None:
            raise OpError(f"no such fluffle: {fluffle.id}")
        return fluffle

    def op_set_bigbun(self, req):
        """Operator only (#9): the launcher names the session that is the Big Bun."""
        sid = str(req["sid"]).strip()
        if not sid:
            raise OpError("missing sid")
        m = self.store.member(sid)
        if m is not None and m.left is None:
            raise OpError("that session is in a fluffle")
        old = self.store.bigbun()
        self.store.set_bigbun(sid)  # also unpins: the operator vouches for whatever runs next
        # Re-registration un-pins even the same sid, so whatever process runs next
        # must not inherit approval power: delegate always resets.
        was_delegate, self.delegate, self.delegate_since_id = self.delegate, False, None
        if old == sid and not was_delegate:
            return {}
        if old and old != sid:
            self.store.move_pending(old, sid)  # a new conversation inherits its mail
            self._stop_courier(old)
            self._wake(old)
        if was_delegate:
            # After the move: it lands after any moved "on".
            self._notify_bigbun(sid, frame_notice(body=DELEGATE_OFF_NOTICE))
        self.changed()
        self._wake(sid)
        return {}

    def op_set_delegate(self, req):
        """Operator only (#15): let the Big Bun decide held requests, or take that back."""
        on = req["on"]
        if type(on) is not bool:
            raise OpError("bad request: on must be true or false")
        bun = self.store.bigbun()
        if on and not bun:
            raise OpError("no Big Bun is set up")
        if on != self.delegate:
            self.delegate = on
            if bun:
                notice = self._notify_bigbun(
                    bun, frame_notice(body=DELEGATE_ON_NOTICE if on else DELEGATE_OFF_NOTICE))
                self.delegate_since_id = notice.id if on else None
                self._wake(bun)
                self.changed()
            else:
                self.delegate_since_id = None
        return {"delegate": self.delegate}

    def _rejoining(self, req) -> Member:
        """The away member `req["sid"]` names; OpError when there is none."""
        m = self.store.member(req["sid"])
        if m is None or m.left is not None:
            raise OpError("not a member")
        if m.away is None:
            raise OpError(f"{m.name} is not away")
        return m

    async def op_rejoin(self, req):
        """Bring an away member back as live session `new_sid`: the same session
        resumed, or (moving its mail and rules) a new one the operator vouches for.
        Sessions are re-listed first: the ticker's listing can be a tick old, or
        much older while fluffle is off, and miss a session that was just resumed."""
        self._rejoining(req)  # fail fast, before listing
        new_sid = req["new_sid"]
        try:
            joined_late = await self._refresh_sessions()
            if not self._session_pids(new_sid) and joined_late:
                await self._refresh_sessions()  # that listing may predate the session
        except Exception as e:
            raise OpError(f"session listing failed ({type(e).__name__})") from None
        return self._rejoin(req)

    def _rejoin(self, req):
        """op_rejoin after the listing: every check again (no awaits: atomic)."""
        sid, new_sid = req["sid"], req["new_sid"]
        m = self._rejoining(req)
        listed = self._session_pids(new_sid)
        if not listed:
            raise OpError("session not running")
        if len(listed) > 1:
            raise OpError("session listed twice; refusing")
        if self._is_bigbun(new_sid):
            raise OpError("that session is the Big Bun")
        if new_sid != sid:
            other = self.store.member(new_sid)
            if other is not None and other.left is None:
                raise OpError("session is already in a fluffle")
            self.store.rebind(sid, new_sid)
        self.store.set_pid(new_sid, listed[0])
        self.store.clear_away(new_sid)
        fluffle = self.store.fluffle(m.fluffle_id)
        body = (f"You are back in fluffle {fluffle.name} as {m.name}." if new_sid == sid
                # a new session has no memory of the fluffle: brief it like an invite
                else self._welcome(fluffle, m.name, new_sid,
                                   f"You are taking over in fluffle {fluffle.name}"))
        self.store.insert_message(fluffle.id, SYSTEM_SENDER, new_sid, "system", body,
                                  "pending-delivery")  # framed at delivery (_frame)
        self._record(fluffle.id, f"{m.name} rejoined" if new_sid == sid
                     else f"{m.name} rejoined as a new session", sid=new_sid)
        self.changed()
        self._wake(new_sid)
        return {}

    def op_rename_fluffle(self, req):
        fluffle = self._live_fluffle(req["fluffle_id"])
        name = str(req["name"]).strip()
        if not name:
            raise OpError("fluffle name must not be blank")
        self._check_fluffle_name_length(name)
        if name == fluffle.name:
            return {}
        self.store.rename_fluffle(fluffle.id, name)
        self._record(fluffle.id, f"renamed from {fluffle.name}")  # after: listed under the new name
        body = f"fluffle {fluffle.name} is now {name}."
        for m in self.store.members(fluffle.id):
            self.store.insert_message(fluffle.id, SYSTEM_SENDER, m.session_id, "system",
                                      body, "pending-delivery")
            self._wake(m.session_id)
        self.changed()
        return {}

    def op_delete_fluffle(self, req):
        fluffle = self._live_fluffle(req["fluffle_id"])
        members = self.store.members(fluffle.id)
        sids = [m.session_id for m in members]
        # Away members come back as non-members anyway (rejoin refuses them), so a
        # notice to them would stay pending for good.
        present = [m.session_id for m in members if m.away is None]
        self._record_drops([h for h in self.store.held() if h.fluffle_id == fluffle.id])
        self._record(fluffle.id, "fluffle deleted")
        # In no fluffle, so it is still delivered once the member has left (pending_for).
        framed = frame_system(fluffle_name=fluffle.name,
                              body=f"fluffle {fluffle.name} was deleted; you are no longer in a fluffle.")
        for sid in present:
            self.store.insert_message(NO_FLUFFLE, SYSTEM_SENDER, sid, "system", framed, "pending-delivery")
        self.store.delete_fluffle(fluffle.id)
        for sid in sids:
            self._stop_courier(sid)
            self._wake(sid)  # its waiter answers "" and the Stop hook exits
        self.changed()
        return {}

    def op_invite(self, req):
        fluffle = self._live_fluffle(req["fluffle_id"])
        sid = req["sid"]
        wants_brief = req.get("brief", False)
        if not isinstance(wants_brief, bool):
            raise OpError("bad request: brief must be true or false")
        prompt = req.get("prompt")
        if prompt is not None and not isinstance(prompt, str):
            raise OpError("bad request: prompt must be a string")
        if self._is_bigbun(sid):
            raise OpError("that session is the Big Bun")
        name = self._member_name(fluffle.id, str(req["name"]))
        listed = next((r for r in self.sessions if r.get("sessionId") == sid), {})
        cwd = listed.get("cwd")
        pids = self._session_pids(sid)
        self.store.add_member(fluffle.id, sid, name, cwd=cwd if isinstance(cwd, str) else None,
                              pid=pids[0] if len(pids) == 1 else None)
        body = self._welcome(fluffle, name, sid, f"You joined fluffle {fluffle.name}")
        self.store.insert_message(fluffle.id, SYSTEM_SENDER, sid, "system", body,
                                  "pending-delivery")  # framed at delivery (_frame)
        if wants_brief:
            self.store.insert_message(fluffle.id, SYSTEM_SENDER, sid, "system", self._briefing(fluffle, sid),
                                      "pending-delivery")
        if prompt and prompt.strip():
            # The operator's starter prompt from spawn: delivered in id order, so after the welcome and briefing.
            self.store.insert_message(fluffle.id, OPERATOR_SENDER, sid, "status", prompt, "pending-delivery")
        self.changed()
        self._wake(sid)
        return {"name": name}

    def _briefing(self, fluffle, sid: str) -> str:
        """The fluffle's history so far for a new member (fluffle.brief): every conversation message the operator
        let through, with the same visibility as bigbun_log; held and dropped request bodies only counted."""
        status = {r.get("sessionId"): r.get("status") for r in self.sessions}
        members = [(m.name, self._member_status(m, status)) for m in self.store.members(fluffle.id)
                   if m.session_id != sid]
        bun = self.store.bigbun()
        if bun:
            members.append(("Big Bun", status.get(bun, "not running")))
        who = self._namer()
        entries, withheld = [], 0
        for m in self.store.log(fluffle.id, kinds=("status", "request")):
            if sid in (m.sender, m.recipient):
                continue
            if m.state in ("held", "dropped"):
                withheld += m.kind == "request"
                continue
            entries.append(brief.Entry(m.id, m.created, who(m.sender), who(m.recipient), m.kind,
                                       m.edited_body if m.edited_body is not None else m.body, m.reply_to))
        return brief.build(fluffle.name, members, entries, withheld=withheld)

    def _welcome(self, fluffle, name: str, sid: str, opening: str) -> str:
        """What a session needs to work in a fluffle it has no context for."""
        others = [m.name for m in self.store.members(fluffle.id) if m.session_id != sid]
        return (f"{opening} as {name}. Other members: "
                f"{', '.join(others) or 'none yet'}. Use fluffle_send(to, kind, body) with to = "
                f"a member name or \"fluffle\" for everyone. kind \"status\" (news) is delivered "
                f"at once; kind \"request\" (asking someone to act) waits for the operator's "
                f"approval, so keep working after sending one. Use fluffle_info() to see members.")

    def _member_name(self, fluffle_id: int, raw: str, exclude: str | None = None) -> str:
        """Normalized `raw`, suffixed -2, -3, ... until no other member of the
        fluffle has it (case-insensitively); `exclude` is the session being renamed."""
        base = normalize_name(raw)
        if not base:
            raise OpError("name must contain letters or digits")
        if is_reserved(base):
            raise OpError(f"name {base} is reserved")
        taken = {m.name.lower() for m in self.store.members(fluffle_id) if m.session_id != exclude}
        name, n = base, 1
        while name.lower() in taken:
            n += 1
            suffix = f"-{n}"
            name = base[:NAME_MAX - len(suffix)].rstrip("-") + suffix
        return name

    def op_rename_member(self, req):
        """Operator only: rename a member, away ones included (not departed ones)."""
        me = self.store.member(req["sid"])
        if me is None or me.left is not None:
            raise OpError("not in a fluffle")
        name = self._member_name(me.fluffle_id, str(req["name"]), exclude=me.session_id)
        if name == me.name:
            return {"name": name}
        self.store.rename_member(me.session_id, name)
        # Everyone, the renamed member included, learns the name fluffle_send now takes.
        body = f"{me.name} is now {name}."
        for m in self.store.members(me.fluffle_id):
            self.store.insert_message(me.fluffle_id, SYSTEM_SENDER, m.session_id, "system",
                                      body, "pending-delivery")
            self._wake(m.session_id)
        self.changed()
        return {"name": name}

    def op_remove(self, req):
        self._remove(req["sid"])
        return {}

    def op_decide(self, req):
        action = req["action"]
        if action not in ACTIONS:
            raise OpError(f"action must be one of {', '.join(ACTIONS)}")
        msg = self._held_msg(int(req["msg_id"]))
        edited = None
        if action == "edit":
            edited = str(req.get("body") or "")
            if not edited.strip():
                raise OpError("edit needs a body")
        self._decide(msg, action, edited, by=None)
        return {}

    def op_bigbun_decide(self, req):
        """From the Big Bun, while the operator has delegate mode on (#15):
        approve or drop a held request; the decision is marked as the Big Bun's."""
        self._require_bigbun(req["sid"])
        if not self.delegate:
            raise OpError(DELEGATE_REFUSED)
        action = req["action"]
        if action not in BIGBUN_ACTIONS:
            raise OpError("action must be approve or drop")
        msg_id = req["msg_id"]
        if not isinstance(msg_id, int) or isinstance(msg_id, bool):
            raise OpError("bad request: msg_id must be an integer")
        msg = self._held_msg(msg_id)
        # A requester lobbying the Big Bun could launder its own request past the operator.
        # Count from the earlier of the hold and delegate mode going on, so lobbying
        # ahead of the request ("approve what I send next") is caught too.
        since = min(self.delegate_since_id, msg.id)
        if self.store.sent_after(msg.sender, self.store.bigbun(), since):
            raise OpError(DELEGATE_LAUNDERED)
        self._decide(msg, action, None, by=BIGBUN_SENDER)
        return {"id": msg.id, "decision": "approved" if action == "approve" else "dropped"}

    def _held_msg(self, msg_id: int) -> Message:
        """The held message `msg_id`; "not held" when it is missing or decided."""
        try:
            msg = self.store.message(msg_id)
        except FluffleError:
            raise OpError("not held") from None
        if msg.state != "held":
            raise OpError("not held")
        return msg

    def _decide(self, msg: Message, action: str, edited: str | None, by: str | None) -> None:
        """Carry out a validated decision on held `msg`; `by` is None for the
        operator, BIGBUN_SENDER for the Big Bun (stored as decided_by)."""
        if action == "drop":
            self.store.set_state(msg.id, "dropped", decided_by=by)
            decision, shown = "dropped", msg.body
        else:
            self.store.set_state(msg.id, "pending-delivery", edited_body=edited, decided_by=by)
            if action == "approve_always":
                self.store.add_rule(msg.fluffle_id, msg.sender, msg.recipient)
            decision = {"approve": "approved", "edit": "edited and approved",
                        "approve_always": "approved, and future requests allowed"}[action]
            shown = edited if edited is not None else msg.body
            self._wake(msg.recipient)
        if by is None:  # the Big Bun's own decisions stay out of its digest
            who = self._namer()
            self._record(msg.fluffle_id, f"#{msg.id} {who(msg.sender)} → "
                         f"{who(msg.recipient)} {decision} by the operator", sid=msg.sender)
        if by == BIGBUN_SENDER:
            decision = f"{decision} by Big Bun"
        outcome = frame_outcome(msg_id=msg.id, recipient_name=self._name(msg.recipient),
                                fluffle_name=self.store.fluffle(msg.fluffle_id).name,
                                decision=decision, body=shown)
        self.store.insert_message(msg.fluffle_id, SYSTEM_SENDER, msg.sender, "outcome",
                                  outcome, "pending-delivery")
        self._wake(msg.sender)
        self.changed()

    def op_shutdown(self, req):
        return {}  # handle() ends serve() once this response is flushed

    def op_revoke(self, req):
        self.store.revoke_rule(int(req["rule_id"]))
        return {}

    # ---- wait (long poll)

    async def wait(self, req, reader, writer) -> dict | None:
        sid = req["sid"]
        if req.get("mode"):
            self.modes[sid] = req["mode"]
        if not self._present(sid) and not self._pending(sid):  # a deleted fluffle's notice
            raise OpError("not in a fluffle")
        if sid in self.waiters:
            raise OpError("waiter exists")
        loop = asyncio.get_running_loop()
        gone = asyncio.ensure_future(reader.read(1))  # EOF (or stray bytes) = client gone
        fut = None
        try:
            while True:
                text = self._take(sid)
                if text or not self._present(sid):
                    return {"text": text}
                fut = self.waiters[sid] = loop.create_future()
                await asyncio.wait({fut, gone}, return_when=asyncio.FIRST_COMPLETED)
                if not fut.done():
                    return None  # connection dropped; nothing delivered
                del self.waiters[sid]
        finally:
            if fut is not None and self.waiters.get(sid) is fut:
                del self.waiters[sid]
            gone.cancel()

    # ---- connections

    async def handle(self, reader, writer) -> None:
        self.writers.add(writer)
        try:
            while line := await reader.readline():
                try:
                    req = json.loads(line)
                except ValueError:
                    req = None
                if not isinstance(req, dict):
                    resp = {"ok": False, "error": "bad request"}
                else:
                    resp = await self.dispatch(req, reader, writer)
                    if resp is None:
                        return
                writer.write((json.dumps(resp) + "\n").encode())
                await writer.drain()
                if isinstance(req, dict) and req.get("op") == "shutdown" and resp.get("ok"):
                    if not self.stop.done():
                        self.stop.set_result(None)
                    return
                if isinstance(req, dict) and req.get("op") == "wait":
                    return
        except (ConnectionError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            self.writers.discard(writer)
            writer.close()

    def _session_pids(self, sid: str) -> list[int | None]:
        """The pid of every listed row for `sid` (None where unreadable)."""
        return self._session_pids_in(self.sessions, sid)

    @staticmethod
    def _session_pids_in(rows: list[dict], sid: str) -> list[int | None]:
        out = []
        for r in rows:
            if r.get("sessionId") != sid:
                continue
            try:
                out.append(int(r["pid"]) if r.get("pid") is not None else None)
            except (TypeError, ValueError):
                out.append(None)
        return out

    async def _verify_session(self, writer, sid) -> str | None:
        """Why the peer may not act as session `sid`, or None. The peer's
        nearest Claude Code ancestor must be the process `claude agents` lists
        for that session. Fails closed."""
        if not isinstance(sid, str) or not sid:
            return "no session id"
        if not paths.enabled():
            return "fluffle is off"
        try:
            mine = await self.session_pid(writer)
        except Exception as e:
            return f"peer check failed ({type(e).__name__})"
        if mine is None:
            return "not started from a Claude session"
        pinned = self.store.bigbun_pid() if self._is_bigbun(sid) else None
        if pinned is not None:
            return None if mine == pinned else "session belongs to another process"
        found = self._session_pids(sid)
        if not found or time.monotonic() - self.sessions_at > SESSIONS_MAX_AGE:
            # A session newer than the listing, or a listing too old to trust.
            try:
                joined_late = await self._refresh_sessions()
                found = self._session_pids(sid)
                if not found and joined_late:
                    # That listing may have run before this session existed.
                    await self._refresh_sessions()
                    found = self._session_pids(sid)
            except Exception as e:
                return f"session listing failed ({type(e).__name__})"
        if not found or found == [None]:
            return "session not found"
        if len(found) > 1:
            # The listing comes from user-writable session files: a second row
            # for one sid may be forged, so trust neither.
            return "ambiguous session"
        return None if found[0] == mine else "session belongs to another process"

    async def _refresh_sessions(self) -> bool:
        """Re-list sessions for a session op; concurrent callers share one
        `agents()` run (each gets its result or its exception). True when this
        caller joined a listing that was already under way, so its rows may
        predate the caller's session."""
        joined_late = self._listing is not None and self._listing_running
        if self._listing is None:
            self._listing = asyncio.ensure_future(self._list_sessions())
            # Retrieve a failure even when every awaiter was cancelled, so the
            # loop never logs "Task exception was never retrieved".
            self._listing.add_done_callback(lambda t: t.cancelled() or t.exception())
        await asyncio.shield(self._listing)  # one caller cancelled must not cancel the rest
        return joined_late

    async def _list_sessions(self) -> None:
        self._listing_running = True
        try:
            rows = await asyncio.to_thread(self.agents)
            self.sessions, self.sessions_at = rows, time.monotonic()
        finally:
            self._listing, self._listing_running = None, False

    async def dispatch(self, req, reader, writer) -> dict | None:
        op = req.get("op")
        if any(k in req and not isinstance(req[k], str) for k in _STR_FIELDS):
            return {"ok": False, "error": "bad request"}
        # No session may take a fixed sender id (#14); one choke point for every op.
        if any(isinstance(req.get(k), str) and req[k].strip() in RESERVED_SIDS
               for k in ("sid", "new_sid")):
            return {"ok": False, "error": "reserved session id"}
        if isinstance(op, str) and op not in SESSION_OPS:
            try:
                reason = await self.authorize(writer)
            except Exception as e:
                reason = f"peer check failed ({type(e).__name__})"
            if reason:
                print(f"fluffled: refused {_log_safe(op)}: {reason}", file=sys.stderr)
                return {"ok": False, "error": f"operator only: {reason}"}
        elif isinstance(op, str):  # a session op
            reason = await self._verify_session(writer, req.get("sid"))
            if reason:
                print(f"fluffled: refused {op} for {_log_safe(str(req.get('sid')))[:8]}: {reason}",
                      file=sys.stderr)
                return {"ok": False, "error": f"not your session: {reason}"}
        try:
            if op == "wait":
                resp = await self.wait(req, reader, writer)
                return None if resp is None else {"ok": True, **resp}
            fn = getattr(self, f"op_{op}", None) if isinstance(op, str) else None
            if fn is None:
                return {"ok": False, "error": f"unknown op {op}"}
            resp = fn(req)
            if inspect.isawaitable(resp):  # an op that must await (rejoin re-lists sessions)
                resp = await resp
            return {"ok": True, **resp}
        except KeyError as e:
            return {"ok": False, "error": f"missing {e.args[0]}"}
        except (OpError, FluffleError) as e:
            return {"ok": False, "error": str(e)}
        except (TypeError, ValueError) as e:
            return {"ok": False, "error": f"bad request: {e}"}
        except Exception as e:
            print(f"fluffled: op {op} failed: {e!r}", file=sys.stderr)
            return {"ok": False, "error": f"internal error: {e}"}

    # ---- periodic work

    async def tick_once(self) -> None:
        if not paths.enabled():
            # Fluffle is off: leave sessions alone (no listing, reaping or courier).
            if not self.paused:
                print("fluffled: fluffle is off; reaper and courier paused", file=sys.stderr)
                self.paused = True
            return
        self.paused = False
        try:
            rows = await asyncio.to_thread(self.agents)
        except Exception as e:  # never reap on a failed listing
            print(f"fluffled: agents failed: {e}", file=sys.stderr)
            return
        self.sessions, self.sessions_at = rows, time.monotonic()
        self._pin_bigbun(rows)
        active = self.store.active_session_ids()
        gone: set[str] = set()
        for sid in sorted(active):
            listed = self._session_pids_in(rows, sid)
            if len(listed) != 1:  # gone, or listed twice (one may be forged)
                self._away(sid)
                gone.add(sid)
                continue
            m = self.store.member(sid)
            if m.pid is None and listed[0] is not None:
                self.store.set_pid(sid, listed[0])  # invited before pids were recorded
            elif m.pid != listed[0]:
                # Same session id, another process: killed and resumed between
                # ticks. Only the operator decides that it is the same member.
                self._away(sid)
                gone.add(sid)
        # After reaping, so a session that went away this tick records no turn.
        self._record_turns(rows, set(active) - gone)
        now = time.time()
        for m in self.store.away_members():
            if now - m.away > AWAY_TTL:
                self._remove(m.session_id)
        await self.courier_tick(rows)

    def _record_turns(self, rows: list[dict], active: set[str]) -> None:
        """Digest each present member's busy/idle changes since the last listing.
        `active` is the member sessions still present after this tick's reaping.
        A first sighting records nothing; away and departed sessions are forgotten.
        Only busy and idle are remembered, so busy -> unknown -> idle is still a turn."""
        status = {r.get("sessionId"): r.get("status") for r in rows}
        for sid in list(self.last_status):
            if sid not in active:
                del self.last_status[sid]
        for sid in sorted(active):
            cur, prev = status.get(sid), self.last_status.get(sid)
            if prev in TURN_STATUSES and cur in TURN_STATUSES and prev != cur:
                m = self.store.member(sid)
                self._record(m.fluffle_id, m.name, sid=sid, turn=cur)
            if cur in TURN_STATUSES:
                self.last_status[sid] = cur

    async def courier_tick(self, rows: list[dict]) -> None:
        if COURIER_MODE == "dropped":
            return
        by_sid = {r.get("sessionId"): r for r in rows}
        names = Counter(r.get("name") for r in rows)
        now = time.time()
        for sid in self._mail_sids():
            r = by_sid.get(sid)
            # Unknown mode qualifies (a fresh invitee has reported none yet);
            # only a known bypassPermissions session is out of the courier's class.
            mode = self.modes.get(sid)
            if (sid in self.waiters or sid in self.couriering or not r
                    or r.get("status") != "idle" or mode == "bypassPermissions"):
                continue
            # SendMessage addresses sessions by name: an ambiguous name could
            # carry this member's messages to someone else.
            name = r.get("name")
            if not isinstance(name, str) or not name or names[name] != 1:
                continue
            msgs = self._pending(sid)
            # Wake once per batch of new mail: mail already covered by a wake waits for the hook.
            fresh = [m for m in msgs if m.id > self.woken.get(sid, 0)]
            if not fresh or now - fresh[0].created <= COURIER_DELAY:
                continue
            retry_at = self.courier_backoff.get(sid, (0.0, 0.0))[0]
            if now < retry_at:
                continue
            task = asyncio.create_task(self._carry(sid, name, msgs))
            self._tasks.add(task)
            self.carriers[sid] = task
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda t, sid=sid: self.carriers.pop(sid, None)
                                   if self.carriers.get(sid) is t else None)

    async def _carry(self, sid: str, name: str, msgs: list[Message]) -> None:
        """Wake an idle session about `msgs`. The mail stays pending: the woken turn's hook delivers it."""
        newest = max(m.id for m in msgs)
        self.couriering.add(sid)
        try:
            await self.courier(name, wake_text(len(msgs)))
        except Exception as e:
            delay = courier_retry_delay(self.courier_backoff.get(sid, (0.0, None))[1])
            self.courier_backoff[sid] = (time.time() + delay, delay)
            print(f"fluffled: courier to {name} failed: {e}; retrying in {delay:.0f}s", file=sys.stderr)
        else:
            self.woken[sid] = max(newest, self.woken.get(sid, 0))
            self.courier_backoff.pop(sid, None)
        finally:
            self.couriering.discard(sid)

    def _digest_pending(self) -> bool:
        """True while the last digest fluffled queued is still undelivered. A Big Bun
        rotation moves it (move_pending) without changing its id."""
        if self.digest_msg_id is None:
            return False
        try:
            return self.store.message(self.digest_msg_id).state == "pending-delivery"
        except FluffleError:  # pruned
            return False

    def digest_once(self) -> None:
        """Send the buffered events to the Big Bun as one digest, then start a new window.
        With no Big Bun the events are dropped; an empty window sends nothing. While
        an earlier digest is undelivered nothing is sent and the window keeps growing,
        so the next digest covers the whole gap."""
        bun = self.store.bigbun()
        if bun and self._digest_pending():
            return
        now, start, events, dropped = self.clock(), self.window_start, self.digest, self.digest_dropped
        # Start the new window first, so a failure below cannot resend this digest.
        self.digest, self.window_start, self.digest_dropped = [], now, 0
        if bun and events:
            body = format_body(events, dropped=dropped)
            # Not _notify_bigbun: the new row's id is kept to coalesce later digests.
            framed = frame_digest(start=start, end=now, body=body)
            m = self.store.insert_message(NO_FLUFFLE, SYSTEM_SENDER, bun, "system", framed, "pending-delivery")
            self.digest_msg_id = m.id
            self._wake(bun)
            self.changed()

    def maybe_digest(self) -> None:
        """Digest once the window is due; while fluffle is off the buffer is kept."""
        if self.clock() - self.window_start >= self.digest_interval and paths.enabled():
            self.digest_once()

    async def ticker(self, tick: float) -> None:
        while True:
            try:
                await self.tick_once()
            except Exception as e:
                print(f"fluffled: tick failed: {e}", file=sys.stderr)
            try:  # its own guard: a tick failing every time must not starve the digest
                self.maybe_digest()
            except Exception as e:
                print(f"fluffled: digest failed: {e}", file=sys.stderr)
            await asyncio.sleep(tick)


def _take_lock(path: Path):
    """Hold an exclusive lock for the daemon's lifetime; closing the fd releases it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise AlreadyRunning(f"fluffled is already running (lock held on {path})") from None
    return fd


def _claim_socket(sock: Path) -> None:
    if not os.path.lexists(sock):
        return
    if not stat.S_ISSOCK(os.lstat(sock).st_mode):
        sock.unlink()  # a plain file would make bind fail
        return
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.connect(str(sock))
    except OSError:
        sock.unlink()  # stale: nothing is listening
        return
    finally:
        probe.close()
    raise AlreadyRunning(f"fluffled is already running at {sock}")


async def serve(store: Store, sock: Path, *,
                agents: Callable[[], list[dict]] = claude_agents,
                courier: Callable[[str, str], Awaitable[None]] = run_courier,
                tick: float = 5.0, authorize: Authorize = peer.check,
                session_pid: SessionPid = peer.session_pid,
                clock: Callable[[], float] = time.time,
                digest_interval: float = DIGEST_INTERVAL,
                on_start: Callable[["Fluffled"], None] | None = None) -> None:
    sock = Path(sock)
    lock_fd = _take_lock(sock.parent / "fluffled.lock")
    try:
        await _serve(store, sock, agents, courier, tick, authorize, session_pid, clock,
                     digest_interval, on_start)
    finally:
        os.close(lock_fd)


async def _serve(store, sock, agents, courier, tick, authorize, session_pid, clock,
                 digest_interval, on_start) -> None:
    _claim_socket(sock)
    fluffled = Fluffled(store, agents=agents, courier=courier, authorize=authorize,
                  session_pid=session_pid, clock=clock, digest_interval=digest_interval)
    if on_start is not None:
        on_start(fluffled)
    fluffled.changed()
    server = await asyncio.start_unix_server(fluffled.handle, path=str(sock), limit=1 << 20)
    os.chmod(sock, 0o600)
    ticker = asyncio.create_task(fluffled.ticker(tick))
    pruning = asyncio.create_task(pruner(store, fluffled.changed))
    try:
        # Not serve_forever() or `async with server`: on exit both wait for
        # every open connection, so a held waiter would block shutdown.
        await fluffled.stop
    finally:
        ticker.cancel()
        pruning.cancel()
        for t in list(fluffled._tasks):
            t.cancel()
        server.close()
        for w in list(fluffled.writers):
            w.close()
        sock.unlink(missing_ok=True)
        try:  # no daemon, nothing waiting: clear the statusline badge
            write_atomic(paths.count_file(), "0\n")
        except OSError:
            pass


async def _run(store: Store) -> None:
    task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await serve(store, paths.socket_path())
    except asyncio.CancelledError:
        pass


def main() -> int:
    store = Store(paths.db_path())
    try:
        asyncio.run(_run(store))
    except AlreadyRunning:
        print("fluffled: already running", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        pass
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
