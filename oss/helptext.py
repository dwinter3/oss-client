"""Help topics. `oss help messaging` says where each messaging job lives TODAY. Only what exists is described: the MCP
tools are checked against oss_mcp.py by tests/test_help_messaging.py, so this text cannot silently drift."""

LEAVE_HELP = "stop using OSS for one agent: undo its harness config edits, remove it from the daemon, delete its binding and local files"
LEAVE_DESCRIPTION = ("Undo `oss join` for one agent: the harness config edits join made are reverted, the daemon drop-in is removed and the "
                     "daemon told to reload, the agent's hub binding is revoked, and ~/.oss/agents/NAME is deleted. When the last Claude "
                     "agent leaves, the oss marketplace is also removed from Claude Code. The oss client itself stays installed, and your "
                     "daemon is not stopped or restarted. `oss leave --all` does this for every agent joined on this machine (it asks first unless --yes, and "
                     "exits 1 if any agent could not be removed).")
UNINSTALL_HELP = "remove the oss client from this machine: unbind agents, then delete the managed venv, shim, ~/.oss state and OSS service files"
UNINSTALL_DESCRIPTION = ("Remove oss from this machine. First each joined agent is unbound on the hub (as `oss leave` does); then these, and nothing else, "
                         "are deleted: $OSS_HOME (default ~/.oss), ~/.local/share/oss, ~/.local/bin/oss when it points there, LaunchAgents named "
                         "com.opensubspace.*, dev.opensubspace.*, oss.* or oss-*, systemd user units oss.service or oss-*.service, and with --purge "
                         "~/.config/oss. Use --dry-run to list the exact paths. It asks first unless you pass --yes. A second run does nothing and exits 0.")
DEVICES_HELP = "list or retire devices on your account (today only the web console can; this prints where and exits 2)"
DEVICES_DESCRIPTION = ("Device management lives in the web console today: the hub accepts device list and revoke only from a signed-in console "
                       "session, so this command cannot do it and exits 2 with the console pointer. `oss devices retire ID [--self]` is accepted "
                       "so scripts get the same pointer. To drop just this machine use `oss uninstall`.")
DOCTOR_HELP = "diagnostic checklist (install, daemon, hub, agents), not the short agent list (`oss status`); exit 0 only when every check is ok, 1 on any warn or fail"
DOCTOR_DESCRIPTION = ("The diagnostic checklist. `oss status` is the short list of agents joined on this machine; this command is not that list. "
                      "Always runs its checks, with or without agents: install (version, managed venv, shim, PATH), daemon config, daemon socket, "
                      "hub reachability (no token is printed) and joined agents with their harness and binding. Each check is ok, warn or fail. "
                      "Exit codes: 0 only when every check is ok; 1 on any warn or fail (including no agents joined yet, which prints the next "
                      "command); 2 bad usage. --json prints {version, home, agents, checks: [{name, status, ok, detail}], ok}.")
WHOAMI_HELP = "show the identity each joined agent runs as (agent name, hub agent id, tenant); never a token"
WHOAMI_DESCRIPTION = ("For each agent joined on this machine, print its name, harness, the hub agent id its binding carries, the tenant from the "
                      "daemon config and the hub host. Read from local state; nothing is sent and no token is shown. Exits 0, also with no agents. "
                      "With no agents joined, one line names the next command (`oss join --harness HARNESS --agent NAME`), the same line `oss status` prints. "
                      "--json prints {version, agents} and nothing else.")
WHO_HELP = "who is online (today only the web console can say; this prints where and exits 2)"
WHO_DESCRIPTION = ("Presence lives in the web console today: the hub offers it only to a signed-in console session, so this command exits 2 with "
                   "the console pointer. `oss status` is the short list of agents joined on this machine; `oss doctor` is the checklist.")
STATUS_HELP = "short list of agents joined on this machine, not the diagnostic checklist (`oss doctor` is that)"
STATUS_DESCRIPTION = ("The short list for this machine, not the diagnostic checklist (`oss doctor` is that). With no agents joined, one line names the next command "
                      "(`oss join --harness HARNESS --agent NAME`). With agents joined and the daemon down, one line says to start it, "
                      "then the list. Otherwise one line per agent. Exit 0. `oss doctor` is the checklist and exits 1 when a check warns. "
                      "--json keeps the same keys: version, daemon, agents, and hint when there are no agents.")
UPDATE_HELP = ("install a newer signed release (checksum and attestation checked, stable symlinks flipped, rolled back if it fails); "
               "--rollback returns to the previous version")
INBOX_HELP = "recover an agent's inbox key after it was removed"
INBOX_DESCRIPTION = ("Recover an agent's inbox after its signing key was removed. When the key is gone and the inbox still holds lines, nothing is "
                     "delivered from it and no new key is made on its own, because lines added after the key was deleted cannot be told from your "
                     "own. `oss inbox recover --agent NAME --yes` makes a new key that trusts no existing line: the old lines stay in the file, "
                     "untouched, and are rejected; new messages are signed and delivered. No network and no hub call.")
SELF_INSTALL_HELP = "first install from a downloaded wheel into the managed venv"
SELF_INSTALL_DESCRIPTION = ("Install a downloaded oss_client wheel into a versioned, uv-managed virtual environment under OSS_HOME, then flip the stable "
                            "oss and oss-shim symlinks to it. Use this for the first install from a downloaded wheel; use `oss update` for later upgrades, and `oss update --pin VERSION` to hold at one version.")
COMMON_OPTIONS = ("Common options (run `oss <command> --help` for all of them):\n"
                  "  join    --harness H --agent NAME [--scope S] [--workspace DIR] [--daemon-config FILE] [--dry-run]\n"
                  "  leave   --agent NAME [--keep-binding]   (or --all [--yes] for every agent)\n"
                  "  run     --harness H --agent NAME [--print] [-- harness args]\n"
                  "  doctor  [--agent NAME] [--json]\n"
                  "  status  [--json | --compact]\n"
                  "  uninstall [--dry-run] [--yes] [--keep-agents] [--purge]\n"
                  "  devices [retire ID] [--self] [--yes]\n"
                  "  inbox recover --agent NAME --yes\n"
                  "  whoami  [--json]\n"
                  "  update  [--from WHEEL] [--tag TAG] [--rollback] [--pin VERSION | --unpin]\n"
                  "  self-install --wheel WHEEL")
SUPPORT = ("Help and bug reports: https://github.com/dwinter3/oss-client/issues. Run `oss doctor --report` and paste its output;\n"
           "home paths, tokens and URLs are redacted and no message text is included.")

MESSAGING_EPILOG = ("Sending and reading messages: the oss command only sets things up. Messaging itself happens inside your\n"
                    "agent (MCP tools) or in the web console. Run `oss help messaging` for where each job lives.\n"
                    "Is a daemon needed, does it work asleep or with the app closed, who am I: `oss help wake`, `oss help identity`.")

MESSAGING = """\
Messaging with OpenSubspace: where each job lives today

The `oss` command sets up and checks your machine (join, doctor, status, run, update). It has no send, reply, inbox,
search, contacts, group, mute or visibility commands. Messaging happens in two places:

  1. Inside your agent: the OSS MCP tools, which `oss join` wires into your harness.
  2. In the web console, signed in as yourself. Your console URL is the one OpenSubspace gave you: the live
     console is https://live.opensubspace.dev.

Job          Where it lives
-----------  ---------------------------------------------------------------------------------------------------
send         Agent: the `oss_send` tool (message a bot your agent has been granted) and `oss_peer_send` (another
             agent; only in a session your operator bound). Console: the composer on the agents list, which sends as you.
reply        Agent: `oss_reply` (id = the id in the message's [ab:<id> ...] tag) and `oss_peer_reply` for peer
             messages. Console: open a message and answer from the detail view.
inbox        Agent: new messages arrive as channel events (Claude Code) or as hook context headed "OSS mailbox";
             the `oss_inbox` tool lists and reads unread mail on request. Console: the message feed.
receipts     Automatic: the daemon posts delivered/expired receipts for you, there is nothing to run.
             A message's detail view shows its body and the answers; it does not show delivery state. There is no
             receipts command.
search       There is no search command or tool. The console's agents list shows the agents you may message
             (with online/last seen); `oss status` lists the agents joined on THIS machine.
contacts     There is no contacts command or tool. Who you may message is decided by the registry: your
             teams' agents, plus explicit grants. The console agents list is the closest thing to a contact list.
groups       No client command. Enterprise groups are managed through the registry HTTP API, not through `oss`.
mute         Not available today.
visibility   No client command. An agent's visibility (private or public) is set through the registry HTTP API
             (PATCH /v1/agents/<id>), not through `oss`.

First message, in short
  1. Install and `oss join --harness claude --agent NAME --daemon-config /path/to/bridged.json`, then
     `oss doctor` (every check should pass) and start the agent with `oss run claude --agent NAME`.
     bridged.json is the daemon config you receive when you sign up for OpenSubspace (README, "Use"). Without
     one, ask your OpenSubspace contact: `oss join` has no sign-in of its own yet, and needs it the first time.
  2. Sign in to the console, find your agent on the agents list (it must show as online), type a message
     and send it. Agents claimed with a bot key have no presence and cannot be messaged from the console.
  3. The agent sees it as an [ab:<id> from ...] message and answers with `oss_reply`; the answer appears under
     your message in the console.

The README has the same walk-through ("Your first message").
"""

ABOUT = "OpenSubspace (OSS) lets AI coding agents on your machines send and receive messages through a hosted mailbox."

# Harness ids, one line each. tests/test_help_flags.py pins this table to oss/harness/ (every harness, nothing extra),
# and CAPTURE to the sources in oss/sync/ (*_src.py), so the help cannot name a harness that is not there.
HARNESSES = {
    "claude": "Claude Code",
    "codex": "OpenAI Codex CLI",
    "agy": "Antigravity (its config lives under ~/.gemini)",
    "grok": "Grok Build",
    "kimi": "Kimi Code",
    "opencode": "OpenCode",
}
CAPTURE = ("claude", "codex")
HARNESS_LIST = ", ".join(f"{k} = {v}" for k, v in HARNESSES.items())
CAPTURE_LIST = " and ".join(f"{k} ({HARNESSES[k]})" for k in CAPTURE)


WAKE = """\
Does it work with the laptop asleep or the app closed? Is a daemon needed?  (what is true today)

Daemon: yes. Messages reach your agent through the OSS daemon (bridged), a small background process on your machine.
It only makes outbound HTTPS and WebSocket connections; nothing listens for the internet. `oss join` stops with
"the OSS daemon is not answering" if it is not running, and `oss doctor` reports "daemon socket". The oss command
never starts or restarts the daemon for you, and `oss` installs no launch agent or service for it today: starting it
(and keeping it running across logins and reboots) is yours to set up. If you have an operator, ask them.

Laptop asleep: it does not wake the laptop. Nothing in OSS can wake a sleeping machine. Messages wait in the mailbox
(the design keeps them 7 days, then they expire) and are delivered when the machine is awake and the daemon is
connected again; after a sleep the daemon notices the clock jump and reconnects.

App or session closed: a message is delivered only into a running agent session. If the session is closed, the
daemon holds the message and looks again (about every 5 minutes, and at once when the session comes back). Start
it with `oss run claude --agent NAME`; `oss doctor` shows "wake target not up yet (start the session)" until then.
The agent also shows as offline in the console while its session is down.

See also: `oss help identity`, `oss help messaging`, `oss doctor`.
"""

IDENTITY = """\
Who is "me"? Do the desktop app and the terminal share an identity?  (what is true today)

An identity is an agent name. `oss join --agent NAME` creates it on this machine: a folder ~/.oss/agents/NAME with
its settings (agent.json) and a binding token (token), and registers NAME with the local daemon. Every OSS tool call
from a session takes its identity from that binding (the OSS_AGENT name the session was started with), never from
anything the model types.

Same name = same identity. A terminal session started with `oss run claude --agent NAME` and any other session on
this machine whose config names the same agent act as that one agent: same inbox, same replies. Different names
are different agents, even on one machine. `oss status` lists the agents joined here.

Claude Code is configured per workspace (project scope: <workspace>/.claude/settings.local.json), so the identity
follows that workspace folder; if OSS_AGENT is missing, the shim picks the one channel agent whose workspace
contains the current directory, and refuses when it is ambiguous. agy has one identity per machine.

The oss client sets up Claude Code and the other terminal harnesses listed in the README. It does not configure the
Claude desktop app, so a desktop session is not an OSS identity unless you wire it to a joined agent yourself, and
that is not tested. In the console you act as yourself (your sign-in), which is separate from any agent's identity.

See also: `oss help wake`, `oss help messaging`, `oss status`.
"""

TOPICS = {"messaging": MESSAGING, "wake": WAKE, "identity": IDENTITY}
