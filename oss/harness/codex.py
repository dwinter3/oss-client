"""Codex: [mcp_servers.oss] in ~/.codex/config.toml (user scope: one identity per CODEX_HOME), or a project
.codex/config.toml, which Codex loads only when that project is trusted. Wake: the daemon's codex thread adapter."""
import json, re
from pathlib import Path

from .. import files
from . import etiquette, run, version_of

NAME, WAKE, DEFAULT_SCOPE, SCOPES = "codex", "thread-queue", "user", ("user", "project")


def binary():
    return "codex", ("--version",)


def adapter_spec(ctx):
    if not ctx.session:
        raise ValueError("codex needs --session <thread id> (the Codex thread the daemon should wake)")
    return {"adapter": "codex", "thread": ctx.session, "reply": "tool"}


def config_path(ctx):
    if ctx.scope == "project":
        return ctx.workspace / ".codex" / "config.toml"
    import os
    return Path(os.environ.get("CODEX_HOME") or ctx.user_home / ".codex") / "config.toml"


# Per-tool approval: `[mcp_servers.oss.tools.<tool>] approval_mode = "approve"` (modes auto|prompt|writes|approve),
# confirmed against codex 0.178.0's own config loader. Only the reply-class tools are ever pre-approved:
# oss_peer_send and any broad mode (default_tools_approval_mode, sandbox, approval_policy) are never set here.
APPROVE = ("oss_reply", "oss_send", "oss_peer_reply")
TOOL_APPROVAL_MIN = (0, 178, 0)
ONE_TIME = ("approve oss_reply once with \"Allow for this session\" in Codex's prompt "
            f"(pre-approval needs codex >= {'.'.join(map(str, TOOL_APPROVAL_MIN))})")


def _vtuple(text):
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def tool_approval_supported():
    v = _vtuple(version_of(*binary())[1])
    return v is None or v >= TOOL_APPROVAL_MIN


def body(ctx):
    env = ", ".join(f"{k} = {json.dumps(v)}" for k, v in ctx.env().items())
    out = f"[mcp_servers.oss]\ncommand = {json.dumps(ctx.shim)}\nargs = []\nenv = {{ {env} }}"
    if tool_approval_supported():
        out += "".join(f'\n[mcp_servers.oss.tools.{t}]\napproval_mode = "approve"' for t in APPROVE)
    return out


def write(ctx):
    files.toml_block(config_path(ctx), f"{ctx.name}", body(ctx), ctx.manifest, section="mcp_servers.oss")
    etiquette.write(ctx)


def approval_check(ctx, got):
    """Pre-approval is exactly the reply tools and nothing broader; older Codex gets the documented manual step."""
    tools = got.get("tools", {}) or {}
    approved = {t for t, c in tools.items() if isinstance(c, dict) and c.get("approval_mode") == "approve"}
    broad = got.get("default_tools_approval_mode") in ("approve", "auto") or bool(approved - set(APPROVE))
    if broad:
        return ("codex tool approval", False, "broader than oss_reply/oss_send: remove default_tools_approval_mode / extra tools approvals")
    if not tool_approval_supported():
        return ("codex tool approval", "ok", "this Codex has no per-tool approval: " + ONE_TIME)
    missing = {"oss_reply", "oss_send"} - approved
    if missing:
        return ("codex tool approval", False, f"not pre-approved: {', '.join(sorted(missing))}; run oss join --replace, or " + ONE_TIME)
    return ("codex tool approval", True, "only " + ", ".join(sorted(approved)) + " pre-approved")


def verify(ctx):
    p = config_path(ctx)
    try:
        import tomllib
        got = tomllib.loads(p.read_text())["mcp_servers"]["oss"]
    except (OSError, ValueError, KeyError):
        return [("codex config", False, f"{p}: [mcp_servers.oss] missing")]
    return [("codex config", got.get("command") == ctx.shim and got.get("env", {}).get("OSS_AGENT") == ctx.name,
             f"{p} [mcp_servers.oss]"), approval_check(ctx, got), etiquette.check(ctx)]
