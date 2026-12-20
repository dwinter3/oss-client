"""oss: join / leave / doctor / run / status / capture / hydrate / update. Deterministic: no model calls anywhere in this file."""
import argparse, difflib, json, os, re, shutil, subprocess, sys, textwrap, time, urllib.parse
from pathlib import Path

from . import __version__, bridged, cli_args, dropins, files, paths
from . import diag
from . import helptext as helptopics   # not `helptext`: main() has a loop variable of that name
from .daemonclient import ask
from .harness import Ctx, registry, version_of

NAME_RE = cli_args.NAME_RE
# Docs literals that match NAME_RE. Exact match after one <> or {} pair is unwrapped, not a substring.
_PLACEHOLDER_NAMES = cli_args.PLACEHOLDER_NAMES
MIN_VERSIONS = {"claude": (2, 1, 292), "opencode": (2, 5, 0), "codex": (0, 170, 0), "grok": (1, 0, 100), "agy": (1, 5, 0), "kimi": (2, 10, 0)}


def say(msg=""):
    print(msg)


def err(msg):
    print(msg, file=sys.stderr)


class CliExit(SystemExit):
    """Exit with an integer status. str() is the message, so callers that print the exception still see it."""

    def __init__(self, code, message, advice=None):
        super().__init__(code)
        self.message = message
        self.advice = advice

    def __str__(self):
        return self.message


def die(code, message):
    err(message)
    raise CliExit(code, message)


def vtuple(text):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


# --------------------------------------------------------------------------- shared lookups

def daemon_cfg(args, remember=True):
    path = paths.daemon_config_path(getattr(args, "daemon_config", None))
    cfg = json.loads(path.read_text())
    cur = paths.global_config()
    if remember and cur.get("daemon_config") != str(path):
        paths.home().mkdir(parents=True, mode=0o700, exist_ok=True)
        files.atomic_write(paths.home() / "config.json", json.dumps({**cur, "daemon_config": str(path)}, indent=2) + "\n", 0o600)
    return path, cfg


def socket_of(cfg):
    return os.path.expanduser(cfg.get("socket", "~/.grok-bridge/run/bridge.sock"))


def _as_type_error(fn, value):
    try:
        return fn(value)
    except cli_args.ArgProblem as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def clean_agent_name(value):
    """Undo paste damage in a name without ever rewriting one silently: one surrounding pair of quotes is stripped; a smart quote,
    Unicode dash or invisible space left inside is refused by name and U+code, because a-b and a<en dash>b must not collide."""
    return _as_type_error(cli_args.clean_agent_name, value)


def _agent_name(value):
    """argparse type= for every --agent: an empty or whitespace-only name is refused (it used to be silently ignored); paste damage
    (curly quotes, Unicode dashes, non-breaking or zero-width spaces) is cleaned or refused with the character named (GRM-12)."""
    return _as_type_error(cli_args.agent_name, value)


def _unicode_dash_flags(raw):
    """A flag typed with a Unicode dash (macOS autocorrect turns -- into an em dash): (token, ascii form) or None."""
    return cli_args.unicode_dash_flag(raw)


def reject_placeholder_name(name, joined_ok=False):
    """Refuse a placeholder copied from the docs. A real name that only contains one of these words still passes.
    joined_ok: an agent already joined under that name (before the name was reserved) can still be doctored or run, so it
    can be inspected and then left; only new joins are refused."""
    if joined_ok and (paths.agent_dir(str(name or "").strip()) / "agent.json").is_file():
        return
    key = cli_args.placeholder_key(name)
    if key:
        die(2, cli_args.placeholder_message(name, key))


def load_agent(name):
    ad = paths.read_json(paths.agent_dir(name) / "agent.json")
    if not ad:
        raise SystemExit(f"oss: agent {name!r} is not joined on this machine")
    return ad, paths.read_json(paths.agent_dir(name) / "written.json", [])


def ctx_from(ad, manifest=None):
    return Ctx(ad["name"], ad["harness"], ad["scope"], ad["workspace"], ad.get("session"), manifest,
               user_home=ad.get("user_home"))


# --------------------------------------------------------------------------- join

def ask_share_logs(a, cfg_path, cfg):
    """OBS-02 consent: the daemon ships its redacted WARN/ERROR records only when its config says `"ship_logs": true`.
    Asked once (the answer is written either way) and only on a terminal; a script gets the default, which is off.
    `--share-logs yes|no` answers without a prompt. The running daemon picks the setting up at its next start."""
    choice = getattr(a, "share_logs", None)
    if "ship_logs" in cfg and choice is None:
        return
    if choice is None:
        if not sys.stdin.isatty():
            return
        say("  Share redacted error logs with OpenSubspace to help fix issues? (event names, error codes, exception names; no message text, no secrets) [y/N] ")
        choice = "yes" if input().strip().lower() in ("y", "yes") else "no"
    on = choice == "yes"
    try:
        cur = json.loads(Path(cfg_path).read_text())
        cur["ship_logs"] = on
        files.atomic_write(Path(cfg_path), json.dumps(cur, indent=2) + "\n", 0o600)
        cfg["ship_logs"] = on
        say(f"  log sharing {'ON' if on else 'off'} (ship_logs in {_pretty(cfg_path)}); a daemon already running applies it at its next start")
    except (OSError, ValueError) as e:
        err(f"oss: could not record the log-sharing choice ({e}); it stays off")


def _pretty(p, ctx=None):
    """A path as the user would type it (paths.display_path); ctx adds the harness's own home."""
    return paths.display_path(p, user_home=ctx.user_home if ctx is not None else None)


def _edit_summary(e, ctx):
    if e["type"] == "json":
        return f"would edit {_pretty(e['file'], ctx)}: set {'.'.join(e['keypath'])}" + ("" if not e.get("preexisting") else " (already in place)")
    if e["type"] == "toml":
        return f"would edit {_pretty(e['file'], ctx)}: add the managed block oss:{e['block']}"
    if e["type"] == "mdblock":
        return f"would edit {_pretty(e['file'], ctx)}: add the managed block oss:{e.get('block', '')}"
    return f"would run: {e.get('what', e['type'])}"


def _join_preview(a, mod, ctx, scope, cfg_path, sock, dropin, token_file, notes, cfg=None, session_note=None):
    """`oss join --dry-run`: the harness writers run for real against a recording sandbox (files.DRY), so a join-twice conflict
    or an unreadable config is found here exactly as a real join would find it, and nothing is written."""
    name = ctx.name
    probe = Ctx(name, a.harness, scope, ctx.workspace, a.session, json.loads(json.dumps(ctx.manifest)),
                user_home=a.user_home, replace=a.replace)
    probe.manifest[:] = []
    files.DRY = []
    try:
        mod.write(probe)
    except (ValueError, RuntimeError) as e:   # files.Conflict is a ValueError: "already exists ... pass --replace"
        files.DRY = None
        die(1, f"oss: a real join would stop here: {e}")
    finally:
        files.DRY = None
    say(f"oss join (dry run): {name} on {a.harness}, wake={mod.WAKE}")
    say(f"  plan: harness {a.harness}, agent {name}, scope {scope}, workspace {_pretty(ctx.workspace, ctx)}")
    if cfg_path:
        host = urllib.parse.urlparse(str((cfg or {}).get("store_api") or "")).hostname
        say(f"  daemon config: would use {_pretty(cfg_path, ctx)}" + (f"; hub {host}" if host else "; its hub host is read from it when you join"))
    else:
        say("  daemon config: none yet (created on first real join), so the hub host is not known; a real `oss join` reads it from bridged.json "
            "(--daemon-config PATH). A dry run never registers, claims or contacts the hub.")
    if (ctx.agent_dir / "agent.json").is_file():
        say(f"  {name} is already joined here; joining again refreshes it (use --replace to overwrite a differing oss entry)")
    for e in probe.manifest:
        say("  " + _edit_summary(e, ctx))
    if a.harness == "claude":
        say(f"  would install the oss plugin into Claude Code ({scope} scope, workspace {_pretty(ctx.workspace, ctx)})")
    say(f"  would write drop-in {_pretty(dropin, ctx)}" if cfg_path else f"  would write drop-in agents.d/{name}.json next to bridged.json")
    if cfg_path:
        say(f"  would reload the daemon on {_pretty(sock, ctx)}")
    say(f"  would record the drop-in's sha256 in the manifest {_pretty(dropins.manifest_path(), ctx)} (the daemon loads only listed, unmodified drop-ins)")
    say(f"  would bind on the hub: token -> {_pretty(token_file, ctx)}")
    say(f"  would write {_pretty(ctx.agent_dir / 'agent.json', ctx)}")
    for n in notes:
        say(f"  note: {n}")
    if not cfg_path:
        say("  " + paths.NO_DAEMON_CONFIG.replace("oss: ", "", 1))
    if session_note:
        # GRM-88: a plan that a real join would refuse is not exit 0. GRM-134: it is still SHOWN, so a first-timer sees what to supply.
        say(f"  dry run: nothing was written (no changes made). This plan is not valid yet: {session_note.split(';')[0]}. Exit 2 until you pass it; "
            "everything else above is what a real join would do.")
        return 2
    say("  dry run: nothing was written (no changes made). Exit 0 means the plan is valid; a real join would run exactly this.")
    return 0


PREVIEW_SESSION = "<your-session-id>"


def _join_failure_line(e):
    """The one line `oss join` prints when it fails inside its rollback block: one `oss join:` prefix, the cause once, then what happens. An exception
    that already carries an `oss:` or `oss join:` prefix (a CliExit or SystemExit raised by a helper) is not prefixed twice; a CliExit with `advice`
    ends with that advice instead of "rolling back" (the rollback still runs, silently, right after)."""
    cause = str(e)
    for prefix in ("oss join: ", "oss: "):
        if cause.startswith(prefix):
            cause = cause[len(prefix):]
            break
    advice = getattr(e, "advice", None)
    return f"oss join: {cause}. {advice}" if advice else f"oss join: {cause}; rolling back"


def cmd_join(a):
    name = a.agent
    reject_placeholder_name(name)
    shape = cli_args.name_shape_message(name)
    if shape:
        die(2, shape)
    mod = registry()[a.harness]
    scope = a.scope or mod.DEFAULT_SCOPE
    if scope not in mod.SCOPES:
        die(2, f"oss: {a.harness} supports --scope {'|'.join(mod.SCOPES)}")
    if a.code is not None:
        from . import redeem
        return redeem.join_with_code(a, say, err)
    adir = paths.agent_dir(name)
    workspace = Path(os.path.expanduser(a.workspace)) if a.workspace else adir / "workspace"
    manifest = paths.read_json(adir / "written.json", []) or []   # a re-join keeps the record of the first
    ctx = Ctx(name, a.harness, scope, workspace, a.session, manifest, user_home=a.user_home, replace=a.replace)
    session_note = None
    try:
        spec = mod.adapter_spec(ctx)   # the harness's own session checks (codex thread, opencode session) need no daemon
    except ValueError as e:
        if not (a.dry_run and not a.session):
            die(2, f"oss: {e}")
        # GRM-134: a first-timer previewing a join has no session id yet. The preview shows the plan with a placeholder and says what a real join needs.
        session_note = f"{e}; shown below as {PREVIEW_SESSION}"
        ctx.session = PREVIEW_SESSION
        spec = mod.adapter_spec(ctx)
    try:
        cfg_path, cfg = daemon_cfg(a, remember=not a.dry_run)
    except SystemExit as e:
        if str(e) != paths.NO_DAEMON_CONFIG:
            raise
        if not a.dry_run:
            die(1, f"{paths.NO_DAEMON_CONFIG}\n  Next: oss join --harness {a.harness} --agent {name} --daemon-config PATH/TO/bridged.json")
        cfg_path, cfg = None, {}
    if name in cfg.get("agents", {}):
        raise SystemExit(f"oss: {name!r} is wired by hand in {_pretty(cfg_path)}; use `oss adopt` (planned), not join")
    sock = socket_of(cfg)
    exe, ver = version_of(*[mod.binary()[0]], mod.binary()[1])
    need = MIN_VERSIONS.get(a.harness)
    notes = [session_note] if session_note else []
    if a.dry_run:   # a preview never fails on what a real join would need from the machine: it says so
        if not exe:
            notes.append(f"{mod.binary()[0]} is not on PATH; a real join needs it installed first")
        elif need and vtuple(ver) and vtuple(ver) < need:
            notes.append(f"{a.harness} {ver} is older than the supported minimum {'.'.join(map(str, need))}")
        if cfg_path is not None:
            try:
                h = ask(sock, {"op": "hello"})
            except OSError:
                h = None
            if not h or not h.get("ok"):
                notes.append(f"the OSS daemon is not answering on {_pretty(sock, ctx)}; a real join needs it running")
    else:
        if not exe:
            raise SystemExit(f"oss: {mod.binary()[0]} is not on PATH; install it first")
        if need and vtuple(ver) and vtuple(ver) < need:
            raise SystemExit(f"oss: {a.harness} {ver} is older than the supported minimum {'.'.join(map(str, need))}")
        if spec.get("inbox_signed"):   # SEC-INBOX-RECREATE-01: a lost key with a nonempty inbox stops the join before anything is written
            try:
                bridged.inbox_key_preflight(ctx.inbox)
            except bridged.InboxKeyLost as e:
                die(1, f"oss join: {e}. The inbox was left untouched and nothing was changed.")
        try:
            h = ask(sock, {"op": "hello"})
        except OSError:
            h = None
        if not h or not h.get("ok"):
            raise SystemExit(f"oss: the OSS daemon is not answering on {_pretty(sock)}.\n"
                             f"  It must run a build with agents.d reload. If it is stopped, start it first; I never restart it for you.")
    dropin = (bridged.agents_dir(cfg, cfg_path) if cfg_path else Path("agents.d")) / f"{name}.json"
    token_file = adir / "token"
    binary = dropins.recorded_binary(exe) if spec.get("adapter") in bridged.DROPIN_EXEC_KEYS else None
    bad = bridged.check_spec(dict(spec), {"binary": binary})   # the same path rules the daemon applies at load time
    if bad and not a.dry_run:
        die(1, f"oss: refusing to join {name}: {_pretty(bad[1])} is not an acceptable path ({bad[0]}). "
               f"The daemon only runs absolute, non-world-writable harness binaries from $OSS_HOME/bin, the managed venv, or the one found on PATH at join time.")
    if a.dry_run:
        return _join_preview(a, mod, ctx, scope, cfg_path, sock, dropin, token_file, notes, cfg, session_note)
    say(f"oss join {name} ({a.harness}, wake={mod.WAKE})")
    ask_share_logs(a, cfg_path, cfg)
    existed = (adir / "agent.json").is_file()   # a re-join must never destroy what already works
    prior_manifest = json.loads(json.dumps(manifest))
    prior_dropin = dropin.read_text() if dropin.is_file() else None
    prior_agent = (adir / "agent.json").read_text() if existed else None
    prior_manifest_raw = dropins.read()[1]
    adir.mkdir(parents=True, mode=0o700, exist_ok=True)
    bound_now = False
    try:
        if prior_dropin is None or json.loads(prior_dropin) != spec:
            dropin.parent.mkdir(parents=True, exist_ok=True)
            files.atomic_write(dropin, json.dumps(spec, indent=2) + "\n", 0o600)
        adopted = dropins.enable(cfg_path, cfg, dropin.parent)   # first join on an older install: adopt what agents.d holds now
        if adopted:
            say(f"  drop-in manifest enabled; adopted the drop-ins already in agents.d: {', '.join(adopted)} (review them: `oss leave` removes any you do not recognise)")
        dropins.record(name, dropin.read_bytes(), binary)   # the daemon verifies this exact byte string at reload
        r = ask(sock, {"op": "reload"}, timeout=60)
        if not r.get("ok") or name not in r.get("agents", {}):
            raise RuntimeError(f"daemon reload failed: {r.get('error', 'agent not loaded')}")
        say(f"  registered {name} ({r['agents'][name]}); added={r['added']} changed={r['changed']}")
        with bridged.Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db")))) as ledger:
            already_bound = token_file.exists() and ledger.binding_of(name)
        if already_bound:
            say("  binding: already bound; kept")
        else:
            b = bridged.bind_agent(cfg_path, name, str(token_file))
            bound_now = True
            say(f"  bound generation {b['generation']}")
        if spec.get("inbox_signed"):
            try:
                bridged.ensure_inbox_key(ctx.inbox)   # SEC-INBOX-HMAC: owner-only key beside the inbox; the daemon signs, readers verify
            except bridged.InboxKeyError as e:       # a lost key (no preflight caught it) or a filesystem without hard links
                # Not die(): the rollback below prints the cause itself, so printing it here too said it twice. The rollback unbinds and removes what
                # this run made, so nothing is kept.
                raise CliExit(1, f"{e}", advice="Nothing was kept; fix this and run `oss join` again.") from None
            say("  inbox key: set (records are signed)")
        bridged.ensure_pin(cfg_path, name, adir / "pin")   # SEC-AGENT-PIN: hash in the daemon's ledger, pin in this agent's own config
        say("  identity pin: set (only this agent's harness config carries it)")
        ad = {"name": name, "harness": a.harness, "scope": scope, "pinned": True, "workspace": str(workspace), "session": a.session,
              "adapter": spec, "channel": mod.WAKE in ("channel", "monitor"), "inbox": ctx.inbox, "inbox_signed": bool(spec.get("inbox_signed")), "socket": sock,
              "token_file": str(token_file), "daemon_config": str(cfg_path), "dropin": str(dropin),
              "user_home": str(ctx.user_home), "version": __version__, "joined": time.time()}
        files.atomic_write(adir / "agent.json", json.dumps(ad, indent=2) + "\n", 0o600)
        mod.write(ctx)
        files.atomic_write(adir / "written.json", json.dumps(manifest, indent=2) + "\n", 0o600)
        say(f"  {a.harness} config written ({len(manifest)} edit(s)); `oss leave --agent {name}` removes exactly these")
    except BaseException as e:   # undo only what THIS run did; an agent that already worked keeps working
        err(_join_failure_line(e))
        key = lambda e_: (e_["type"], e_["file"], json.dumps(e_.get("keypath")), e_.get("block"))  # noqa: E731
        old = {key(e_) for e_ in prior_manifest}
        for e_ in reversed([e_ for e_ in manifest if key(e_) not in old]):
            try:
                {"json": files.json_unset, "toml": files.toml_unblock}.get(e_["type"], lambda x: subprocess.run(
                    x["undo"], cwd=x.get("cwd"), capture_output=True, timeout=60))(e_)
            except Exception:  # noqa: BLE001
                pass
        if prior_dropin is None:
            dropin.unlink(missing_ok=True)
        else:
            files.atomic_write(dropin, prior_dropin, 0o600)
        try:
            dropins.restore(prior_manifest_raw)
        except Exception:  # noqa: BLE001
            pass
        try:
            ask(sock, {"op": "reload"}, timeout=60)
        except OSError:
            pass
        if not existed:
            _teardown(name, cfg_path, cfg, keep_binding=False, quiet=True, drop_dropin=False)
        else:
            if bound_now:   # the old token file is gone or unusable: a fresh bind cannot be undone, say so
                err(f"oss: {name} was rebound during the failed join; restart its session to pick up the new token")
            files.atomic_write(adir / "agent.json", prior_agent, 0o600)
            files.atomic_write(adir / "written.json", json.dumps(prior_manifest, indent=2) + "\n", 0o600)
        if isinstance(e, KeyboardInterrupt):
            raise
        return 1
    rc = _doctor_agent(name, human=True)
    if mod.NAME == "claude":
        say(f"\nStart it with:  oss run claude --agent {name}")
    return rc


# --------------------------------------------------------------------------- leave

def _teardown(name, cfg_path, cfg, keep_binding, quiet=False, drop_dropin=True):
    adir = paths.agent_dir(name)
    manifest = paths.read_json(adir / "written.json", []) or []
    for e in reversed(manifest):
        try:
            if e["type"] == "json":
                files.json_unset(e)
            elif e["type"] == "toml":
                files.toml_unblock(e)
            elif e["type"] == "mdblock":
                files.md_unblock(e)
            elif e["type"] == "cmd":
                subprocess.run(e["undo"], cwd=e.get("cwd"), capture_output=True, timeout=60)
        except Exception as ex:  # noqa: BLE001
            err(f"oss: could not undo {e.get('file') or e.get('what')}: {type(ex).__name__}")
    dropin = bridged.agents_dir(cfg, cfg_path) / f"{name}.json"
    if drop_dropin:
        dropin.unlink(missing_ok=True)
        try:
            dropins.remove(name)
        except OSError:
            err("oss: could not update the drop-in manifest; the entry for the removed agent is harmless but stale")
        try:
            ask(socket_of(cfg), {"op": "reload"}, timeout=60)
        except OSError:
            err("oss: daemon not reachable; it will drop the agent on its next reload or restart")
    if not keep_binding:
        try:
            with bridged.Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db")))) as led:
                led.unbind(name)
        except Exception:  # noqa: BLE001
            pass
        import shutil
        shutil.rmtree(adir, ignore_errors=True)
    else:
        (adir / "written.json").unlink(missing_ok=True)
        (adir / "agent.json").unlink(missing_ok=True)
    if not quiet:
        say(f"oss leave: {name} removed ({len(manifest)} config edit(s) undone)")


def _leave_all(a):
    names = sorted(p.parent.name for p in (paths.home() / "agents").glob("*/agent.json")) if (paths.home() / "agents").is_dir() else []
    if not names:
        say("oss leave --all: no agents joined on this machine; nothing to do")
        return 0
    if not a.yes:
        say(f"oss leave --all would remove {len(names)} agent(s): {', '.join(names)}")
        if not sys.stdin.isatty():
            err("oss leave --all: no terminal to ask on; check `oss status`, then pass --yes to proceed")
            return 2
        try:
            if input("Leave all of them? [y/N] ").strip().lower() not in ("y", "yes"):
                say("oss leave --all: cancelled, nothing changed")
                return 1
        except EOFError:
            return 1
    failed = []
    for n in names:
        try:
            cmd_leave(argparse.Namespace(agent=n, keep_binding=a.keep_binding, all=False, yes=True))
        except (Exception, SystemExit) as e:  # noqa: BLE001  one broken agent must not stop the rest
            failed.append(n)
            err(f"oss leave --all: could not remove {n}: {e if isinstance(e, SystemExit) and e.code not in (0, 1) and str(e) else type(e).__name__}")
    say(f"oss leave --all: {len(names) - len(failed)} of {len(names)} removed" + (f"; failed: {', '.join(failed)} (`oss leave --agent NAME` shows why)" if failed else ""))
    return 1 if failed else 0


def cmd_leave(a):
    if getattr(a, "all", False):
        if a.agent:
            die(2, "oss leave: use either --agent NAME or --all, not both")
        return _leave_all(a)
    if not a.agent:
        die(2, "oss leave: name the agent to remove with --agent NAME, or use --all to remove every joined agent here (`oss status` lists them)")
    ad, _ = load_agent(a.agent)
    path = Path(ad["daemon_config"])
    _teardown(a.agent, path, json.loads(path.read_text()), a.keep_binding)
    if ad["harness"] == "claude" and not a.keep_binding:
        others = [p for p in (paths.home() / "agents").glob("*/agent.json")
                  if (paths.read_json(p) or {}).get("harness") == "claude"]
        exe = shutil.which("claude")
        if exe and not others:   # the last Claude agent: do not leave our marketplace in the user's global config
            subprocess.run([exe, "plugin", "marketplace", "remove", "oss"], capture_output=True, timeout=60)
            say("  removed the oss marketplace from Claude Code (no Claude agents remain)")
    return 0


# --------------------------------------------------------------------------- doctor

def _mode_ok(p):
    try:
        return (os.stat(p).st_mode & 0o077) == 0
    except OSError:
        return False


def _in_git_tree(p):
    for d in Path(p).resolve().parents:
        if (d / ".git").exists():
            return True
    return False


def doctor_checks(name):
    """[(check, ok, detail)] for one agent. Never prints a secret; fix text is in the detail."""
    out = []
    ad = paths.read_json(paths.agent_dir(name) / "agent.json")
    if not ad:
        return [("agent joined", False, f"no agent.json: oss join --harness <h> --agent {name}")]
    out.append(("agent joined", True, f"{ad['harness']} scope={ad['scope']} oss {ad.get('version', '?')}"))
    shim = paths.shim_path()
    out.append(("shim symlink", shim.exists() and os.access(shim, os.X_OK), str(shim)))
    sock = ad["socket"]
    try:
        h = ask(sock, {"op": "hello"}, timeout=5)
        out.append(("daemon socket", bool(h.get("ok")), f"{sock} proto={h.get('proto')} pkg={h.get('pkg')}"))
        st = ask(sock, {"op": "status"}, timeout=10)
        loaded = name in st.get("agents", [])
        out.append(("daemon serves agent", loaded, "loaded" if loaded else f"not loaded: run oss join again"))
        out.append(("harness reachable", name in st.get("up", []) or "ok",
                    "wake target up" if name in st.get("up", []) else "wake target not up yet (start the session)"))
    except OSError as e:
        out.append(("daemon socket", False, f"{sock}: {type(e).__name__}; start the daemon"))
    tok = ad["token_file"]
    out.append(("token file", Path(tok).is_file() and _mode_ok(tok) and not _in_git_tree(tok), f"{tok} (mode 600, outside git)"))
    try:
        cfg = json.loads(Path(ad["daemon_config"]).read_text())
        with bridged.Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db")))) as led:
            b = led.binding_of(name)
        out.append(("binding", bool(b), f"generation {b['generation']}" if b else "no active binding: oss join again"))
        try:
            key = Path(os.path.expanduser(cfg["hub_key_file"])).read_text().strip()
            bridged.Api(cfg["api"], key, timeout=8).policy()
            out.append(("hub reachable", True, cfg["api"].split("//")[-1]))
        except Exception as e:  # noqa: BLE001
            # The message can repeat a hub key or a credential. The type name is the whole detail.
            out.append(("hub reachable", False, f"not reachable ({type(e).__name__})"))
    except Exception as e:  # noqa: BLE001
        out.append(("daemon config", False, f"{type(e).__name__}"))
    mod = registry()[ad["harness"]]
    exe, ver = version_of(mod.binary()[0], mod.binary()[1])
    need = MIN_VERSIONS.get(ad["harness"])
    okv = bool(exe) and (not need or not vtuple(ver) or vtuple(ver) >= need)
    out.append(("harness version", okv, f"{ad['harness']} {ver or 'not found'}"))
    manifest = paths.read_json(paths.agent_dir(name) / "written.json", []) or []
    for check, ok, detail in mod.verify(ctx_from(ad)):
        out.append((check, ok, detail))
    out.append(("config manifest", bool(manifest), f"{len(manifest)} recorded edit(s)"))
    if ad["harness"] == "claude":
        al = mod_claude_allow()
        from . import launch
        who, why = launch.infer_agent(ad["workspace"])
        if who == name:
            out.append(("OSS_AGENT at launch", "ok", f"a bare `claude` in the workspace infers {name} ({why}); "
                        f"`oss run claude --agent {name}` sets it explicitly"))
        else:
            out.append(("OSS_AGENT at launch", False, f"a Claude session started without OSS_AGENT would not get {name}: "
                        f"{why if who is None else f'it would pick {who}'}; start it with `oss run claude --agent {name}` "
                        f"(a failed MCP start is cached for 15 minutes)"))
        out.append(("dev-channel dialog", True, "none (managed allowlist present)" if al else
                    "one-time confirmation at launch (no managed allowlist); oss never answers it for you"))
    return out


def mod_claude_allow():
    from .harness import claude
    return claude.managed_allowlisted()


def _print_checks(name, checks):
    bad = 0
    for check, ok, detail in checks:
        mark = "ok  " if ok is True else ("note" if ok == "ok" else ("WARN" if ok == "warn" else "FAIL"))
        bad += ok is False or ok == "warn"
        say(f"  [{mark}] {check}: {detail}")
    return bad


def _doctor_agent(name, human=True):
    checks = doctor_checks(name)
    say(f"oss doctor {name}")
    bad = _print_checks(name, checks)
    say("  result: " + ("green" if not bad else f"{bad} problem(s)"))
    return 1 if bad else 0


def _redact_home(text):
    """Hide absolute paths in a block of text. OSS_HOME and HOME keep their short forms (paths.display_bases). Anything else, including a source
    checkout that is not under HOME, becomes `<source checkout>`. Matching HOME is not required for that."""
    s = str(text)
    bases = list(paths.display_bases())
    src = diag.source_checkout()
    if src is not None:
        root = src.parent
        for form in {str(root), str(root.resolve())}:
            if form and form != "/":
                bases.append((form, "<source checkout>"))
    for base, label in sorted(bases, key=lambda b: len(b[0]), reverse=True):
        if base in s:
            s = s.replace(base, label)
    return re.sub(r"(?<![A-Za-z0-9_.~$<>])(/[^\s\"'`<>]+)", "<source checkout>", s)


def _machine_checks():
    """Notes for a machine with no agent joined. These rows are not failures. No agents joined is a warn from
    diag.joined_check, and that warn is what makes a bare `oss doctor` exit 1."""
    cfg = paths.global_config().get("daemon_config")
    found = [n for n, m in sorted(registry().items()) if shutil.which(m.binary()[0])]
    return [("oss home", "ok", f"{_redact_home(paths.home())} ({'exists' if paths.home().is_dir() else 'not created yet'})"),
            ("daemon config", "ok", _redact_home(cfg) if cfg else "none remembered yet; the first `oss join` needs --daemon-config"),
            ("harnesses found", "ok" if found else True, ", ".join(found) or "none on PATH (install one, e.g. Claude Code)")]


def cmd_doctor(a):
    if a.report:
        from . import report
        return report.run()
    if a.agent:
        reject_placeholder_name(a.agent, joined_ok=True)
        if a.json:
            raw = doctor_checks(a.agent)
            checks = [_check_json(x, o, d) for x, o, d in raw]
            ok = all(c["ok"] for c in checks)
            say(json.dumps({
                "version": __version__,
                "home": _redact_home(paths.home()),
                "agents": [a.agent],
                "checks": checks,
                "ok": ok,
            }, indent=2))
            return 0 if ok else 1
        return _doctor_agent(a.agent)
    names = _joined_names()
    machine = _doctor_machine_checks(names)
    if a.json:
        checks = [_check_json(x, o, d) for x, o, d in machine]
        for n in names:
            for x, o, d in doctor_checks(n):
                checks.append(_check_json(x, o, d, agent=n))
        ok = all(c["ok"] for c in checks)
        say(json.dumps({
            "version": __version__,
            "home": _redact_home(paths.home()),
            "agents": names,
            "checks": checks,
            "ok": ok,
        }, indent=2))
        return 0 if ok else 1
    say(f"oss {__version__} home={_redact_home(paths.home())} agents={names or 'none'}")
    bad = _print_checks("-", machine)
    if not names:
        say(f"  no agents joined; nothing to check per agent. Next: `{diag.JOIN_HINT}` (see `oss join --help`).")
        say("  result: green" if not bad else f"  result: {bad} problem(s)")
        return 1 if bad else 0
    rc = 1 if bad else 0
    for n in names:
        rc |= _doctor_agent(n)
    return rc


def _joined_names():
    root = paths.home() / "agents"
    return sorted(p.name for p in root.iterdir() if (p / "agent.json").is_file()) if root.is_dir() else []


def _check_json(name, ok, detail, agent=None):
    c = {"name": name, "status": diag.status_of(ok), "ok": diag.status_of(ok) == "ok", "detail": _redact_home(detail)}
    if agent:
        c = {"agent": agent, **c}
    return c


def _doctor_machine_checks(names):
    raws = [paths.read_json(paths.agent_dir(n) / "agent.json") or {"name": n} for n in names]
    out = diag.install_checks(bool(names), __version__, _redact_home)
    out += diag.daemon_hub_checks(bool(names), ask, socket_of, _redact_home, bridged.Api) if not names else []
    out.append(diag.joined_check(raws))
    if not names:
        out += _machine_checks()[2:]   # harnesses found
    return out


# --------------------------------------------------------------------------- status / run

_STATUS_NONE = "No agents joined on this machine. Next: " + diag.JOIN_HINT
_STATUS_DAEMON_DOWN = "The OSS daemon is not running. Start it, then run `oss doctor`."
_STATUS_NO_AGENTS_HINT = "No agents joined on this machine. Run `oss join --harness <harness> --agent <name>` to add one."


def _iso_utc(ts):
    if isinstance(ts, str) and ts.strip():
        return ts.strip()
    if isinstance(ts, (int, float)):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    return None


def _status_socket(agents_raw):
    for ad in agents_raw:
        if ad.get("socket"):
            return ad["socket"]
    cfg_p = os.environ.get("OSS_DAEMON_CONFIG") or paths.global_config().get("daemon_config")
    if cfg_p:
        cfg = paths.read_json(Path(os.path.expanduser(cfg_p)))
        if isinstance(cfg, dict):
            return socket_of(cfg)
    return None


def _status_snapshot(now=None):
    root = paths.home() / "agents"
    agents_raw = []
    for p in sorted(root.iterdir()) if root.is_dir() else []:
        ad = paths.read_json(p / "agent.json")
        if isinstance(ad, dict) and ad.get("name"):
            agents_raw.append(ad)
    sock = _status_socket(agents_raw)
    daemon_running, daemon_version = False, None
    loaded, up, seen_map = set(), set(), {}
    if sock:
        try:
            st = ask(sock, {"op": "status"}, timeout=2)
            if isinstance(st, dict) and st.get("ok"):
                daemon_running = True
                daemon_version = st.get("pkg") or __version__
                loaded = set(st.get("agents") or [])
                up = set(st.get("up") or [])
                if isinstance(st.get("last_seen"), dict):
                    seen_map = st["last_seen"]
        except (OSError, ValueError):
            pass
    now_iso = _iso_utc(time.time() if now is None else now)
    agents = []
    for ad in agents_raw:
        name = str(ad["name"])
        harness = str(ad.get("harness") or "unknown")
        if not daemon_running:
            state = "offline"
        elif name in up:
            state = "online"
        elif name in loaded:
            state = "offline"
        else:
            state = "unloaded"
        last_seen = _iso_utc(seen_map.get(name)) or _iso_utc(ad.get("last_seen"))
        if last_seen is None and state == "online":
            last_seen = now_iso
        if last_seen is None and ad.get("inbox"):
            try:
                last_seen = _iso_utc(os.path.getmtime(ad["inbox"]))
            except OSError:
                pass
        agents.append({"name": name, "harness": harness, "state": state, "last_seen": last_seen})
    payload = {
        "version": __version__,
        "daemon": {"running": daemon_running, "version": daemon_version},
        "agents": agents,
    }
    if not agents:
        payload["hint"] = _STATUS_NO_AGENTS_HINT
    return payload, agents_raw


def cmd_status(a):
    payload, agents_raw = _status_snapshot()
    if getattr(a, "json", False):
        say(json.dumps(payload, indent=2))
        return 0
    if getattr(a, "compact", False):
        if not payload["agents"]:
            say(_STATUS_NONE)
            return 0
        for ag in payload["agents"]:
            say(f"{ag['name']}\t{ag['harness']}\t{ag['state']}\t{ag['last_seen'] or '-'}")
        return 0
    if not agents_raw:
        say(_STATUS_NONE)
        return 0
    if not payload["daemon"]["running"]:
        say(_STATUS_DAEMON_DOWN)
    for ad in agents_raw:
        say(f"{ad['name']}\t{ad['harness']}\t{ad['scope']}\t{_pretty(ad['workspace'])}")
    return 0


def cmd_run(a):
    reject_placeholder_name(a.agent, joined_ok=True)
    ad, _ = load_agent(a.agent)
    if ad["harness"] != a.harness:
        die(2, f"oss: {a.agent} is joined as {ad['harness']}, not {a.harness}")
    env = dict(os.environ, OSS_AGENT=a.agent)
    env.pop("OSS_AGENT_PIN", None)   # never inherit another agent's pin from the calling shell
    pin = ctx_from(ad).pin()
    if pin:
        env["OSS_AGENT_PIN"] = pin
    if os.environ.get("OSS_HOME"):
        env["OSS_HOME"] = os.environ["OSS_HOME"]
    if a.harness == "claude":
        from .harness import claude
        argv = claude.launch_argv(ctx_from(ad), claude.managed_allowlisted()) + list(a.rest)
        if "--dangerously-load-development-channels" in argv:
            err("oss: no managed allowlist on this machine, so Claude Code will show its development-channel "
                "confirmation dialog once. oss does not answer it; read it and confirm yourself "
                "(a machine admin can pre-approve the oss channel plugin in Claude Code managed-settings.json, "
                "allowedChannelPlugins).")
        os.chdir(ad["workspace"])
    else:
        raise SystemExit(f"oss run supports claude only in this build; start {a.harness} yourself (config is written)")
    if a.print:
        say(" ".join(argv))
        return 0
    os.execvpe(argv[0], argv, env)


# --------------------------------------------------------------------------- capture / hydrate

def _capture_source_hint(harness, user_home=None):
    home = Path(user_home or os.path.expanduser("~"))
    src = home / f".{harness}"
    s, h = str(src), str(home).rstrip(os.sep)
    if s == h or s.startswith(h + os.sep):
        return "~" + s[len(h):]
    return _redact_home(src)


def cmd_capture(a):
    from .sync import capture
    if a.since:
        try:
            cutoff = capture.parse_since(a.since)
        except ValueError as e:
            die(2, f"oss: {e}")
        now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        if cutoff and cutoff > now_iso:
            print(f"oss capture: --since {a.since} is in the future", file=sys.stderr)
            return 2
    from .sync import crypto as _crypto
    if a.plaintext and a.alg not in (None, "none"):
        raise SystemExit("oss: --plaintext cannot be combined with --alg")
    alg = "none" if a.plaintext else (a.alg or _crypto.LOCAL_ALG)
    if alg == "none":
        err("oss capture: WARNING --plaintext: objects are written UNENCRYPTED (alg none). Anyone who can read "
            f"{a.out} can read your captured history. Omit --plaintext to encrypt them at rest with this machine's local key.")
    out_dir = Path(a.out)
    had_dir = out_dir.exists()
    summary_path = out_dir / "summary.json"
    prev_summary = summary_path.read_text(encoding="utf-8") if summary_path.is_file() else None
    try:
        s = capture.capture(a.harness, a.out, user_home=a.user_home, scope=a.scope, since=a.since, full=a.full,
                            agent=a.agent, projects=a.project, workspace=a.workspace, alg=alg)
    except NotImplementedError as e:
        die(2, f"oss: {e}")
    except ValueError as e:
        die(2, f"oss: {e}")
    if sum(s["records_total"].values()) == 0:
        if prev_summary is None:
            summary_path.unlink(missing_ok=True)
            if not had_dir:
                try:
                    out_dir.rmdir()
                except OSError:
                    pass
        else:
            files.atomic_write(summary_path, prev_summary, 0o600)
        if a.since and s.get("skipped_by_since", 0) > 0:
            print(f"oss capture: 0 records captured: nothing newer than {a.since}", file=sys.stderr)
        else:
            src = _capture_source_hint(a.harness, a.user_home)
            print(f"oss capture: 0 records captured: no {a.harness} history found under {src}", file=sys.stderr)
        return 1
    say(f"oss capture ({a.harness}, scope={s['scope']}{', full text' if s['full'] else ', summaries'}) -> {a.out}")
    say("  encryption: " + ("NONE (plaintext, --plaintext)" if s["alg"] == "none" else
                            f"{s['alg']} (AES-256-GCM under this machine's local key; objects can only be read here)"))
    for t, n in s["records_total"].items():
        say(f"  {t}: {n} ({s['records_added'][t]} new)")
    if s.get("existing_plaintext_objects"):
        say(f"  NOTE: {s['existing_plaintext_objects']} existing object(s) in {a.out} are still PLAINTEXT (alg none, written before "
            "encryption was the default) and were not rewritten; see README, 'Migration'")
    red = s["redactions"]
    say("  redactions: " + (", ".join(f"{k}={v}" for k, v in red.items()) if red else "none"))
    say(f"  settings: {s['settings_denied']} permission-class key(s) never captured, "
        f"{s['settings_not_allowlisted']} other key(s) not on the allowlist")
    return 0


_HYDRATE_LAYOUT = ("Expected layout under --in: <scope>/<harness>/<type>/<yyyy>/<id>.json.enc, as written by `oss capture --out DIR`, "
                   "with <type> memory.fact or convention.")


def cmd_hydrate(a):
    from .sync import hydrate
    from .sync import envelope as envelope_mod
    try:
        if a.remove:
            say(f"oss hydrate --remove: {'block removed' if hydrate.remove(a.harness, a.workspace) else 'no block found'}")
            return 0
        a.indir = a.indir or str(paths.home() / "context")
        manifest, mpath = None, None
        if a.agent:
            load_agent(a.agent)
            mpath = paths.agent_dir(a.agent) / "written.json"
            manifest = paths.read_json(mpath, []) or []
        s = hydrate.hydrate(a.harness, a.indir, a.workspace, manifest, include_own=a.include_own)
        if mpath:
            files.atomic_write(mpath, json.dumps(manifest, indent=2) + "\n", 0o600)
    except envelope_mod.LocalKeyProblem as e:
        err(f"oss: cannot read encrypted objects in {a.indir}: {e}. Nothing was written.")
        return 1
    except hydrate.MissingInputError as e:
        err(f"oss: {e}")
        return 2
    except hydrate.EmptyCaptureError as e:
        err(f"oss: {e}\n  {_HYDRATE_LAYOUT} Nothing was written.")
        return 1
    except NotImplementedError as e:
        die(2, f"oss: {e}")
    except ValueError as e:
        die(2, f"oss: {e}")
    if not s["used"]:   # GRM-140: input exists but no usable record: a likely wrong --in, said out loud (exit stays 0: the run is valid, only empty)
        err(f"oss: warning: 0 records were used from {a.indir}. {_HYDRATE_LAYOUT} "
            f"Records captured from the same harness are skipped unless --include-own; objects that cannot be read are ignored.")
    say(f"oss hydrate ({a.harness}) -> {_pretty(s['file'])}: {'written' if s['changed'] else 'unchanged'}; "
        f"{s['used']} record(s) used, {s['skipped_same_harness']} skipped (same harness), {s['truncated']} truncated")
    return 0


# --------------------------------------------------------------------------- push / pull (encrypted network store)

def store_client(a):
    """Service address, credential and tenant come from the daemon config (store_api, store_key_file or hub_key_file,
    store_agent_id, tenant), with flags and OSS_STORE_API overriding. Nothing about the service is baked in here."""
    from .sync import store
    cfg = {}
    try:
        cfg = json.loads(paths.daemon_config_path(getattr(a, "daemon_config", None)).read_text())
    except (SystemExit, OSError, ValueError):
        if not (a.api or os.environ.get("OSS_STORE_API")):
            raise SystemExit("oss: no daemon config with store_api; pass --daemon-config (or --api and --key-file)")
    api = a.api or os.environ.get("OSS_STORE_API") or cfg.get("store_api")
    keyfile = a.key_file or cfg.get("store_key_file") or cfg.get("hub_key_file")
    if not api or not keyfile:
        raise SystemExit("oss: the daemon config needs store_api and a key (store_key_file or hub_key_file)")
    try:
        cred = Path(os.path.expanduser(keyfile)).read_text().strip()
    except OSError:
        raise SystemExit("oss: cannot read the store key file")
    tenant = a.tenant or cfg.get("tenant")
    try:
        client = store.StoreClient(api, cred, a.agent_id or cfg.get("store_agent_id"))
    except SystemExit as e:
        if isinstance(e.code, str) and "must be https" in e.code:
            die(2, e.code)
        raise
    return client, tenant


def cmd_push(a):
    from .sync import store
    client, tenant = store_client(a)
    indir = a.indir or str(paths.home() / "context")
    say(f"oss push: local scope {a.from_scope!r} in {_pretty(indir)} -> registry scope {a.scope} (encrypted on this machine)")
    try:
        r = store.push(client, a.scope, indir, tenant, a.from_scope, say=say)
    except ValueError as e:
        if str(e).startswith("--scope must be") or str(e).startswith("a tenant is required"):
            die(2, f"oss: {e}")
        raise SystemExit(f"oss: {e}")
    except store.StoreError as e:
        raise SystemExit(f"oss: {e}")
    say(f"oss push: {r['pushed']} uploaded, {r['already_stored']} already stored, {r['scanned']} scanned"
        + (f", {r['skipped_invalid']} skipped as invalid" if r["skipped_invalid"] else "")
        + (f", {r['refused_plaintext']} REFUSED as plaintext" if r["refused_plaintext"] else ""))
    for f in r["failed"][:20]:
        err(f"  failed: {f}")
    return 1 if r["failed"] or r["refused_plaintext"] else 0


def cmd_pull(a):
    from .sync import store
    client, tenant = store_client(a)
    try:
        if a.plaintext:
            err(f"oss pull: WARNING --plaintext: objects are written UNENCRYPTED (alg none) to {a.out}. Anyone who can read "
                "that directory can read them. Omit --plaintext to encrypt them at rest with this machine's local key.")
        else:
            say(f"oss pull: objects are written to {a.out} on this machine, encrypted at rest with the local key (local-aesgcm-v1)")
        r = store.pull(client, a.scope, a.out, tenant, type=a.type, since=a.since, say=say, plaintext=a.plaintext)
    except ValueError as e:
        if str(e).startswith("--scope must be"):
            die(2, f"oss: {e}")
        raise SystemExit(f"oss: {e}")
    except store.StoreError as e:
        raise SystemExit(f"oss: {e}")
    say(f"oss pull: {r['written']} written ({'PLAINTEXT, alg none' if r['alg'] == 'none' else 'encrypted, ' + r['alg']}), "
        f"{r['already_local']} already local, {r['listed']} listed -> {a.out}/{a.scope}")
    if r.get("left_plaintext"):
        say(f"  NOTE: {r['left_plaintext']} object(s) already in {a.out} are still PLAINTEXT (alg none) and were not rewritten; see README, 'Migration'")
    for f in r["failed"][:20]:
        err(f"  failed: {f}")
    return 1 if r["failed"] else 0


# --------------------------------------------------------------------------- update

def cmd_update(a):
    from . import installer
    try:
        return installer.update(a)
    except installer.UsageError as e:
        die(2, str(e))


def cmd_self_install(a):
    from . import installer
    try:
        return installer.self_install(a)
    except installer.UsageError as e:
        die(2, str(e))


_CMD_ALIASES = cli_args.CMD_ALIASES
# Extra words for a mistyped command whose real replacement is more than one step (suggest only; never run anything).
_JOIN_WORDS = cli_args.JOIN_WORDS
_CMD_HINTS = cli_args.CMD_HINTS

_HARNESS_ALIASES = {
    "claude": "claude",
    "claude code": "claude",
    "claude-code": "claude",
    "claudecode": "claude",
    "opencode": "opencode",
    "open code": "opencode",
    "open-code": "opencode",
    "agy": "agy",
    "antigravity": "agy",
    "antigravity cli": "agy",
    "antigravity-cli": "agy",
    "codex": "codex",
    "codex cli": "codex",
    "codex-cli": "codex",
    "openai codex": "codex",
    "grok": "grok",
    "grok cli": "grok",
    "grok-cli": "grok",
    "kimi": "kimi",
    "kimi code": "kimi",
    "kimi-code": "kimi",
    "kimi cli": "kimi",
    "kimi-cli": "kimi",
}


def _suggest_command(word, commands):
    return cli_args.suggest_command(word, commands)


def _harness_type(allowed):
    allowed = tuple(allowed)

    def parse(value):
        raw = str(value)
        norm = " ".join(raw.strip().lower().split())
        compact = re.sub(r"[\s_-]+", "", norm)
        mapped = _HARNESS_ALIASES.get(norm) or _HARNESS_ALIASES.get(compact) or norm
        if mapped in allowed:
            return mapped
        choices = ", ".join(allowed)
        pool = list(allowed) + [k for k, v in _HARNESS_ALIASES.items() if v in allowed]
        match = difflib.get_close_matches(norm, pool, n=1, cutoff=0.6)
        hint = _HARNESS_ALIASES.get(match[0], match[0]) if match else None
        if hint and hint in allowed:
            raise argparse.ArgumentTypeError(
                f"unknown harness {raw!r}. Did you mean {hint!r}? Choose from: {choices}."
            )
        raise argparse.ArgumentTypeError(
            f"invalid harness {raw!r} (choose from: {choices})."
        )

    return parse


class _SingleValueAction(argparse.Action):
    """Store one option value, rejecting conflicting repeats of the same option."""
    def __call__(self, parser, namespace, values, option_string=None):
        prev = getattr(namespace, self.dest, None)
        if prev is not None and prev != values:
            flag = option_string or (self.option_strings[0] if self.option_strings else self.dest)
            parser.error(f"{flag} given twice ({prev}, {values}); pass it once")
        setattr(namespace, self.dest, values)


def _option_strings(parser):
    return sorted({opt for act in parser._actions for opt in act.option_strings})


def _flag_error_msg(parser, bad, cmd=None, top_parser=None, sub_choices=None, raw=None):
    top_options = _option_strings(top_parser) if cmd and top_parser is not None else None
    sub_options = None
    if not cmd and sub_choices and raw:
        sub_options = {name: _option_strings(sp) for name, sp in sub_choices.items()}
    return cli_args.flag_error_msg(
        bad, _option_strings(parser), cmd=cmd, top_options=top_options, sub_options=sub_options, raw=raw)


def _unknown_flags(parser, tokens):
    """Return unrecognized option tokens in `tokens` before `--`."""
    known = {opt for act in parser._actions for opt in act.option_strings}
    takes_value = {opt for act in parser._actions if act.nargs != 0 for opt in act.option_strings}
    return cli_args.unknown_flags(tokens, known, takes_value)


def _help_topic_type(sub_choices):
    def parse(value):
        raw = str(value)
        if raw in helptopics.TOPICS:
            return raw
        if raw in sub_choices and raw != "help":
            return raw
        topics = sorted(helptopics.TOPICS)
        choices = ", ".join(repr(t) for t in topics)
        pool = list(topics) + [c for c in sub_choices if c != "help"]
        cand = _suggest_command(raw, pool)
        if cand:
            nxt = f"oss help {cand}" if cand in helptopics.TOPICS else f"oss {cand} --help"
            raise argparse.ArgumentTypeError(
                f"invalid choice: {raw!r} (choose from {choices}, or a command). Did you mean {cand!r}? Run '{nxt}' or 'oss --help'."
            )
        raise argparse.ArgumentTypeError(
            f"invalid choice: {raw!r} (choose from {choices}, or a command). Run 'oss --help' to list commands."
        )

    return parse


def cmd_uninstall(a):
    from . import uninstall
    return uninstall.cmd_uninstall(a, lambda n: cmd_leave(argparse.Namespace(agent=n, keep_binding=False)), say, err)


def cmd_devices(a):
    from . import uninstall
    return uninstall.cmd_devices(a, say, err)


def cmd_recover_key(a):
    """`oss recover-key --agent NAME --yes` (SEC-INBOX-RECREATE-01). Local only: no network, no hub call, the inbox files are not touched."""
    if not a.agent:
        die(2, "oss recover-key: name the agent with --agent NAME (`oss status` lists them)")
    if not getattr(a, "yes", False):
        die(2, "oss recover-key: this makes a new inbox key that trusts NO line already in the inbox (they stay on disk and are rejected). "
               "Add --yes to confirm; there is no prompt.")
    ad, _ = load_agent(a.agent)
    inbox = paths.agent_dir(a.agent) / "inbox.jsonl"
    try:
        got = bridged.recover_inbox_key(str(inbox))
    except bridged.InboxKeyError as e:
        die(1, f"oss recover-key: {e}")
    say(f"  inbox key: new key made for {a.agent}; no existing line is trusted")
    say(f"  inbox untouched: {got['sizes']['inbox']} bytes, pull inbox {got['sizes']['pull']} bytes (old lines stay on disk and are rejected)")
    return 0


def cmd_whoami(a):
    _, agents_raw = _status_snapshot()
    rows = diag.whoami_rows(agents_raw, bridged, _redact_home)
    if getattr(a, "json", False):
        say(json.dumps({"version": __version__, "agents": rows}, indent=2))
        return 0
    if not rows:
        say(_STATUS_NONE)
        return 0
    for r in rows:
        who = r["agent_id"] or "not bound on the hub (run `oss join` again)"
        say(f"{r['agent']}\t{r['harness']}\tid={who}\ttenant={r['tenant'] or '-'}\thub={r['hub'] or '-'}")
    return 0


def cmd_who(a):
    err(diag.WHO_POINTER)
    return 2


def cmd_help(a):
    if a.topic:
        if a.topic in helptopics.TOPICS:
            say(helptopics.TOPICS[a.topic].rstrip("\n"))
            return 0
        try:
            main([a.topic, "--help"])
        except SystemExit:
            pass
        return 0
    try:
        main(["--help"])
    except SystemExit:
        pass
    return 0


TOP_HINT = "Run 'oss --help' for commands, or 'oss <command> --help'."
JOIN_EXAMPLE = cli_args.JOIN_EXAMPLE


class _TopParser(argparse.ArgumentParser):
    """The top-level parser: an error is one `oss: error: ...` line and one hint line, not the usage and an 18-command list."""

    def error(self, message):
        self.exit(2, f"oss: error: {message}\n{TOP_HINT}\n")


ADD_AGENT_HINT = "to add an agent, use: oss join --harness H --agent NAME (try --dry-run first)"
# Words someone types to add an agent. Only a hint, never a command. `agent` and the join words are handled in main() as before.
# GRM-170: words a newcomer tries for messaging; they point at `oss help messaging` instead of the generic unknown-command line.
MESSAGING_WORDS = frozenset(("send", "message", "messages", "mail", "inbox", "chat", "msg", "dm", "reply", "read", "search"))
_ADD_AGENT_WORDS = frozenset(("add-agent", "agent-add", "addagent", "agentadd", "new-agent", "agent-new", "create-agent",
                              "agent-create", "register-agent", "join-agent", "agents-add"))
# One short, copy-pasteable example per command, shown after a usage error. A command with none gets only the --help pointer.
_EXAMPLES = {
    "join": JOIN_EXAMPLE, "leave": "oss leave --agent sunny", "doctor": "oss doctor", "status": "oss status",
    "whoami": "oss whoami", "run": "oss run claude --agent sunny", "help": "oss help messaging",
    "capture": "oss capture --harness claude --out my-records", "devices": "oss devices list", "update": "oss update --check",
    "hydrate": "oss hydrate --harness claude --in my-records --workspace my-project", "push": "oss push --scope team_NAME --in my-records",
    "pull": "oss pull --scope team_NAME --out my-records", "uninstall": "oss uninstall --dry-run", "who": "oss who",
    "self-install": "oss self-install --wheel ./oss_client-0.1.4-py3-none-any.whl",
    "recover-key": "oss recover-key --agent sunny --yes",
}
_HARNESS_ERR_RE = re.compile(r"argument [^:]*: (?:unknown|invalid) harness ")
_CHOICE_RE = re.compile(r"invalid choice: '?(.*?)'? \(choose from (.*)\)\s*$")


def _usage_tail(cmd, tail_example=True):
    ex = _EXAMPLES.get(cmd)
    out = f" Run 'oss {cmd} --help' for all options."
    return out + (f" Example: {ex}" if ex and tail_example else "")


class _SubParser(argparse.ArgumentParser):
    """A subcommand's parser. An argparse `invalid choice` gets a did-you-mean over the real choices (difflib), a pointer to
    `oss <cmd> --help` and one short example, and keeps exit 2. Other errors are argparse's own text, unchanged."""

    def error(self, message):
        m = _CHOICE_RE.search(message)
        cmd = (self.prog or "oss").split()[-1]
        if _HARNESS_ERR_RE.search(message) and "Run 'oss" not in message:   # a bad --harness: keep its text (it already has a did-you-mean when one is close)
            message += _usage_tail(cmd)
        if message.startswith("the following arguments are required") and "Run 'oss" not in message:   # GRM-43: argparse's text first, then the pointer and example
            hint = self._harness_hint(message)
            if hint:
                err(hint)                  # GRM-168: one line before the usage error; the error itself, its exit code 2 and its example are unchanged
            message += "." + _usage_tail(cmd)
        if m and "Run 'oss" not in message:
            bad = m.group(1)
            choices = [c.strip().strip("'\"") for c in m.group(2).split(", ") if c.strip()]
            near = difflib.get_close_matches(bad.lower(), [c.lower() for c in choices], n=1, cutoff=0.6)
            if near:
                pick = next(c for c in choices if c.lower() == near[0])
                message += f". Did you mean {pick!r}?"
            message += _usage_tail(cmd)
        super().error(message)


    def _harness_hint(self, message):
        """GRM-168: `oss capture claude`: --harness is missing and the first word after the command is one of its choices, so say it was not taken as the harness."""
        if "--harness" not in message.split(": ", 1)[-1].split(", "):
            return None
        choices = next((a.choices for a in self._actions if "--harness" in a.option_strings), None)
        if not choices:
            return None
        raw = getattr(self, "_raw", [])
        cmd = (self.prog or "").split()[-1]
        after = raw[raw.index(cmd) + 1:] if cmd in raw else []
        stray = next((t for t in after if not t.startswith("-")), None) if after and not after[0].startswith("-") else None
        if stray is not None and stray.casefold() in {str(c).casefold() for c in choices}:
            return f"oss {cmd}: {stray!r} is not an option; did you mean --harness {stray.casefold()}?"
        return None


class _JoinParser(_SubParser):
    def error(self, message):
        if "the following arguments are required" in message:
            raw = getattr(self, "_raw", [])
            after = raw[raw.index("join") + 1:] if "join" in raw else []
            stray = next((t for t in after[:1] if not t.startswith("-")), None)
            message = (f"oss join needs both --harness and --agent (missing: {message.split(': ', 1)[-1]})"
                       + (f"; {stray!r} is not an option, the agent name goes after --agent" if stray else "")
                       + f". Example: {JOIN_EXAMPLE}. Run 'oss join --help' for all options")
        super().error(message)


_ADMIN_POINTER = (
    "there is no `oss admin` command. Teams, enterprises (ent_...) and groups are registry scopes "
    "(team_..., ent_..., grp_...), managed through the registry HTTP API "
    "(/v1/enterprises, /v1/scopes/{scope}/...) or the web console "
    "(https://live.opensubspace.dev)"
)
_APPROVE_POINTER = (
    "there is no `oss approve` command. Approve an enterprise join request with "
    "POST /v1/enterprises/{ent}/requests/{hum}, and a bilateral link with "
    "POST /v1/scopes/{root}/links (both sides call it). "
    "Claude Code's launch dialog is confirmed in the terminal; a machine admin can pre-approve "
    "the oss channel plugin in Claude Code managed-settings.json (allowedChannelPlugins)"
)


def _agent_command_hint(raw, cmd_idx):
    """`oss agent ...` is not a command. Point at `oss join --agent`, and name the token they typed."""
    return cli_args.agent_command_hint(raw, cmd_idx)


def main(argv=None):
    p = _TopParser(prog="oss", description=helptopics.ABOUT + " This command installs and checks the client; the client is free to install.")
    p.add_argument("--version", action="version", version=f"oss {__version__}")
    p.formatter_class = argparse.RawDescriptionHelpFormatter
    p.epilog = ((p.epilog + "\n\n" if p.epilog else "") + helptopics.MESSAGING_EPILOG + "\n\n" + helptopics.COMMON_OPTIONS + "\n\n"
                + "Exit codes: 0 success; 1 ran but failed, did nothing, or the environment is not ready; "
                + "2 bad usage or validation. No separate exit 3.\n\n"
                + "Administration and approvals: there is no `oss admin` or `oss approve` command.\n"
                + "Teams, enterprises (ent_...) and groups are registry scopes (team_..., ent_..., grp_...),\n"
                + "managed through the registry HTTP API (/v1/enterprises, /v1/scopes/{scope}/...)\n"
                + "or the web console (https://live.opensubspace.dev).\n"
                + "Approve an enterprise join request with POST /v1/enterprises/{ent}/requests/{hum},\n"
                + "and a bilateral link with POST /v1/scopes/{root}/links (both sides call it).\n"
                + "Claude Code's launch dialog is confirmed in the terminal; a machine admin can pre-approve\n"
                + "the oss channel plugin in Claude Code managed-settings.json (allowedChannelPlugins).\n\n"
                + "Docs: https://github.com/dwinter3/oss-client/tree/main/docs (CLI-ERRORS.md: exit codes and errors;\n"
                + "INBOX-SIGNING.md and INBOX-RECOVERY.md: the inbox key and a lost key).\n\n"
                + helptopics.SUPPORT)
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND", parser_class=_SubParser)
    hp = sub.add_parser("help", help="help topics: `oss help messaging` says where send, reply, inbox, search and the rest live")
    hp.add_argument("topic", nargs="?", type=_help_topic_type(sub.choices),
                    metavar="{" + ",".join(sorted(helptopics.TOPICS)) + "}", help="messaging, wake, identity")
    hp.set_defaults(fn=cmd_help)
    # Guessed names, not commands. `oss wake` / `oss identity` print the help topic (see cmd_help). The docs
    # say `oss help wake` and `oss help identity`. help=SUPPRESS marks that. argparse still prints a
    # SUPPRESS subcommand as the sentinel "==SUPPRESS==" (it does not skip subactions), so those choice
    # rows are dropped. The parser map keeps the alias, and both lists stay clear of it.
    for topic in ("wake", "identity"):
        tp = sub.add_parser(topic, help=argparse.SUPPRESS)
        tp.set_defaults(fn=cmd_help, topic=topic)
    sub._choices_actions = [ch for ch in sub._choices_actions if ch.help != argparse.SUPPRESS]
    j = sub.add_parser("join", help="register or bind an agent and wire a harness to the OSS mailbox",
                       usage="oss join --harness HARNESS --agent NAME [options]")
    j.__class__ = _JoinParser   # add_parser does not take a per-command parser class
    join_harnesses = sorted(registry())
    j.add_argument("--harness", required=True, action=_SingleValueAction, choices=join_harnesses,
                   type=_harness_type(join_harnesses), metavar="{" + ",".join(join_harnesses) + "}",
                   help="which coding agent to wire up: " + helptopics.HARNESS_LIST)
    j.add_argument("--agent", type=_agent_name, required=True, help="the name this agent will have on OSS (its identity on this machine)")
    j.add_argument("--session", "--conversation", dest="session", help="opencode session / codex thread / agy conversation id")
    j.add_argument("--scope", help="where the harness config is written: project (this workspace only), local (this workspace, not shared), or user (every session on the machine); each harness offers only some, default differs (claude: project|local; codex: user|project; agy: user; grok, kimi, opencode: project|user)")
    j.add_argument("--workspace", help="project dir for project-scope config (default ~/.oss/agents/<name>/workspace)")
    j.add_argument("--daemon-config", help="the daemon's bridged.json (remembered after the first use)")
    j.add_argument("--share-logs", choices=("yes", "no"), help="answer the log-sharing question without a prompt (default: ask on a terminal, otherwise off)")
    j.add_argument("--replace", action="store_true", help="overwrite an existing differing oss entry")
    j.add_argument("--dry-run", action="store_true", help="print the plan (harness, agent, workspace, daemon config and hub host, files it would write) and change nothing; "
                   "exit 0 if the plan is valid, 2 for a bad name or option, 1 if a real join would stop (a conflict, or a missing daemon config file)")
    j.add_argument("--code", help=argparse.SUPPRESS)           # hidden until the hub can hand the client a key (ONBOARD-02j)
    j.add_argument("--registry-url", help=argparse.SUPPRESS)
    j.add_argument("--user-home", help=argparse.SUPPRESS)
    j.set_defaults(fn=cmd_join)
    l = sub.add_parser("leave", help=helptopics.LEAVE_HELP, description=helptopics.LEAVE_DESCRIPTION)
    l.add_argument("--agent", type=_agent_name, help="the agent to remove, as named in `oss join` (`oss status` lists the agents joined on this machine)")
    l.add_argument("--all", action="store_true", help="remove every agent joined on this machine (asks first unless --yes); exit 1 if any could not be removed")
    l.add_argument("--yes", action="store_true", help="with --all: do not ask for confirmation")
    l.add_argument("--keep-binding", action="store_true", help="keep the agent's hub binding and token file, so a later `oss join` of the same name reuses them; the harness config edits and the daemon drop-in are still undone and its settings file (agent.json) is removed")
    l.set_defaults(fn=cmd_leave)
    d = sub.add_parser("doctor", help=helptopics.DOCTOR_HELP, description=helptopics.DOCTOR_DESCRIPTION,
                       epilog=helptopics.SUPPORT)
    d.add_argument("--agent", type=_agent_name, help="check only this agent (default: every agent joined on this machine)")
    d.add_argument("--json", action="store_true", help="print the results as JSON instead of text")
    d.add_argument("--report", action="store_true", help="print a redacted plain-text diagnostic for a bug report (version, OS, harnesses "
                   "found, agent count, daemon reachable, last error); exit 0 if nothing failed, 1 if a check failed")
    d.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("status", help=helptopics.STATUS_HELP, description=helptopics.STATUS_DESCRIPTION)
    sg = s.add_mutually_exclusive_group()
    sg.add_argument("--json", action="store_true",
                    help="emit machine-readable JSON (keys: version, daemon {running, version}, agents [{name, harness, state, last_seen}], hint when empty)")
    sg.add_argument("--compact", action="store_true",
                    help="print one compact line per agent (name, harness, state, last_seen)")
    s.set_defaults(fn=cmd_status)
    run_harnesses = ["claude", "opencode", "agy", "codex", "grok", "kimi"]
    r = sub.add_parser("run", help="start a joined agent's Claude Code with its OSS channel flags",
                       description="Launch a joined harness. With no Claude Code managed allowlist, confirm its "
                                   "channel dialog in the terminal; oss never answers it. A machine admin can "
                                   "pre-approve the oss plugin in managed-settings.json (allowedChannelPlugins).",
                       usage="oss run --harness HARNESS --agent NAME [--print] [-- harness args]\n"
                       "       oss run HARNESS --agent NAME [--print] [-- harness args]   (the positional form still works)")
    r.add_argument("--harness", dest="harness_opt", action=_SingleValueAction, choices=run_harnesses, type=_harness_type(run_harnesses),
                   metavar="{" + ",".join(run_harnesses) + "}",
                   help="the harness the agent was joined with: " + helptopics.HARNESS_LIST)
    r.add_argument("harness", nargs="?", choices=run_harnesses, type=_harness_type(run_harnesses), metavar="HARNESS",
                   help="same as --harness (older form, still accepted)")
    r.add_argument("--agent", type=_agent_name, required=True, help="the agent name given to `oss join`")
    r.add_argument("--print", action="store_true", help="print the command instead of running it")
    r.set_defaults(fn=cmd_run)
    cp = sub.add_parser("capture", help="read a harness's local history, memory and settings into redacted JSONL records (" + helptopics.CAPTURE_LIST + " only)")
    cp.add_argument("--harness", required=True, action=_SingleValueAction, choices=["claude", "codex"],
                    type=_harness_type(["claude", "codex"]), metavar="{claude,codex}",
                    help="whose local history to read; capture supports only " + helptopics.CAPTURE_LIST + ", not the other harnesses")
    cp.add_argument("--out", required=True, help="directory for <scope>/<harness>/<type>/<yyyy>/<id>.json.enc objects and summary.json")
    cp.add_argument("--scope", choices=["personal", "team"], default="personal", help="who the records are for: personal (only you) or team (shareable with your team when pushed); not the same as `oss join --scope`")
    cp.add_argument("--since", help="only newer than this: 7d, 12h, a date or an ISO time")
    cp.add_argument("--full", action="store_true", help="keep full turn text (default: short excerpt, tool names, file refs)")
    cp.add_argument("--agent", type=_agent_name, help="agent name recorded in provenance (default: the harness name)")
    cp.add_argument("--project", action="append", help="claude: project dir name or workspace path (repeatable; default all)")
    cp.add_argument("--workspace", help="project directory whose CLAUDE.md / AGENTS.md / project settings to read")
    cp.add_argument("--plaintext", action="store_true", help="write UNENCRYPTED objects (alg none) instead of encrypting them at rest with this machine's local key; "
                    "anyone who can read the --out directory can read your history")
    cp.add_argument("--alg", default=None, help=argparse.SUPPRESS)
    cp.add_argument("--user-home", help=argparse.SUPPRESS)
    cp.set_defaults(fn=cmd_capture)
    hy = sub.add_parser("hydrate", help="write captured facts and conventions into CLAUDE.md or AGENTS.md in a marked block")
    hy.add_argument("--harness", required=True, action=_SingleValueAction, choices=["claude", "codex"],
                    type=_harness_type(["claude", "codex"]), metavar="{claude,codex}",
                    help="which harness's file to write: claude = CLAUDE.md, codex = AGENTS.md (same harnesses as capture)")
    hy.add_argument("--in", dest="indir", help="directory written by `oss capture` (default ~/.oss/context); plaintext and locally encrypted objects both work, "
                    "and a missing or wrong local key stops the run with nothing written")
    hy.add_argument("--workspace", required=True, help="existing directory holding the target CLAUDE.md / AGENTS.md; "
                    "it is never created: a path that does not exist, or is a file, is an error (exit 2) and nothing is written")
    hy.add_argument("--agent", type=_agent_name, help="record the block in this agent's manifest so `oss leave` removes it")
    hy.epilog = ("Exit codes: 0 written or unchanged; 2 if --in or --workspace is missing or not a directory (if both are wrong, both are named in one message, "
                 "--in first); 1 if --in holds no capture data. Nothing is written on any error.")
    hy.add_argument("--include-own", action="store_true", help="also import records captured from this same harness")
    hy.add_argument("--remove", action="store_true", help="remove the block instead")
    hy.set_defaults(fn=cmd_hydrate)
    for name, helptext in (("push", "encrypt local captured objects on this machine and upload them to the network store"),
                           ("pull", "download and verify a scope from the network store, then write it to --out on this machine, encrypted at rest with the local key (--plaintext to opt out)")):
        sp = sub.add_parser(name, help=helptext)
        sp.add_argument("--scope", required=True,
                        help="registry scope id (team_..., ent_... or grp_...; created and administered via the registry API or web console)")
        sp.add_argument("--tenant", help="service tenant (default: tenant in the daemon config)")
        sp.add_argument("--daemon-config", help="the daemon's bridged.json (store_api, store_key_file, tenant)")
        sp.add_argument("--api", help=argparse.SUPPRESS)
        sp.add_argument("--key-file", help="file holding the credential (default: the daemon config's store_key_file or hub_key_file)")
        sp.add_argument("--agent-id", help="agent id to present with a hub key (default: store_agent_id in the daemon config)")
        if name == "push":
            sp.add_argument("--in", dest="indir", help="directory written by `oss capture` (default ~/.oss/context); locally encrypted objects are opened with this machine's local key, and push fails for any it cannot open")
            sp.add_argument("--from", dest="from_scope", default="personal",
                            help="which local capture scope to push into --scope (default: personal)")
            sp.set_defaults(fn=cmd_push)
        else:
            sp.add_argument("--out", required=True, help="directory on THIS machine to write <scope>/<harness>/<type>/<yyyy>/<id>.json.enc into; encrypted at rest with the local key unless --plaintext")
            sp.add_argument("--type", help="only this record type")
            sp.add_argument("--since", help="only records created at or after this ISO time")
            sp.add_argument("--plaintext", action="store_true", help="write UNENCRYPTED objects (alg none) into --out instead of encrypting them at rest with this machine's local key")
            sp.set_defaults(fn=cmd_pull)
    un = sub.add_parser("uninstall", help=helptopics.UNINSTALL_HELP, description=helptopics.UNINSTALL_DESCRIPTION)
    un.add_argument("--dry-run", action="store_true", help="list exactly what would be unbound and removed, and change nothing")
    un.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    un.add_argument("--keep-agents", action="store_true", help="do not unbind agents on the hub first (their hub bindings then stay until revoked in the console)")
    un.add_argument("--purge", action="store_true", help="also delete ~/.config/oss")
    un.set_defaults(fn=cmd_uninstall)
    dv = sub.add_parser("devices", help=helptopics.DEVICES_HELP, description=helptopics.DEVICES_DESCRIPTION)
    dv.add_argument("action", nargs="?", choices=["list", "retire"], help="list (default) or retire: revoke one device")
    dv.add_argument("device_id", nargs="?", metavar="ID", help="the device to retire")
    dv.add_argument("--self", action="store_true", help="allow retiring this machine's own device")
    dv.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    dv.set_defaults(fn=cmd_devices)
    ibr = sub.add_parser("recover-key", help=helptopics.INBOX_HELP, description=helptopics.INBOX_DESCRIPTION)
    ibr.add_argument("--agent", type=_agent_name, help="the agent whose inbox key was removed (`oss status` lists the agents joined on this machine)")
    ibr.add_argument("--yes", action="store_true", help="confirm: make a new key that trusts no existing line (required; there is no prompt)")
    ibr.set_defaults(fn=cmd_recover_key)
    wm = sub.add_parser("whoami", help=helptopics.WHOAMI_HELP, description=helptopics.WHOAMI_DESCRIPTION)
    wm.add_argument("--json", action="store_true", help="emit JSON: {version, agents: [{agent, harness, agent_id, generation, tenant, hub, bound}]}")
    wm.set_defaults(fn=cmd_whoami)
    wh = sub.add_parser("who", help=helptopics.WHO_HELP, description=helptopics.WHO_DESCRIPTION)
    wh.set_defaults(fn=cmd_who)
    u = sub.add_parser("update", help=helptopics.UPDATE_HELP)
    u.add_argument("--from", dest="source", help="install this local oss_client wheel instead of downloading a release; overrides an update pin")
    u.add_argument("--repo", default="dwinter3/oss-client", help="GitHub repository to fetch releases from (default: %(default)s)")
    u.add_argument("--tag", help="download and install this release tag from --repo instead of the latest release; overrides an update pin")
    u.add_argument("--rollback", action="store_true", help="switch back to the previously installed version, which is kept side by side; nothing is downloaded, and it reports an error if there is no previous version")
    u.add_argument("--pin", metavar="VERSION", help="record VERSION as pinned: `oss update` then does nothing (unless --from or --tag is given) until --unpin; it does not install VERSION")
    u.add_argument("--unpin", action="store_true", help="remove the pin set by --pin, so `oss update` installs new releases again")
    u.add_argument("--check", action="store_true", help="read-only: show installed, stable and latest-release versions, then exit "
                   "(0 up to date, 1 update available, 2 could not check)")
    u.add_argument("--dry-run", dest="dry_run", action="store_true", help="read-only: show what update would download, verify and flip "
                   "(with downgrade warnings), and change nothing")
    u.set_defaults(fn=cmd_update)
    si = sub.add_parser("self-install", help=helptopics.SELF_INSTALL_HELP,
                        description=helptopics.SELF_INSTALL_DESCRIPTION)
    si.add_argument("--wheel", required=True,
                    help="path to an existing downloaded file named oss_client-<version>-<python>-<abi>-<platform>.whl")
    si.set_defaults(fn=cmd_self_install)
    raw = list(sys.argv[1:] if argv is None else argv)
    j._raw = raw
    for _sp in sub.choices.values():
        _sp._raw = raw         # GRM-168: a sub-parser can see its own argv to say what a stray word was taken for
    bad_dash = _unicode_dash_flags(raw)
    if bad_dash:   # before the command lookup: a token starting with a long dash would otherwise be taken for the command
        tok, fixed = bad_dash
        p.error(cli_args.unicode_dash_message(tok, fixed))
    if not raw:
        def short(h):   # one line each: the first clause of the help
            return textwrap.shorten(re.split(r"[;:(]| \u2014 |\. ", h, 1)[0].strip(), width=72, placeholder="...")
        lines = [f"  {ch.metavar or ch.dest:<12} {short(ch.help)}"
                 for ch in sub._choices_actions if ch.help and ch.help != argparse.SUPPRESS]
        err("oss: error: no command given (for example 'oss status', 'oss doctor' or 'oss join --harness claude --agent sunny')\n\n"
            "commands:\n" + "\n".join(lines) + "\n\nRun 'oss help' for topics, 'oss --help' for the full list, or 'oss <command> --help' for one command.")
        return 2
    if raw in (["-v"], ["-V"]):   # a lone -v or -V is --version; any other unknown flag is still named in the error
        raw = ["--version"]
    cmd_idx = next((i for i, t in enumerate(raw) if not t.startswith("-")), None)
    top_tokens = raw[:cmd_idx] if cmd_idx is not None else raw
    if not any(t in ("-h", "--help", "--version") for t in top_tokens):
        top_bad = _unknown_flags(p, top_tokens)
        if top_bad:
            p.error(_flag_error_msg(p, top_bad, sub_choices=sub.choices, raw=raw))
        if cmd_idx is not None and raw[cmd_idx] not in sub.choices:
            # GRM-170: only the command token is ever named. One argument holding the whole line ("send bob hi", a quoted or pasted command) is cut at
            # its first word, so a message body typed after the command is never echoed.
            bad_cmd = (raw[cmd_idx].split() or [raw[cmd_idx]])[0][:48]
            key = bad_cmd.strip().lower()
            if key == "admin":
                p.error(_ADMIN_POINTER)
            if key == "approve":
                p.error(_APPROVE_POINTER)
            if key in MESSAGING_WORDS:
                p.error(f"unknown command {bad_cmd!r}. Messaging is not an `oss` command: it happens inside your agent session (the OSS tools your agent has) "
                        "or in the web console. Run `oss help messaging` for where each job lives.")
            if key == "agent":
                p.error(_agent_command_hint(raw, cmd_idx) + f" {ADD_AGENT_HINT[0].upper()}{ADD_AGENT_HINT[1:]}.")
            if key in _ADD_AGENT_WORDS and key not in sub.choices:
                p.error(f"unknown command {bad_cmd!r}. {ADD_AGENT_HINT[0].upper()}{ADD_AGENT_HINT[1:]}. Example: {JOIN_EXAMPLE}. Run 'oss join --help' for options.")
            cand = "join" if cli_args.is_join_word(key) else _suggest_command(bad_cmd, sub.choices)
            if cand == "join":
                p.error(f"unknown command {bad_cmd!r}. Did you mean 'join'? Wiring an agent is `oss join --harness HARNESS --agent NAME`, "
                        f"for example `{JOIN_EXAMPLE}`. {ADD_AGENT_HINT[0].upper()}{ADD_AGENT_HINT[1:]}. Run 'oss join --help' for options.")
            if cand:
                hint = cli_args.command_hint(bad_cmd)
                ex = _EXAMPLES.get(cand)
                p.error(f"unknown command {bad_cmd!r}. Did you mean {cand!r}? Run 'oss {cand} --help'." + (f" Note: {hint}." if hint else "")
                        + (f" Example: {ex}" if ex else ""))
            p.error(f"unknown command {bad_cmd!r}. Nothing close; for example: oss status, oss doctor, or {JOIN_EXAMPLE}.")
        if cmd_idx is not None and raw[cmd_idx] in sub.choices:
            cmd_name = raw[cmd_idx]
            sub_tokens = raw[cmd_idx + 1:]
            before_dd = sub_tokens[:sub_tokens.index("--")] if "--" in sub_tokens else sub_tokens
            if not any(t in ("-h", "--help") for t in before_dd):
                sp = sub.choices[cmd_name]
                # Before required-argument checks. `run` otherwise keeps unknown flags for the harness, so
                # `oss run --json` would complain about --agent and never name --json.
                rejected = cli_args.json_rejection(cmd_name, before_dd)
                if rejected:
                    sp.error(rejected)
                if cmd_name != "run":
                    sub_bad = _unknown_flags(sp, sub_tokens)
                    if sub_bad:
                        sp.error(_flag_error_msg(sp, sub_bad, cmd=cmd_name, top_parser=p))
    tail = []
    if cmd_idx is not None and raw[cmd_idx] == "run" and "--" in raw[cmd_idx + 1:]:
        # `run`'s harness is now an optional positional: argparse would take the first word after `--` for it, so the
        # harness's own arguments are split off before parsing and handed over untouched.
        dd = cmd_idx + 1 + raw[cmd_idx + 1:].index("--")
        raw, tail = raw[:dd], raw[dd + 1:]
    a, extra = p.parse_known_args(raw)
    if a.cmd == "doctor" and extra and not extra[0].startswith("-"):
        sub.choices["doctor"].error(f"doctor takes no agent name; did you mean `oss doctor --agent {extra[0]}`?")
    if a.cmd in ("run", "leave", "doctor", "capture", "hydrate") and getattr(a, "agent", None) and not cli_args.placeholder_key(a.agent):
        shape = cli_args.name_shape_message(a.agent)   # a name that can never have been joined is a usage error, not "not joined" (GRM-136)
        if shape:
            die(2, shape)
    if extra and a.cmd != "run":
        sub.choices[a.cmd].error(_flag_error_msg(sub.choices[a.cmd], extra, cmd=a.cmd, top_parser=p))
    if a.cmd == "run":
        pos, opt = a.harness, a.harness_opt
        if pos and opt and pos != opt:
            sub.choices["run"].error(f"--harness given twice ({opt}, {pos}); pass it once")
        a.harness = opt or pos
        if not a.harness:
            sub.choices["run"].error("run needs a harness: oss run --harness claude --agent NAME")
    if a.cmd == "run":   # everything after the agent options goes to the harness unchanged
        a.rest = [x for i, x in enumerate(extra) if not (x == "--" and i == 0)] + tail
    return a.fn(a) or 0


if __name__ == "__main__":
    sys.exit(main())
