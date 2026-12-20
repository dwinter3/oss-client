"""oss-shim: the one MCP stdio entry point every harness config names (~/.oss/bin/oss-shim). The harness config
carries only OSS_AGENT; this resolves the rest from ~/.oss/agents/<name>/agent.json, so an upgrade or a moved
socket never needs a config rewrite."""
import os, sys

from . import paths


def verify_identity(agent, pin, ad):
    """Fail closed: the daemon must agree that this process is `agent` before its token file or inbox are used. A machine
    that joined before pins existed (agent.json has no `pinned`) and carries no pin keeps working; the daemon still
    refuses it if a second agent has since joined."""
    if not pin and not ad.get("pinned"):
        return
    if not pin:
        raise SystemExit(f"oss-shim: {agent} is pinned and this process carries no OSS_AGENT_PIN, so it is not that agent's session. "
                         f"Start it with `oss run <harness> --agent {agent}`, or re-run `oss join --agent {agent}`")
    from .daemonclient import ask
    try:
        r = ask(os.path.expanduser(ad["socket"]), {"op": "whoami", "agent": agent, "pin": pin}, timeout=10)
    except OSError as e:
        raise SystemExit(f"oss-shim: cannot confirm {agent}'s identity with the daemon ({e.strerror or e}); refusing to serve")
    if not isinstance(r, dict) or not r.get("ok"):
        raise SystemExit(f"oss-shim: {(r or {}).get('error', 'identity check failed') if isinstance(r, dict) else 'identity check failed'}")


def resolve_env(agent):
    ad = paths.read_json(paths.agent_dir(agent) / "agent.json")
    if not ad:
        raise SystemExit(f"oss-shim: agent {agent!r} is not joined here (no {paths.agent_dir(agent) / 'agent.json'}); "
                         f"run: oss join --harness <h> --agent {agent}")
    env = {"AB_AGENT": agent, "AB_SOCKET": ad["socket"], "AB_BINDING_FILE": ad["token_file"]}
    pin = os.environ.get("OSS_AGENT_PIN", "")   # from this process's environment ONLY, never looked up by agent name
    verify_identity(agent, pin, ad)
    if pin:
        env["AB_AGENT_PIN"] = pin
    if ad.get("channel"):
        env["AB_CHANNEL_INBOX"] = ad["inbox"]
        if ad.get("inbox_signed"):
            env["AB_INBOX_SIGNED"] = "1"   # set by the shim from agent.json: a deleted key is an error, not "unsigned mode"
    return env, ad


def _real(p):
    try:
        return os.path.realpath(os.path.expanduser(str(p)))
    except OSError:
        return str(p)


def infer_agent(cwd=None):
    """(name, why). Used only when OSS_AGENT is missing: Claude Code caches a failed MCP start for 15 minutes, so a
    shim that can name its agent from where it runs is better than one that exits. Channel agents only, and only
    when the match is unique: the agent whose workspace is the cwd, else the one whose workspace contains it.
    name is None when nothing or more than one agent matches; why says which."""
    here = _real(cwd or os.getcwd())
    exact, inside = [], []
    root = paths.home() / "agents"
    for f in sorted(root.glob("*/agent.json")) if root.is_dir() else []:
        ad = paths.read_json(f) or {}
        if not ad.get("channel") or not ad.get("workspace"):
            continue
        ws = _real(ad["workspace"])
        name = ad.get("name") or f.parent.name
        if ws == here:
            exact.append(name)
        elif here.startswith(ws.rstrip(os.sep) + os.sep):
            inside.append(name)
    for found, how in ((exact, "workspace is the cwd"), (inside, "cwd is inside its workspace")):
        if len(found) == 1:
            return found[0], how
        if len(found) > 1:
            return None, f"{len(found)} channel agents share this workspace ({', '.join(found)})"
    return None, "no channel agent has this directory as its workspace"


def shim_main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["--hook"]:
        return hook_shim(argv)
    agent = os.environ.get("OSS_AGENT")
    if not agent and not os.environ.get("OSS_SHIM_NO_INFER"):
        agent, why = infer_agent()
        if agent:
            sys.stderr.write(f"oss-shim: OSS_AGENT is not set; using {agent!r} ({why}, from {paths.home() / 'agents'})\n")
        else:
            sys.stderr.write(f"oss-shim: OSS_AGENT is not set and the agent cannot be inferred: {why}. "
                             f"Start the session with `oss run claude --agent <name>` or set OSS_AGENT; nothing to serve\n")
            return 2
    if not agent:
        sys.stderr.write("oss-shim: OSS_AGENT is not set (the harness config should pass it); nothing to serve\n")
        return 2
    env, ad = resolve_env(agent)
    if os.environ.get("OSS_NO_PUMP") and not argv:   # Kimi Code: the MCP server must not hold the inbox lock; --once does
        env.pop("AB_CHANNEL_INBOX", None)
    os.environ.update(env)
    from . import oss_mcp   # imported after the environment is set: it reads AB_CHANNEL_INBOX at import
    if argv == ["--monitor"]:
        argv = ["--monitor", ad["inbox"]]
    if argv == ["--once"]:
        argv = ["--once", ad["inbox"]]
    return oss_mcp.main(argv)


def hook_shim(argv):
    """`oss-shim --hook`: the Claude Code hook entry. It must never get in the session's way, so an agent that cannot
    be named or is not joined here is silence and exit 0, not an error."""
    agent = os.environ.get("OSS_AGENT")
    if not agent and not os.environ.get("OSS_SHIM_NO_INFER"):
        agent, _ = infer_agent()
    if not agent:
        return 0
    try:
        env, _ = resolve_env(agent)
    except (SystemExit, OSError, KeyError, TypeError, ValueError):
        return 0
    if not env.get("AB_CHANNEL_INBOX"):
        return 0
    os.environ.update(env)
    from . import oss_mcp
    if argv == ["--once"]:
        argv = ["--once", ad["inbox"]]
    return oss_mcp.main(argv)


if __name__ == "__main__":
    sys.exit(shim_main())
