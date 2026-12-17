"""oss-shim: the one MCP stdio entry point every harness config names (~/.oss/bin/oss-shim). The harness config
carries only OSS_AGENT; this resolves the rest from ~/.oss/agents/<name>/agent.json, so an upgrade or a moved
socket never needs a config rewrite."""
import os, sys

from . import paths


def resolve_env(agent):
    ad = paths.read_json(paths.agent_dir(agent) / "agent.json")
    if not ad:
        raise SystemExit(f"oss-shim: agent {agent!r} is not joined here (no {paths.agent_dir(agent) / 'agent.json'}); "
                         f"run: oss join --harness <h> --agent {agent}")
    env = {"AB_AGENT": agent, "AB_SOCKET": ad["socket"], "AB_BINDING_FILE": ad["token_file"]}
    if ad.get("channel"):
        env["AB_CHANNEL_INBOX"] = ad["inbox"]
    return env, ad


def shim_main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    agent = os.environ.get("OSS_AGENT")
    if not agent:
        sys.stderr.write("oss-shim: OSS_AGENT is not set (the harness config should pass it); nothing to serve\n")
        return 2
    env, ad = resolve_env(agent)
    os.environ.update(env)
    from . import oss_mcp   # imported after the environment is set: it reads AB_CHANNEL_INBOX at import
    if argv == ["--monitor"]:
        argv = ["--monitor", ad["inbox"]]
    return oss_mcp.main(argv)


if __name__ == "__main__":
    sys.exit(shim_main())
