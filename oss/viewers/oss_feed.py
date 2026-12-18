#!/usr/bin/env python3
"""Live, read-only feed of OSS mailbox traffic for a human watching a terminal.

Sources: the daemon ledger (oss-run/bridged.db, opened mode=ro) lists the messages and local replies; the hub
API supplies sender, recipient, body and timestamps (GET /v1/messages/<id>) and agent presence (GET /v1/agents).
The hub has no list endpoint, so the ledger is the index. Only GET requests are made. The bot key is read from
a file and sent as a header; it is never printed or logged. Nothing is sent, acked, replied or written.

  oss_feed.py [--run-dir DIR] [--once] [--width N] [--limit N]

q or Ctrl-C quits. Refresh is every 2 s. Colours follow the pod meters: green ok, yellow waiting, red bad.
"""
import argparse
import json
import os
import select
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

REFRESH_S = 2.0
STALE_S = 600.0            # stop polling a message nobody has touched for this long
FETCH_TTL_S = 4.0          # re-read a non-terminal message at most this often
TERMINAL = {"replied", "rejected", "expired"}
SUBJECT_MAX = 60
GREEN, YELLOW, RED, DIM, WHITE = 78, 220, 203, 247, 255
STATE_COLOUR = {"queued": YELLOW, "delivered": GREEN, "replied": GREEN, "rejected": RED, "expired": RED}
# Ledger-only fallback (hub unreachable): the daemon's local state mapped onto the hub vocabulary.
LEDGER_STATE = {"held": "queued", "injecting": "queued", "failed": "queued", "injected": "delivered",
                "done": "delivered", "dropped": "rejected"}


# ------------------------------------------------------------------ formatting (pure, unit tested)

def parse_ts(value):
    """ISO-8601 string (Z or offset, optional fraction) or epoch number to epoch seconds, else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def clock(ts):
    return "--:--:--" if ts is None else datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def latency(seconds):
    """Compact duration: 0.4s, 12s, 3m05s, 2h10m, 3d. None or negative shows a dash."""
    if seconds is None or seconds < 0:
        return "-"
    if seconds < 10:
        return f"{seconds:.1f}s"
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d"


def state_of(hub_state, ledger_state=None):
    """Hub state wins; otherwise map the daemon's local state; unknown values show as 'unknown'."""
    s = (hub_state or "").lower()
    if s in STATE_COLOUR:
        return s
    if s:
        return "unknown"
    return LEDGER_STATE.get((ledger_state or "").lower(), "unknown")


def clean(text):
    """One printable line: control characters (ESC, CR, LF, ...) become spaces, so message text can never
    drive the terminal."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(text or "")).split())


def subject_of(body, limit=SUBJECT_MAX):
    for line in str(body or "").splitlines():
        line = clean(line)
        if line:
            return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return "(empty)"


def cells(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1 for c in s)


def fit(text, width):
    """Pad or cut to exactly `width` terminal cells (ellipsis when cut)."""
    if width <= 0:
        return ""
    out, used = "", 0
    for c in text:
        w = cells(c)
        if used + w > width - (1 if cells(text) > width else 0):
            break
        out, used = out + c, used + w
    if cells(text) > width:
        out += "…"
        used += 1
    return out + " " * (width - used)


def paint(text, colour, on=True, bold=False):
    return f"\x1b[{1 if bold else 0};38;5;{colour}m{text}\x1b[0m" if on else text


def row_line(r, width, color=True, indent=False):
    """One feed line. Tiers: >=100 full; 80-99 drops reply latency; 60-79 drops latency and the sender
    prefix; <60 time, state, subject. Always exactly `width` cells (so stale text never lingers)."""
    st = r["state"]
    ind = "  ↳ " if indent else ""
    pair = f"{r['sender']} → {r['recipient']}"
    lat = f"{latency(r.get('delivery_s')):>6} {latency(r.get('reply_s')):>6}"
    if width >= 100:
        fixed = [(clock(r["ts"]), WHITE), ("  ", 0), (fit(ind + pair, 34), WHITE), (" ", 0),
                 (fit(st, 9), STATE_COLOUR.get(st, DIM)), (" ", 0), (lat, DIM), ("  ", 0)]
    elif width >= 80:
        fixed = [(clock(r["ts"]), WHITE), (" ", 0), (fit(ind + pair, 30), WHITE), (" ", 0),
                 (fit(st, 9), STATE_COLOUR.get(st, DIM)), (" ", 0), (f"{latency(r.get('delivery_s')):>6}", DIM), (" ", 0)]
    elif width >= 60:
        fixed = [(clock(r["ts"]), WHITE), (" ", 0), (fit(ind + r["recipient"], 16), WHITE), (" ", 0),
                 (fit(st, 9), STATE_COLOUR.get(st, DIM)), (" ", 0)]
    else:
        fixed = [(clock(r["ts"]), WHITE), (" ", 0), (fit(st[:4], 4), STATE_COLOUR.get(st, DIM)), (" ", 0)]
    used = sum(cells(t) for t, _ in fixed)
    subj = fit(r["subject"], max(0, width - used))
    parts = [paint(t, c, color) if c else t for t, c in fixed]
    return "".join(parts) + subj


def header_lines(agents, width, now=None, color=True, source_note=""):
    """agents: list of (name, online). Returns two lines: counts and the offline names."""
    up = [n for n, o in agents if o]
    down = [n for n, o in agents if not o]
    title = paint("OSS feed", WHITE, color, True) + paint(f"  {clock(now or time.time())}", DIM, color)
    count = paint(f"  {len(up)} online", GREEN if up else RED, color, True)
    count += paint(f"  {len(down)} offline", RED if down else DIM, color, bool(down))
    if source_note:
        count += paint(f"  {source_note}", YELLOW, color)
    names = (" offline: " + ", ".join(down)) if down else " all agents online"
    return [title + count, paint(fit(names, width), DIM, color)]


def column_header(width, color=True):
    if width >= 100:
        t = f"{'time':8}  {fit('sender → recipient', 34)} {fit('state', 9)} {'deliv':>6} {'reply':>6}  subject"
    elif width >= 80:
        t = f"{'time':8} {fit('sender → recipient', 30)} {fit('state', 9)} {'deliv':>6} subject"
    elif width >= 60:
        t = f"{'time':8} {fit('to', 16)} {fit('state', 9)} subject"
    else:
        t = f"{'time':8} {'st':4} subject"
    return paint(fit(t, width), DIM, color)


# ------------------------------------------------------------------ sources (read-only)

def read_ledger(path, limit=40):
    """Newest deliveries plus all local replies for them. Opened mode=ro with query_only."""
    uri = Path(path).expanduser().resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
        db.execute("PRAGMA query_only=ON")
        deliveries = db.execute("SELECT id, agent_id, state, updated FROM deliveries ORDER BY updated DESC LIMIT ?",
                                (limit,)).fetchall()
        ids = [d[0] for d in deliveries]
        replies = []
        if ids:
            q = ",".join("?" * len(ids))
            replies = db.execute(f"SELECT in_reply_to, message, state, created FROM replies "
                                 f"WHERE in_reply_to IN ({q}) ORDER BY created", ids).fetchall()
        names = dict(db.execute("SELECT agent_id, name FROM agents").fetchall())
        peers = {}
        if ids:
            peers = {r[0]: r[1:] for r in db.execute(
                f"SELECT id, from_name, body, created FROM peer_out WHERE id IN ({q})", ids)}
    return {"deliveries": deliveries, "replies": replies, "names": names, "peers": peers}


class Hub:
    """GET-only client with a per-message cache. fetch() never raises; errors are kept for the header."""

    def __init__(self, api, key):
        self.api, self._key = api.rstrip("/"), key
        self.msgs, self.fetched, self.error = {}, {}, None

    def _get(self, path):
        req = urllib.request.Request(self.api + path, method="GET", headers={"Authorization": "Bearer " + self._key})
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read())

    AGENTS_TTL_S = 30.0   # NO-POLL: the roster changes on presence flips, not every 2 s; the screen still redraws at REFRESH_S

    def agents(self):
        have = getattr(self, "_agents", None)
        if have is not None and time.monotonic() - have[0] < self.AGENTS_TTL_S:
            return have[1]
        try:
            rows = self._get("/v1/agents").get("agents", [])
            self._agents = (time.monotonic(), rows)
            return rows
        except Exception as e:  # noqa: BLE001
            self.error = type(e).__name__
            return None

    def message(self, msg_id, now, recent=True):
        """A fetched message is re-read only while it can still change: not terminal, not absent, and
        (recent) touched in the last STALE_S seconds. Everything else is served from the cache."""
        have = self.msgs.get(msg_id)
        if have is not None and (have.get("state") in TERMINAL or have.get("_absent") or not recent
                                 or now - self.fetched.get(msg_id, 0) < FETCH_TTL_S):
            return have
        try:
            d = self._get("/v1/messages/" + urllib.parse.quote(msg_id, safe=""))
            self.msgs[msg_id], self.fetched[msg_id], self.error = d, now, None
            return d
        except urllib.error.HTTPError as e:
            self.fetched[msg_id] = now
            if e.code == 404:   # peer mail and other bots' mail are not readable here: a normal gap, not an error
                self.msgs[msg_id] = {"_absent": True, "state": "absent"}
                return self.msgs[msg_id]
            self.error = f"HTTP {e.code}"
            return have
        except Exception as e:  # noqa: BLE001
            self.error = type(e).__name__
            self.fetched[msg_id] = now
            return have


def build_rows(ledger, hub_msgs, now=None):
    """Join ledger and hub data into display rows, newest first, each reply nested under its parent.
    hub_msgs: id -> hub message dict (may be missing). Pure."""
    names = ledger["names"]
    kids = {}
    for parent, body, state, created in ledger["replies"]:
        kids.setdefault(parent, []).append((created, body, state))
    out = []
    for msg_id, agent_id, lstate, updated in ledger["deliveries"]:
        m = hub_msgs.get(msg_id) or {}
        absent = bool(m.get("_absent"))
        if absent:
            m = {}
        peer = ledger.get("peers", {}).get(msg_id)   # (from_name, body, created): mail between local sessions
        if peer and not m:
            text, who = peer[1], peer[0]
            try:   # the daemon stores the peer envelope as JSON; the human text is its "message"
                env = json.loads(peer[1])
                if isinstance(env, dict):
                    text, who = env.get("message", peer[1]), env.get("from_session") or who
                    if env.get("in_reply_to"):
                        text = "↩ " + str(text)
            except ValueError:
                pass
            m = {"from": who, "from_kind": "agent", "message": text, "sent_at": peer[2]}
            absent = False
        sent = parse_ts(m.get("sent_at"))
        delivered = parse_ts(m.get("delivered_at"))
        acted = parse_ts(m.get("acted_at"))
        recipient = clean(m.get("to") or names.get(agent_id) or agent_id or "?")
        sender = clean(m.get("from") or ("peer" if absent else "?"))
        if m.get("from_kind") == "agent" and sender != "peer":
            sender = "peer " + sender
        if m.get("from_verified") is False:
            sender = "unverified " + sender
        state = state_of(m.get("state"), lstate)
        replies = sorted(kids.get(msg_id, []))
        first_reply = replies[0][0] if replies else None
        reply_s = (first_reply - delivered) if (first_reply and delivered) else \
                  (acted - delivered) if (state == "replied" and acted and delivered) else None
        if state == "delivered" and replies:
            state = "replied"
        row = {"id": msg_id, "ts": sent or updated, "sender": sender, "recipient": recipient, "state": state,
               "delivery_s": (delivered - sent) if (delivered and sent) else None, "reply_s": reply_s,
               "subject": subject_of(m.get("message")) if m else
               "(other sender's mail: body not visible)" if absent else "(hub unreachable)", "children": []}
        for created, body, rstate in replies:
            row["children"].append({"id": msg_id, "ts": created, "sender": recipient, "recipient": sender,
                                    "state": "replied", "delivery_s": None,
                                    "reply_s": (created - delivered) if delivered else None,
                                    "subject": subject_of(body), "children": []})
        out.append(row)
    out.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return out


def frame(rows, agents, width, height, color=True, note="", now=None):
    lines = header_lines(agents, width, now, color, note) + [column_header(width, color)]
    body = []
    for r in rows:
        body.append(row_line(r, width, color))
        for c in r["children"]:
            body.append(row_line(c, width, color, indent=True))
    room = max(0, height - len(lines) - 1)
    lines += body[:room]
    if len(body) > room:
        lines.append(paint(fit(f"… {len(body) - room} more (widen or enlarge the window)", width), DIM, color))
    return lines


# ------------------------------------------------------------------ main

def load_config(run_dir):
    cfg = json.loads((run_dir / "bridged.json").read_text())
    key = (run_dir / "oss-lead.key").read_text().strip()
    return cfg, key


def collect(run_dir, cfg, hub, limit):
    """One refresh: returns (rows, agents, note). Every failure degrades to a note, never an exception."""
    now = time.time()
    note = ""
    try:
        ledger = read_ledger(Path(os.path.expanduser(cfg.get("ledger") or str(run_dir / "bridged.db"))), limit)
    except (sqlite3.Error, OSError):
        return [], [], "ledger unavailable"
    msgs = {d[0]: hub.message(d[0], now, recent=now - d[3] < STALE_S) for d in ledger["deliveries"]}
    msgs = {k: v for k, v in msgs.items() if v}
    ag = hub.agents()
    agents = [(a["name"], bool(a.get("online"))) for a in (ag or [])]
    if ag is None or hub.error:
        note = f"hub: {hub.error}"
    return build_rows(ledger, msgs, now), sorted(agents), note


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-dir", default="~/agent-bridge-reviews/oss-run")
    ap.add_argument("--once", action="store_true", help="print one frame and exit (no terminal control)")
    ap.add_argument("--width", type=int)
    ap.add_argument("--limit", type=int, default=40)
    ap.add_argument("--no-color", action="store_true")
    a = ap.parse_args(argv)
    run_dir = Path(a.run_dir).expanduser()
    try:
        cfg, key = load_config(run_dir)
    except (OSError, ValueError) as e:
        print(f"oss_feed: cannot read config or key ({type(e).__name__})", file=sys.stderr)
        return 2
    hub = Hub(cfg["api"], key)
    if a.once:
        size = os.get_terminal_size() if sys.stdout.isatty() else os.terminal_size((100, 50))
        rows, agents, note = collect(run_dir, cfg, hub, a.limit)
        print("\n".join(frame(rows, agents, a.width or size.columns, 10 ** 6, not a.no_color and sys.stdout.isatty(), note)))
        return 0

    import termios
    import tty
    state = {"rows": [], "agents": [], "note": "starting"}
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            try:
                state["rows"], state["agents"], state["note"] = collect(run_dir, cfg, hub, a.limit)
            except Exception as e:  # noqa: BLE001
                state["note"] = f"error {type(e).__name__}"
            stop.wait(REFRESH_S)
    threading.Thread(target=worker, daemon=True).start()
    old = termios.tcgetattr(0)
    out = sys.stdout
    try:
        tty.setcbreak(0)
        out.write("\x1b[?1049h\x1b[?25l")
        while not stop.is_set():
            size = os.get_terminal_size()
            lines = frame(state["rows"], state["agents"], a.width or size.columns, size.lines,
                          not a.no_color, state["note"])
            out.write("\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J")
            out.flush()
            if select.select([0], [], [], REFRESH_S)[0] and os.read(0, 16)[:1] in (b"q", b"Q"):
                break
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        termios.tcsetattr(0, termios.TCSADRAIN, old)
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
