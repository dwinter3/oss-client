"""Machine-level checks for `oss doctor`, and `oss whoami` / `oss who`. No token is ever read into output.

Check values: True = ok, "ok" = informational note (counts as ok), "warn" = degraded, False = failed. Doctor exits 0 only
when nothing is warn or failed."""
import json, os, shutil, sys
from pathlib import Path

from . import paths

JOIN_HINT = "oss join --harness HARNESS --agent NAME"
WHO_POINTER = ("oss who: presence (who is online) is not available to the client yet: the hub offers it only to a signed-in\n"
               "console session. Open the agents list in the web console (https://live.opensubspace.dev); online agents show there.\n"
               "To see this machine's own agents, run `oss status`; for the identity they run as, `oss whoami`.")


def status_of(ok):
    return "ok" if ok is True or ok == "ok" else ("warn" if ok == "warn" else "fail")


def _daemon_cfg():
    """(path or None, cfg dict or None, problem or None)"""
    p = os.environ.get("OSS_DAEMON_CONFIG") or paths.global_config().get("daemon_config")
    if not p:
        return None, None, None
    pp = Path(os.path.expanduser(p))
    cfg = paths.read_json(pp)
    return pp, cfg if isinstance(cfg, dict) else None, (None if pp.is_file() else "file not found")


def source_checkout():
    """The package directory when oss is running from a source checkout, else None. A checkout is a package that lives outside
    $OSS_HOME/versions and ~/.local/share/oss and is either inside a git work tree or a pip editable install. A package
    installed some other way (system pip, a wheel in site-packages) is not one: it still gets the managed-install warnings."""
    pkg = Path(__file__).resolve().parent
    for managed in (paths.home() / "versions", Path(os.path.expanduser("~")) / ".local" / "share" / "oss"):
        try:
            pkg.relative_to(Path(os.path.realpath(managed)))
            return None
        except ValueError:
            pass
    root = pkg.parent   # the oss-client repo root holds oss/ directly; a .git higher up (a dotfiles repo in ~) does not count
    if (root / ".git").exists() and (root / "pyproject.toml").is_file():
        return pkg
    try:
        from importlib import metadata
        for dist in ("oss-client", "oss_client"):
            try:
                du = json.loads(metadata.distribution(dist).read_text("direct_url.json") or "{}")
            except metadata.PackageNotFoundError:
                continue
            if (du.get("dir_info") or {}).get("editable"):
                return pkg
    except Exception:  # noqa: BLE001
        pass
    return None


def install_checks(has_agents, version, redact):
    src = source_checkout()
    out = [("install version", True, f"oss {version}")]
    home = paths.home()
    out.append(("oss home", True if home.is_dir() else "warn", f"{redact(home)} ({'exists' if home.is_dir() else 'not created yet'})"))
    st = paths.read_json(home / "state.json", {}) or {}
    cur = st.get("current")
    venv = home / "versions" / str(cur) / "venv" if cur else None
    share = Path(os.path.expanduser("~")) / ".local" / "share" / "oss" / "venv"
    if venv and (venv / "bin" / "oss").exists():
        out.append(("managed venv", True, redact(venv)))
    elif (share / "bin" / "oss").exists():
        out.append(("managed venv", True, redact(share)))
    else:
        if src:
            out.append(("managed venv", True, f"source checkout at {redact(src.parent)}; managed venv not used"))
        else:
            out.append(("managed venv", "warn", "none found (a manual install?); `oss self-install --wheel WHEEL` creates one"))
    shim = paths.shim_path()
    if shim.exists() and os.access(shim, os.X_OK):
        out.append(("shim", True, redact(shim)))
    else:
        out.append(("shim", False if has_agents else "warn", f"{redact(shim)} missing or not executable; harness configs name it"))
    exe = shutil.which("oss")
    bindir = str(home / "bin")
    on_path = bindir in os.environ.get("PATH", "").split(os.pathsep)
    if exe or on_path:
        out.append(("PATH", True, f"`oss` resolves to {redact(exe)}" if exe else f"{redact(bindir)} is on PATH"))
    elif src:
        out.append(("PATH", True, f"source checkout at {redact(src.parent)}; run it as `python3 -m oss.cli`, no PATH entry needed"))
    else:
        out.append(("PATH", "warn", f"`oss` is not on PATH; add {redact(bindir)} (export PATH=\"{redact(bindir)}:$PATH\")"))
    return out


def daemon_hub_checks(has_agents, ask, socket_of, redact, Api):
    """Daemon config, socket and hub, with or without agents. Down is warn with no agents (nothing needs it), fail with."""
    bad = False if has_agents else "warn"
    pp, cfg, problem = _daemon_cfg()
    if pp is None:
        return [("daemon config", "warn", f"none remembered yet; the first `oss join` needs --daemon-config ({JOIN_HINT})"),
                ("daemon socket", "warn", "skipped: no daemon config"), ("hub", "warn", "skipped: no daemon config")]
    if problem or cfg is None:
        why = problem or "not valid JSON"
        return [("daemon config", False, f"{redact(pp)}: {why}"),
                ("daemon socket", "warn", "skipped: daemon config unusable"), ("hub", "warn", "skipped: daemon config unusable")]
    out = [("daemon config", True, redact(pp))]
    sock = socket_of(cfg)
    try:
        h = ask(sock, {"op": "hello"}, timeout=3)
        out.append(("daemon socket", bool(h.get("ok")) or bad, f"{redact(sock)} proto={h.get('proto')} pkg={h.get('pkg')}"))
    except (OSError, ValueError) as e:
        out.append(("daemon socket", bad, f"{redact(sock)}: not reachable ({type(e).__name__}); start the daemon"))
    try:
        key = Path(os.path.expanduser(cfg["hub_key_file"])).read_text().strip()
        Api(cfg["api"], key, timeout=5).policy()
        out.append(("hub", True, "reachable at " + str(cfg["api"]).split("//")[-1].split("/")[0]))
    except KeyError:
        out.append(("hub", "warn", "daemon config names no hub_key_file or api"))
    except Exception as e:  # noqa: BLE001
        out.append(("hub", bad, f"not reachable ({type(e).__name__})"))
    return out


def joined_check(agents):
    if not agents:
        return ("joined agents", "warn", f"none joined; next: `{JOIN_HINT}`")
    return ("joined agents", True, ", ".join(f"{a['name']} ({a.get('harness', '?')})" for a in agents))


def whoami_rows(agents, bridged, redact):
    """One row per joined agent: name, harness, agent id, generation, tenant, hub host. Identifiers only, never a token."""
    rows = []
    for ad in agents:
        row = {"agent": ad["name"], "harness": ad.get("harness"), "agent_id": None, "generation": None,
               "tenant": None, "hub": None, "bound": False}
        try:
            cfg = json.loads(Path(ad["daemon_config"]).read_text())
            row["tenant"] = cfg.get("tenant")
            row["hub"] = str(cfg.get("api", "")).split("//")[-1].split("/")[0] or None
            with bridged.Ledger(Path(os.path.expanduser(cfg.get("ledger", "~/.grok-bridge/bridged.db")))) as led:
                b = led.binding_of(ad["name"])
            if b:
                row.update(agent_id=b["agent_id"], generation=b["generation"], bound=True)
        except Exception:  # noqa: BLE001
            pass
        rows.append(row)
    return rows
