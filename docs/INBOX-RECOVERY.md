# Inbox key loss and recovery

What happens when an agent's inbox key (`~/.oss/agents/NAME/inbox.jsonl.key`) is deleted, and the one command that brings the inbox back. This page is about **re-creation**; the key file, legacy slots and events are on the inbox signing page (docs/INBOX-SIGNING.md, #112). Read from `oss/inbox_sig.py`, `oss/oss_mcp.py`, `oss/bridged.py` and `oss/cli.py`.

*Docs note: #112 had not merged when this was written, so this section lives in its own file; the lines to fold into INBOX-SIGNING.md are listed at the end.*

## The rule

**Never silently trust existing lines.** A key is made on its own only the first time (the one-time migration of an inbox from before signing, where the lines already there stay readable as legacy). A key that existed and is now gone is a *lost* key, and the code does not make a new one over lines it cannot vouch for: whoever could delete the key could also have appended lines, and recording the current files as legacy would accept them.

## How a lost key is told from a first key

Evidence that is not the key file:

1. **Two `keyed` markers** (mode 0600, no secret in them). They are written when a key is first made, and also the first time any reader finds a key that was made before the markers existed (or one marker is missing). One is `inbox.jsonl.keyed` beside the key. The other is **outside the agent's directory**: `~/.oss/inbox-keyed/<hash of the key path>`, which is where the agent-directory-wide delete (the key, its marker and everything beside them) does not reach. Either one makes a missing key a lost key. An inbox that does not sit under `agents/NAME/` has only the first.
2. **A signed record.** Any line carrying a `mac` field, in the inbox or in the pull inbox (the first 16 MiB of each is scanned), proves a key existed.

What an attacker who can write your files can still do (everything runs as your user, so this is not closable without a place the user's own processes cannot write; the daemon ledger is the same user's file too, so it was not used):
- delete the key, **both** markers and every line carrying a `mac` (or replace the inbox with unsigned lines): the next join looks like a first creation and trusts what is there;
- **plant a key file of their own**: a key that exists is used as it is, so the attacker can sign lines. That is the "same user can sign" limit of the inbox signing page, not new here.
The markers and the signed-record check cost one more step each and make the common case (delete the key, append lines) fail closed. Readers check the marker only (not the 16 MiB scan) on every read; the scan runs when a key is about to be created.

## What happens on a lost key

| Inbox and pull inbox | Result |
|---|---|
| Either file has bytes | **Refused.** No key is made, no legacy is recorded, both files are left byte for byte as they are. Nothing is delivered from them: the channel pump, the pull reader, `oss_inbox` (by id and list), `find_message` and the daemon's delivery check all stop with "inbox key was removed and is not re-created on its own...". `oss join` stops **before it writes anything** ("oss join: inbox key removed; run `oss recover-key --agent NAME --yes`. The inbox was left untouched and nothing was changed.", exit 1). One rate-limited line (`inbox-key-recreate-refused`, at most once a minute per inbox) names the agent and the recovery command, whichever of these meets the lost key first (creation, join, the pump, the pull reader, the daemon). |
| Both are empty or absent | A new key with `legacy: {}` is made, and `inbox-key-recreated` is logged. |

## Recover

```
oss recover-key --agent NAME --yes
```

Makes a new key that trusts **no** existing line (`legacy` is `{}`). The inbox and pull inbox are not touched: old lines stay on disk and are rejected (`unsigned`, or `bad-mac` for lines signed with the old key), new messages are signed with the new key and delivered. Without `--yes` it exits 2 and does nothing (there is no prompt). It refuses when a usable key exists (nothing to recover); a corrupt or loose key file is replaced. No network and no hub call. It logs `inbox-key-recovered` with the agent and the two file sizes (`inbox_bytes`, `pull_bytes`) and prints those sizes; the key is never printed.

## Missing key and marker

The case the sections above do not cover: the key file is gone **and** neither marker is there (`<inbox>.keyed` beside the key, or the one under `~/.oss/inbox-keyed/`). The key is then simply *absent*, not *lost*. What the readers do depends on whether the history carries a signed line (a top-level `mac`): the table below.

**What happens** (pinned by `tests/test_inbox_nomarker_readpath.py` and `tests/test_daemon_signed_check.py`; the table is for the three readers, the daemon's row follows it):

| Inbox history, key and both markers gone | `AB_INBOX_SIGNED` unset | `AB_INBOX_SIGNED=1` (a joined agent's readers) |
|---|---|---|
| (a) only unsigned lines | every reader delivers them | the pump, the pull reader and `oss_inbox` by id read nothing and say the key is missing ("inbox key is missing; re-run `oss join`") |
| (b) lines that carry a `mac` (a signed history) | **every reader refuses it like a lost key** (SEC-INBOX-READPATH-NOMARKER-02; nothing delivered, `oss recover-key` named) | as (a): the three readers stop |
| (c) both | **every reader refuses all of it** (one `mac` is enough) | as (a): the three readers stop |

The table is the channel pump, the pull reader (`oss_inbox` list) and `oss_inbox` by id. The daemon's delivery check has its own rule (next list). Two more facts from the same tests:

- With signing unset, a forged line appended after the key and markers were deleted is no longer delivered when the history carries a signed record (rows b and c); in an unsigned-only history (row a) it is still delivered like any other line, because nothing says a key ever existed. The signed-record scan runs when a key would be **created** (join, recover) and, since SEC-INBOX-READPATH-NOMARKER-02, on the read path whenever the key is absent.
- **The daemon's delivery check now fails closed (SEC-DAEMON-SIGNED-CHECK-01).** Its `has`/`where`/`pulled` used to count any id-bearing line as delivered when there was no key at all, so a forged line carrying a real message id made the daemon skip injecting the real message. Now, with no key file and no marker: a **signed agent** (`ClaudeChannel(signed=True)`, from the spec's `inbox_signed`, the same setting the shim exports to the readers as `AB_INBOX_SIGNED`; the daemon does not read the environment variable itself) counts **nothing** as delivered, and so does an agent not marked signed whose inbox or pull inbox **carries a line with a `mac`** (a key existed). Either way it logs `inbox-key-unusable` (at most once per 60 s per text, then with `suppressed`; the lost-key case, with a marker, also logs `inbox-key-recreate-refused`). The daemon then does **not** skip the message: `inject` refuses to write (the missing-key or lost-key error), nothing is appended, and the daemon's existing inject-failed path holds the message and retries it (bounded by its attempt limit). A legacy unsigned inbox with no signed record is unchanged: its lines still count, with no log line.
- Nothing is written by a reader in any of these cases: no key, no marker, no change to either inbox file, and no `inbox-key-recreate-refused` line (that event needs a marker or a mac seen when a key is made).

**The rule that applies.** The lead's rule, verbatim: *"A missing key and marker alone cannot establish that an inbox was always unsigned. For signed or ambiguous histories, require fail-closed reads and explicit recovery. Have QA review legacy compatibility before any runtime change."* So an inbox with no key and no marker is **not** proof that it never had one: an attacker who deleted the key, both markers and (if they cared) the `mac` fields looks the same as an inbox from before signing existed, and today's readers accept it as such.

**Recovery, today.** The same command works whether the key is lost or merely absent:

```
oss recover-key --agent NAME --yes
```

It makes a key that trusts **no** existing line and leaves both inbox files as they are (tested for a keyless, markerless, mixed history: the old lines are rejected afterwards, a new message is delivered). To keep a message you still need, **copy it out first**: read the line you want from `~/.oss/agents/NAME/inbox.jsonl` (or `inbox.pull.jsonl`) and save it somewhere else, because after recovery every old line is rejected, including your own and including ones the old key signed. Do not edit the inbox files in place; recovery needs them untouched.

**Phase 2 (done: SEC-INBOX-READPATH-NOMARKER-02).** With no key and no marker and signing **not** required, the channel pump, the pull reader (`oss_inbox` list and the hook) and `oss_inbox` by id now apply the daemon's evidence test: a **top-level `mac` key** on a line of the inbox or the pull inbox means a key existed. They then refuse exactly like a lost key: nothing is delivered, the error is "inbox key removed; run `oss recover-key --agent NAME --yes`", and one rate-limited `inbox-key-recreate-refused` line names that command. An inbox with only unsigned lines is unchanged (still delivered). With `AB_INBOX_SIGNED=1` nothing changed: a missing key stops every reader, whatever the history.

**The evidence scan** (`_carries_mac` in `oss/inbox_keyfile.py`) runs only when the key is absent. It reads the **whole file** (the inbox and the pull inbox, in 1 MiB chunks, in linear time: about 0.2 s per 20 MiB), so a signed line is found wherever it sits: after a long legacy prefix, or in the middle of a large file. It parses only lines that contain the bytes `mac`, skips a line over 262,144 bytes (the record cap) unparsed, and requires `mac` as a key of the line's top-level JSON object, so a message whose text mentions "mac" is not evidence. The answer is cached per (path, inode, size, mtime), so a poll loop or the daemon does not rescan an unchanged file (an append rescans once).

**The hard cap.** A keyless, markerless inbox or pull inbox **larger than 256 MiB** (`MAC_SCAN_HARD_CAP`) is not scanned: it cannot be checked, so it is treated as **ambiguous** and refused exactly like a signed history (same "inbox key removed; run `oss recover-key --agent NAME --yes`" text), with one log line `inbox-key-scan-refused` (`reason` `too-large`, the file name, its size and the cap) per file state. A legacy inbox that large without a key is therefore refused until `oss recover-key`: **copy the messages you need out first; `oss recover-key` trusts no old line** (every old line is rejected afterwards).

**Three refusal texts (OC-INBOX-EVIDENCE-TEXT-01).** Every reader (the channel pump, the pull reader, `oss_inbox` list and by id and its tool answer), the daemon's delivery check (`inbox-key-unusable`) and `oss join` name the reason, and all three name the same command. Each is about 67 characters with a short name and at most 111 with the longest agent name (48 characters); log fields keep up to `KEYLOG_TEXT_MAX` = 160 characters, so the command is never cut in a log line (the 80-character cut they had before is gone). NAME is the agent.

| Case | Text |
|---|---|
| A key that existed and was deleted (its marker is present) | `inbox key removed; run \`oss recover-key --agent NAME --yes\`` (unchanged) |
| No key and no marker, but a signed record (a top-level `mac`) is in the inbox or the pull inbox | `signed history but no key; run \`oss recover-key --agent NAME --yes\`` |
| No key and no marker, and a file over the 256 MiB scan cap (cannot be checked) | `inbox too large to verify; run \`oss recover-key --agent NAME --yes\`` |

If a file is over the cap and another carries a signed record, the "signed history" text is used. The `inbox-key-recreate-refused` event keeps its name and fields; for the two keyless cases it also carries `why` (`signed` or `too-large`). The 60 s rate limit applies per text, so a change of reason is logged at once.

**Recovery** is unchanged and local: `oss recover-key --agent NAME --yes` (copy out any line you need first: every old line is rejected afterwards).

## Events

| Event | Level | `error_code` | Fields |
|---|---|---|---|
| `inbox-key-recreate-refused` | WARN | `W_INBOX_KEY_RECREATE_REFUSED` | `agent`, `recover` (the command); `why` (`signed` or `too-large`) when there was no marker |
| `inbox-key-scan-refused` | WARN | `W_INBOX_KEY_SCAN_REFUSED` | `reason` (`too-large`), `file` (the file name), `bytes` (its size), `cap` (256 MiB) | an inbox or pull inbox over the scan cap, with no key and no marker, cannot be checked for signed records and is refused like a signed history (once per file state) |
| `inbox-key-recreated` | INFO | none | `agent` |
| `inbox-key-recovered` | INFO | none | `agent`, `inbox_bytes`, `pull_bytes` |
| `inbox-key-unusable` | ERROR | `E_INBOX_KEY_UNUSABLE` | `error` (one of the three texts above, with the agent named, when a reader hits it) |

## Gaps

- `oss status` and `oss doctor` report no inbox key state today, so nothing was added to them; a lost key shows in the log lines above and in the join/recover output.
- A reader of a machine whose key is missing, with **no** marker and no `AB_INBOX_SIGNED=1`, still reads as before; see "Missing key and marker" above for what is pinned and what is planned.
- The two checks above are the whole of the evidence (see the attacker note).
- Lines already on disk when recovery runs are never delivered, even your own old ones; to keep one, copy it out before.

## Lines for docs/INBOX-SIGNING.md (once #112 has merged)

- In "Who rotates it": replace "A new key records the inbox and pull files as they are at that moment as the new legacy prefix" with "A key that existed is not re-created over a nonempty inbox: see docs/INBOX-RECOVERY.md; the way back is `oss recover-key --agent NAME --yes`, which trusts no existing line."
- In the events table add `inbox-key-recreate-refused`, `inbox-key-recreated` and `inbox-key-recovered` as in the table above.
