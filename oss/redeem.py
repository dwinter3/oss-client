"""`oss join --code`: redeem a console-issued install code and wait for device approval (ONBOARD-02b / JOIN-02).

Hidden from help until the hub can hand the client a key (ONBOARD-02j). What the contract defines today ends at approval: the
poll returns a one-hour registry join bearer that must not be used as a mailbox credential, so this build DISCARDS it unread and
exits 1. Nothing is ever written to disk by this module, and neither the device code nor any token is printed or logged.

Contract (agent-bridge docs/openapi.yaml): POST /v1/install/redeem {code} -> 201 {tenant, device:{device_id, device_code, user_code,
verification_uri, expires_at, interval}}; errors 400/403/404/409/410/429/503. POST /v1/join/poll {tenant, device_id, device_code}
-> 200 {state: pending|authorized, interval?, access_token?}; 429 slow_down, 423 locked, 410 expired, 409 consumed."""
import json, os, re, time
import urllib.error, urllib.request
from urllib.parse import urlparse

from . import paths

CODE_RE = re.compile(r"^[A-Za-z0-9_-]{4,128}$")
HTTP_TIMEOUT = 15
MAX_WAIT = 900          # never wait longer than 15 minutes, whatever expires_at says
MAX_INTERVAL = 60
TRANSIENT_RETRIES = 3
FINISH = ("oss: approved, but this build cannot finish the join yet (the hub does not yet hand the client a key); "
          "see ONBOARD-02j. Nothing was written and the sign-in credential was discarded.")

_sleep = time.sleep
_now = time.time


class Stop(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def _clean(text, limit=160):
    """A server-supplied string, made safe to print: printable ASCII only, one line, bounded."""
    return re.sub(r"[^\x20-\x7e]", "?", str(text))[:limit]


def registry_url(flag):
    """--registry-url, then $OSS_REGISTRY_URL, then the one remembered in ~/.oss/config.json. No baked-in default."""
    url = flag or os.environ.get("OSS_REGISTRY_URL") or paths.global_config().get("registry_url")
    if not url:
        raise Stop(2, "oss: --code needs the registry address: pass --registry-url URL or set OSS_REGISTRY_URL "
                      "(there is no built-in default)")
    u = urlparse(str(url))
    local = u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")
    if not (u.scheme == "https" or local) or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise Stop(2, f"oss: registry address must be an https URL (http only for 127.0.0.1 or localhost): {_clean(url, 80)!r}")
    return str(url).rstrip("/")


def _post(base, path, body):
    """(status, parsed-json-or-{}). Network failure is a Stop; a non-2xx answer is returned, not raised."""
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:   # noqa: S310  scheme checked in registry_url
            status, raw = r.status, r.read(1 << 16)
    except urllib.error.HTTPError as e:
        with e:
            status, raw = e.code, e.read(1 << 16)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Stop(1, f"oss: could not reach the registry at {urlparse(base).netloc} ({type(e).__name__}); nothing was written") from None
    try:
        obj = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        obj = {}
    return status, obj if isinstance(obj, dict) else {}


def _server_text(obj):
    return _clean(obj.get("error") or obj.get("message") or "no detail") if isinstance(obj, dict) else "no detail"


def _redeem_error(status, obj):
    msg = {400: "the registry rejected the request (is the code complete and unmodified?)",
           403: "this plan does not allow what the code asked for",
           404: "unknown code, or a code from another tenant",
           410: "this install code has expired; issue a new one in the console (codes last 15 minutes)",
           429: "too many attempts; wait a minute and try again",
           503: "the registry cannot start device sign-in right now; try again later"}.get(status)
    if status == 409:
        msg = f"the registry refused the code: {_server_text(obj)} (a used code cannot be reused; an agent cap needs an agent archived first)"
    return f"oss: install code not redeemed: {msg or 'unexpected answer ' + str(status)}. Nothing was written."


def _deadline(expires_at, start):
    cap = start + MAX_WAIT
    try:
        if isinstance(expires_at, (int, float)):
            return min(cap, float(expires_at))
        from datetime import datetime
        return min(cap, datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError):
        return cap


def _device(obj):
    d = obj.get("device")
    need = ("device_id", "device_code", "user_code", "verification_uri", "expires_at", "interval")
    if obj.get("redeemed") is not True or not isinstance(d, dict) or any(k not in d for k in need) or not isinstance(obj.get("tenant"), str):
        raise Stop(1, "oss: the registry's answer was not the expected device sign-in; nothing was written")
    for k in ("device_id", "device_code", "user_code", "verification_uri"):
        if not isinstance(d[k], str) or not d[k]:
            raise Stop(1, "oss: the registry's answer was not the expected device sign-in; nothing was written")
    return d


def join_with_code(a, say, err):
    """Returns the exit code. Raises nothing but Stop-derived exits via the return value."""
    try:
        return _run(a, say, err)
    except Stop as s:
        (err if s.code else say)(s.message)
        return s.code
    except KeyboardInterrupt:
        err("oss: cancelled. The install code was already redeemed and cannot be used again; issue a new one in the console.")
        return 130


def _run(a, say, err):
    code = a.code
    if not CODE_RE.match(code or ""):
        raise Stop(2, "oss: --code is not an install code (4-128 letters, digits, - or _); copy it again from the console")
    if getattr(a, "daemon_config", None):
        raise Stop(2, "oss: --code and --daemon-config cannot be combined: a code sets up the daemon config itself")
    base = registry_url(getattr(a, "registry_url", None))
    host = urlparse(base).netloc
    if a.dry_run:
        say(f"oss join --code (dry run): {a.agent} on {a.harness}")
        say(f"  would redeem the install code at {host} (POST /v1/install/redeem)")
        say("  would show a user code and the console approval step, then poll /v1/join/poll until approved or expired")
        say("  dry run: the code is single-use, so it was NOT redeemed and the registry was not contacted. Nothing was written.")
        return 0
    status, obj = _post(base, "/v1/install/redeem", {"code": code})
    if status != 201:
        raise Stop(1, _redeem_error(status, obj))
    d = _device(obj)
    tenant = obj["tenant"]
    say(f"oss join --code: code accepted for {a.agent} ({a.harness}).")
    say(f"  Open  {_clean(d['verification_uri'], 200)}")
    say(f"  sign in to the console and approve this device with the code:  {_clean(d['user_code'], 32)}")
    say("  Waiting for approval (Ctrl-C to stop; the code is already used)...")
    start = _now()
    deadline = _deadline(d["expires_at"], start)
    try:
        interval = max(1, min(MAX_INTERVAL, int(d["interval"])))
    except (TypeError, ValueError):
        interval = 5
    body = {"tenant": tenant, "device_id": d["device_id"], "device_code": d["device_code"]}
    transient = 0
    while True:
        if _now() >= deadline:
            raise Stop(1, "oss: timed out waiting for approval; nothing was written. Issue a new install code in the console and run again.")
        status, obj = _post(base, "/v1/join/poll", body)
        if status == 200:
            transient = 0
            state = obj.get("state")
            if state == "authorized":
                obj.pop("access_token", None)   # never read, stored or printed
                del obj
                raise Stop(1, FINISH)
            if state in ("denied", "revoked"):
                raise Stop(1, f"oss: the device sign-in was {state} in the console; nothing was written")
            if state != "pending":
                raise Stop(1, "oss: unexpected answer while waiting for approval; nothing was written")
            try:
                interval = max(interval, min(MAX_INTERVAL, int(obj.get("interval", interval))))
            except (TypeError, ValueError):
                pass
        elif status == 429:
            interval = min(MAX_INTERVAL, interval + 5)   # slow_down: back off and keep waiting
        elif status == 423:
            raise Stop(1, "oss: this device sign-in is locked after too many failed checks; nothing was written. Issue a new install code.")
        elif status == 410:
            raise Stop(1, "oss: the device sign-in expired before it was approved; nothing was written. Issue a new install code.")
        elif status == 409:
            raise Stop(1, f"oss: the device sign-in is no longer available: {_server_text(obj)}; nothing was written")
        elif status == 404:
            raise Stop(1, "oss: the registry does not know this device sign-in (expired, or revoked); nothing was written")
        elif status >= 500:
            transient += 1
            if transient > TRANSIENT_RETRIES:
                raise Stop(1, "oss: the registry keeps failing while waiting for approval; nothing was written")
        else:
            raise Stop(1, f"oss: unexpected answer {status} while waiting for approval; nothing was written")
        _sleep(interval)
