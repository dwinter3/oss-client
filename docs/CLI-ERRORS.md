# Exit codes and error messages

How `oss` reports a problem. This is what the client does today; the examples are real output, copied from a run in a fresh temporary HOME, so every path is shown as `~/...`.

## Exit codes

| Code | Meaning | Examples |
|---|---|---|
| 0 | It worked. | A valid `oss join --dry-run` plan. `oss status` with nothing joined. `oss hydrate` that finds capture data but can use 0 records: it exits 0 and prints a warning on stderr (the run is valid, only empty). |
| 1 | It ran, but could not finish, or the environment is not ready. | A real `oss join` with no daemon config, or one whose `--daemon-config` file is missing. `oss hydrate --in DIR` where DIR holds no capture data. An agent that is not joined on this machine (a well-formed name that is not joined). |
| 2 | A usage error, or a plan that is not valid yet. | A mistyped command or an invalid choice. A bad or placeholder `--agent` name, for `join`, `leave`, `doctor`, `run` and `capture` alike. A dry run that is missing a required `--session` (the plan is still printed). A missing `--in` or `--workspace` directory for `oss hydrate`. |

There is no exit 3. `oss --help` states the same convention in one line.

## What an error message gives you

A usage error says what was wrong, then points the way out:

- **a did-you-mean** when something real is close (matched against the real commands or choices), and none when nothing is;
- a **`Run 'oss <command> --help'`** pointer;
- one short **example** for the commands that have one.

Words people type to add an agent (`agent`, `add`, `add-agent`, `agent-add`, `create-agent`, ...) are not commands. They get a hint that points at `oss join`, and exit 2. Nothing is written.

### A mistyped choice (exit 2)

```
$ oss capture --harness claude --out out --scope persnal
usage: oss capture [-h] --harness {claude,codex} --out OUT
                   [--scope {personal,team}] [--since SINCE] [--full]
                   [--agent AGENT] [--project PROJECT] [--workspace WORKSPACE]
                   [--plaintext]
oss capture: error: argument --scope: invalid choice: 'persnal' (choose from personal, team). Did you mean 'personal'? Run 'oss capture --help' for all options. Example: oss capture --harness claude --out my-records
```

### Trying to add an agent with a guessed command (exit 2)

```
$ oss agent-add sunny
oss: error: unknown command 'agent-add'. To add an agent, use: oss join --harness H --agent NAME (try --dry-run first). Example: oss join --harness claude --agent my-agent-name. Run 'oss join --help' for options.
Run 'oss --help' for commands, or 'oss <command> --help'.
```

### A bad agent name (exit 2)

A name is 2-48 characters of `a-z 0-9 _ -`, starting with a letter or digit. Placeholders copied from docs (`agent_name`, `your-agent`, `name`, ...) are refused in any case.

```
$ oss join --harness claude --agent "Bad Name"
oss: --agent must be 2-48 chars of a-z 0-9 _ - and start with a letter or digit
$ oss join --harness claude --agent agent_name
oss: --agent 'agent_name' is a reserved placeholder name (agent_name). Pick a specific name for this agent, for example lane-7 or review-bot.
```

## Previewing a join: `oss join --dry-run`

A dry run prints the plan and **never writes anything and never contacts the hub** (it does not register, claim or bind). It works before you have a daemon config, and before you have a session id.

With no daemon config yet, a valid plan is exit 0:

```
$ oss join --dry-run --harness claude --agent sunny
oss join (dry run): sunny on claude, wake=channel
  plan: harness claude, agent sunny, scope project, workspace ~/.oss/agents/sunny/workspace
  daemon config: none yet (created on first real join), so the hub host is not known; a real `oss join` reads it from bridged.json (--daemon-config PATH). A dry run never registers, claims or contacts the hub.
  would edit ~/.oss/agents/sunny/workspace/.claude/settings.local.json: set permissions.allow
  would install the oss plugin into Claude Code (project scope, workspace ~/.oss/agents/sunny/workspace)
  would write drop-in agents.d/sunny.json next to bridged.json
  would record the drop-in's sha256 in the manifest ~/.oss/state/dropins.json (the daemon loads only listed, unmodified drop-ins)
  would bind on the hub: token -> ~/.oss/agents/sunny/token
  would write ~/.oss/agents/sunny/agent.json
  no daemon config yet: bridged.json is created by the installer (curl … | sh, or `oss join --code XXXX` once available). Pass --daemon-config PATH once (it is remembered in ~/.oss/config.json) or set OSS_DAEMON_CONFIG.
  dry run: nothing was written (no changes made). Exit 0 means the plan is valid; a real join would run exactly this.
```

When the plan needs something you have not given, it still prints the whole plan, with a placeholder, and exits 2 until you pass it. Codex needs the thread to wake (`--session`):

```
$ oss join --dry-run --harness codex --agent sunny
oss join (dry run): sunny on codex, wake=thread-queue
  plan: harness codex, agent sunny, scope user, workspace ~/.oss/agents/sunny/workspace
  daemon config: none yet (created on first real join), so the hub host is not known; a real `oss join` reads it from bridged.json (--daemon-config PATH). A dry run never registers, claims or contacts the hub.
  would edit ~/.codex/config.toml: add the managed block oss:sunny
  would edit ~/.codex/AGENTS.md: add the managed block oss:etiquette-sunny
  would write drop-in agents.d/sunny.json next to bridged.json
  would record the drop-in's sha256 in the manifest ~/.oss/state/dropins.json (the daemon loads only listed, unmodified drop-ins)
  would bind on the hub: token -> ~/.oss/agents/sunny/token
  would write ~/.oss/agents/sunny/agent.json
  note: codex needs --session <thread id> (the Codex thread the daemon should wake); shown below as <your-session-id>
  no daemon config yet: bridged.json is created by the installer (curl … | sh, or `oss join --code XXXX` once available). Pass --daemon-config PATH once (it is remembered in ~/.oss/config.json) or set OSS_DAEMON_CONFIG.
  dry run: nothing was written (no changes made). This plan is not valid yet: codex needs --session <thread id> (the Codex thread the daemon should wake). Exit 2 until you pass it; everything else above is what a real join would do.
```

A real join (no `--dry-run`) with no daemon config is exit 1, and says what to do next:

```
$ oss join --harness claude --agent sunny
oss: no daemon config yet: bridged.json is created by the installer (curl … | sh, or `oss join --code XXXX` once available). Pass --daemon-config PATH once (it is remembered in ~/.oss/config.json) or set OSS_DAEMON_CONFIG.
  Next: oss join --harness claude --agent sunny --daemon-config PATH/TO/bridged.json
```

## `oss hydrate`: a wrong `--in`

A directory that does not exist is a usage error (exit 2), the same as a missing `--workspace`. A directory with no capture data is exit 1 and names the layout `hydrate` expects. Nothing is written in either case.

```
$ oss hydrate --harness claude --in missing --workspace proj
oss: --in missing: no such directory
$ oss hydrate --harness claude --in empty --workspace proj
oss: no capture data found in empty; did you mean the --out directory written by `oss capture`?
  Expected layout under --in: <scope>/<harness>/<type>/<yyyy>/<id>.json.enc, as written by `oss capture --out DIR`, with <type> memory.fact or convention. Nothing was written.
```

If the directory has capture data but 0 records can be used (unreadable objects, or records from the same harness, which are skipped unless `--include-own`), `hydrate` prints a warning with the same layout on stderr and exits 0.

## A deleted inbox key: `oss recover-key`

When a joined agent's inbox key is deleted and the inbox has bytes in it, nothing is delivered from them and no key is made on its own. `oss join` stops before it writes anything (exit 1):

> `oss join: inbox key removed; run `oss recover-key --agent NAME --yes`. The inbox was left untouched and nothing was changed.`

(NAME is the agent.) With no key and no marker, the text names the reason instead: "signed history but no key; run `oss recover-key --agent NAME --yes`" (a signed record is in the inbox) or "inbox too large to verify; run `oss recover-key --agent NAME --yes`" (a file over the 256 MiB scan cap); see INBOX-RECOVERY.md. The way back is `oss recover-key --agent NAME --yes`: it makes a new key that trusts no line already in the inbox and leaves the inbox files as they are. It is local only, with no prompt: without `--yes` it is exit 2 and does nothing.

```
$ oss recover-key --agent sunny
oss recover-key: this makes a new inbox key that trusts NO line already in the inbox (they stay on disk and are rejected). Add --yes to confirm; there is no prompt.
```

A missing `--agent` is exit 2 as well. When the key is usable, or cannot be replaced, it is exit 1: "oss recover-key: inbox key is present and usable: nothing to recover", "oss recover-key: inbox key cannot be replaced: <exception type>", "oss recover-key: inbox key could not be created". The log events and codes (`W_INBOX_KEY_RECREATE_REFUSED`, `E_INBOX_KEY_UNUSABLE`, `inbox-record-rejected` with `reason` `size`) are in [INBOX-SIGNING.md](INBOX-SIGNING.md); the procedure is in [INBOX-RECOVERY.md](INBOX-RECOVERY.md).

## A filesystem without hard links

A new inbox key is published with a hard link (so no reader ever sees a half-written key). Where the link fails with an error that means "no hard links here" (`EPERM`, `ENOTSUP`/`EOPNOTSUPP`, `ENOSYS`, `EXDEV`, `EMLINK`), key creation stops. There is no copy-and-rename fallback: no key and no marker is written and the temporary file is removed. Any other error (`EIO`, `EACCES`, `ENOSPC`, ...) is not reported this way. Put `OSS_HOME` on a local filesystem. The text names the error and the agent's directory; `EPERM` can also mean a protected directory, so it says so:

> `this filesystem does not support hard links (or a protected directory refused one), which inbox key creation needs (EPERM in ~/.oss/agents/NAME); put OSS_HOME on a local filesystem`

- **`oss join` (exit 1)** prints that text once, as the whole failure line: `oss join: <text>. Nothing was kept; fix this and run `oss join` again.` (one `oss join:` prefix; no `rolling back` tail, but the rollback still runs). Other join failures inside the rollback step print `oss join: <cause>; rolling back`, also once. The join is rolled back completely: the binding, the agent directory, `agent.json` and the token are gone, so the same `oss join` works on a filesystem that supports links.
- **`oss recover-key` (exit 1)** prints `oss recover-key: <text>`. The inbox files are untouched and no key is made; run it again once links work.

The event is `inbox-key-create-failed` (ERROR, `E_INBOX_KEY_CREATE_FAILED`, fields `reason` = `link-unsupported` and `errno`); see [INBOX-SIGNING.md](INBOX-SIGNING.md).

## How paths are shown

An error message shows a path **as you typed it**, or home-relative (`~/...`, `~/.oss/...`, or `$OSS_HOME/...` when you set a custom OSS home). It never shows the resolved absolute path, a temporary directory root or a `/private/...` prefix. For example, a bad `--daemon-config` is echoed as typed:

```
$ oss join --harness claude --agent sunny --daemon-config nope.json
oss: daemon config nope.json not found
```
