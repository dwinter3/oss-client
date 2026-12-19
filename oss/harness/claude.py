"""Claude Code: a plugin from the local oss marketplace (bundles the MCP server and the channel), installed at
project scope into the agent's own workspace, so other Claude sessions on the machine never load it. The inbound
wake is the channel (inbox file tailed by the shim). Tool names are mcp__plugin_oss_oss__*."""
import json, shutil
from pathlib import Path

from .. import files, paths
from . import run, version_of

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "claude", "channel", "project", ("project", "local")
PLUGIN, MARKETPLACE = "oss", "oss"
TOOLS = [f"mcp__plugin_{PLUGIN}_oss__{t}" for t in ("oss_reply", "oss_send", "oss_peer_send", "oss_peer_reply", "oss_inbox")]


def binary():
    return "claude", ("--version",)


def adapter_spec(ctx):
    return {"adapter": "claude", "inbox": ctx.inbox, "reply": "tool"}


def marketplace_dir():
    return paths.home() / "marketplace"


def write(ctx):
    if files.DRY is not None:   # dry run: the plugin install and marketplace steps are only described by the caller
        files.json_set(ctx.workspace / ".claude" / "settings.local.json", ["permissions", "allow"], TOOLS,
                       ctx.manifest, replace=ctx.replace)
        return
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("claude is not on PATH; install Claude Code first")
    mk = marketplace_dir()
    if not (mk / ".claude-plugin" / "marketplace.json").is_file():
        raise RuntimeError(f"{mk} is not a marketplace; run `oss self-install` or `oss update` first")
    ctx.workspace.mkdir(parents=True, exist_ok=True)
    rc, out = run([exe, "plugin", "marketplace", "list"], cwd=ctx.workspace)
    if str(mk) not in out and not _marketplace_known(out):
        rc, out = run([exe, "plugin", "marketplace", "add", str(mk)], cwd=ctx.workspace)
        if rc != 0:
            raise RuntimeError(f"claude plugin marketplace add failed: {out[-300:]}")
    else:
        run([exe, "plugin", "marketplace", "update", MARKETPLACE], cwd=ctx.workspace)
    rc, out = run([exe, "plugin", "install", f"{PLUGIN}@{MARKETPLACE}", "--scope", ctx.scope], cwd=ctx.workspace)
    if rc != 0:
        raise RuntimeError(f"claude plugin install failed: {out[-300:]}")
    ctx.manifest.append({"type": "cmd", "what": "claude plugin", "cwd": str(ctx.workspace),
                         "undo": [exe, "plugin", "uninstall", f"{PLUGIN}@{MARKETPLACE}", "--scope", ctx.scope]})
    # Least privilege: pre-approve only the OSS tools, in the workspace's own settings file.
    files.json_set(ctx.workspace / ".claude" / "settings.local.json", ["permissions", "allow"], TOOLS,
                   ctx.manifest, replace=ctx.replace)


def _marketplace_known(listing):
    return any(line.strip().lstrip("❯ ").startswith(MARKETPLACE) for line in listing.splitlines())


def launch_argv(ctx, managed_allowlisted):
    """What `oss run claude` execs. Without a managed allowlist the dev-channel flag (and its one-time
    confirmation dialog, which oss never answers for you) is the only way a non-Anthropic channel loads."""
    flag = ["--channels", f"plugin:{PLUGIN}@{MARKETPLACE}"] if managed_allowlisted else \
           ["--dangerously-load-development-channels", f"plugin:{PLUGIN}@{MARKETPLACE}"]
    return ["claude", *flag]


def verify(ctx):
    exe = shutil.which("claude")
    out = []
    if not exe:
        return [("claude binary", False, "claude not on PATH")]
    rc, text = run([exe, "plugin", "list"], cwd=ctx.workspace)
    out.append(("plugin installed", rc == 0 and f"{PLUGIN}@{MARKETPLACE}" in text,
                f"{PLUGIN}@{MARKETPLACE} in `claude plugin list`" if rc == 0 else text[-120:]))
    allow = json.loads((ctx.workspace / ".claude" / "settings.local.json").read_text()) \
        if (ctx.workspace / ".claude" / "settings.local.json").is_file() else {}
    out.append(("tools pre-approved", set(TOOLS) <= set(allow.get("permissions", {}).get("allow", [])),
                "mcp__plugin_oss_oss__* in workspace settings.local.json"))
    return out


def managed_allowlisted():
    """True when the machine-wide managed settings allow our channel (so no dev-channel dialog)."""
    for p in ("/Library/Application Support/ClaudeCode/managed-settings.json", "/etc/claude-code/managed-settings.json"):
        d = paths.read_json(p, {}) or {}
        if d.get("channelsEnabled") and any(e.get("plugin") == PLUGIN and e.get("marketplace") == MARKETPLACE
                                            for e in d.get("allowedChannelPlugins", [])):
            return True
    return False
