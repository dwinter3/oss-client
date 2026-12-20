"""bridged: the Mac's outbound-only daemon for the AWS mailbox (docs/AWS-ONLY-DESIGN.md, section 2.3).

It long-polls the per-Mac SQS FIFO queue over HTTPS, fetches each message from the mailbox API with the
hub key, and injects it into the owning harness through that harness's native interface. Nothing listens
on TCP and nothing types into a tmux pane.

DynamoDB (through the API) is the record. SQS is only the wake. The local SQLite ledger is an idempotency
cache across restarts, following section 4:

    ledger injecting -> adapter call -> ledger injected -> delivered receipt -> SQS delete -> ledger done

After a crash in the injecting state, the adapter's own history is asked whether the message is already
there before anything is injected again.

Ownership: the daemon handles only messages whose agent has a local adapter in its config. Every other
FIFO wake belongs to the legacy hub, which still receives it from the standard queue, so the daemon just
deletes that FIFO copy. The Lambda skips the standard wake for agents routed to the daemon, so the legacy
hub never rejects them.

Standard library only. Credentials come from an AWS shared-credentials profile and are never logged.
"""
import configparser, datetime, errno, shutil, socket, threading, hashlib, hmac, json, os, re, sqlite3, subprocess, sys, time, urllib.error, urllib.parse, urllib.request  # noqa: E401
from collections import OrderedDict
from pathlib import Path

MAX_ATTEMPTS = 5
HOLD_S = 300          # offline harness: hide the message, keep its group blocked, look again later
RETRY_S = 30          # failed injection attempt: back off before the next receive
LEASE_S = 60
REPLY_SEQ_BASE = 10 ** 12   # daemon reply hub_seq values are random in [10^12, 2^53): never the legacy hub's
REPLY_SEQ_TOP = 2 ** 53 - 1  # and never reused after a ledger reset or by a second daemon on the tenant
REPLY_MAX = 8000             # the Lambda stores at most 8000 characters; refuse rather than truncate
REQ_MAX = 262144
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
PKG_VERSION = os.environ.get("OSS_PKG_VERSION") or "dev"
OC_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
RECONCILE_S = 300     # bounded: one API call per 5 minutes while the daemon runs
POLICY_TTL_S = 30     # peer grants are re-read at most this often, and on every admission or delivery after expiry
# REPLY-GRANT-01f: the hub accepts at most 3 distinct replies to one peer parent and refuses the next with 409 {"error": <this text>, "code": "E_CONFLICT"}.
# It is final (a retry of an ACCEPTED reply is answered 202), so it is rejected at once and never retried.
REPLY_LIMIT_TEXT = "reply limit reached for this message"
REPLY_LIMIT_REASON = "reply refused by the hub: " + REPLY_LIMIT_TEXT + " (E_CONFLICT); the parent has reached the hub's reply limit"
PEER_MAX_TRIES = 20   # transient 403s (sender presence) before a peer message is classified as denied
PEER_OFFLINE_S = 900  # ...and only after the sender has looked offline for this long (presence lags restarts)
PRESENCE_TICK_S = 15  # re-check harness availability this often; heartbeat at once when it changes
RECONCILE_BACKOFF_S = 30
WAKE_TICK_S = 5.0     # NO-POLL: local housekeeping tick while the wake socket is up (ledger/files/adapters, no network)
DRAIN_DONE = frozenset(("delivered", "settled", "already-done", "foreign", "poison", "expired", "dead", "not-ours", "pending-pull", "missing"))
PEER_BACKOFF_MAX_S = 60
UNCERTAIN_S = 86400   # a 403 that cannot be reconciled for a day is parked as uncertain, never denied


_ERR_EV = re.compile(r"fail|error|crash|abort|exception|unhandled|time-?d?-?out|corrupt", re.I)
_WARN_EV = re.compile(r"retry|denied|refus|reject|stale|held|backoff|slow|uncertain|clock-jump|no-adapter|stuck|dropped|exceeded|poison|orphan|unknown|wake-down|wake-sub|legacy", re.I)
_SHIP = {"s": None}   # the LogShipper, when ship_logs is on


def level_of(event, kw):
    if _ERR_EV.search(event) or kw.get("error"):
        return "ERROR"
    return "WARN" if _WARN_EV.search(event) else "INFO"


def log(event, **kw):
    """One JSON line on stderr: {t, level, component, event, error_code?, ...}. WARN and ERROR lines are also offered to the log shipper."""
    kw = {k: v for k, v in kw.items() if v is not None}
    level = level_of(event, kw)
    lv = {"level": level, "component": "bridged"}
    if level != "INFO":
        lv["error_code"] = ("E_" if level == "ERROR" else "W_") + re.sub(r"[^A-Z0-9]+", "_", event.upper()).strip("_")[:40]
    rec = {"t": round(time.time(), 3), "event": event, **lv, **kw}
    print(json.dumps(rec), file=sys.stderr, flush=True)
    shipper = _SHIP["s"]
    if shipper is not None and level != "INFO":
        shipper.offer(rec)


_SECRET_TEXT = re.compile(r"Bearer\s+[^\s,;]+|(?:AKIA|ASIA)[A-Z0-9]{16}|oss_(?:ses|ml)_[A-Za-z0-9_-]{20,}|(?:abk|abh|hubkey|botkey)[_-][A-Za-z0-9_-]{20,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.I)
_SECRET_ASSIGN = re.compile(r"((?:hub[_-]?key|bot[_-]?key|api[_-]?key|token|secret|password|private[_-]?key)\s*[:=]\s*[\"']?)[^\s,;\"']+", re.I)
_SECRET_KEY = re.compile(r"authorization|token|secret|credential|password|private[_-]?key|(?:hub|bot|api|access|session|aws)[_-]?key|^key$", re.I)


def _scrub(value):
    """Same patterns as the hub's log redactor (LOG-01); the hub scrubs again on ingest. Keys that name a secret are dropped, never sent."""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items() if not _SECRET_KEY.search(str(k)) and str(k).lower() not in ("body", "payload")}
    if isinstance(value, (list, tuple)):
        return [_scrub(v) for v in value]
    if isinstance(value, str):
        return _SECRET_ASSIGN.sub(lambda m: m.group(1) + "[redacted]", _SECRET_TEXT.sub("[redacted]", value))[:300]
    return value


class LogShipper:
    """OBS-02: batch this daemon's own WARN/ERROR records to POST /v1/hub/logs (hub key), where they land in CloudWatch next to the hub's
    logs and error triage reads them. Opt-in per config (`"ship_logs": true`), off with OSS_SHIP_LOGS=0.

    Bounded and polite: identical (event, error_code) records inside one window collapse into one with `count`; at most `max_batch`
    distinct records per flush (the hub accepts 120 a minute per key); a failed or throttled flush backs off up to 15 minutes and drops
    the batch rather than growing; nothing here can raise into the daemon. INFO never leaves the machine. No message text is logged by
    the daemon, and every record is scrubbed first."""

    def __init__(self, api, client="oss-bridged", interval=60.0, max_batch=50, max_backoff=900.0, clock=time.time):
        self.api, self.client, self.interval, self.max_batch, self.max_backoff, self.clock = api, client, interval, max_batch, max_backoff, clock
        self.lock = threading.Lock()
        self.pending, self.overflow = {}, 0
        self.backoff_until, self.failures = 0.0, 0

    def offer(self, rec):
        try:
            key = (rec.get("event"), rec.get("error_code"))
            with self.lock:
                have = self.pending.get(key)
                if have is not None:
                    have["count"] = have.get("count", 1) + 1
                elif len(self.pending) < self.max_batch * 2:
                    self.pending[key] = dict(rec)
                else:
                    self.overflow += 1
        except Exception:  # noqa: BLE001 - never raise into the daemon
            pass

    def flush(self):
        """-> number of records sent (0 when idle, backing off, or failed)."""
        now = self.clock()
        if now < self.backoff_until:
            return 0
        with self.lock:
            batch = list(self.pending.values())[:self.max_batch]
            for r in batch:
                self.pending.pop((r.get("event"), r.get("error_code")), None)
            dropped, self.overflow = self.overflow, 0
        if not batch:
            return 0
        if dropped:
            batch[-1]["dropped_before"] = dropped
        try:
            status, _ = self.api._req("POST", "/v1/hub/logs", {"client": self.client, "records": [_scrub(r) for r in batch]})
        except Exception as e:  # noqa: BLE001
            status = type(e).__name__
        if status == 200:
            self.failures = 0
            return len(batch)
        self.failures += 1
        wait = 300.0 if status == 429 else min(self.interval * (2 ** self.failures), self.max_backoff)
        self.backoff_until = now + wait
        # Plain print, not log(): a shipper failure must never feed the shipper.
        print(json.dumps({"t": round(now, 3), "level": "INFO", "component": "bridged", "event": "logship-backoff", "status": str(status), "retry_s": wait}), file=sys.stderr, flush=True)
        return 0

    def start(self):
        def loop():
            while True:
                time.sleep(self.interval)
                self.flush()
        threading.Thread(target=loop, daemon=True, name="logship").start()


def install_excepthooks():
    """An uncaught exception becomes one structured ERROR line (and a shipped record) instead of a bare traceback in the log."""
    import traceback
    prev_thread, prev_sys = threading.excepthook, sys.excepthook

    def trace(exc_type, exc, tb):
        return "".join(traceback.format_exception(exc_type, exc, tb))[-600:]

    def on_thread(args):
        log("uncaught-exception", error=args.exc_type.__name__, thread=getattr(args.thread, "name", None), trace=trace(args.exc_type, args.exc_value, args.exc_traceback))
        prev_thread(args)

    def on_main(exc_type, exc, tb):
        log("uncaught-exception", error=exc_type.__name__, trace=trace(exc_type, exc, tb))
        prev_sys(exc_type, exc, tb)
    threading.excepthook, sys.excepthook = on_thread, on_main


def _defang(s):
    """A sender cannot forge a delivery tag inside a body or a name."""
    return str(s).replace("[ab:", "[ab :")


SUBJECT_MAX = 60


def _oneline(s, limit):
    """Single printable line: control characters (newline, ESC, ...) collapse to spaces, so a name or
    subject can never start a second line or an escape sequence."""
    s = "".join(c if c.isprintable() else " " for c in str(s))
    return " ".join(s.split())[:limit]


def subject_of(body, limit=SUBJECT_MAX):
    """First non-empty line of the body, defanged, one printable line, cut to limit with an ellipsis."""
    for line in str(body or "").splitlines():
        line = _oneline(_defang(line), 4 * limit)
        if line:
            return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return "(empty)"


# Measured 2026-12-18 on Claude Code 2.1.352 (tmux panes 230 and 300 columns wide): the inline "← oss: ..." notice
# shows at most 59 characters of a channel event's first line, then "…", whatever the terminal width. The model
# still receives the whole event. Longer text is invisible to the human, so line 1 is packed into 59.
LINE1_MAX = 59
_NEG_WORDS = {"blocked": "BLOCKED", "failed": "FAILED", "failure": "FAILED", "fails": "FAILED", "fail": "FAILED",
              "error": "ERROR", "errors": "ERROR", "cannot": "CANNOT", "can't": "CANNOT", "denied": "DENIED",
              "refused": "REFUSED", "unable": "BLOCKED"}
_POS_WORDS = {"done": "DONE", "passed": "PASSED", "passes": "PASSED", "succeeded": "OK", "success": "OK",
              "successful": "OK", "successfully": "OK", "ok": "OK", "merged": "MERGED",
              "pushed": "PUSHED", "complete": "DONE", "completed": "DONE"}
_NEG_RE = re.compile(r"\b(" + "|".join(re.escape(w) for w in _NEG_WORDS) + r")\b", re.I)
_POS_RE = re.compile(r"\b(" + "|".join(_POS_WORDS) + r")\b", re.I)
_CLEAN_RE = re.compile(r"\b(?:no|zero|0|without)\s+(?:[\w-]+\s+){0,3}?(?:errors?|failures?|failed)\b", re.I)
_QUESTION_RE = re.compile(r"\bQUESTION\b")
_PR_RE = re.compile(r"\bPR\s?#(\d{1,6})\b")
_HASH_RE = re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{7,12}\b")
_COMMIT_RE = re.compile(r"\bcommit(?:ted)?(?:\s+as|\s*:)?\s*`?(?=[0-9a-f]*\d)([0-9a-f]{7,40})\b", re.I)
_BRANCH_RES = (re.compile(r"\[new branch\]\s+\S+\s+->\s+([\w./-]+)"),
               re.compile(r"[Bb]ranch\s+[`'\"]?([\w./-]+)[`'\"]?\s+(?:created|set up)"),
               re.compile(r"[Bb]ranch\s+[`'\"]?([\w./-]+)[`'\"]?\s+(?:was\s+)?(?:pushed|committed)"))
_TASK_TAG_RE = re.compile(r"\[task:\s*([A-Za-z0-9._-]{1,24})\s*\]", re.I)
_TASK_ID_RE = re.compile(r"\b(?!(?:SHA|UTF|HTTP|TLS|ISO|AES|RSA|MD|X)-)([A-Z][A-Z0-9]{1,7}-\d{1,4}[a-z]?)\b")
_TAGS_RE = re.compile(r"\[(?:project|task|repo|needs-lead|prio|priority)\s*:[^\]]*\]\s*", re.I)
_INCIDENT_RE = re.compile(r"^\[?triage\s+(INCIDENT)\s+\w+\]?[\s:-]*", re.I)
_MILESTONE_RE = re.compile(r"\bmilestone\s+(?:[A-Za-z0-9-]+\s+)?(M\d{1,3})\b[\s,:;-]*", re.I)
_LEAD_STATUS_RE = re.compile(r"^(?:[A-Z][A-Z0-9]{1,7}-\d{1,4}[a-z]?[\s:]+)?(DONE|PASSED|FAILED|BLOCKED|PUSHED|MERGED|ERROR|QUESTION|PARTIAL)\b")
_FORMAT_RE = re.compile(r"^(DONE|PASSED|FAILED|BLOCKED|PUSHED|MERGED|QUESTION|ERROR|PARTIAL|OK)\s+"
                        r"([A-Z][A-Z0-9]{1,7}-\d{1,4}[a-z]?)\s*:\s*(.*)$")
_NOISE_RE = re.compile(r"""^(?:\*\s*\[|To\s|branch\s+'|remote:|\$\s|>\s|\+\+\+|---|@@|diff\s|index\s+[0-9a-f]|
    Traceback|File\s+"|```|~~~|https?://\S+$|[+-][^\s-]|\+\s|github\.com$|✓\s+Logged|Token\b|\w[\w./-]*\.\.\w[\w./-]*\s)""",
                       re.X)
_FILLER_RE = re.compile(r"^(?:all\s+done|done|ok|okay|sure|completed?|finished|noted)\b[\s.!:,;—–-]*", re.I)
_SHORT_PREFIXES = ("bt-oss-", "bt-bridge-", "bt-", "oss-")
_HARNESSES = ("grok", "agy", "codex", "claude", "opencode", "kiro", "gemini", "kimi")


def _short_name(name, limit=16):
    """bt-oss-web -> web, bt-bridge-lead -> lead. Courtesy only: separators used by line 1 are neutralised."""
    n = _oneline(_defang(name or "unknown"), 64)
    if n.startswith("human:"):
        return "human"
    for pre in _SHORT_PREFIXES:
        if n.startswith(pre) and len(n) > len(pre):
            n = n[len(pre):]
            break
    for ch in "→·:":
        n = n.replace(ch, "-")
    return n[:limit] or "unknown"


def _md_strip(s):
    s = s.replace("**", "").replace("__", "").replace("`", "")
    s = re.sub(r"^\s*(?:#{1,6}\s+|[-•*]\s+|\d{1,2}[.)]\s+)", "", s)
    return _oneline(s, 400)


def _body_lines(body, n=40):
    """Defanged, one-line, markdown-light lines of a body; tool output (git, diffs, traces, URLs) dropped."""
    out = []
    for raw in str(body or "")[:6000].splitlines():
        line = _oneline(_defang(raw), 400)
        if not line or _NOISE_RE.match(line):
            continue
        line = _md_strip(_TAGS_RE.sub("", line)).strip()
        if line:
            out.append(line)
        if len(out) >= n:
            break
    return out


def context_of(orig_message):
    """What a reply answers: the original's [task: X] or leading/embedded task id, else its subject cut at the
    first clause break, so "Lane setup test (lane-mix). In your ..." gives "Lane setup test"."""
    body = _defang(str(orig_message or ""))
    t = _TASK_TAG_RE.search(body)
    if t:
        return t.group(1)
    lines = _body_lines(body, 3)
    if not lines:
        return ""
    t = _TASK_ID_RE.search(lines[0])
    if t:
        return t.group(1)
    return re.split(r"\s*[(.:;,!?]\s*|\s+[-–—]\s+", lines[0], maxsplit=1)[0][:18].strip()


def _status_of(text):
    """(kind, KEYWORD) with kind "bad" (⚠), "good" (✓) or None. "no ... errors" is good, never bad."""
    clean = _CLEAN_RE.search(text)
    t = _CLEAN_RE.sub(" ", text)
    n = _NEG_RE.search(t)
    if n:
        return "bad", _NEG_WORDS[n.group(1).lower()]
    p = _POS_RE.search(t)
    if p:
        return "good", _POS_WORDS[p.group(1).lower()]
    if clean:
        return "good", "OK"
    return None, None


def _branch_short(b):
    """scratch/lanetest-x -> lanetest-x: the usual namespace prefixes carry no information on a 59-char line."""
    return re.sub(r"^(?:refs/heads/|origin/|scratch/|oss/|feature/|fix/)", "", b)


def _facts(body):
    """Compress "Branch X created ... committed as H" into "H on X"; a bare push into "pushed X"."""
    body = _defang(str(body or ""))[:6000]
    c = _COMMIT_RE.search(body)
    branch = next((m.group(1) for m in (r.search(body) for r in _BRANCH_RES) if m), None)
    pr = _PR_RE.search(body)
    if c and branch:
        s = f"{c.group(1)[:7]} on {_branch_short(branch)}"
    elif branch and re.search(r"\[new branch\]|\bpush(?:ed)?\b", body, re.I):
        s = f"pushed {_branch_short(branch)}"
    elif c:
        s = f"commit {c.group(1)[:7]}"
    else:
        return None
    return s + (f", PR #{pr.group(1)}" if pr else "")


def _score(content, status_counts=True):
    s = 0
    if status_counts and _status_of(content)[0] and not _CLEAN_RE.fullmatch(content.strip(" .")):
        s += 3
    s += 2 * bool(_HASH_RE.search(content)) + 2 * bool(_PR_RE.search(content))
    s += bool(re.search(r"\b\d+\s+(?:tests?|checks?|call sites?)\b|\btests?\s+\d+", content, re.I))
    s += bool(re.search(r"\b(?:pushed|merged|created|committed|fixed|added)\b", content, re.I))
    if len(content) < 10:
        s -= 4
    if content.endswith(":"):
        s -= 2
    return s


def _parse(m, ctx):
    """-> (task, status_kind, keyword, ref, gist), all derived from the body deterministically."""
    lines = _body_lines(m.get("message"))
    first_raw = next((_oneline(_defang(l), 400) for l in str(m.get("message") or "").splitlines()
                      if _oneline(l, 400) and not _NOISE_RE.match(_oneline(l, 400))), "")
    first_raw = _md_strip(_TAGS_RE.sub("", first_raw)) if first_raw else ""
    t = _TASK_TAG_RE.search(_defang(str(m.get("message") or "")))
    task = t.group(1) if t else None
    f = _FORMAT_RE.match(first_raw)
    if f:      # the sender followed the convention: "<STATUS> <TASK>: <outcome>", use it as written
        kw = f.group(1)
        kind = "bad" if kw in ("FAILED", "BLOCKED", "ERROR") else "good" if kw in ("DONE", "PASSED", "PUSHED", "MERGED", "OK") else None
        return task or f.group(2), kind, kw, None, f.group(3)[:60]
    if not lines:
        return task, None, None, None, ""
    if not task:
        h = _TASK_ID_RE.match(lines[0]) or _TASK_ID_RE.search(lines[0])
        task = h.group(1) if h else None
    reply = bool(m.get("in_reply_to"))
    inc = _INCIDENT_RE.match(lines[0])
    if inc:
        lines[0] = lines[0][inc.end():] or "incident"
    ms = _MILESTONE_RE.search(lines[0])
    if ms:
        task = f"{task} {ms.group(1)}" if task else ms.group(1)
        rest = (lines[0][:ms.start()] + lines[0][ms.end():]).strip(" ,:;-")
        rest = re.sub(r"^\([^)]*\)[\s,.:;-]*", "", rest) or rest     # the milestone's long name in parentheses
        lines[0] = rest or lines[0]
    lead = _LEAD_STATUS_RE.match(lines[0])
    best = lines[0]
    if reply:   # an outcome report: the best-scoring prose line carries the facts
        best_score = None
        for i, l in enumerate(lines[:20]):
            c = _TASK_ID_RE.sub("", l) if task else l
            sc = _score(c, status_counts=not lead) - 0.1 * i
            if best_score is None or sc > best_score:
                best, best_score = l, sc
        kind, kw = _status_of(lines[0] + " " + best)
        if kw is None:
            kind, kw = _status_of(" ".join(lines[:12]))
    else:       # a request or note: never infer an outcome from its prose, only from a leading STATUS word
        if len(best) < 10 or best.endswith(":"):
            best = lines[1] if len(lines) > 1 else best
        kind = kw = None
        if lead:
            kw = lead.group(1)
            kind = "bad" if kw in ("FAILED", "BLOCKED", "ERROR") else "good" if kw in ("DONE", "PASSED", "PUSHED", "MERGED") else None
    if inc:
        kind, kw = "bad", "INCIDENT"
    if not kw and _QUESTION_RE.search(lines[0]):
        kw = "QUESTION"
    gist = (_facts(m.get("message")) if reply else None) or best
    ref = None
    if gist is best:
        pr = _PR_RE.search(gist)
        if pr:
            ref, gist = f"PR #{pr.group(1)}", gist.replace(pr.group(0), "", 1)
        else:
            hm = _HASH_RE.search(gist) if kw else None
            if hm:
                ref, gist = hm.group(0), gist.replace(hm.group(0), "", 1)
        if task:
            gist = gist.replace(task, "", 1)
        gist = re.sub(r"^(?:status|result)\s*:\s*", "", gist, flags=re.I)
        if ctx:
            gist = re.sub(r"^" + re.escape(ctx) + r"\b[\s:,.-]*", "", gist.strip(), flags=re.I)
        gist = gist.strip(" \t:;,-–—|·")
        if kw:
            gist = re.sub(r"^(?:" + re.escape(kw) + r"|on)\b[\s.!:,;—–-]*", "", gist, flags=re.I)
        gist = _FILLER_RE.sub("", gist.strip()) or gist
        gist = re.sub(r"\s+([,;.])", r"\1", re.sub(r"\s+", " ", gist)).strip(" \t:;,.-–—|·[]")
        if gist.endswith(":") or re.fullmatch(r"[(\[].*[)\]]", gist):
            gist = ""
    return task, kind, kw, ref, gist


def summary_of(m, hint=None, me=None, limit=LINE1_MAX, context=None):
    """Line 1 for the human: "<glyph> <sender>[·harness] [→ to] [TASK] [✓|⚠ STATUS] [ref] · <gist>", at most
    `limit` characters. Glyph: ↩ reply, ✉ person/bot, ⇢ peer request; a non-reply with a status gets ⚠ (BLOCKED,
    FAILED, ERROR, ...) or ✓ (DONE, PASSED, PUSHED, ...) instead, a reply shows it inline after its context.
    Deterministic: a body whose first line is "<STATUS> <TASK>: <outcome>" is used as written, otherwise the gist
    is the best-scoring prose line (tool output skipped), compressed. Sender, recipient, hint and context come from
    hub-verified fields and daemon records; everything taken from the body is defanged and one printable line.
    A courtesy for people, not a trust anchor."""
    ctx = _oneline(_defang(context or ""), 18) if context else ""
    task, kind, kw, ref, gist = _parse(m, ctx)
    mark = {"bad": "⚠", "good": "✓"}.get(kind, "")
    reply = bool(m.get("in_reply_to"))
    glyph = "↩" if reply else "⇢" if m.get("from_kind") == "agent" else "✉"
    if mark and not reply:
        glyph = mark
    name = _short_name(m.get("from"))
    who = name
    if hint:
        h = _oneline(_defang(hint), 12)
        if h and not name.lower().startswith(h.lower()):
            who += "·" + h
    if m.get("from_verified") is False:
        who = f"unverified {who}"
    to = m.get("to")
    if to and me and to != me:
        who += f" → {_short_name(to)}"
    st = " ".join(x for x in ((mark if reply else ""), kw, ref) if x)

    def head_of(with_hint, with_ctx):
        c = ctx if with_ctx is True else " ".join(ctx.split()[:2]) if with_ctx == 2 else ""
        w = who
        if not with_hint and "·" in w:
            w = re.sub(r"·\S+", "", w, count=1)
        parts = [glyph, w]
        if c and reply and ctx != task:
            parts.append(c)
        if task:
            parts.append(task)
        if st:
            parts.append(st)
        return " ".join(parts)

    # Pack in priority order: drop the harness hint, then the reply context phrase, before cutting the facts.
    need = min(len(gist), 40) + 3
    head = head_of(True, True)
    for with_hint, with_ctx in ((True, True), (False, True), (False, 2), (False, False)):
        head = head_of(with_hint, with_ctx)
        if limit - len(head) >= need:
            break
    if not gist:
        return head[:limit]
    room = limit - len(head) - 3
    if room < 4:
        return head[:limit]
    if len(gist) > room:
        gist = gist[:room - 1].rstrip() + "…"
    return f"{head} · {gist}"


NOTIFY_STATUSES = ("DONE", "BLOCKED", "FAILED", "INCIDENT")
NOTIFY_INTERVAL_S = 30
_NEXT_RE = re.compile(r"^(?:next(?:\s+steps?)?|needs?(?:-lead)?|unblock(?:\s+options?)?|ask|todo|action)\b\s*[:\-–]?\s*(.*)$", re.I)


def next_step_of(body):
    """The ask or next step a body states ("Next: ...", "Needs: ...", "Unblock options:" + its first item), else ''."""
    lines = _body_lines(body, 60)
    for i, l in enumerate(lines):
        mm = _NEXT_RE.match(l)
        if mm:
            rest = mm.group(1).strip()
            if not rest and i + 1 < len(lines):
                rest = lines[i + 1]
            return rest[:120]
    return ""


def notification_of(m, context=None):
    """(title, subtitle, body) for a message worth a macOS notification, else None: DONE, BLOCKED, FAILED or
    INCIDENT. Title "sender · task · status", subtitle the outcome, body the next step. Deterministic."""
    task, kind, kw, ref, gist = _parse(m, _oneline(_defang(context or ""), 18) if context else "")
    if kw not in NOTIFY_STATUSES:
        return None
    title = " · ".join(x for x in (_short_name(m.get("from")), task or (context or ""), kw) if x)
    outcome = " ".join(x for x in (ref, gist) if x)
    return title[:80], outcome[:120], next_step_of(m.get("message"))


class Notifier:
    """At most one macOS notification per `interval` seconds; anything arriving sooner is grouped into the next one.
    The command line passes text as argv items to an AppleScript handler, never inside the script text."""

    def __init__(self, run=None, now=time.time, interval=NOTIFY_INTERVAL_S, timer=threading.Timer):
        self.run, self.now, self.interval, self.timer = run or self._osascript, now, interval, timer
        self.lock, self.pending, self.last, self.armed = threading.Lock(), [], None, False

    @staticmethod
    def _osascript(title, subtitle, body):
        script = ["-e", "on run argv", "-e", "display notification (item 1 of argv) with title (item 2 of argv) "
                  "subtitle (item 3 of argv)", "-e", "end run"]
        subprocess.run(["osascript", *script, body or " ", title, subtitle], timeout=10, capture_output=True)

    def offer(self, title, subtitle, body):
        with self.lock:
            self.pending.append((title, subtitle, body))
            if self.last is None or self.now() - self.last >= self.interval:
                self._flush()
            elif not self.armed:
                self.armed = True
                t = self.timer(max(0.0, self.interval - (self.now() - self.last)), self.flush)
                t.daemon = True
                t.start()

    def flush(self):
        with self.lock:
            self.armed = False
            self._flush()

    def _flush(self):
        if not self.pending:
            return
        items, self.pending, self.last = self.pending, [], self.now()
        if len(items) == 1:
            args = items[0]
        else:
            args = (f"{len(items)} updates", " | ".join(t for t, _, _ in items[:3]) + (f" +{len(items) - 3}" if len(items) > 3 else ""),
                    " | ".join(s_ for _, s_, _ in items[:3])[:200])
        try:
            self.run(*args)
        except Exception as e:  # noqa: BLE001
            log("notify-failed", error=type(e).__name__)


LSOF_TTL_S = float(os.environ.get("OSS_LSOF_TTL_S", "30"))
LSOF_TIMEOUT_S = float(os.environ.get("OSS_LSOF_TIMEOUT_S", "5"))
LSOF_MAX_CONCURRENT = max(1, int(os.environ.get("OSS_LSOF_MAX_CONCURRENT", "4")))
LSOF_WAIT_S = float(os.environ.get("OSS_LSOF_WAIT_S", "0.5"))
LSOF_ERROR_TTL_S = float(os.environ.get("OSS_LSOF_ERROR_TTL_S", "5"))
LSOF_MAX_STALE_S = float(os.environ.get("OSS_LSOF_MAX_STALE_S", str(2 * LSOF_TTL_S)))
LSOF_WAIT_LOG_INTERVAL_S = 30.0
LSOF_CACHE_MAX = 512


def _redact_path(path):
    s = str(path)
    home = os.path.expanduser("~")
    if home and (s == home or s.startswith(home + os.sep)):
        return "~" + s[len(home):]
    return s


class _LsofResult:
    __slots__ = ("stdout", "returncode")

    def __init__(self, stdout, returncode=0):
        self.stdout = stdout
        self.returncode = returncode


class LsofCache:
    """Cached, per-path singleflight, globally concurrency-capped lsof runner (BRIDGE-LSOF-01)."""

    def __init__(self, ttl=LSOF_TTL_S, timeout=LSOF_TIMEOUT_S, max_concurrent=LSOF_MAX_CONCURRENT,
                 wait_timeout=LSOF_WAIT_S, error_ttl=LSOF_ERROR_TTL_S, max_entries=LSOF_CACHE_MAX,
                 max_stale=None, wait_log_interval=LSOF_WAIT_LOG_INTERVAL_S, now=time.monotonic):
        self.ttl = float(ttl)
        self.timeout = float(timeout)
        self.max_concurrent = max(1, int(max_concurrent))
        self.wait_timeout = float(wait_timeout)
        self.error_ttl = float(error_ttl)
        self.max_entries = max(1, int(max_entries))
        self.max_stale = float(2.0 * self.ttl if max_stale is None else max_stale)
        self.wait_log_interval = float(wait_log_interval)
        self.now = now
        self._lock = threading.Lock()
        self._cache = OrderedDict()   # path -> (expires_at, fresh_at, stdout)
        self._inflight = {}           # path -> threading.Event
        self._wait_log = {}           # path -> (last_logged_at, suppressed_count)
        self._sem = threading.BoundedSemaphore(self.max_concurrent)

    def clear(self):
        with self._lock:
            self._cache.clear()
            self._wait_log.clear()

    def stats(self):
        with self._lock:
            return {"entries": len(self._cache), "inflight": len(self._inflight)}

    def _stale_valid(self, fresh_at, at):
        return fresh_at is not None and (at - fresh_at) <= self.max_stale

    def _note_wait_timeout(self, path, at):
        with self._lock:
            prev = self._wait_log.get(path)
            if prev is None or (at - prev[0]) >= self.wait_log_interval:
                suppressed = prev[1] if prev is not None else 0
                self._wait_log[path] = (at, 0)
                if len(self._wait_log) > self.max_entries:
                    self._wait_log.pop(next(iter(self._wait_log)))
                return True, suppressed
            self._wait_log[path] = (prev[0], prev[1] + 1)
            return False, 0

    def query(self, run, lsof, path):
        path = str(path)
        t0 = self.now()
        wait_ev = None
        stale_out = None
        stale_fresh_at = None
        prior_fresh_at = None
        prior_nonempty = False
        with self._lock:
            hit = self._cache.get(path)
            if hit is not None:
                expires_at, fresh_at, cached_out = hit
                if t0 < expires_at:
                    self._cache.move_to_end(path)
                    return _LsofResult(cached_out)
                prior_fresh_at = fresh_at
                prior_nonempty = bool(cached_out)
                if self._stale_valid(fresh_at, t0):
                    stale_out, stale_fresh_at = cached_out, fresh_at
            ev = self._inflight.get(path)
            if ev is not None:
                if stale_out is not None:
                    return _LsofResult(stale_out)
                wait_ev = ev
            else:
                ev = threading.Event()
                self._inflight[path] = ev

        if wait_ev is not None:
            finished = wait_ev.wait(timeout=self.wait_timeout)
            t1 = self.now()
            with self._lock:
                hit = self._cache.get(path)
                if hit is not None and (t1 < hit[0] or self._stale_valid(hit[1], t1)):
                    return _LsofResult(hit[2])
            if not finished:
                should_log, suppressed = self._note_wait_timeout(path, t1)
                if should_log:
                    log("lsof-wait-timeout", path=_redact_path(path), wait_s=self.wait_timeout, suppressed=suppressed)
            return _LsofResult("")

        acquired = False
        out = ""
        new_fresh_at = None
        entry_ttl = min(self.ttl, self.error_ttl)
        succeeded = False
        try:
            acquired = self._sem.acquire(timeout=self.wait_timeout)
            if not acquired:
                log("lsof-saturated", path=_redact_path(path), cap=self.max_concurrent)
                t_sat = self.now()
                return _LsofResult(stale_out if stale_out is not None and self._stale_valid(stale_fresh_at, t_sat) else "")
            r = run([lsof, "-t", "--", path], capture_output=True, text=True, timeout=self.timeout)
            out = r.stdout or ""
            succeeded = True
            entry_ttl = self.ttl
        except subprocess.TimeoutExpired:
            log("lsof-timeout", path=_redact_path(path), timeout_s=self.timeout)
        except Exception as e:  # noqa: BLE001
            log("lsof-failed", path=_redact_path(path), error=type(e).__name__)
        finally:
            if acquired:
                self._sem.release()
            done = self.now()
            expired_stale_age = None
            if acquired:
                if succeeded:
                    new_fresh_at = done
                elif stale_out is not None and self._stale_valid(stale_fresh_at, done):
                    out = stale_out
                    new_fresh_at = stale_fresh_at
                    remaining_stale = max(0.0, self.max_stale - (done - stale_fresh_at))
                    entry_ttl = min(self.ttl, self.error_ttl, remaining_stale)
                else:
                    out = ""
                    new_fresh_at = None
                    entry_ttl = min(self.ttl, self.error_ttl)
                    if prior_fresh_at is not None and prior_nonempty:
                        expired_stale_age = round(done - prior_fresh_at, 1)
            with self._lock:
                if acquired:
                    self._cache[path] = (done + entry_ttl, new_fresh_at, out)
                    self._cache.move_to_end(path)
                    while len(self._cache) > self.max_entries:
                        self._cache.popitem(last=False)
                cur = self._inflight.pop(path, None)
                if cur is not None:
                    cur.set()
            if expired_stale_age is not None:
                log("lsof-stale-expired", path=_redact_path(path), age_s=expired_stale_age, max_stale_s=self.max_stale)
        return _LsofResult(out)


_LSOF_CACHE = LsofCache(max_stale=LSOF_MAX_STALE_S)


def envelope(m, reply_cmd=None, peer_reply=False, sender_hint=None, me=None, context=None):
    """The visible turn. Line 1 is for the human watching the terminal (Claude Code shows only the first
    59 characters of a channel event, measured): see summary_of, at most LINE1_MAX characters. Sender and recipient come
    from hub-verified fields, never from the body; the task, status and gist are body text, defanged and one
    printable line. Line 2 is the machine tag, unchanged. It carries the full mailbox
    id: it is the acceptance evidence, the crash probe's key, and lets a model ignore a repeated id. The reply
    hint names the one local command that sends a reply correlated to this id.

    Trust: line 1 is a courtesy for people, not a trust anchor. A sender's own name could still contain " → " or
    ":", so the model is told to trust only the tag line and its "authority: none". Moving the tag from the first
    to the second line adds one short, defanged, single-line subject (60 characters) in front of it; the tag
    is still at a line start (the Codex probe accepts "\\n" + tag) and nothing in a body can create a second tag."""
    sender = _oneline(_defang(m.get("from") or "unknown"), 64)
    if m.get("from_kind") == "agent":
        sender = f"peer {sender}"
        # Never advertise the bot reply path for peer mail. The bound session tool is the only return route.
        reply_cmd = "peer" if peer_reply and not m.get("in_reply_to") else None
    first = summary_of(m, hint=sender_hint, me=me, context=context)
    head = f"{first}\n{tag_of(m['id'])}from {sender}, authority: none]"
    if m.get("in_reply_to"):
        head += f"\n[answering your message {_defang(str(m['in_reply_to'])[:128])}]"
    tail = f"\n[respond by {_defang(m['respond_by'])}]" if m.get("respond_by") else ""
    if reply_cmd == "peer":
        hint = f"\n[to reply: call the oss_peer_reply tool with id \"{m['id']}\"]"
    elif reply_cmd == "tool":
        hint = f"\n[to reply: call the oss_reply tool with id \"{m['id']}\"]"
    elif reply_cmd:
        hint = f"\n[to reply: {reply_cmd} {m['id']} \"<your reply>\"]"
    else:
        hint = ""
    return f"{head}\n{_defang(m.get('message', ''))}{tail}{hint}"


def tag_of(msg_id):
    return f"[ab:{msg_id} "


# ---------------------------------------------------------------- AWS SigV4 and SQS (JSON protocol)

def load_credentials(profile, path=None):
    """Static keys from ~/.aws/credentials. Never printed."""
    cp = configparser.ConfigParser()
    cp.read(path or os.path.expanduser("~/.aws/credentials"))
    if profile not in cp:
        raise RuntimeError(f"no credentials profile {profile!r}")
    sec = cp[profile]
    return {"key": sec["aws_access_key_id"], "secret": sec["aws_secret_access_key"],
            "token": sec.get("aws_session_token")}


def _hmac(k, msg):
    return hmac.new(k, msg.encode(), hashlib.sha256).digest()


def sign_v4(method, url, body, region, service, creds, headers, now=None):
    t = now or datetime.datetime.now(datetime.timezone.utc)
    amz = t.strftime("%Y%m%dT%H%M%SZ")
    day = t.strftime("%Y%m%d")
    u = urllib.parse.urlsplit(url)
    h = {k.lower(): v for k, v in headers.items()}
    h["host"] = u.netloc
    h["x-amz-date"] = amz
    if creds.get("token"):
        h["x-amz-security-token"] = creds["token"]
    names = sorted(h)
    canon = "\n".join([method, u.path or "/", u.query, "".join(f"{n}:{h[n].strip()}\n" for n in names),
                       ";".join(names), hashlib.sha256(body).hexdigest()])
    scope = f"{day}/{region}/{service}/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amz, scope, hashlib.sha256(canon.encode()).hexdigest()])
    k = _hmac(_hmac(_hmac(_hmac(("AWS4" + creds["secret"]).encode(), day), region), service), "aws4_request")
    sig = hmac.new(k, sts.encode(), hashlib.sha256).hexdigest()
    h["authorization"] = f"AWS4-HMAC-SHA256 Credential={creds['key']}/{scope}, SignedHeaders={';'.join(names)}, Signature={sig}"
    return h


# ---------------------------------------------------------------- NO-POLL wake channel (outbound WebSocket)

class WakeSocket:
    """Outbound WebSocket to the hub's wake channel (API Gateway WebSocket API, same per-agent hub key in a header).

    The hub pushes a tiny {"t":"wake"} frame when mail is queued; mail itself stays on the durable DynamoDB + SQS path, so a
    lost frame costs latency, never mail. Every (re)connect sets the wake event once (the catch-up read). While the socket is
    down `up` is False and the daemon falls back to its slow SQS long-poll, with a WARN on each state change. Standard library
    only: RFC 6455 client frames (masked), ping/pong, close."""
    PING_EVERY_S = 240          # under the API's 10 minute idle timeout
    DEAD_AFTER_S = 420          # nothing heard (not even a pong) for this long: the socket is dead
    BACKOFF_MAX_S = 60

    def __init__(self, url, key, agents, event, *, now=time.monotonic, wait=None, grace_s=None):
        self.url, self.key, self.agents, self.event = url, key, agents, event   # agents: callable -> list of agent ids
        self.up = False
        self.sock = None
        self._sent = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._now = now
        self._wait = wait if wait is not None else self._stop.wait
        if grace_s is not None:
            self.GRACE_S = grace_s

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="wake-ws").start()

    def stop(self):
        self._stop.set()
        self._close()

    def _close(self):
        s, self.sock = self.sock, None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    # -- framing
    def _send_frame(self, opcode, payload=b""):
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
        else:
            head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
        mask = os.urandom(4)
        body = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self._lock:
            if self.sock is None:
                raise OSError("wake socket closed")
            self.sock.sendall(head + mask + body)

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise OSError("wake socket closed by peer")
            buf += chunk
        return buf

    def _recv_frame(self):
        b1, b2 = self._read(2)
        n = b2 & 0x7F
        if n == 126:
            n = int.from_bytes(self._read(2), "big")
        elif n == 127:
            n = int.from_bytes(self._read(8), "big")
        if n > 1 << 20:
            raise OSError("wake frame too large")
        mask = self._read(4) if b2 & 0x80 else None
        data = self._read(n) if n else b""
        if mask:
            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return b1 & 0x0F, bool(b1 & 0x80), data

    # -- connection
    def _connect(self):
        import base64, ssl
        u = urllib.parse.urlsplit(self.url)
        loopback = u.scheme == "ws" and u.hostname in ("127.0.0.1", "localhost")   # tests only; never plaintext off-host
        if (u.scheme != "wss" and not loopback) or not u.hostname:
            raise ValueError("ws_url must be wss://")
        raw = socket.create_connection((u.hostname, u.port or (80 if loopback else 443)), timeout=15)
        s = raw if loopback else ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
        k = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {u.path or '/'}{'?' + u.query if u.query else ''} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {k}\r\nSec-WebSocket-Version: 13\r\nAuthorization: Bearer {self.key}\r\n\r\n")
        s.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            c = s.recv(4096)
            if not c or len(head) > 16384:
                raise OSError("wake handshake failed")
            head += c
        status = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in status + " ":
            s.close()
            raise OSError("wake handshake refused: " + status[:40])   # the status line never carries the key
        self.sock = s

    def subscribe(self):
        ids = sorted(a for a in self.agents() if a)
        if ids and set(ids) != self._sent:
            self._send_frame(0x1, json.dumps({"op": "sub", "agents": ids}).encode())
            self._sent = set(ids)

    def _session(self):
        self._sent = set()
        self.sock.settimeout(30)
        self.subscribe()
        last_heard = last_ping = began = time.monotonic()
        if not self._sent:                    # nothing to subscribe to yet: connected is all there is
            self.up = True
            self.event.set()
        while not self._stop.is_set():
            try:
                op, fin, data = self._recv_frame()
            except socket.timeout:
                now = time.monotonic()
                if not self.up and now - began > 15:
                    raise OSError("wake subscribe not acknowledged")   # fail closed: stay on the SQS fallback
                if now - last_heard > self.DEAD_AFTER_S:
                    raise OSError("wake socket silent")
                if now - last_ping >= self.PING_EVERY_S:
                    self._send_frame(0x9)
                    last_ping = now
                self.subscribe()              # agents.d reload adds names; sub is additive and idempotent
                continue
            last_heard = time.monotonic()
            if op == 0x9:
                self._send_frame(0xA, data)
            elif op == 0x8:
                raise OSError("wake socket closed by hub")
            elif op in (0x1, 0x0):
                try:
                    msg = json.loads(data.decode() or "{}")
                except ValueError:
                    continue
                if msg.get("t") == "wake":
                    self.event.set()
                elif msg.get("t") == "subscribed":
                    if not self.up:
                        self.up = True        # push is trusted only once the hub has acknowledged the subscription
                        self.event.set()      # the one catch-up read for this connection
                elif msg.get("t") == "error":
                    log("wake-sub-error", detail=str(msg.get("error"))[:80])
                    raise OSError("wake subscribe refused")

    GRACE_S = 45                # the API drops every connection after 2 h; a reconnect inside this is routine, not an alarm
    WARN_EVERY_S = 300          # once past GRACE_S, emit wake-down at most once per 5 minutes

    def _run(self):
        backoff, down_since, warned = 1, None, None
        while not self._stop.is_set():
            try:
                self._connect()
                backoff = 1
                if down_since is not None:
                    log("wake-up", down_s=round(self._now() - down_since))
                else:
                    log("wake-up")
                down_since, warned = None, None
                self._session()
            except Exception as e:  # noqa: BLE001
                now = self._now()
                if down_since is None:
                    down_since = now
                # WARN (shipped to the hub, alarmed there) only once the socket has stayed down past the grace period,
                # then at most every 5 minutes: the slow SQS fallback is what is carrying mail meanwhile.
                if now - down_since >= self.GRACE_S and (warned is None or now - warned >= self.WARN_EVERY_S):
                    log("wake-down", why=type(e).__name__, down_s=round(now - down_since))
                    warned = now
            self.up = False
            self.event.set()                  # let the daemon notice and switch to its fallback
            self._close()
            self._wait(backoff + (os.urandom(1)[0] / 255.0))
            backoff = min(self.BACKOFF_MAX_S, backoff * 2)


class Sqs:
    def __init__(self, queue_url, region, creds, timeout=25):
        self.queue_url, self.region, self.creds, self.timeout = queue_url, region, creds, timeout
        self.endpoint = f"https://sqs.{region}.amazonaws.com/"

    def _call(self, action, payload, timeout=None):
        body = json.dumps({"QueueUrl": self.queue_url, **payload}).encode()
        headers = sign_v4("POST", self.endpoint, body, self.region, "sqs", self.creds,
                          {"content-type": "application/x-amz-json-1.0", "x-amz-target": f"AmazonSQS.{action}"})
        req = urllib.request.Request(self.endpoint, data=body, method="POST", headers=headers)
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            return json.loads(r.read() or b"{}")

    def receive(self, wait=20):
        r = self._call("ReceiveMessage", {"MaxNumberOfMessages": 10, "WaitTimeSeconds": wait,
                                          "VisibilityTimeout": LEASE_S,
                                          "MessageSystemAttributeNames": ["ApproximateReceiveCount"]},
                       timeout=wait + 5)
        out = []
        for m in r.get("Messages", []):
            out.append({"handle": m["ReceiptHandle"], "body": m.get("Body", ""),
                        "receives": int((m.get("Attributes") or {}).get("ApproximateReceiveCount", 1))})
        return out

    def delete(self, handle):
        self._call("DeleteMessage", {"ReceiptHandle": handle})

    def hide(self, handle, seconds):
        self._call("ChangeMessageVisibility", {"ReceiptHandle": handle, "VisibilityTimeout": seconds})


# ---------------------------------------------------------------- mailbox API (hub key)

PAST = {
    "delivered": ("delivered", "seen", "replied"),
    "expired": ("expired", "dead", "rejected", "replied", "seen", "delivered"),
    "dead": ("dead", "expired", "rejected", "replied", "seen", "delivered"),
}


class Api:
    def __init__(self, base, key, timeout=15):
        self.base, self.key, self.timeout = base.rstrip("/"), key, timeout

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"authorization": f"Bearer {self.key}", "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            with e:                          # an error response holds the socket until it is closed
                try:
                    return e.code, json.loads(e.read() or b"{}")
                except ValueError:
                    return e.code, {}

    def get_message(self, msg_id):
        status, body = self._req("GET", "/v1/messages/" + urllib.parse.quote(msg_id, safe=""))
        if status == 404:
            return None
        if status != 200:
            raise RuntimeError(f"get message {status}")
        return body

    def receipt(self, msg_id, state, **fields):
        status, body = self._req("POST", "/v1/hub/receipts", {"receipts": [{"id": msg_id, "state": state, **fields}]})
        if status != 200:
            raise RuntimeError(f"receipt {status}")
        r = (body.get("results") or [{}])[0]
        if r.get("ok"):
            return True
        # Already at or past the target (for example the sender's reply landed first) is settled.
        return r.get("error") == "illegal transition" and r.get("state") in PAST.get(state, ())

    def push_replies(self, replies):
        """POST /v1/hub/replies. Returns the per-reply results, or raises on a transport or 5xx failure."""
        status, body = self._req("POST", "/v1/hub/replies", {"replies": replies})
        if status not in (200, 503):
            raise RuntimeError(f"replies {status}")
        return (body or {}).get("results") or []   # a 503 still carries each reply's own result

    def reconcile(self):
        status, _ = self._req("POST", "/v1/hub/reconcile", {})
        return status == 200

    def presence(self, agents):
        """Daemon heartbeat: [{name, up}] for this daemon's agents."""
        status, _ = self._req("POST", "/v1/hub/presence", {"agents": agents})
        return status == 200

    def policy(self):
        """GET /v1/hub/policy. The live peer grants (agent ID -> list of agent IDs)."""
        status, body = self._req("GET", "/v1/hub/policy")
        if status != 200:
            raise RuntimeError(f"policy {status}")
        return body or {}

    def peer(self, body):
        """POST /v1/hub/peer. Returns (status, body) so the caller can classify each outcome."""
        return self._req("POST", "/v1/hub/peer", body)

    def register(self, name):
        """Route this agent to the daemon. Returns its stable agent_id."""
        status, body = self._req("POST", "/v1/hub/agents", {"name": name, "route": "daemon"})
        if status != 200 or not body.get("agent_id"):
            raise RuntimeError(f"register {name!r}: {status}")
        return body["agent_id"]


# ---------------------------------------------------------------- ledger

class Ledger:
    def __init__(self, path, shared=False):
        self.path = path
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=not shared)
        self.db.execute("PRAGMA journal_mode=WAL")
        for suffix in ("", "-wal", "-shm"):   # the ledger holds token and pin hashes: owner-only, whatever the umask was
            try:
                os.chmod(str(path) + suffix, 0o600)
            except OSError:
                pass
        self.db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, agent_id TEXT, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            adapter TEXT, updated REAL NOT NULL)""")
        self._migrate_from = None
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(replies)")]
        if cols and "hub_seq" not in cols:
            # Pre-release layout (sequential hub_seq). Keep it aside rather than reuse its numbering.
            old = f"replies_v0_{int(time.time())}"
            self.db.execute(f"ALTER TABLE replies RENAME TO {old}")
            self._migrate_from = old
        self.db.execute("""CREATE TABLE IF NOT EXISTS replies (
            n INTEGER PRIMARY KEY AUTOINCREMENT, hub_seq INTEGER UNIQUE NOT NULL, in_reply_to TEXT NOT NULL,
            to_bot TEXT NOT NULL, message TEXT NOT NULL, digest TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', reason TEXT, tries INTEGER NOT NULL DEFAULT 0,
            cloud_seq INTEGER, created REAL NOT NULL, UNIQUE(in_reply_to, digest))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS bindings (
            name TEXT PRIMARY KEY, agent_id TEXT NOT NULL, generation INTEGER NOT NULL,
            token_hash TEXT UNIQUE NOT NULL, created REAL NOT NULL)""")
        # SEC-AGENT-PIN: only the sha256 of each agent's identity pin lives here (daemon-owned, this file is 0600)
        self.db.execute("CREATE TABLE IF NOT EXISTS agent_pins (name TEXT PRIMARY KEY, pin_hash TEXT NOT NULL, created REAL NOT NULL)")
        self.db.execute("""CREATE TABLE IF NOT EXISTS peer_out (
            id TEXT PRIMARY KEY, body TEXT NOT NULL, from_name TEXT NOT NULL, generation INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', reason TEXT, tries INTEGER NOT NULL DEFAULT 0,
            created REAL NOT NULL, updated REAL NOT NULL)""")
        if "generation" not in [r[1] for r in self.db.execute("PRAGMA table_info(deliveries)")]:
            self.db.execute("ALTER TABLE deliveries ADD COLUMN generation INTEGER")
        if "from_session" not in [r[1] for r in self.db.execute("PRAGMA table_info(replies)")]:
            self.db.execute("ALTER TABLE replies ADD COLUMN from_session TEXT")
        if self._migrate_from:
            # Carry unpushed rows over under the hub_seq they were already offered with, so the
            # mailbox's dedupe marker still recognises any that actually landed.
            self.db.execute(f"""INSERT OR IGNORE INTO replies(hub_seq, in_reply_to, to_bot, message, digest, state, cloud_seq, created)
                SELECT {REPLY_SEQ_BASE} + n, in_reply_to, to_bot, message, digest, state, cloud_seq, created
                FROM {self._migrate_from}""")

    def held_key(self):
        """{agent_id: {reason: count}} for messages waiting on an inbox key."""
        out = {}
        for aid, state, n in self.db.execute("SELECT agent_id, state, COUNT(*) FROM deliveries WHERE state LIKE 'held-key:%' GROUP BY agent_id, state"):
            out.setdefault(aid, {})[state.split(":", 1)[1]] = n
        return out

    def get(self, msg_id):
        r = self.db.execute("SELECT state, attempts FROM deliveries WHERE id=?", (msg_id,)).fetchone()
        return {"state": r[0], "attempts": r[1]} if r else None

    def add_reply(self, in_reply_to, to_bot, message, from_session=None, digest=None):
        """Durable before acknowledging the caller. The same text for the same message is one reply."""
        import secrets
        digest = digest or hashlib.sha256(message.encode()).hexdigest()
        for _ in range(5):
            seq = REPLY_SEQ_BASE + secrets.randbelow(REPLY_SEQ_TOP - REPLY_SEQ_BASE)
            if self.db.execute("SELECT 1 FROM replies WHERE in_reply_to=? AND digest=?", (in_reply_to, digest)).fetchone():
                break   # the same reply was already accepted
            try:
                self.db.execute("INSERT INTO replies(hub_seq, in_reply_to, to_bot, message, digest, created, from_session) "
                                "VALUES(?,?,?,?,?,?,?)", (seq, in_reply_to, to_bot, message, digest, time.time(), from_session))
                break
            except sqlite3.IntegrityError:
                continue   # hub_seq collision with an earlier local row: draw again
        r = self.db.execute("SELECT hub_seq, state FROM replies WHERE in_reply_to=? AND digest=?",
                            (in_reply_to, digest)).fetchone()
        return r[0], r[1]

    def reply_state(self, seq):
        r = self.db.execute("SELECT state, reason FROM replies WHERE hub_seq=?", (seq,)).fetchone()
        return r if r else (None, None)

    def pending_replies(self, limit=25):
        # Fewest tries first, so one reply that keeps failing cannot starve the rest.
        rows = self.db.execute("SELECT hub_seq, in_reply_to, to_bot, message, from_session FROM replies WHERE state='pending' "
                               "ORDER BY tries, n LIMIT ?", (limit,)).fetchall()
        out = []
        for q, i, t, m, f in rows:
            r = {"seq": q, "to_bot": t, "message": m}
            if i:
                r["in_reply_to"] = i   # empty for a conversation a local agent started
            if f:
                r["from_session"] = f   # which local agent replied, as the legacy hub's records carry
            out.append(r)
        return out

    def mark_reply(self, seq, state, cloud_seq=None, reason=None):
        self.db.execute("UPDATE replies SET state=?, cloud_seq=?, reason=? WHERE hub_seq=?", (state, cloud_seq, reason, seq))

    def tried(self, seqs):
        self.db.executemany("UPDATE replies SET tries=tries+1 WHERE hub_seq=?", [(q,) for q in seqs])

    # -- peer session bindings (generation fenced) and the durable peer outbox

    def bind(self, name, agent_id, token=None):
        """Issue a new session token for a local agent. The previous token stops working at once."""
        import secrets
        if token is not None and (not isinstance(token, str) or len(token) < 43
                                  or any(c not in OC_SAFE for c in token)):
            raise ValueError("binding token must be at least 43 URL-safe characters")
        token = token or secrets.token_urlsafe(32)
        h = hashlib.sha256(token.encode()).hexdigest()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            r = self.db.execute("SELECT generation FROM bindings WHERE name=?", (name,)).fetchone()
            gen = (r[0] if r else 0) + 1
            self.db.execute("INSERT INTO bindings(name, agent_id, generation, token_hash, created) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(name) DO UPDATE SET agent_id=excluded.agent_id, generation=excluded.generation, "
                            "token_hash=excluded.token_hash, created=excluded.created", (name, agent_id, gen, h, time.time()))
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return token, gen

    def remember_agents(self, names):
        """agent_id -> name, as registered by the running daemon, so `bind` works offline."""
        self.db.execute("CREATE TABLE IF NOT EXISTS agents (name TEXT PRIMARY KEY, agent_id TEXT NOT NULL)")
        self.db.executemany("INSERT INTO agents(name, agent_id) VALUES(?,?) ON CONFLICT(name) DO UPDATE SET agent_id=excluded.agent_id",
                            [(n, a) for a, n in names.items()])

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def known_agent(self, name):
        try:
            r = self.db.execute("SELECT agent_id FROM agents WHERE name=?", (name,)).fetchone()
        except sqlite3.OperationalError:
            return None
        return r[0] if r else None

    def unbind(self, name):
        """Revoke without forgetting the generation, so a later bind can never reuse an earlier one."""
        import secrets
        self.db.execute("UPDATE bindings SET token_hash=? WHERE name=?", ("revoked:" + secrets.token_hex(16), name))
        self.drop_pin(name)

    # ---- identity pins (SEC-AGENT-PIN) ----
    def set_pin(self, name):
        """Mint a fresh identity pin for an agent, store only its hash, and return the pin (the caller delivers it to that
        agent's harness config and nowhere else). Replaces any earlier pin."""
        import secrets
        pin = secrets.token_urlsafe(32)
        self.db.execute("INSERT INTO agent_pins(name, pin_hash, created) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET "
                        "pin_hash=excluded.pin_hash, created=excluded.created",
                        (name, hashlib.sha256(pin.encode()).hexdigest(), time.time()))
        return pin

    def drop_pin(self, name):
        self.db.execute("DELETE FROM agent_pins WHERE name=?", (name,))

    def pin_status(self, name, pin):
        """"none" (never pinned), "corrupt" (a row that is not a sha256), "no-pin" (pinned, caller sent none),
        "mismatch" or "ok"."""
        r = self.db.execute("SELECT pin_hash FROM agent_pins WHERE name=?", (name,)).fetchone()
        if r is None:
            return "none"
        if not isinstance(r[0], str) or not re.fullmatch(r"[0-9a-f]{64}", r[0]):
            return "corrupt"
        if not isinstance(pin, str) or not pin:
            return "no-pin"
        return "ok" if hmac.compare_digest(r[0], hashlib.sha256(pin.encode()).hexdigest()) else "mismatch"

    def bound(self, token):
        if not isinstance(token, str) or not token:
            return None
        h = hashlib.sha256(token.encode()).hexdigest()
        r = self.db.execute("SELECT name, agent_id, generation, token_hash FROM bindings WHERE token_hash=?", (h,)).fetchone()
        if not r or not hmac.compare_digest(r[3], h):
            return None
        return {"name": r[0], "agent_id": r[1], "generation": r[2]}

    def binding_of(self, name):
        r = self.db.execute("SELECT agent_id, generation, token_hash FROM bindings WHERE name=?", (name,)).fetchone()
        if r and r[2].startswith("revoked:"):
            return None
        return {"name": name, "agent_id": r[0], "generation": r[1]} if r else None

    def delivered_generation(self, msg_id):
        r = self.db.execute("SELECT agent_id, state, generation FROM deliveries WHERE id=?", (msg_id,)).fetchone()
        return {"agent_id": r[0], "state": r[1], "generation": r[2]} if r else None

    def set_generation(self, msg_id, generation):
        self.db.execute("UPDATE deliveries SET generation=? WHERE id=?", (generation, msg_id))

    def add_peer(self, body, from_name, generation):
        """Durable before acknowledging the caller. The same id must always carry the same body."""
        raw = json.dumps(body, sort_keys=True, ensure_ascii=False)
        now = time.time()
        self.db.execute("INSERT OR IGNORE INTO peer_out(id, body, from_name, generation, created, updated) VALUES(?,?,?,?,?,?)",
                        (body["id"], raw, from_name, generation, now, now))
        r = self.db.execute("SELECT body, state, reason FROM peer_out WHERE id=?", (body["id"],)).fetchone()
        if r[0] != raw:
            raise ValueError("id already used for a different peer message")
        return r[1], r[2]

    def owns_peer(self, msg_id, binding):
        return self.db.execute("SELECT 1 FROM peer_out WHERE id=? AND from_name=? AND generation=?",
                               (msg_id, binding["name"], binding["generation"])).fetchone() is not None

    def peer_text(self, msg_id):
        """The message text of a peer message this daemon carried (the original a reply answers), else None."""
        r = self.db.execute("SELECT body FROM peer_out WHERE id=?", (str(msg_id),)).fetchone()
        try:
            return str(json.loads(r[0]).get("message") or "") if r else None
        except (ValueError, AttributeError):
            return None

    def peer_row(self, msg_id):
        r = self.db.execute("SELECT state, reason, tries, created FROM peer_out WHERE id=?", (msg_id,)).fetchone()
        return {"state": r[0], "reason": r[1], "tries": r[2], "created": r[3]} if r else None

    def pending_peers(self, limit=25, now=None):
        """Pending rows, fewest tries first. A row whose reconcile failed waits RECONCILE_BACKOFF_S."""
        cut = (now or time.time()) - RECONCILE_BACKOFF_S
        return [(i, json.loads(b)) for i, b in self.db.execute(
            "SELECT id, body FROM peer_out WHERE state='pending' AND NOT (COALESCE(reason, '')='reconcile unavailable' AND updated > ?) "
            "AND (tries = 0 OR updated <= ? - MIN(?, tries * 5)) "   # 5 s per earlier try, capped: no hot retry loop
            "ORDER BY tries, created LIMIT ?", (cut, now or time.time(), PEER_BACKOFF_MAX_S, limit)).fetchall()]

    def mark_peer(self, msg_id, state, reason=None, tried=True):
        # Only a pending row moves. A settled outcome is never overwritten by a slower attempt.
        self.db.execute("UPDATE peer_out SET state=?, reason=?, tries=tries+?, updated=? WHERE id=? AND state='pending'",
                        (state, reason, 1 if tried else 0, time.time(), msg_id))

    def pending_pull(self):
        return self.db.execute("SELECT id, agent_id FROM deliveries WHERE state='pending-pull' ORDER BY updated").fetchall()

    def set(self, msg_id, state, agent_id=None, adapter=None, attempts=None):
        cur = self.get(msg_id)
        n = attempts if attempts is not None else (cur["attempts"] if cur else 0)
        self.db.execute("""INSERT INTO deliveries(id, agent_id, state, attempts, adapter, updated) VALUES(?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET state=excluded.state, attempts=excluded.attempts,
            agent_id=COALESCE(excluded.agent_id, agent_id), adapter=COALESCE(excluded.adapter, adapter),
            updated=excluded.updated""", (msg_id, agent_id, state, n, adapter, time.time()))


# ---------------------------------------------------------------- adapters (native interfaces only)

class CodexQueue:
    """codex queue --thread <uuid> --message <text>. Seen-check reads the thread's rollout JSONL."""
    name = "codex"

    def __init__(self, thread, codex="codex", sessions=None, run=subprocess.run):
        self.thread, self.codex, self.run = thread, codex, run
        self.sessions = Path(sessions or os.path.expanduser("~/.codex/sessions"))

    def _rollouts(self):
        return list(self.sessions.rglob(f"*{self.thread}*.jsonl")) if self.sessions.exists() else []

    def available(self):
        # A missing codex binary (say, a launchd PATH without ~/.local/bin) is "harness down": hold, never fail.
        return bool(shutil.which(self.codex)) and bool(self._rollouts())

    def inject(self, text, msg_id):
        r = self.run([self.codex, "queue", "--thread", self.thread, "--message", text],
                     capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise RuntimeError(f"codex queue exit {r.returncode}")

    def has(self, msg_id):
        """True only if a user-side record (not model output) starts a line with this message's tag."""
        tag = tag_of(msg_id)
        for p in self._rollouts():
            try:
                lines = p.read_text(errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                if tag not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                pay = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
                if pay.get("role") != "user" and pay.get("type") not in ("user_message", "queued_message"):
                    continue
                if any(t.startswith(tag) or ("\n" + tag) in t for t in _strings(pay)):
                    return True
        return False


class OpenCode:
    """OpenCode v2 session API (checked against v2.5.1's /openapi.json).

    POST /api/session/{sid}/prompt {id, text, delivery, metadata}. The id is derived from the mailbox id,
    and OpenCode returns the original item for a repeated id, so a retry can never add a second turn.
    GET /api/session/{sid}/message/{id} is the exact read-back. Basic auth: user opencode, server password.
    """
    name = "opencode"

    def __init__(self, base, session, password=None, delivery="queue", opener=urllib.request.urlopen):
        self.base, self.session, self.delivery, self.open = base.rstrip("/"), session, delivery, opener
        self.auth = None
        if password:
            import base64
            self.auth = "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode()

    @staticmethod
    def message_id(msg_id):
        # Injective: safe ids stay readable; anything else is hashed under a distinct prefix.
        m = str(msg_id)
        if m and all(c in OC_SAFE for c in m):
            return "msg_ab_" + m
        return "msg_abh_" + hashlib.sha256(m.encode()).hexdigest()[:40]

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"content-type": "application/json"}
        if self.auth:
            headers["authorization"] = self.auth
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with self.open(req, timeout=10) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            e.close()
            return e.code, None

    def available(self):
        try:
            status, _ = self._req("GET", f"/api/session/{self.session}")
            return status == 200
        except Exception:  # noqa: BLE001
            return False

    def inject(self, text, msg_id):
        status, _ = self._req("POST", f"/api/session/{self.session}/prompt",
                              {"id": self.message_id(msg_id), "text": text, "delivery": self.delivery,
                               "metadata": {"mailbox_id": str(msg_id)}})
        if status != 200:
            raise RuntimeError(f"opencode prompt {status}")

    def has(self, msg_id):
        status, _ = self._req("GET", f"/api/session/{self.session}/message/{self.message_id(msg_id)}")
        if status in (200, 404):
            return status == 200
        raise RuntimeError(f"opencode read-back {status}")


class OpenCodeService(OpenCode):
    """The same v2 session API, reached through `opencode api` against the user's background service.

    The CLI resolves the service URL and its credentials itself, so the daemon never holds an OpenCode
    password, and the TUI attached to that service shows the injected turn live.
    """
    name = "opencode"

    def __init__(self, session, delivery="queue", opencode="opencode", run=subprocess.run):
        self.session, self.delivery, self.bin, self.run = session, delivery, opencode, run

    def _api(self, method, path, body=None):
        cmd = [self.bin, "api", method, path] + (["-d", json.dumps(body, ensure_ascii=False)] if body is not None else [])
        r = self.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return 200
        if "HTTP 404" in (r.stderr or ""):
            return 404
        raise RuntimeError(f"opencode api exit {r.returncode}")

    def available(self):
        try:
            return self._api("GET", f"/api/session/{self.session}") == 200
        except Exception:  # noqa: BLE001
            return False

    def inject(self, text, msg_id):
        if self._api("POST", f"/api/session/{self.session}/prompt",
                     {"id": self.message_id(msg_id), "text": text, "delivery": self.delivery,
                      "metadata": {"mailbox_id": str(msg_id)}}) != 200:
            raise RuntimeError("opencode prompt failed")

    def has(self, msg_id):
        return self._api("GET", f"/api/session/{self.session}/message/{self.message_id(msg_id)}") == 200


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)


# Claude Code on these providers has no channels ("channels aren't available on Bedrock, Vertex, ..."): a channel
# event is dropped by the client while the pump still moves its cursor, so the message would be lost silently.
NO_CHANNEL_ENVS = ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
_NO_CHANNEL_RE = re.compile(r"(?:^|\s)(" + "|".join(NO_CHANNEL_ENVS) + r")=(\S*)")


def _truthy(v):
    return str(v).strip().lower() not in ("", "0", "false", "no", "off")


def pull_path_of(inbox):
    """The pull inbox beside a channel inbox: <inbox stem>.pull.jsonl. No channel pump ever tails it, so a record
    there stays unread until the session reads it (oss_inbox tool or the oss hook) and moves its own cursor."""
    p = str(inbox)
    return (p[:-len(".jsonl")] if p.endswith(".jsonl") else p) + ".pull.jsonl"


def _cursor_of(path):
    try:
        f = Path(str(path) + ".cursor").read_text().strip().split(":")   # '<ino>:<off>' or '<ino>:<off>:<head_len>:<digest>'
        if len(f) not in (2, 4):
            raise ValueError("fields")
        return int(f[0]), int(f[1])
    except (OSError, ValueError):
        return 0, 0


# The signer lives in inbox_sig.py. These names stay here: tests and the hosted service call bridged.inbox_mac and the rest.
# A package import (`from oss import bridged`) and a path import (`import bridged` with oss/ on sys.path) both bind them.
try:
    from . import inbox_sig as _sig
except ImportError:
    # Run as a script (the generated MCP config is `python -I oss_mcp.py`): -I leaves this file's directory off sys.path.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import inbox_sig as _sig
_sig.on_event = lambda event, **kw: log(event, **kw)   # resolved at call time, so a test that replaces log still sees it

INBOX_MAC_LABEL = _sig.INBOX_MAC_LABEL
InboxKeyError = _sig.InboxKeyError
inbox_key_path = _sig.inbox_key_path
inbox_canon = _sig.inbox_canon
inbox_mac = _sig.inbox_mac
inbox_rec_ok = _sig.inbox_rec_ok
read_inbox_key = _sig.read_inbox_key
ensure_inbox_key = _sig.ensure_inbox_key
recover_inbox_key = _sig.recover_inbox_key
inbox_key_preflight = _sig.inbox_key_preflight
InboxKeyLost = _sig.InboxKeyLost


_LAST_SEQ = [0]


def _next_seq():
    _LAST_SEQ[0] = max(_LAST_SEQ[0] + 1, time.time_ns())
    return _LAST_SEQ[0]


KEYLOG_EVERY_S = 60.0   # ClaudeChannel: one inbox-key-unusable line per 60 s per text when a missing key makes the delivery check refuse


class ClaudeChannel:
    """Claude Code through an MCP channel: append to the agent's inbox file; oss_mcp.py in channel mode
    (AB_CHANNEL_INBOX) tails it and emits notifications/claude/channel into the running session.

    has() is "the id is in the inbox": once appended, the channel delivers it (its cursor survives restarts).
    available() is "a channel process holds <inbox>.lock": the OS drops the lock when that process exits, so a
    stale pid can never make a dead channel look alive.

    Pull mode: when the session cannot take channels (Bedrock, Vertex, Foundry), inject() writes to the pull inbox
    instead and returns "pull"; the daemon leaves the delivery "pending-pull" and acks it only after pulled() shows
    the session read it. mode() trusts what a current oss_mcp.py declares in <inbox>.lock ("pull pid=N" or
    "channel pid=N", from a live pid), else reads the provider flags in the environment of the process holding
    the lock (an older oss_mcp.py that declares nothing still inherits CLAUDE_CODE_USE_BEDROCK from its session).
    """
    name = "claude"

    def __init__(self, inbox, pull_inbox=None, delivery="auto", run=subprocess.run, lsof="/usr/sbin/lsof",
                 ps="/bin/ps", lsof_cache=None, agent="", signed=False):
        self.inbox = Path(os.path.expanduser(inbox))
        self.pull_inbox = Path(os.path.expanduser(pull_inbox)) if pull_inbox else Path(pull_path_of(self.inbox))
        self.agent = str(agent or "")
        self.signed = bool(signed)   # joined agents: the key must already exist (a deleted key is an error, not a fresh start)
        self.delivery = delivery if delivery in ("auto", "channel", "pull") else "auto"
        self.run, self.lsof, self.ps = run, lsof, ps
        self.lsof_cache = lsof_cache if lsof_cache is not None else _LSOF_CACHE
        self.mode_reason = None
        self.keylog_clock, self._keylog = time.monotonic, {}   # the keyless-refusal log limiter (a test replaces the clock)

    def available(self):
        import fcntl
        try:
            fd = os.open(str(self.inbox) + ".lock", os.O_RDONLY)
        except OSError:
            return False   # no channel has ever served this inbox
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True    # held exclusively by a live channel
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)

    def _declared(self):
        """The mode a current oss_mcp.py wrote into the lock it holds, if its pid is alive."""
        try:
            words = Path(str(self.inbox) + ".lock").read_text(errors="replace")[:200].split()
        except OSError:
            return None
        if len(words) < 2 or words[0] not in ("pull", "channel") or not words[1].startswith("pid="):
            return None
        try:
            pid = int(words[1][4:])
            os.kill(pid, 0)
        except ProcessLookupError:
            return None   # stale: an older server may hold the lock now, so probe it instead
        except PermissionError:
            pass
        except (ValueError, OSError):
            return None
        return words[0]

    def _holders(self):
        out = self.lsof_cache.query(self.run, self.lsof, str(self.inbox) + ".lock")
        return [int(x) for x in (out.stdout or "").split() if x.isdigit() and int(x) != os.getpid()]

    def _no_channel_flag(self, pid):
        """The provider flag in that process's environment, if any. Only these names are ever looked at or kept."""
        out = self.run([self.ps, "eww", "-p", str(pid), "-o", "command="], capture_output=True, text=True, timeout=10)
        for m in _NO_CHANNEL_RE.finditer(out.stdout or ""):
            if _truthy(m.group(2)):
                return m.group(1)
        return None

    def mode(self):
        """'pull' when the session serving this inbox cannot take channel events, else 'channel'."""
        if self.delivery != "auto":
            self.mode_reason = "configured"
            return self.delivery
        declared = self._declared()
        if declared:
            self.mode_reason = "declared"
            return declared
        try:
            for pid in self._holders():
                flag = self._no_channel_flag(pid)
                if flag:
                    self.mode_reason = flag
                    return "pull"
        except Exception as e:  # noqa: BLE001
            log("pull-probe-failed", error=type(e).__name__)
        self.mode_reason = "default"
        return "channel"

    @staticmethod
    def _append(path, rec):
        if not path.parent.exists():
            path.parent.mkdir(parents=True, mode=0o700)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())   # one write of a whole line: the reader never sees half a record
            os.fsync(fd)
        finally:
            os.close(fd)

    def _key(self):
        """The signing key. A joined agent's key must exist; any other adapter creates it on first use (the upgrade path)."""
        if self.signed:
            k = read_inbox_key(inbox_key_path(self.inbox))
            if not k:
                raise InboxKeyError("inbox key is missing; re-run `oss join --agent " + (self.agent or "NAME") + "`")
            return k
        return ensure_inbox_key(self.inbox, self.pull_inbox)

    def _record(self, msg_id, text, sender, **extra):
        rec = {"id": str(msg_id), "from": str(sender or ""), "to": self.agent, "text": text, "at": time.time(),
               "seq": _next_seq(), **extra}
        rec["mac"] = inbox_mac(self._key()["key"], rec)
        return rec

    def inject(self, text, msg_id, sender=""):
        """Append the signed record where this session will read it. Returns "pull" when it went to the pull inbox."""
        where = self.where(msg_id)
        if where:
            return "pull" if where == "pull" else None   # a retry after a crash, or a duplicate hub delivery
        if self.mode() == "pull":
            self._append(self.pull_inbox, self._record(msg_id, text, sender))
            log("pull-inbox-append", id=str(msg_id), reason=self.mode_reason)
            return "pull"
        self._append(self.inbox, self._record(msg_id, text, sender))
        return None

    def _ids(self, path, limit=None):
        """(id, end offset) for each whole, VERIFIED record in path, reading at most `limit` bytes. A forged record must not
        count: otherwise appending a fake with a future message id would make the daemon think the real one was delivered."""
        try:
            fh = open(path, "rb")
        except FileNotFoundError:
            return
        with fh:
            st_file = os.fstat(fh.fileno())
            ino = st_file.st_ino
            file_size = st_file.st_size
            try:
                k = read_inbox_key(inbox_key_path(self.inbox))
            except InboxKeyError as e:
                log("inbox-key-unusable", error=str(e)[:_sig.KEYLOG_TEXT_MAX])
                return
            role = "pull" if Path(path) == self.pull_inbox else "inbox"
            key_path = inbox_key_path(self.inbox)
            if k is None:
                # SEC-DAEMON-SIGNED-CHECK-01: no key file, no marker. For a joined agent (signed), or an inbox that carries a signed record (a key
                # existed), "no key" is not "legacy": counting every id-bearing line as delivered would let a forged line carrying a real message id
                # suppress that message. Count nothing (like an unusable or lost key); inject() then refuses to write and the daemon's existing
                # inject-failed path retries. Only a legacy, unsigned inbox with no signed record keeps the old counting.
                why = self._keyless_refusal()
                if why:
                    self._log_keyless(why)
                    return
            else:
                _sig.observe(key_path, k["legacy"], role, ino, file_size, path)
            off = 0
            end = file_size if limit is None else min(limit, file_size)
            # SEC-INBOX-SIZECAP-01: bounded lines (inbox_sig.iter_lines); an oversize one is rejected before json and MAC work, never held in memory
            for _at, n, line in _sig.iter_lines(fh, 0, end):
                off += n
                if line is None:
                    log("inbox-record-rejected", reason="size", offset=off, file=Path(path).name)
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not (isinstance(rec, dict) and rec.get("id")):
                    continue
                if k is not None:
                    why = _sig.reject_reason(k["key"], k["legacy"], role, self.agent or None, rec, ino, off,
                                             path, file_size, key_path)
                    if why:
                        log("inbox-record-rejected", reason=why, offset=off, file=Path(path).name)
                        continue
                yield str(rec["id"]), off

    def key_hold_reason(self):
        """SEC-DAEMON-HOLD-RECOVER-01: why delivery to this agent must wait for `oss recover-key`, as a fixed token (never message text), or None when the key is
        usable (or this is a legacy unsigned inbox, which keeps today's path). No side effect: nothing is created or logged. lost: the key was removed (a marker
        survives). missing: a signed agent with no key. signed / too-large: no key, and the inbox carries a signed record / is too big to check. unusable: a
        signed agent's key file that does not read (loose mode, unreadable, corrupt)."""
        kind, _ = _sig.classify_key(inbox_key_path(self.inbox))
        if kind == "ok":
            return None
        if kind == "lost":
            return "lost"
        if kind == "absent":
            if self.signed:
                return "missing"
            return _sig.keyless_reason(self.inbox, self.pull_inbox)    # "signed", "too-large", or None (a legacy unsigned inbox)
        return "unusable" if self.signed else None

    def _keyless_refusal(self):
        """Why a missing key (no file, no marker) must fail closed, or None for a legacy unsigned inbox. The same two tests as the readers and
        `oss join`: the agent signs (the spec's inbox_signed, which is also what the shim exports as AB_INBOX_SIGNED), or an inbox file carries a "mac"."""
        if self.signed:
            return "inbox key is missing; re-run `oss join --agent " + (self.agent or "NAME") + "`"
        why = _sig.keyless_reason(self.inbox, self.pull_inbox)
        if why:
            return _sig.REFUSAL_TEXTS[why].replace("NAME", self.agent or "NAME")
        return None

    def _log_keyless(self, text):
        """inbox-key-unusable, at most once per 60 s per distinct text, then with `suppressed` = how many were held back (the readers' rule)."""
        now = self.keylog_clock()
        last = self._keylog
        if last.get("text") == text and now - last["at"] < KEYLOG_EVERY_S:
            last["held"] += 1
            return
        fields = {"error": text[:_sig.KEYLOG_TEXT_MAX]}
        if last.get("text") == text and last["held"]:
            fields["suppressed"] = last["held"]
        self._keylog = {"text": text, "at": now, "held": 0}
        log("inbox-key-unusable", **fields)

    def where(self, msg_id):
        mid = str(msg_id)
        for label, path in (("channel", self.inbox), ("pull", self.pull_inbox)):
            if any(i == mid for i, _ in self._ids(path)):
                return label
        return None

    def has(self, msg_id):
        return self.where(msg_id) is not None

    def pulled(self):
        """Ids in the pull inbox that the session has read: the whole record lies before the pull cursor."""
        ino, off = _cursor_of(self.pull_inbox)
        try:
            if os.stat(self.pull_inbox).st_ino != ino:
                return set()
        except OSError:
            return set()
        return {i for i, end in self._ids(self.pull_inbox, off) if end <= off}


class AgyAgent:
    """Antigravity CLI (agy) through `agy agentapi send-message <conversation> <text>`.

    agentapi talks to the language server of the agy process that hosts the conversation. That server's port
    and CSRF token change on every agy start, so they are discovered per call: the process holding
    presence/<conversation>.lock (lsof) names its pid, and daemon/cli_<port>.json with that pid holds the port
    and token. The token goes only into the child's environment, never argv, logs or error text.

    send-message never blocks on a busy turn: it writes messages/<uuid>.json (sender "system") at once and the
    session shows it as a high-priority system message at the next step, so busy needs no hold. It also
    "succeeds" for a conversation the server does not host (it creates a stray brain/<id> directory), which is
    why available() requires a live lock holder and inject() sends only to that holder's server.
    has() is the accepted-message file, or a SYSTEM_MESSAGE row in the transcript; model output never counts.
    """
    name = "agy"

    def __init__(self, conversation, agy=None, home=None, lsof="/usr/sbin/lsof", ps="/bin/ps", run=subprocess.run,
                 lsof_cache=None):
        self.conversation = str(conversation)
        if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", self.conversation):
            raise ValueError(f"agy conversation must be a uuid, got {conversation!r}")
        self.home = Path(os.path.expanduser(home or "~/.gemini/antigravity-cli"))
        self.agy = os.path.expanduser(agy or "~/.local/bin/agy")
        self.lsof, self.ps, self.run = lsof, ps, run
        self.lsof_cache = lsof_cache if lsof_cache is not None else _LSOF_CACHE

    def _pids(self):
        """Processes hosting the conversation: the presence-lock holder, or (agy takes that lock only once a turn
        runs in a resumed conversation) an agy started with --conversation/--resume/-r <id>."""
        pids = set()
        lock = self.home / "presence" / f"{self.conversation}.lock"
        try:
            if lock.exists():
                r = self.lsof_cache.query(self.run, self.lsof, lock)
                pids |= {int(x) for x in (r.stdout or "").split() if x.isdigit()}
            r = self.run([self.ps, "-axo", "pid=,args="], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return pids
        for line in (r.stdout or "").splitlines():
            parts = line.split()
            if len(parts) > 2 and parts[0].isdigit() and os.path.basename(parts[1]) == "agy":
                args = parts[2:]
                if any(a in ("--conversation", "--resume", "-r") and i + 1 < len(args) and args[i + 1] == self.conversation
                       or a in (f"--conversation={self.conversation}", f"--resume={self.conversation}")
                       for i, a in enumerate(args)):
                    pids.add(int(parts[0]))
        return pids

    def _endpoint(self):
        pids = self._pids()
        for f in sorted((self.home / "daemon").glob("cli_*.json")):
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if isinstance(d, dict) and d.get("pid") in pids and d.get("httpPort") and d.get("csrfToken"):
                return f"127.0.0.1:{int(d['httpPort'])}", str(d["csrfToken"])
        return None

    def available(self):
        # No holder (agy not running this conversation) or no agy binary: harness down, hold and never fail.
        return os.access(self.agy, os.X_OK) and self._endpoint() is not None

    def inject(self, text, msg_id):
        ep = self._endpoint()
        if ep is None:
            raise RuntimeError("agy conversation is not running")
        env = {**os.environ, "ANTIGRAVITY_LS_ADDRESS": ep[0], "ANTIGRAVITY_CSRF_TOKEN": ep[1]}
        r = self.run([self.agy, "agentapi", "send-message", self.conversation, text],
                     capture_output=True, text=True, timeout=30, env=env)
        try:
            out = json.loads(r.stdout or "{}")
        except ValueError:
            out = {}
        if r.returncode != 0 or out.get("error"):
            raise RuntimeError(f"agy send-message exit {r.returncode}: {str(out.get('error') or '')[:200]}")
        if (out.get("response") or {}).get("sendMessage", {}).get("recipientId") != self.conversation:
            raise RuntimeError("agy send-message: no acceptance for this conversation")

    def has(self, msg_id):
        tag = tag_of(msg_id)
        gen = self.home / "brain" / self.conversation / ".system_generated"
        for p in (gen / "messages").glob("*.json"):
            try:
                rec = json.loads(p.read_text(errors="replace"))
            except (OSError, ValueError):
                continue
            if isinstance(rec, dict) and rec.get("sender") == "system" and str(rec.get("content", "")).startswith(tag):
                return True
        try:
            with (gen / "logs" / "transcript.jsonl").open(errors="replace") as fh:
                for line in fh:
                    if tag not in line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("type") == "SYSTEM_MESSAGE" and ("content=" + tag) in str(rec.get("content", "")):
                        return True
        except OSError:
            pass
        return False


HARNESS_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,23}$")


def harness_of(spec):
    """The harness label reported to the hub: the spec's explicit `harness` (for a harness that runs behind another
    adapter, e.g. grok through the claude adapter), else the adapter kind. Empty when neither is a plain label."""
    h = str(spec.get("harness") or spec.get("adapter") or "").strip().lower()
    return h if HARNESS_RE.match(h) else ""


def build_adapter(spec):
    a = _build_adapter(spec)
    a.reply = spec.get("reply")   # "tool" (MCP oss_reply) or a command; default: the daemon's reply_command
    a.harness = harness_of(spec)
    return a


def _build_adapter(spec):
    kind = spec.get("adapter")
    if kind == "codex":
        return CodexQueue(spec["thread"], codex=spec.get("codex", "codex"), sessions=spec.get("sessions"))
    if kind == "opencode" and not spec.get("base"):
        return OpenCodeService(spec["session"], delivery=spec.get("delivery", "queue"), opencode=spec.get("opencode", "opencode"))
    if kind == "opencode":
        pw = Path(os.path.expanduser(spec["password_file"])).read_text().strip() if spec.get("password_file") else None
        return OpenCode(spec["base"], spec["session"], password=pw, delivery=spec.get("delivery", "queue"))
    if kind == "claude":
        return ClaudeChannel(spec["inbox"], pull_inbox=spec.get("pull_inbox"), delivery=spec.get("delivery", "auto"),
                             agent=spec.get("agent", ""), signed=spec.get("inbox_signed") is True)
    if kind == "agy":
        return AgyAgent(spec["conversation"], agy=spec.get("agy"), home=spec.get("home"))
    raise ValueError(f"unknown adapter {kind!r}")


# ---------------------------------------------------------------- the daemon

HELD_KEY = "held-key"      # ledger state "held-key:<reason>": signed delivery waiting for a usable inbox key (SEC-DAEMON-HOLD-RECOVER-01)


def _key_exc_reason(e, adapter):
    """The hold reason for an inject exception that IS an unusable-key refusal (by type, never by text), else None."""
    if isinstance(e, _sig.InboxKeyLost):
        return getattr(e, "reason", None) or "lost"
    if isinstance(e, InboxKeyError) and getattr(adapter, "signed", False):
        return "unusable"
    return None


TERMINAL = {"rejected", "expired", "dead", "replied", "seen"}


class Daemon:
    def __init__(self, sqs, api, ledger, adapters, tenant, now=time.time, reply_cmd=None, names=None,
                 peer_enabled=False, peers=None):
        self.sqs, self.api, self.ledger, self.adapters, self.tenant, self.now = sqs, api, ledger, adapters, tenant, now
        self.names = dict(names or {})   # agent_id -> configured agent name
        self.held = {}                   # agent_id -> {message id: latest receipt handle} held while the harness was down
        self.next_release_check = 0.0
        self.reply_cmd = reply_cmd
        # Replies have their own connection (WAL), shared by the socket threads and the loop under a lock.
        self.replies = Ledger(ledger.path, shared=True)
        self.lock = threading.Lock()
        # Peer routing stays off until the mailbox route is deployed and the operator enables it.
        self.peer_enabled = bool(peer_enabled)
        self.peers = dict(peers or {})   # remote peer name -> stable agent ID (local agents come from names)
        self._policy, self._policy_at = None, -1e18
        self.peer_push_lock = threading.Lock()   # one sender at a time: a row is never in flight twice
        self.peer_clock = time.time              # outbox scheduling clock (tests move it)
        self.specs = {}                          # agent name -> adapter spec, as last loaded (for reload)
        self.reload_source = None                # callable -> (specs, drop-in names); set by main()
        self.dropins = set()                     # names that came from agents.d (the only ones reload may remove)
        self.reload_lock = threading.Lock()
        self.pins_required = True                # SEC-AGENT-PIN: "agent_pins": "off" in bridged.json restores the old trust-the-caller socket
        self._unpinned_logged = set()
        self.notify_agents = set(filter(None, os.environ.get("OSS_NOTIFY_AGENTS", "bt-bridge-lead").split(","))) \
            if sys.platform == "darwin" else set()
        self.notifier = Notifier()

    # ---------------------------------------------------------------- hot reload (agents.d drop-ins)

    def close(self):
        """Release the reply ledger's connection. The caller owns, and closes, the ledger it passed in."""
        self.replies.close()

    def reload(self):
        """Re-read bridged.json plus agents.d/*.json and apply the difference without a restart.

        New names are registered with the hub and get an adapter; a changed drop-in rebuilds that adapter only;
        a name that lost its drop-in is removed (its binding revoked, held messages stay on the queue).
        Names in bridged.json itself are never removed here. The adapter and name maps are replaced as whole
        objects, so the run loop, which reads them without a lock, always sees one consistent set.
        """
        if not self.reload_source:
            raise ValueError("reload is not configured on this daemon")
        with self.reload_lock:
            specs, now_dropins = self.reload_source()
            specs, now_dropins = dict(specs), set(now_dropins)
            for name in LAST_REFUSED & self.dropins:   # a drop-in that stopped verifying never changes or removes a loaded agent
                if name in self.specs and name not in specs:
                    specs[name] = self.specs[name]
                    now_dropins.add(name)
            names = dict(self.names)
            adapters = dict(self.adapters)
            by_name = {n: a for a, n in names.items()}
            added, changed, removed = [], [], []
            for name, spec in specs.items():
                if name not in by_name:
                    aid = self.api.register(name)      # a hub failure aborts before anything is swapped
                    adapter = build_adapter(spec)
                    names[aid] = name
                    adapters[aid] = adapter
                    by_name[name] = aid
                    added.append(name)
                elif self.specs.get(name) != spec and name in now_dropins:
                    adapters[by_name[name]] = build_adapter(spec)
                    changed.append(name)
            for name in sorted(self.dropins - set(specs)):
                aid = by_name.get(name)
                if aid:
                    names.pop(aid, None)
                    adapters.pop(aid, None)
                    self.held.pop(aid, None)
                    with self.lock:
                        self.replies.unbind(name)   # the shared connection: this runs on a socket thread
                    removed.append(name)
            with self.lock:
                self.replies.remember_agents({a: n for a, n in names.items() if n in added})
            self.names, self.adapters = names, adapters
            self.specs, self.dropins = dict(specs), set(now_dropins)
            if removed:   # tell the hub now rather than waiting for presence to age out; best effort
                try:
                    self.api.presence([{"name": n, "up": False} for n in removed])
                except Exception as e:  # noqa: BLE001
                    log("presence-after-remove-failed", error=type(e).__name__)
            log("reload", added=added, changed=changed, removed=removed)
            return {"added": added, "changed": changed, "removed": removed,
                    "agents": {n: a for n, a in by_name.items() if a in names}}

    # ---------------------------------------------------------------- peer routing (session bound)

    def bind(self, name):
        """Operator action: issue a session token for a local agent. Returns (token, generation)."""
        ids = [a for a, n in self.names.items() if n == name]
        if not ids:
            raise ValueError("bind: not an agent on this daemon")
        with self.lock:
            return self.replies.bind(name, ids[0])

    def _grants(self, fresh=False):
        mono = time.monotonic()
        if fresh or self._policy is None or mono - self._policy_at >= POLICY_TTL_S:
            pol = self.api.policy()
            grants = pol.get("peer_grants") if isinstance(pol, dict) else None
            self._policy = grants if isinstance(grants, dict) else {}
            self._policy_at = mono
        return self._policy

    def _granted(self, src, dst, fresh=False):
        allowed = self._grants(fresh).get(src)
        return isinstance(allowed, list) and dst in allowed

    def _live_request(self, parent_id, src, src_name, dst, dst_name):
        """A result can only reverse a live original peer request, never another result."""
        if not all(isinstance(v, str) and v for v in (parent_id, src, src_name, dst, dst_name)) or src == dst:
            return False
        p = self.api.get_message(parent_id)
        if (not p or p.get("id") != parent_id or p.get("from_kind") != "agent" or p.get("route") != "daemon"
                or p.get("in_reply_to") is not None or p.get("state") not in ("queued", "accepted", "delivered", "seen")
                or (p.get("from_agent_id"), p.get("from"), p.get("agent_id"), p.get("to"))
                != (src, src_name, dst, dst_name)):
            return False
        try:
            exp = datetime.datetime.fromisoformat(p["expires_at"].replace("Z", "+00:00"))
            return exp.tzinfo is not None and exp.timestamp() > self.now()
        except (KeyError, AttributeError, ValueError, TypeError, OverflowError):
            return False

    def _peer_admit(self, m, agent):
        """Delivery-time revalidation of a peer message: routing on, recipient bound, grant still live."""
        if not self.peer_enabled:
            return "disabled", None
        binding = self.ledger.binding_of(self.names.get(agent, ""))
        if not binding or binding["agent_id"] != agent:
            return "unbound", None
        try:
            src, dst = str(m.get("from_agent_id") or ""), agent
            parent = m.get("in_reply_to")
            if parent is not None:
                if (m.get("to") != binding["name"]
                        or not self._live_request(parent, agent, binding["name"], src, m.get("from"))):
                    return "invalid-parent", None
                src, dst = dst, src
            ok = self._granted(src, dst, fresh=True)
        except Exception as e:  # noqa: BLE001
            log("policy-unavailable", error=type(e).__name__)
            return "policy-unavailable", None
        return ("ok", binding["generation"]) if ok else ("not-granted", None)

    def _session(self, token):
        if not self.peer_enabled:
            raise ValueError("peer routing is disabled on this daemon")
        with self.lock:
            s = self.replies.bound(token)
        if not s or self.names.get(s["agent_id"]) != s["name"]:
            raise ValueError("no current session binding: ask the operator to bind this session")
        return s

    def _peer_id(self, prefix, *parts):
        return prefix + hashlib.sha256("\x1f".join(map(str, parts)).encode()).hexdigest()[:40]

    def _queue_peer(self, s, body):
        try:
            src, dst = s["agent_id"], body["to_agent_id"]
            if "in_reply_to" in body:
                src, dst = dst, src
            if not self._granted(src, dst, fresh=True):
                raise ValueError("peer not granted by the live policy")
        except ValueError:
            raise
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"peer policy unavailable ({type(e).__name__}); retry with the same send_id") from None
        with self.lock:
            self.replies.add_peer(body, s["name"], s["generation"])
        self.push_peer()
        with self.lock:
            row = self.replies.peer_row(body["id"])
        if row["state"] in ("rejected", "denied"):
            raise ValueError(f"peer message {row['state']}: {row['reason'] or 'refused'}")
        return body["id"], row["state"]

    def _pin_gate(self, name, pin, op):
        """The one policy. A pinned agent is served only with its own pin. An agent with no pin row (hand-wired in bridged.json, or
        joined before pins existed) is served as before and logged once; `oss join` pins it. A pin presented for an agent the
        daemon has no row for means the daemon's state was lost: refuse. Nothing here ever falls back to an env value."""
        def refuse(code, text):
            log("agent-pin-refused", op=str(op)[:24], agent=str(name)[:64], reason=code)
            raise ValueError(f"identity check failed: {text}")
        if not self.pins_required:
            return name
        with self.lock:
            st = self.replies.pin_status(name, pin)
        if st == "ok":
            return name
        hint = f"re-run `oss join --agent {name}` to mint a new pin"
        if st == "none":
            if pin:
                refuse("pin-state-missing", f"the daemon has no pin recorded for {name!r} (its state was reset); {hint}")
            if name not in self._unpinned_logged:
                self._unpinned_logged.add(name)
                log("agent-unpinned", agent=str(name)[:64], hint="run oss join to pin it")
            return name
        if st == "corrupt":
            refuse("pin-state-corrupt", f"the pin state for {name!r} is unreadable; {hint}")
        if st == "no-pin":
            refuse("no-pin-presented", f"{name!r} is pinned and this caller presented no pin, so it is not that agent's session; {hint}")
        refuse("pin-mismatch", f"the pin presented does not belong to {name!r}; this is not that agent's session; {hint}")

    def authorize(self, req):
        """SEC-AGENT-PIN: which agent is really calling, or ValueError. Every identity-bearing socket op passes through here.
        The caller's claim (`from`, `agent`, or the owner of its token) must come with that agent's pin, which only the agent's own
        harness config holds; the daemon compares its hash with the one `oss join` stored. A claim never falls back to an env value
        or to another agent, and a refusal is logged without any token or pin material. Returns the verified name, or None for a
        reply that names no agent (accept_reply then pins against the message's recipient)."""
        op = req.get("op")
        claimed = req.get("from") if op == "send" else req.get("agent")
        if claimed is not None and not isinstance(claimed, str):
            raise ValueError("agent must be a string")
        if op in PEER_OPS:
            with self.lock:
                s = self.replies.bound(req.get("token"))
            if not s:
                return claimed   # no such binding: the op itself refuses it
            if claimed and claimed != s["name"]:
                log("agent-pin-refused", op=str(op)[:24], agent=claimed[:64], reason="token-agent-mismatch")
                raise ValueError(f"identity check failed: this session's token does not belong to {claimed!r}")
            claimed = s["name"]
        if not claimed:
            return None
        return self._pin_gate(claimed, req.get("pin"), op)

    def peer_send(self, token, to, message, send_id=None):
        """A bound session starts a peer conversation. The sender is the binding, never an argument."""
        import secrets
        s = self._session(token)
        if not isinstance(message, str) or not isinstance(to, str) or (send_id is not None and not isinstance(send_id, str)):
            raise ValueError("to, message and send_id must be strings")
        if not message.strip() or len(message) > REPLY_MAX:
            raise ValueError(f"message must be 1 to {REPLY_MAX} characters")
        local = {n: a for a, n in self.names.items()}
        to_id = local.get(to) or self.peers.get(to)
        if not to_id:
            raise ValueError("unknown peer: not a local agent or a configured peer")
        if to_id == s["agent_id"]:
            raise ValueError("a session cannot message itself")
        mid = self._peer_id("p", s["agent_id"], to_id, send_id) if send_id else "p" + secrets.token_hex(20)
        body = {"id": mid, "from_session": s["name"], "from_agent_id": s["agent_id"], "to": to,
                "to_agent_id": to_id, "message": message}
        return self._queue_peer(s, body)

    def peer_reply(self, token, parent_id, message):
        """Return a result on the same thread. Only the session generation that received the parent may
        answer it, and only to the parent's sender with the identities reversed."""
        s = self._session(token)
        if not isinstance(message, str) or not isinstance(parent_id, str):
            raise ValueError("id and message must be strings")
        if not message.strip() or len(message) > REPLY_MAX:
            raise ValueError(f"reply must be 1 to {REPLY_MAX} characters")
        with self.lock:
            d = self.replies.delivered_generation(parent_id)
        if not d or d["state"] not in ("injected", "done", "pending-pull") or d["agent_id"] != s["agent_id"]:
            raise ValueError("unknown message id: only a peer message delivered to this session can be answered")
        if d["generation"] is None:
            raise ValueError("not a peer message for this session")
        if d["generation"] != s["generation"]:
            raise ValueError("stale session: this message was delivered to an earlier binding of this agent")
        m = self.api.get_message(parent_id)
        if (not m or m.get("id") != parent_id or m.get("in_reply_to") is not None
                or m.get("from_kind") != "agent" or m.get("route") != "daemon"
                or str(m.get("agent_id")) != s["agent_id"] or m.get("to") != s["name"]
                or not m.get("from_agent_id") or not m.get("from")):
            raise ValueError("not a peer message for this session")
        if m.get("state") in ("dead", "expired") or self._expired(m):
            raise ValueError("the original message has expired")
        body = {"id": self._peer_id("r", parent_id, hashlib.sha256(message.encode()).hexdigest()),
                "from_session": s["name"], "from_agent_id": s["agent_id"], "to": str(m["from"]),
                "to_agent_id": str(m["from_agent_id"]), "in_reply_to": parent_id, "message": message}
        return self._queue_peer(s, body)

    def peer_status(self, token, msg_id):
        s = self._session(token)
        with self.lock:
            r = self.replies.db.execute("SELECT state, reason, from_name FROM peer_out WHERE id=?", (str(msg_id),)).fetchone()
        if not r or r[2] != s["name"]:
            raise ValueError("unknown peer message for this session")
        return r[0], r[1]

    def _reconcile_peer(self, mid, body):
        """A 403 on a retry can hide an earlier commit. Read the id back before classifying it."""
        m = self.api.get_message(mid)
        if m is None:
            return None
        same = (m.get("from_kind") == "agent" and m.get("from_agent_id") == body["from_agent_id"]
                and str(m.get("agent_id")) == body["to_agent_id"] and m.get("message") == body["message"]
                and (m.get("in_reply_to") or None) == body.get("in_reply_to"))
        return "admitted" if same else "rejected"

    def push_peer(self):
        """Send pending peer messages with their original id and body. Never mint a new id on retry."""
        with self.peer_push_lock:
            return self._push_peer()

    def _reply_authorized(self, body):
        # Pending replies may outlive the worker binding or the original assignment.
        if not self.peer_enabled or self.names.get(body["from_agent_id"]) != body["from_session"]:
            return False
        with self.lock:
            binding = self.replies.binding_of(body["from_session"])
            if (not binding or binding["agent_id"] != body["from_agent_id"]
                    or not self.replies.owns_peer(body["id"], binding)):
                return False
        src, dst = body["to_agent_id"], body["from_agent_id"]
        return (self._live_request(body["in_reply_to"], src, body["to"], dst, body["from_session"])
                and self._granted(src, dst, fresh=True))

    def _push_peer(self):
        with self.lock:
            batch = self.replies.pending_peers(now=self.peer_clock())
        done = 0
        for mid, body in batch:
            try:
                if "in_reply_to" in body and not self._reply_authorized(body):
                    # Reconcile before denying in case an earlier attempt committed.
                    status, res = 403, {"error": "peer not granted"}
                else:
                    status, res = self.api.peer(body)
            except Exception as e:  # noqa: BLE001
                log("peer-push-failed", id=mid, error=type(e).__name__)
                with self.lock:
                    self.replies.mark_peer(mid, "pending", "transport")
                continue
            err = str((res if isinstance(res, dict) else {}).get("error") or "")
            state, reason = "pending", err or str(status)
            if status == 202:
                state, reason = "admitted", None
            elif status == 409 and err == "id conflict":
                state = "rejected"
            elif (status == 409 and "in_reply_to" in body and err == REPLY_LIMIT_TEXT
                  and isinstance(res, dict) and res.get("code") == "E_CONFLICT"):
                state, reason = "rejected", REPLY_LIMIT_REASON   # not "pending": a pending row is re-sent on every push
            elif status == 400:
                state = "rejected"
            elif status == 403:
                try:
                    found = self._reconcile_peer(mid, body)
                except Exception as e:  # noqa: BLE001
                    log("peer-reconcile-failed", id=mid, error=type(e).__name__)
                    with self.lock:   # cannot classify yet: back off and retry without counting it
                        row = self.replies.peer_row(mid) or {}
                        if time.time() - row.get("created", time.time()) >= UNCERTAIN_S:
                            self.replies.mark_peer(mid, "uncertain", "reconcile unavailable for a day", tried=False)
                            log("peer-uncertain", id=mid)
                        else:
                            self.replies.mark_peer(mid, "pending", "reconcile unavailable", tried=False)
                    continue
                if found:
                    state, reason = found, (None if found == "admitted" else "id holds a different message")
                elif err in ("peer not granted", "invalid parent message"):
                    state = "denied"
                else:
                    # Usually stale presence (a sender just restarted). Refresh it now rather than in 5 minutes,
                    # and give up only after many tries AND a long offline window.
                    self.refresh_presence()
                    with self.lock:
                        row = self.replies.peer_row(mid) or {}
                    long_gone = time.time() - row.get("created", time.time()) >= PEER_OFFLINE_S
                    state = "denied" if long_gone and row.get("tries", 0) + 1 >= PEER_MAX_TRIES else "pending"
            with self.lock:
                self.replies.mark_peer(mid, state, reason)
            if state != "pending":
                log("peer-" + state, id=mid, reason=reason)
                done += state == "admitted"
        return done

    def send_as(self, from_name, to_bot, message, send_id=None):
        """A local agent starts a conversation with a bot. The mailbox checks the grant.
        send_id makes a retried send one message; without it every call is a new message."""
        import secrets
        message, from_name, to_bot = str(message), str(from_name), str(to_bot)
        if not message.strip() or len(message) > REPLY_MAX:
            raise ValueError(f"message must be 1 to {REPLY_MAX} characters")
        if from_name not in self.names.values():
            raise ValueError("from must be an agent on this daemon")
        if not to_bot.strip() or len(to_bot) > 128:
            raise ValueError("to must be a bot name")
        key = f"send:{from_name}:{to_bot}:{send_id}" if send_id else f"send:{secrets.token_hex(16)}"
        with self.lock:
            seq, _ = self.replies.add_reply("", to_bot, message, from_session=from_name,
                                            digest=hashlib.sha256(key.encode()).hexdigest())
        self.push_pending()
        with self.lock:
            st, reason = self.replies.reply_state(seq)
        if st == "rejected":
            raise ValueError(f"send rejected by the mailbox: {reason or 'invalid'}")
        return seq, st

    def release_held(self, every=5.0):
        """A harness that comes back gets its held messages now, not when the 5-minute hold runs out."""
        if not self.held or time.monotonic() < self.next_release_check:
            return []
        self.next_release_check = time.monotonic() + every
        released = []
        for agent, handles in list(self.held.items()):
            adapter = self.adapters.get(agent)
            try:
                up = bool(adapter and adapter.available())
            except Exception:  # noqa: BLE001
                up = False
            if not up:
                continue
            for h in handles.values():
                try:
                    self.sqs.hide(h, 0)   # visible again; FIFO order within the agent's group is kept
                except Exception as e:  # noqa: BLE001
                    log("release-failed", error=type(e).__name__)   # a stale handle: the hold expiry covers it
            del self.held[agent]
            released.append(agent)
            log("released-held", agent_id=agent, count=len(handles))
        return released

    def refresh_presence(self, force=True):
        """Heartbeat now if forced, or if any harness changed up/down since the last heartbeat. Rate limited."""
        # Separate limits: a routine state check never suppresses a forced refresh after a 403.
        mono = time.monotonic()
        gate = "_presence_force_next" if force else "_presence_next"
        if mono < getattr(self, gate, 0.0):
            return False
        setattr(self, gate, mono + PRESENCE_TICK_S)
        if not force:
            states = {}
            for agent_id, adapter in self.adapters.items():
                if not self.names.get(agent_id):
                    continue   # heartbeat() reports named agents only; compare like with like
                try:
                    states[agent_id] = bool(adapter.available())
                except Exception:  # noqa: BLE001
                    states[agent_id] = False
            if states == getattr(self, "_presence_last", None):
                return False
        try:
            sent = self.heartbeat()
        except Exception as e:  # noqa: BLE001
            log("heartbeat-failed", error=type(e).__name__)
            return False
        by_name = {x["name"]: x["up"] for x in sent}
        self._presence_last = {a: by_name[n] for a, n in self.names.items() if a in self.adapters and n in by_name}
        log("presence-refreshed", up=sorted(x["name"] for x in sent if x["up"]))
        return True

    def heartbeat(self):
        """Tell the mailbox which agents have a live harness, for bot discovery."""
        agents = []
        for agent_id, adapter in self.adapters.items():
            name = self.names.get(agent_id)
            if not name:
                continue
            try:
                up = bool(adapter.available())
            except Exception:  # noqa: BLE001
                up = False
            row = {"name": name, "up": up}
            if getattr(adapter, "harness", ""):
                row["harness"] = adapter.harness
            agents.append(row)
        if agents:
            self.api.presence(agents)
        return agents

    def accept_reply(self, in_reply_to, message, agent=None, pin=None):
        """A local harness replies to a message this daemon delivered. Returns (hub_seq, state). With `agent` (the verified
        caller) the message must have been delivered to that agent: one agent cannot answer another's mail."""
        message = str(message)
        if not message.strip() or len(message) > REPLY_MAX:
            raise ValueError(f"reply must be 1 to {REPLY_MAX} characters")
        with self.lock:
            row = self.replies.get(in_reply_to)
        if not row or row["state"] not in ("injected", "done", "pending-pull"):
            raise ValueError("unknown message id: only a message this daemon delivered can be replied to")
        m = self.api.get_message(in_reply_to)
        if not m or m.get("route") != "daemon" or str(m.get("agent_id")) not in self.adapters:
            raise ValueError("not a message for an agent on this daemon")
        owner = self.names.get(str(m.get("agent_id")))
        if agent is not None and owner != agent:
            log("agent-pin-refused", op="reply", agent=str(agent)[:64], reason="not-recipient")
            raise ValueError("identity check failed: that message was not delivered to this agent")
        if agent is None and owner:
            self._pin_gate(owner, pin, "reply")   # no claim: the message's own recipient must be the one answering
        if m.get("from_kind") == "agent":
            raise ValueError("peer messages cannot use the bot reply path")
        sender = str(m.get("from") or "")
        if not sender:
            raise ValueError("message has no sender to reply to")
        with self.lock:
            seq, state = self.replies.add_reply(in_reply_to, sender, message, from_session=str(m.get("to") or "") or None)
        self.push_pending()
        with self.lock:
            st, reason = self.replies.reply_state(seq)
        if st == "rejected":
            raise ValueError(f"reply rejected by the mailbox: {reason or 'invalid'}")
        return seq, st

    def push_pending(self):
        with self.lock:
            batch = self.replies.pending_replies()
        if not batch:
            return 0
        try:
            results = self.api.push_replies(batch)
        except Exception as e:  # noqa: BLE001
            log("reply-push-failed", error=type(e).__name__, pending=len(batch))
            return 0
        done = 0
        with self.lock:
            self.replies.tried([r["seq"] for r in batch])
            for r in results:
                seq = r.get("hub_seq")
                if r.get("cloud_seq"):
                    self.replies.mark_reply(seq, "pushed", r["cloud_seq"])
                    done += 1
                elif r.get("skipped"):
                    self.replies.mark_reply(seq, "rejected", reason=str(r.get("reason") or "invalid"))
                    log("reply-rejected", hub_seq=seq, reason=r.get("reason"))
        if done:
            log("replies-pushed", count=done)
        return done

    def _sender_hint(self, m):
        """Harness of the sender when it is one of this daemon's own agents: the drop-in's `harness`, else the
        join record's `harness`, else the binary named by a `start` command, else the adapter kind. Cheap, local."""
        try:
            name = m.get("from")
            spec = self.specs.get(name) or {}
            h = harness_of({"harness": spec.get("harness")}) if spec.get("harness") else ""
            if not h and spec.get("inbox"):
                rec = Path(spec["inbox"]).parent / "agent.json"
                if rec.is_file():
                    h = harness_of({"harness": json.loads(rec.read_text()).get("harness")})
            if not h and spec.get("start"):
                exe = Path(str(spec["start"]).split()[0]).name if str(spec["start"]).split() else ""
                h = exe if exe in _HARNESSES else ""
            if not h:
                by_name = {n: a for a, n in self.names.items()}
                h = getattr(self.adapters.get(by_name.get(name)), "harness", "") or ""
            return h or None
        except Exception:  # noqa: BLE001
            return None

    def _reply_context(self, m):
        """For a reply, the task id or subject of the message it answers: from this daemon's own ledger, else the
        mailbox. Best effort: any failure just means no context."""
        parent = m.get("in_reply_to")
        if not parent:
            return None
        try:
            text = self.replies.peer_text(parent)
            if text is None:
                p = self.api.get_message(str(parent))
                text = str(p.get("message") or "") if p else ""
            return context_of(text) or None
        except Exception:  # noqa: BLE001
            return None

    def _notify(self, m, agent, context):
        """A macOS notification for DONE/BLOCKED/FAILED/INCIDENT addressed to a notify agent (default the lead)."""
        try:
            if self.names.get(agent) not in self.notify_agents:
                return
            n = notification_of(m, context)
            if n:
                self.notifier.offer(*n)
        except Exception as e:  # noqa: BLE001
            log("notify-failed", error=type(e).__name__)

    def _expired(self, m):
        exp = m.get("expires_at")
        if not exp:
            return False
        try:
            return datetime.datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() <= self.now()
        except ValueError:
            return False

    def handle(self, q, blocked=None):
        """Process one received wake. Returns a short outcome label (for tests and logs).

        `blocked` holds agents whose earlier message in this batch was hidden, so a later message in the
        same FIFO group waits behind it instead of overtaking it.
        """
        blocked = blocked if blocked is not None else set()
        try:
            body = json.loads(q["body"])
            msg_id = str(body["id"])
            tenant = str(body.get("tenant_id") or self.tenant)
        except (ValueError, KeyError, TypeError):
            log("poison-wake")
            self.sqs.delete(q["handle"])
            return "poison"
        if tenant != self.tenant:
            log("foreign-wake", id=msg_id, tenant_id=tenant)
            self.sqs.delete(q["handle"])
            return "foreign"
        row = self.ledger.get(msg_id)
        if row and row["state"] in ("done", "dropped"):
            self.sqs.delete(q["handle"])
            return "already-done"
        if row and row["state"] == "pending-pull":
            # Already in the agent's pull inbox: settle_pulled acks it once the session has read it.
            self.sqs.delete(q["handle"])
            return "pending-pull"
        m = self.api.get_message(msg_id)
        if m is None:
            if q.get("receives", 1) >= MAX_ATTEMPTS:
                log("missing-record", id=msg_id)
                self.sqs.delete(q["handle"])
                return "missing"
            self.sqs.hide(q["handle"], RETRY_S)
            return "retry-missing"
        if m.get("route") != "daemon":
            # Fixed at send time: the legacy hub owns it and has its own standard wake. Never inject here,
            # even when a local adapter exists, or both would deliver.
            self.sqs.delete(q["handle"])
            return "not-ours"
        agent = str(m.get("agent_id") or "")
        if agent in blocked:
            self.sqs.hide(q["handle"], RETRY_S)
            return "deferred"
        adapter = self.adapters.get(agent)

        def hold(seconds, outcome, state=None):
            blocked.add(agent)
            if state and not (row and row["attempts"] > 0):
                self.ledger.set(msg_id, state, agent, getattr(adapter, "name", None))
            self.sqs.hide(q["handle"], seconds)
            return outcome

        state = m.get("state")
        mine = row and (row["state"] == "injected" or row["attempts"] > 0)
        if state in TERMINAL or (state == "delivered" and not mine):
            self.ledger.set(msg_id, "done", agent, getattr(adapter, "name", None))
            self.sqs.delete(q["handle"])
            return "settled"
        if adapter is None:
            if self._expired(m) and not mine:
                if not self.api.receipt(msg_id, "expired"):
                    return hold(RETRY_S, "receipt-pending")
                self.ledger.set(msg_id, "dropped", agent)
                self.sqs.delete(q["handle"])
                return "expired"
            # Ours, but this daemon has no adapter for it (config drift). Keep the only wake.
            log("no-adapter", id=msg_id, agent_id=agent)
            return hold(HOLD_S, "held-no-adapter")
        if row and row["state"] == "injected":
            return self._settle(q, msg_id, agent, adapter, blocked)
        key_hold = None
        try:
            key_hold = adapter.key_hold_reason() if hasattr(adapter, "key_hold_reason") else None
        except Exception:  # noqa: BLE001
            key_hold = None
        if row and row["attempts"] > 0 and not key_hold:
            # An earlier attempt (crashed, timed out, failed, or later held) may still have handed the
            # message over. Ask the harness before trying again. (Not while the key is unusable: the answer would be a guess.)
            try:
                present = adapter.has(msg_id)
            except Exception as e:  # noqa: BLE001
                log("probe-failed", id=msg_id, error=type(e).__name__)
                return hold(RETRY_S, "probe-failed")
            if present:
                where = getattr(adapter, "where", None)
                if where and where(msg_id) == "pull":
                    return self._park_pull(q, msg_id, agent)
                self.ledger.set(msg_id, "injected")
                return self._settle(q, msg_id, agent, adapter, blocked)
        if self._expired(m):
            if not self.api.receipt(msg_id, "expired"):
                return hold(RETRY_S, "receipt-pending")
            self.ledger.set(msg_id, "dropped", agent, adapter.name)
            self.sqs.delete(q["handle"])
            return "expired"
        peer_gen = None
        if m.get("from_kind") == "agent":
            verdict, peer_gen = self._peer_admit(m, agent)
            if verdict != "ok":
                log("peer-held", id=msg_id, reason=verdict)
                return hold(RETRY_S if verdict == "policy-unavailable" else HOLD_S, "held-peer-" + verdict)
        if not adapter.available():
            self.held.setdefault(agent, {})[msg_id] = q["handle"]   # the newest handle replaces an older one
            return hold(HOLD_S, "held", "held")
        if key_hold:
            return self._hold_key(q, msg_id, agent, adapter, row, key_hold, hold)
        if row and str(row["state"]).startswith(HELD_KEY):
            log("inbox-key-resume", id=msg_id)               # the key is usable again: one delivery, attempts continue from where they were
        attempts = (row["attempts"] if row else 0) + 1
        if attempts > MAX_ATTEMPTS:
            if not self.api.receipt(msg_id, "dead", last_error="injection failed"):
                return hold(RETRY_S, "receipt-pending")
            self.ledger.set(msg_id, "dropped", agent, adapter.name)
            self.sqs.delete(q["handle"])
            return "dead"
        self.ledger.set(msg_id, "injecting", agent, adapter.name, attempts=attempts)
        if peer_gen is not None:
            self.ledger.set_generation(msg_id, peer_gen)   # the only session generation allowed to answer
        try:
            ctx_text = self._reply_context(m)
            placed = adapter.inject(envelope({**m, "id": msg_id}, getattr(adapter, "reply", None) or self.reply_cmd,
                                    peer_reply=peer_gen is not None and getattr(adapter, "reply", None) == "tool",
                                    sender_hint=self._sender_hint(m), me=self.names.get(agent),
                                    context=ctx_text), msg_id, **({"sender": str(m.get("from") or "")} if isinstance(adapter, ClaudeChannel) else {}))
        except Exception as e:  # noqa: BLE001
            reason = _key_exc_reason(e, adapter)
            if reason:      # the key went bad between the check and the write: the same hold, and this attempt does not count
                self.ledger.set(msg_id, HELD_KEY + ":" + reason, attempts=attempts - 1)
                return self._hold_key(q, msg_id, agent, adapter, {"state": "injecting", "attempts": attempts - 1}, reason, hold)
            log("inject-failed", id=msg_id, attempt=attempts, error=type(e).__name__)
            self.ledger.set(msg_id, "failed", attempts=attempts)
            return hold(RETRY_S, "inject-failed")
        self._notify(m, agent, ctx_text)
        if placed == "pull":
            return self._park_pull(q, msg_id, agent)
        self.ledger.set(msg_id, "injected")
        return self._settle(q, msg_id, agent, adapter, blocked)

    def _hold_key(self, q, msg_id, agent, adapter, row, reason, hold):
        """Hold a message whose agent has no usable inbox key: not failed, not dead, attempts untouched. The ledger state names the reason, one log line when
        the hold starts (or the reason changes), the ORIGINAL expires_at still ends it (handle() checks it before this), and HOLD_S is the re-check."""
        state = HELD_KEY + ":" + reason
        if not row or row["state"] != state:
            log("inbox-key-hold", id=msg_id, reason=reason)
        self.ledger.set(msg_id, state, agent, getattr(adapter, "name", None))
        return hold(HOLD_S, "held-key")

    def _park_pull(self, q, msg_id, agent):
        """The session cannot take channel events, so the record waits in its pull inbox. It is durable there and in
        the ledger, so the wake is deleted; the hub hears "delivered" only when settle_pulled sees it was read."""
        self.ledger.set(msg_id, "pending-pull")
        self.sqs.delete(q["handle"])
        log("pending-pull", id=msg_id, agent_id=agent)
        return "pending-pull"

    def settle_pulled(self):
        """Ack every pending-pull delivery whose record the session has read (oss_inbox tool or the oss hook)."""
        rows = self.ledger.pending_pull()
        if not rows:
            return []
        by_agent = {}
        for msg_id, agent in rows:
            by_agent.setdefault(agent, []).append(msg_id)
        settled = []
        for agent, ids in by_agent.items():
            adapter = self.adapters.get(agent)
            pulled = getattr(adapter, "pulled", None)
            if not pulled:
                continue
            try:
                read = pulled()
            except Exception as e:  # noqa: BLE001
                log("pull-check-failed", agent_id=agent, error=type(e).__name__)
                continue
            for msg_id in ids:
                if msg_id not in read:
                    continue
                stamp = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
                try:
                    ok = self.api.receipt(msg_id, "delivered", delivered_at=stamp)
                except Exception as e:  # noqa: BLE001
                    log("receipt-failed", id=msg_id, error=type(e).__name__)
                    continue   # retried on the next sweep
                if not ok:
                    log("pulled-receipt-refused", id=msg_id)   # e.g. expired at the hub meanwhile; it was still read
                self.ledger.set(msg_id, "done")
                log("delivered", id=msg_id, agent_id=agent, adapter=getattr(adapter, "name", None), via="pull")
                settled.append(msg_id)
        return settled

    def _settle(self, q, msg_id, agent, adapter, blocked):
        stamp = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            ok = self.api.receipt(msg_id, "delivered", delivered_at=stamp)
        except Exception as e:  # noqa: BLE001
            log("receipt-failed", id=msg_id, error=type(e).__name__)
            ok = False
        if not ok:
            # Injected is recorded, so the next receive settles without injecting again.
            blocked.add(agent)
            self.sqs.hide(q["handle"], RETRY_S)
            return "receipt-pending"
        self.sqs.delete(q["handle"])
        self.ledger.set(msg_id, "done")
        log("delivered", id=msg_id, agent_id=agent, adapter=adapter.name)
        return "delivered"

    def run_once(self, wait=20):
        out, blocked = [], set()
        for q in self.sqs.receive(wait=wait):
            try:
                out.append(self.handle(q, blocked))
            except Exception as e:  # noqa: BLE001
                log("handle-error", error=type(e).__name__)
                out.append("error")
        try:
            self.settle_pulled()
        except Exception as e:  # noqa: BLE001
            log("settle-pulled-error", error=type(e).__name__)
        return out

    def drain(self):
        """Zero-wait SQS receives until the queue is empty. Returns (outcomes, seconds until a stuck message needs another look or None)."""
        total = []
        for _ in range(20):
            out = self.run_once(wait=1)   # 1 s long poll: a short poll can miss messages on some servers
            total += out
            if not out:
                break
        stuck = [o for o in total if o not in DRAIN_DONE]
        if not stuck:
            return total, None
        if "error" in stuck:               # still in flight under its receive lease: look again once it expires
            return total, LEASE_S + 2
        return total, (HOLD_S if all(str(o).startswith("held") for o in stuck) else RETRY_S)

    def run(self, reconcile_every=RECONCILE_S):
        backoff = 1
        last_wall, last_mono = time.time(), time.monotonic()
        next_reconcile = 0.0
        next_drain, retries = 0.0, 0
        ws = getattr(self, "wake", None)   # NO-POLL: a WakeSocket, or None (then the SQS long-poll is the only path)
        while True:
            if time.monotonic() >= next_reconcile:
                try:
                    self.api.reconcile()   # republish any message whose wake failed and was never retried
                except Exception as e:  # noqa: BLE001
                    log("reconcile-failed", error=type(e).__name__)
                try:
                    self.heartbeat()
                except Exception as e:  # noqa: BLE001
                    log("heartbeat-failed", error=type(e).__name__)
                next_reconcile = time.monotonic() + reconcile_every
                next_drain = 0.0   # backstop for a lost wake frame: one drain per reconcile, not a loop
            try:
                if ws is not None and ws.up:
                    woke = self.wake_event.wait(timeout=WAKE_TICK_S)
                    if woke:
                        self.wake_event.clear()   # cleared before the drain, so a frame during it is seen next turn
                    try:
                        self.settle_pulled()      # local file check: a Bedrock session's pull inbox is acked within one tick
                    except Exception as e:  # noqa: BLE001
                        log("settle-pulled-error", error=type(e).__name__)
                    if woke or time.monotonic() >= next_drain:
                        got, again = self.drain()
                        if again:
                            retries = 0
                        elif not woke and not got and retries < 4 and next_drain != float("inf"):
                            again, retries = RETRY_S, retries + 1   # a timer drain that found nothing: the hidden message may need a little longer
                        next_drain = time.monotonic() + again if again else float("inf")
                else:
                    self.run_once()        # the slow fallback: only while the wake socket is down (or not configured)
                self.push_pending()
                if self.peer_enabled:
                    self.refresh_presence(force=False)   # a restarted sender is visible within seconds
                    self.push_peer()
                if self.release_held() and ws is not None:
                    next_drain = 0.0       # a harness came back: its held messages are visible again
                backoff = 1
            except Exception as e:  # noqa: BLE001
                log("poll-error", error=type(e).__name__, backoff=backoff)
                time.sleep(backoff)
                backoff = min(60, backoff * 2)
            wall, mono = time.time(), time.monotonic()
            if (wall - last_wall) - (mono - last_mono) > 60:
                log("clock-jump")   # sleep and wake: the next request opens a fresh connection anyway
                next_drain = 0.0
            last_wall, last_mono = wall, mono


PEER_OPS = ("peer_send", "peer_reply", "peer_status")
IDENTITY_OPS = ("send", "reply", "whoami") + PEER_OPS   # every op that acts as an agent: checked by Daemon.authorize
ADMIN_OPS = ("hello", "reload", "status")   # owner-only socket: the operator's machine, not a bound session
PROTO = 1                                   # wire protocol integer; bumped only for incompatible socket changes


def admin_op(daemon, req):
    """hello: protocol and package version. status: who this daemon serves. reload: re-read agents.d."""
    try:
        op = req["op"]
        if op == "hello":
            return {"ok": True, "proto": PROTO, "pkg": PKG_VERSION}
        if op == "status":
            ids = dict(daemon.names)
            return {"ok": True, "proto": PROTO, "pkg": PKG_VERSION, "peer": bool(daemon.peer_enabled),
                    "agents": sorted(ids.values()),
                    "up": sorted(n for a, n in ids.items() if _up(daemon.adapters.get(a))),
                    "held_key": _held_key_view(daemon, ids)}
        return {"ok": True, **daemon.reload()}
    except (ValueError, KeyError, TypeError, RuntimeError) as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": type(e).__name__}


def _held_key_view(daemon, ids):
    """{agent name: {"count": n, "reason": r}} for agents with messages held for a missing inbox key (no paths, no text)."""
    try:
        with daemon.lock:
            raw = daemon.replies.held_key()      # the shared (thread-safe) connection: this runs on the socket thread
    except Exception:  # noqa: BLE001
        return {}
    out = {}
    for aid, reasons in raw.items():
        name = ids.get(aid)
        if name:
            out[name] = {"count": sum(reasons.values()), "reason": sorted(reasons)[0]}
    return out


def _up(adapter):
    try:
        return bool(adapter and adapter.available())
    except Exception:  # noqa: BLE001
        return False


def peer_op(daemon, req):
    """Session-bound peer operations. The token names the sender; a request can never choose one."""
    try:
        token = req.get("token")
        if req["op"] == "peer_send":
            mid, state = daemon.peer_send(token, req["to"], req["message"], req.get("send_id"))
        elif req["op"] == "peer_reply":
            mid, state = daemon.peer_reply(token, req["id"], req["message"])
        else:
            state, reason = daemon.peer_status(token, str(req["id"]))
            return {"ok": True, "id": str(req["id"]), "state": state, "reason": reason}
        return {"ok": True, "id": mid, "state": state}
    except (ValueError, KeyError, TypeError) as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": type(e).__name__}


# Pending connections the kernel queues while the accept loop is busy. Every lane's shim and every liveness probe
# connects to this one socket, and a full queue is an immediate ConnectionRefusedError (macOS) for the client, so a
# daemon with many lanes starting together must not refuse them. 64 is far above any realistic burst and below the OS cap.
SOCKET_BACKLOG = 64


class _Listener(socket.socket):
    """The daemon's listening socket. close() shuts it down first.

    On Linux, close() alone does not wake a thread blocked in accept(). That thread keeps the old socket, and a retry
    after a signal calls accept() again with the raw fd number, which by then can belong to the next listener the
    process opens. It then answers that listener's clients with its own, stale daemon (TEST-FLAKE-02). shutdown()
    makes accept() fail at once, so the loop ends before the fd number is freed. `thread` is the accept loop."""
    thread = None

    def close(self):
        try:
            self.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass   # already closed, or a platform that has nothing to shut down on a listener
        super().close()


def serve_socket(daemon, path):
    """Owner-only unix socket for local harness tools. One JSON request per connection:
    {"op": "reply", "id": <mailbox id>, "message": <text>} -> {"ok": true, "hub_seq": n, "state": ...}."""
    path = Path(path)
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    if path.exists() or path.is_symlink():
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.connect(str(path))
            probe.close()
            raise RuntimeError(f"another daemon is already serving {path}")
        except OSError:
            path.unlink()   # stale socket from a previous run
    srv = _Listener(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        srv.bind(str(path))
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    srv.listen(SOCKET_BACKLOG)

    gone = {"n": 0, "at": 0.0}

    def client_gone(op, e):
        """The peer hung up before it read the answer (a probe, a timed-out shim). Not an error: count it, and say so at most once a minute."""
        gone["n"] += 1
        now = time.time()
        if now - gone["at"] >= 60:
            log("socket-client-gone", op=op, exc=type(e).__name__, count=gone["n"])
            gone["n"], gone["at"] = 0, now

    def answer(conn, out, op=None):
        try:
            conn.sendall(json.dumps(out).encode() + b"\n")
        except OSError as e:   # BrokenPipeError, ConnectionResetError, TimeoutError
            client_gone(op, e)

    def one(conn):
        with conn:
            conn.settimeout(30)
            buf = b""
            try:
                while not buf.endswith(b"\n") and len(buf) < REQ_MAX:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            except OSError as e:
                client_gone(None, e)
                return
            if not buf.strip():
                return   # connect-and-close (liveness probe): nothing to answer, and nobody to answer to
            op = None
            try:
                req = json.loads(buf)
                if not isinstance(req, dict):
                    raise ValueError("request must be an object")
                op = req.get("op")
                who = daemon.authorize(req) if op in IDENTITY_OPS else None
                if op == "whoami":
                    answer(conn, {"ok": True, "agent": who}, op)
                    return
                if op == "reply":
                    seq, state = daemon.accept_reply(str(req["id"]), req["message"], agent=who, pin=req.get("pin"))
                elif op == "send":
                    seq, state = daemon.send_as(who, req["to"], req["message"], req.get("send_id"))
                elif op in PEER_OPS:
                    answer(conn, peer_op(daemon, req), op)
                    return
                elif op in ADMIN_OPS:
                    answer(conn, admin_op(daemon, req), op)
                    return
                else:
                    raise ValueError("unsupported op")
                out = {"ok": True, "hub_seq": seq, "state": state}
            except (ValueError, KeyError, TypeError) as e:
                out = {"ok": False, "error": str(e)}
            except Exception as e:  # noqa: BLE001
                log("socket-op-failed", op=str(op)[:40], error=type(e).__name__)
                out = {"ok": False, "error": type(e).__name__}
            answer(conn, out, op)

    def loop():
        delay = 1.0
        while True:
            try:
                conn, _ = srv.accept()
                delay = 1.0
                threading.Thread(target=one, args=(conn,), daemon=True).start()
            except (ConnectionAbortedError, ConnectionResetError, InterruptedError):
                continue   # the peer gave up between connect and accept (macOS ECONNABORTED): nothing to accept, nothing wrong
            except OSError as e:
                if srv.fileno() == -1 or e.errno in (errno.EBADF, errno.EINVAL):
                    log("socket-listener-dead", error=type(e).__name__)   # the listening socket is gone; retrying cannot help
                    return
                log("socket-accept-error", error=type(e).__name__, retry_s=delay)   # e.g. EMFILE: back off instead of spinning
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
            except Exception as e:  # noqa: BLE001
                log("socket-accept-error", error=type(e).__name__, retry_s=delay)
                time.sleep(delay)
                delay = min(delay * 2, 30.0)
    srv.thread = threading.Thread(target=loop, daemon=True)
    srv.thread.start()
    return srv


def default_spool():
    return f"/tmp/ab-spool-{os.getuid()}"


def serve_spool(daemon, path, interval=1.0, once=False):
    """Sandbox fallback for harness tools that may not open a unix socket (Codex's sandbox denies it).

    A request is <name>.json = {"op": "reply", "id", "message"}, written atomically (tmp then rename) into an
    owner-only directory. The answer is <name>.out with the same JSON the socket returns.
    """
    d = Path(path)
    d.mkdir(mode=0o700, exist_ok=True)
    st = d.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise RuntimeError(f"spool {d} must be owned by this user with mode 0700")

    def sweep():
        for f in sorted(d.glob("*.json")):
            out = f.with_suffix(".out")
            try:
                if f.is_symlink() or f.stat().st_size > REQ_MAX:
                    raise ValueError("request too large or not a regular file")
                req = json.loads(f.read_text())
                if isinstance(req, dict) and req.get("op") in PEER_OPS:
                    daemon.authorize(req)
                    res = peer_op(daemon, req)
                elif not isinstance(req, dict) or req.get("op") != "reply":
                    raise ValueError("unsupported op")
                else:
                    who = daemon.authorize(req)
                    seq, state = daemon.accept_reply(str(req["id"]), req["message"], agent=who, pin=req.get("pin"))
                    res = {"ok": True, "hub_seq": seq, "state": state}
            except (ValueError, KeyError, TypeError, AttributeError) as e:
                res = {"ok": False, "error": str(e)}
            except Exception as e:  # noqa: BLE001
                log("spool-error", error=type(e).__name__)
                continue   # transient: leave the request for the next sweep
            tmp = out.with_suffix(".tmp")
            tmp.write_text(json.dumps(res))
            tmp.replace(out)
            f.unlink(missing_ok=True)

    if once:
        sweep()
        return None

    def loop():
        while True:
            try:
                sweep()
            except Exception as e:  # noqa: BLE001
                log("spool-error", error=type(e).__name__)
            time.sleep(interval)
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def stage_token(path, token):
    """Write the token to a unique owner-only temp file next to path. Returns (path, temp)."""
    import tempfile
    path = Path(os.path.expanduser(path))
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".bind-", suffix=".tmp")   # O_EXCL, mode 0600, unique
    ok = False
    try:
        data = token.encode()
        while data:   # os.write may write fewer bytes than asked without raising
            data = data[os.write(fd, data):]
        os.fsync(fd)
        ok = True
    finally:
        try:
            os.close(fd)
        except OSError:
            ok = False
            raise
        finally:
            if not ok:
                Path(tmp).unlink(missing_ok=True)   # never leave a raw token behind
    return path, tmp


def write_token(path, token):
    """Owner-only, written atomically. The token is never printed."""
    path, tmp = stage_token(path, token)
    try:
        os.replace(tmp, path)   # replaces a symlink at path itself rather than writing through it
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def agents_dir(cfg, cfg_path):
    return Path(os.path.expanduser(cfg.get("agents_d") or (Path(cfg_path).resolve().parent / "agents.d")))


# ---------------------------------------------------------------- drop-in manifest (SEC-DROPIN-MANIFEST)
# agents.d/*.json adds agents to a running daemon. With "dropin_manifest": PATH in bridged.json, a drop-in loads only if the
# manifest lists its name and the sha256 of its exact bytes, and its paths pass check_spec(). `oss join` writes the manifest
# (mode 0600, under $OSS_HOME/state); a process that can only write into agents.d cannot add or change an agent.
# Same-uid limit: a process that can also write the manifest can still forge an entry; see the README.
DROPIN_EXEC_KEYS = {"codex": "codex", "opencode": "opencode", "agy": "agy"}   # adapter -> the spec field the daemon execs
DROPIN_DATA_KEYS = ("inbox", "pull_inbox", "sessions", "home", "password_file")
LAST_REFUSED = set()    # names the latest load_agents() refused; reload() keeps a known-good loaded spec for these


def dropin_hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _oss_home():
    return Path(os.path.expanduser(os.environ.get("OSS_HOME") or "~/.oss"))


def _unsafe_mode(path):
    """World-writable (regular file or directory, sticky bit or not)."""
    try:
        return bool(os.stat(path).st_mode & 0o002)
    except OSError:
        return True


def exec_roots():
    home = _oss_home()
    return [os.path.realpath(r) for r in (home / "bin", home / "versions", Path(os.path.expanduser("~")) / ".local" / "share" / "oss" / "venv")]


def check_exec_path(value, recorded=None):
    """None if `value` may be exec'd by the daemon, else a short reason. The path must be absolute, free of `..`, resolve to a
    regular executable file inside an allowed root ($OSS_HOME/bin, the managed venvs) or be exactly the harness binary recorded
    at join time (same path, same resolved target), and neither it nor its directory may be world-writable."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return "not-a-path"
    if not os.path.isabs(value):
        return "relative-path"
    if ".." in Path(value).parts:
        return "dotdot"
    try:
        real = os.path.realpath(value)
    except (OSError, ValueError):
        return "unresolvable"
    in_root = any(real == r or real.startswith(r + os.sep) for r in exec_roots())
    is_recorded = bool(recorded) and value == recorded.get("path") and real == recorded.get("real")
    if not (in_root or is_recorded):
        lexical = [r for r in exec_roots() if os.path.normpath(value).startswith(r + os.sep)]
        return "symlink-escape" if lexical else "outside-allowed-roots"
    if not os.path.isfile(real) or not os.access(real, os.X_OK):
        return "not-an-executable-file"
    if _unsafe_mode(real) or _unsafe_mode(os.path.dirname(real)) or _unsafe_mode(os.path.dirname(value)):
        return "world-writable"
    return None


def check_data_path(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        return "not-a-path"
    p = os.path.expanduser(value)
    if not os.path.isabs(p):
        return "relative-path"
    if ".." in Path(p).parts:
        return "dotdot"
    d = os.path.dirname(os.path.realpath(p))
    if os.path.isdir(d) and _unsafe_mode(d):
        return "world-writable"
    return None


def check_spec(spec, entry=None):
    """(reason, field) of the first bad path in a drop-in spec, or None. Fills in the recorded harness binary for an adapter whose
    spec names none, so the daemon never resolves a bare command name through PATH for a manifest-listed agent."""
    rec = (entry or {}).get("binary")
    key = DROPIN_EXEC_KEYS.get(spec.get("adapter"))
    if key and not spec.get(key) and rec:
        spec[key] = rec["path"]
    for field in set(DROPIN_EXEC_KEYS.values()):
        if field in spec:
            why = check_exec_path(spec[field], rec)
            if why:
                return why, field
    for field in DROPIN_DATA_KEYS:
        if spec.get(field) is not None:
            why = check_data_path(spec[field])
            if why:
                return why, field
    return None


def read_dropin_manifest(path):
    """{name: {sha256, binary?}}. Raises ValueError for anything but an owner-only regular file holding the expected JSON."""
    st = os.lstat(path)
    if not stat_is_regular(st) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError("manifest-not-owner-only-regular-file")
    obj = json.loads(Path(path).read_text())
    ents = obj.get("dropins") if isinstance(obj, dict) and obj.get("v") == 1 else None
    if not isinstance(ents, dict) or any(not isinstance(v, dict) or not isinstance(v.get("sha256"), str) for v in ents.values()):
        raise ValueError("manifest-malformed")
    return ents


def stat_is_regular(st):
    import stat as _st
    return _st.S_ISREG(st.st_mode)


def _read_nofollow(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return os.read(fd, REQ_MAX + 1)
    finally:
        os.close(fd)


def warn_if_legacy(cfg):
    """One WARN at start when drop-ins load without the hash manifest (the pre-SEC-DROPIN-MANIFEST behaviour)."""
    if not cfg.get("dropin_manifest"):
        log("dropin-manifest-legacy", note="agents.d drop-ins load without a hash manifest; run `oss join` to add dropin_manifest")
        return True
    return False


def load_agents(cfg_path):
    """bridged.json agents plus agents.d/<name>.json drop-ins. Returns (specs by name, drop-in names).

    A drop-in is one JSON object (the adapter spec) in a file named <name>.json. It can never replace a
    name already in bridged.json, and a malformed file is skipped with a log line, never fatal.

    With "dropin_manifest" set in bridged.json a drop-in loads only if listed with a matching sha256 of its exact bytes and with
    safe paths; anything else logs `dropin-refused` (name and reason only, never content) and is skipped. Without the key the
    old behaviour stays (legacy)."""
    cfg = json.loads(Path(cfg_path).read_text())
    specs = dict(cfg.get("agents", {}))
    dropins = set()
    LAST_REFUSED.clear()
    d = agents_dir(cfg, cfg_path)
    mpath = cfg.get("dropin_manifest")
    manifest, manifest_bad = None, None
    if mpath:
        try:
            manifest = read_dropin_manifest(os.path.expanduser(str(mpath)))
        except (OSError, ValueError) as e:
            manifest_bad = e.args[0] if isinstance(e, ValueError) and e.args and isinstance(e.args[0], str) and e.args[0].startswith("manifest-") else "manifest-unreadable"
    if d.is_dir():
        for f in sorted(d.glob("*.json")):
            name = f.stem
            try:
                if f.is_symlink() or f.stat().st_size > REQ_MAX or not NAME_RE.match(name):
                    raise ValueError("bad file")
                raw = _read_nofollow(f)
                if len(raw) > REQ_MAX:
                    raise ValueError("bad file")
                spec = json.loads(raw)
                if not isinstance(spec, dict) or "adapter" not in spec:
                    raise ValueError("not an adapter spec")
            except (OSError, ValueError) as e:
                log("dropin-skipped", file=f.name, error=type(e).__name__)
                continue
            if name in cfg.get("agents", {}):
                log("dropin-ignored", name=name, reason="already in bridged.json")
                continue
            if mpath:
                reason = field = None
                ent = (manifest or {}).get(name)
                if manifest_bad:
                    reason = manifest_bad
                elif ent is None:
                    reason = "not-listed"
                elif not hmac.compare_digest(str(ent["sha256"]), dropin_hash(raw)):
                    reason = "hash-mismatch"
                else:
                    bad = check_spec(spec, ent)
                    if bad:
                        reason, field = "bad-path", bad[1] + ":" + bad[0]
                if reason:
                    LAST_REFUSED.add(name)
                    log("dropin-refused", name=name, reason=reason, field=field)
                    continue
            specs[name] = spec
            dropins.add(name)
    return specs, dropins


def ensure_pin(cfg_path, name, pin_file):
    """Mint or reuse the agent's identity pin (SEC-AGENT-PIN). The hash goes into the daemon's ledger; the pin itself goes to
    `pin_file` (owner-only) for the operator's launcher and the agent's own harness config, and is returned for that. An existing
    pin file that still matches the ledger is kept, so a re-join does not invalidate a running session."""
    cfg = json.loads(Path(cfg_path).read_text())
    pin_file = Path(pin_file)
    with Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db")))) as ledger:
        try:
            have = pin_file.read_text().strip() if pin_file.is_file() and not pin_file.is_symlink() else ""
        except OSError:
            have = ""
        if have and ledger.pin_status(name, have) == "ok":
            return have
        pin = ledger.set_pin(name)
    path, tmp = stage_token(pin_file, pin)
    try:
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return pin


def bind_agent(cfg_path, name, out=None):
    """Bind (or rebind) one local session. Offline: it uses the agent ID the running daemon registered, and
    fences out every earlier binding of that agent. Returns {bound, agent_id, generation, token_file}."""
    cfg = json.loads(Path(cfg_path).read_text())
    if name not in load_agents(cfg_path)[0]:
        raise SystemExit(f"{name!r} is not an agent in {cfg_path} or its agents.d")
    with Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db")))) as ledger:
        agent_id = ledger.known_agent(name)
        if not agent_id:
            raise SystemExit(f"{name!r} has no registered agent ID yet; start the daemon once first")
        import secrets
        token = secrets.token_urlsafe(32)
        # Stage the file, switch the ledger, then publish the file. A failed stage or ledger bind leaves the
        # current session working. A failed publish after the bind has already revoked the old binding: the
        # temp file is removed and the operator must bind again.
        path, tmp = stage_token(out or f"~/.grok-bridge/run/bind/{name}.token", token)
        try:
            _, gen = ledger.bind(name, agent_id, token)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        try:
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)   # never leave a raw token behind
            raise SystemExit(f"bound generation {gen} but could not write {path}; fix the path and bind again")
        return {"bound": name, "agent_id": agent_id, "generation": gen, "token_file": str(path)}


def bind_cli(cfg_path, name, out=None):
    """bridged.py bind <config> <agent> [token-file]"""
    print(json.dumps(bind_agent(cfg_path, name, out)))


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    if argv[:1] == ["bind"]:
        return bind_cli(*argv[1:4])
    cfg_path = Path((argv or [os.path.expanduser("~/.grok-bridge/bridged.json")])[0])
    cfg = json.loads(cfg_path.read_text())
    creds = load_credentials(cfg.get("aws_profile", "agent-bridge-daemon"))
    key = Path(os.path.expanduser(cfg["hub_key_file"])).read_text().strip()
    api = Api(cfg["api"], key)
    install_excepthooks()
    if cfg.get("ship_logs") is True and os.environ.get("OSS_SHIP_LOGS") != "0":
        _SHIP["s"] = LogShipper(api, client="oss-bridged/" + str(cfg.get("tenant", "")))
        _SHIP["s"].start()
    # Config is keyed by agent name. Registering routes each one to this daemon and returns its agent_id,
    # which is what message rows carry. Register before sending, so new messages are stamped daemon.
    warn_if_legacy(cfg)
    specs, dropins = load_agents(cfg_path)
    names = {api.register(name): name for name in specs}
    adapters = {aid: build_adapter(specs[name]) for aid, name in names.items()}
    ledger = Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db"))))
    ledger.remember_agents(names)
    d = Daemon(Sqs(cfg["queue_url"], cfg.get("region", "us-east-1"), creds), api,
               ledger, adapters, cfg["tenant"], reply_cmd=cfg.get("reply_command"), names=names,
               peer_enabled=cfg.get("peer") is True, peers=cfg.get("peers"))
    d.pins_required = cfg.get("agent_pins", "on") != "off"
    if not d.pins_required:
        log("agent-pins-off", warning="any local process can act as any agent on this socket")
    d.specs = dict(specs)
    d.dropins = set(dropins)
    d.reload_source = lambda: load_agents(cfg_path)
    sock = os.path.expanduser(cfg.get("socket", "~/.grok-bridge/run/bridge.sock"))
    serve_socket(d, sock)
    spool = os.path.expanduser(cfg["spool"]) if cfg.get("spool") else None   # opt-in sandbox fallback
    if spool:
        try:
            serve_spool(d, spool)
        except Exception as e:  # noqa: BLE001
            log("spool-disabled", error=str(e))
            spool = None
    ws_url = cfg.get("ws_url")
    if ws_url and os.environ.get("OSS_WS") != "0":
        d.wake_event = threading.Event()
        d.wake = WakeSocket(ws_url, key, lambda: list(d.names), d.wake_event)
        d.wake.start()
    log("start", agents=sorted(adapters), socket=sock, spool=spool, wake=bool(getattr(d, "wake", None)))
    d.run()


if __name__ == "__main__":
    main()
