"""`oss uninstall` and `oss devices`.

uninstall: a Python port of the anchored set in agent-bridge cloud/install/uninstall.sh (that script is not shipped in
the client wheel and must not be fetched and piped to a shell, so the same set is reimplemented here). Only these are
ever touched, each only when it is a plain file or directory (never a symlink to somewhere else):

    $OSS_HOME (default ~/.oss)               state, agents, versions, bin (needs a file oss wrote: bin/oss-shim,
                                             agents/*/agent.json, state.json or config.json with daemon_config)
    ~/.local/share/oss                       the curl|sh managed venv
    ~/.local/bin/oss                         only when it points into one of the two trees above
    ~/Library/LaunchAgents/{com,dev}.opensubspace.*.plist, oss.*.plist, oss-*.plist   (anchored, never *oss*)
    ~/.config/systemd/user/oss.service, oss-*.service
    ~/.config/oss                            only with --purge

devices: the hub's device routes (/console/join-devices...) accept console cookies only, so there is nothing a client
can call. The command says where to do it and exits 2."""
import fnmatch, os, subprocess, sys
from pathlib import Path

from . import paths

CONSOLE_URL = "https://live.opensubspace.dev"
PLIST_PATTERNS = ("com.opensubspace.*.plist", "dev.opensubspace.*.plist", "oss.*.plist", "oss-*.plist")
UNIT_PATTERNS = ("oss.service", "oss-*.service")

DEVICES_POINTER = (
    "oss devices: this command cannot list or retire devices yet: the hub only offers device management to a signed-in\n"
    f"console session, not to the client. Do it in the web console ({CONSOLE_URL}): open the device sign-ins panel\n"
    "(\"Pending device sign-ins\", the page that approves a new device) and revoke the device there.\n"
    "To drop only this machine, run `oss uninstall` (or `oss leave --agent NAME` for one agent).")


def _home():
    return Path(os.path.expanduser("~"))


def _plain_dir(p):
    return p.is_dir() and not p.is_symlink()


def _within(p, roots):
    try:
        rp = Path(os.path.realpath(p))
    except OSError:
        return False
    return any(rp == r or r in rp.parents for r in roots)


def _oss_home_ok(h):
    """OSS_HOME is removed only if it is a plain directory that is not HOME (or above it) and holds OSS state."""
    home = Path(os.path.realpath(_home()))
    rh = Path(os.path.realpath(h))
    if h.is_symlink() or not h.is_dir() or rh == home or rh in home.parents or rh == Path(rh.anchor):
        return False
    return _has_oss_marker(h)


def _has_oss_marker(h):
    """Only files that oss itself writes count, never a bare bin/, versions/, agents/ or config.json: an OSS_HOME that
    points at an ordinary directory (say ~/Projects, which may well hold bin/ and config.json) must never be removed."""
    shim = h / "bin" / "oss-shim"
    if shim.is_symlink() or shim.is_file():
        return True
    ag = h / "agents"
    if _plain_dir(ag) and any(ag.glob("*/agent.json")):
        return True
    st = paths.read_json(h / "state.json")
    if isinstance(st, dict) and "current" in st and isinstance(st.get("previous", []), list):
        return True
    cfg = paths.read_json(h / "config.json")
    return isinstance(cfg, dict) and "daemon_config" in cfg


def plan(purge=False):
    """[(kind, path)] of exactly what uninstall would remove. kinds: tree, file, launchagent, unit."""
    home = _home()
    out = []
    oh = paths.home()
    share = home / ".local" / "share" / "oss"
    roots = [Path(os.path.realpath(p)) for p in (oh, share)]
    for pat_dir, pats, kind in ((home / "Library" / "LaunchAgents", PLIST_PATTERNS, "launchagent"),
                                (home / ".config" / "systemd" / "user", UNIT_PATTERNS, "unit")):
        parent_ok = _plain_dir(pat_dir) and _plain_dir(pat_dir.parent) and (kind != "unit" or _plain_dir(home / ".config"))
        if kind == "launchagent":
            parent_ok = parent_ok and _plain_dir(home / "Library")
        if parent_ok:
            for f in sorted(pat_dir.iterdir()):
                if any(fnmatch.fnmatchcase(f.name, p) for p in pats) and f.is_file() and not f.is_symlink():
                    out.append((kind, f))
    shim = home / ".local" / "bin" / "oss"
    if _plain_dir(shim.parent) and (shim.is_symlink() or shim.is_file()):
        pointed = False
        if shim.is_symlink():
            pointed = _within(shim, roots)   # resolves the chain; a link elsewhere is not ours
        else:
            try:
                txt = shim.read_text(errors="replace")
                pointed = any(str(r) + "/" in txt for r in roots)
            except OSError:
                pass
        if pointed or (shim.is_symlink() and not shim.exists() and "share/oss/venv" in os.readlink(shim)):
            out.append(("file", shim))
    if _plain_dir(share.parent) and share.parent.name == "share" and (_plain_dir(share)):
        out.append(("tree", share))
    if _oss_home_ok(oh):
        out.append(("tree", oh))
    if purge:
        cfg = home / ".config" / "oss"
        if _plain_dir(cfg):
            out.append(("tree", cfg))
    return out


def agents():
    """Names of agents joined on this machine (ones that still have an agent.json under OSS_HOME)."""
    d = paths.home() / "agents"
    if not _plain_dir(d):
        return []
    return sorted(p.parent.name for p in d.glob("*/agent.json"))


def _svc_stop(kind, path):
    try:
        if kind == "launchagent" and sys.platform == "darwin":
            subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}", str(path)], capture_output=True, timeout=30)
        elif kind == "unit":
            subprocess.run(["systemctl", "--user", "stop", path.name], capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _confirm(prompt):
    if not sys.stdin.isatty():
        return None
    try:
        return input(prompt).strip().lower() in ("y", "yes")
    except EOFError:
        return None


def cmd_uninstall(a, leave_fn, say, err):
    items = plan(a.purge)
    joined = [] if a.keep_agents else agents()
    if not items and not joined:
        say("oss uninstall: nothing to remove (already uninstalled)")
        return 0
    verb = "would remove" if a.dry_run else "removing"
    if joined:
        say(f"{'would unbind' if a.dry_run else 'unbinding'} {len(joined)} agent(s) on the hub first (like `oss leave --agent NAME`): "
            + ", ".join(joined) + "  (--keep-agents skips this)")
    for kind, p in items:
        say(f"{verb} {p}" + ("  (stop service first)" if kind in ("launchagent", "unit") else ""))
    if a.dry_run:
        return 0
    if not a.yes:
        ok = _confirm("Remove the items above? [y/N] ")
        if ok is None:
            err("oss uninstall: no terminal to ask on; review with --dry-run, then pass --yes to proceed")
            return 2
        if not ok:
            say("oss uninstall: cancelled, nothing changed")
            return 1
    import shutil
    for name in joined:
        try:
            leave_fn(name)
        except (Exception, SystemExit) as e:  # noqa: BLE001  a dead daemon must not block the local removal
            err(f"oss uninstall: could not unbind {name} ({type(e).__name__}); its hub binding may need revoking in the console")
    for kind, p in plan(a.purge):   # re-plan: leave removed some of it already
        _svc_stop(kind, p)
        if kind == "tree":
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    say("oss uninstall: done. Harness config edits made by `oss join` were undone for each agent; re-install any time.")
    return 0


def cmd_devices(a, say, err):
    err(DEVICES_POINTER)
    return 2
