"""One module per harness: wake mechanism, adapter spec, config writer, verify. Same interface for all:

    NAME, WAKE, DEFAULT_SCOPE, SCOPES
    adapter_spec(ctx)   -> daemon drop-in (what wakes this harness when mail arrives)
    write(ctx)          -> idempotent config edits, recorded in ctx.manifest
    verify(ctx)         -> list of (check, ok, detail) using the harness's own tooling where it has some
    binary()            -> executable name, version_args
"""
import json, os, shutil, subprocess
from pathlib import Path

from .. import paths


class Ctx:
    """Everything a writer needs for one agent. `home` is the OSS home; `user_home` the harness config root."""

    def __init__(self, name, harness, scope, workspace, session=None, manifest=None, user_home=None, replace=False):
        self.name, self.harness, self.scope = name, harness, scope
        self.workspace = Path(workspace)
        self.session = session
        self.manifest = manifest if manifest is not None else []
        self.user_home = Path(user_home or os.path.expanduser("~"))
        self.replace = replace
        self.shim = str(paths.shim_path())
        self.agent_dir = paths.agent_dir(name)
        self.inbox = str(self.agent_dir / "inbox.jsonl")

    def pin(self):
        """This agent's identity pin (SEC-AGENT-PIN), minted by `oss join` into an owner-only file; "" before the first join."""
        try:
            p = self.agent_dir / "pin"
            return p.read_text().strip() if p.is_file() and not p.is_symlink() else ""
        except OSError:
            return ""

    def env_prefix(self):
        """`OSS_AGENT=x OSS_AGENT_PIN=y ` for harnesses whose config is a command string."""
        return " ".join(f"{k}={v}" for k, v in self.env().items() if k in ("OSS_AGENT", "OSS_AGENT_PIN")) + " "

    def env(self):
        e = {"OSS_AGENT": self.name}
        if self.pin():
            e["OSS_AGENT_PIN"] = self.pin()
        if os.environ.get("OSS_HOME"):
            e["OSS_HOME"] = str(paths.home())
        return e


def inbox_spec(ctx):
    """The drop-in spec of every harness that is woken through an inbox file: signed records (SEC-INBOX-HMAC)."""
    return {"adapter": "claude", "inbox": ctx.inbox, "reply": "tool", "agent": ctx.name, "inbox_signed": True}


def run(argv, cwd=None, timeout=60):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def version_of(binary, args=("--version",)):
    exe = shutil.which(binary)
    if not exe:
        return None, None
    try:
        rc, out = run([exe, *args], timeout=20)
    except Exception:  # noqa: BLE001
        return exe, None
    return exe, (out.splitlines() or [""])[0][:80]


def registry():
    from . import agy, claude, codex, grok, kimi, opencode
    return {m.NAME: m for m in (claude, opencode, agy, codex, grok, kimi)}
