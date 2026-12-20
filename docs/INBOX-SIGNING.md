# Inbox signing (oss-client)

Operator page for the signed inbox: what the key file is, how unsigned old lines are still read, what revokes that, and what the logs say. Everything here is read from this repo: `oss/inbox_sig.py` (the one signer and the legacy rules), `oss/oss_mcp.py` (`Verifier`, the channel pump, the pull reader) and `oss/bridged.py` (`ClaudeChannel`, the daemon's writer and delivery check). Nothing below is a real key, inode or digest; the example uses obvious fakes. Paths are home-relative.

## What is signed, and who checks it

The daemon (`ClaudeChannel`) appends one JSON object and a newline per message, to the agent's inbox (`~/.oss/agents/NAME/inbox.jsonl`) or, when the session cannot take channels, to the pull inbox beside it (`inbox.pull.jsonl`). Each record has a `mac`: HMAC-SHA256, 64 lowercase hex characters, over the compact JSON array

`["oss-inbox-v1", id, from, to, text, at, seq]`

`id`, `from`, `to` and `text` must be strings, `at` a number and `seq` an integer (a bool is neither). The key is not in the record.

Readers that verify before they deliver:

- the channel pump (`oss_mcp.py`), before it emits a channel notification;
- the pull reader (`oss_inbox`, the hook and the monitors, same file), before a message is shown or marked read;
- the daemon's delivery check (`ClaudeChannel.has` / `where`), so a forged line carrying a future message id does not count as already delivered.

A record with a `mac` that does not verify is dropped with reason `bad-mac`. It also fails when its `to` is non-empty and differs from the reader's agent (`AB_AGENT` for the pump, the agent name for the daemon). A line that is not a JSON object is `malformed`. A record with no `mac` is `unsigned` unless the legacy rule below lets it through.

## The key file

- **Where:** `<inbox>.key`, beside the inbox: `~/.oss/agents/NAME/inbox.jsonl.key`.
- **Format** (version 1; any other `v`, or a key that is not 32 bytes, is corrupt):

```json
{"v": 1, "key": "<64 hex characters, FAKE EXAMPLE: 0000...0000>", "created": 1700000000.0,
 "legacy": {"inbox": [1234, 4096, "<sha256 hex of those bytes>"], "pull": [1235, 0, "<sha256 hex>"]}}
```

`created` is unix seconds (a float). `legacy` maps a role (`inbox` or `pull`) to a slot; a role with no file at creation has no slot.
- **Permissions:** it must be a regular file, owned by the reading user, with no group or other bits (0600), and not a symlink. A file that is none of those is unusable, not "absent". The directory is created mode 0700.
- **Who creates it:** `oss join` (for a harness that signs, `inbox_signed` in its spec) calls `ensure_inbox_key`: 32 random bytes, mode 0600, `O_NOFOLLOW`, written to a temporary file and published with a hard link, so a reader never sees a half-written key (this needs a filesystem that supports hard links: keep `OSS_HOME` on a local filesystem. There is deliberately no copy-and-rename fallback, which could leave a half-written key visible; on a filesystem without hard links key creation fails closed, see `inbox-key-create-failed` below). The daemon's adapter does the same on first use for any adapter that is not marked signed (the upgrade path). If two writers race, the loser reads the winner's file. Before it writes anything, a join of a signing harness checks for a lost key (see "Who rotates it" below) and stops with the recovery command.
- **Who rotates it:** nothing does on its own, and there is no rotate command. `oss join` again keeps an existing key. A key that **existed before** (its `<inbox>.keyed` marker, the second marker under `~/.oss/inbox-keyed/`, or any signed record in the inbox or pull inbox proves it) is **not re-created over a nonempty inbox**: no key is made, no legacy slot is recorded, the files are left as they are, and the readers, `oss join` and the daemon refuse to deliver from them. The explicit way back is `oss recover-key --agent NAME --yes`, which makes a new key that trusts **no** line already in the inbox (old lines stay on disk and are rejected; copy out any you need first). With both files empty or absent a new key is made on its own and `inbox-key-recreated` is logged. Only the very first key for an inbox records the files that are already there as the legacy prefix (next section). The whole procedure, evidence and limits are in [INBOX-RECOVERY.md](INBOX-RECOVERY.md). That includes a key that is simply gone with no marker: a signed record in the inbox or pull inbox is enough evidence, and every reader and the daemon refuse ("Missing key and marker" there). `oss leave` removes the whole agent directory, key included.
- **How the evidence for "a key existed" is found:** with no key and no marker, a reader scans the inbox and the pull inbox for a signed record (a top-level `mac`) over the **whole file**, up to a 256 MiB cap; a larger file cannot be checked and is refused as ambiguous. Details and recovery: INBOX-RECOVERY.md "Missing key and marker".
- **Where it goes:** nowhere. It is read from disk by the daemon and the readers on this machine; it is not sent to the hub, put in a harness config, or logged. Its hex is never changed by any later rewrite (the rewrite code aborts if it would be).

## Legacy slots: reading lines written before signing

A joined agent whose inbox already had lines when the key was created must still see them. The key's `legacy` slot records that prefix:

- **Three items, `[inode, size, digest]`** (written by current code): `size` is the file length at creation and `digest` covers bytes `[0, size)`.
- **Two items, `[inode, size]`** (older keys): no digest. It still loads; see the upgrade step.

An **unsigned** record (no `mac`) is delivered only when all of these hold: the reader has the key's file path and the file size to check against (otherwise it is `unsigned`); the file's inode is the slot's inode; the record's last byte, newline included, is at or before `size`; for a three-item slot, the digest of `[0, size)` still matches (an empty digest never matches); and the role has not been revoked. A record that starts inside the prefix but ends after it is not legacy. Signed records never need the allowance. A digest mismatch does not revoke the slot: the unsigned record is rejected and the slot stays, so restoring the original bytes makes it match again.

The digest of a prefix: up to and including 1 MiB, SHA-256 of the whole prefix. Longer, SHA-256 of `b"e"`, the size as 8 big-endian bytes, the first 64 KiB and the last 64 KiB. The middle of a prefix over 1 MiB is not covered (see limits).

## Revocation: what happens to old lines

The role's slot is removed (in the process, and written back to the key file when the process owns it, so a restart does not bring it back) when:

- the inbox is a different inode than the slot's, or is shorter than the recorded `size`;
- the reader's cursor no longer fits the file (another inode, offset past the end, or different first bytes under the same inode: a truncate and refill, or a reused inode number): the pump logs `channel-inbox-replaced`, the pull reader `pull-inbox-replaced`, restarts at offset 0 and revokes that role;
- the cursor file cannot be trusted at all (a symlink, another user's, group- or world-accessible, or corrupt): that reader starts at 0 with the legacy allowance off for the role (`channel-cursor-unusable` / `pull-cursor-unusable`, field `reason`). A message already shown can be shown again (at-least-once).

After a revoke every unsigned line is `unsigned`. Old **signed** lines keep verifying while the key is unchanged.

## The upgrade trust step

A two-item slot becomes `[inode, size, digest]` at the first look by a process that owns the key (the daemon, the shim, the monitors): under an exclusive lock on the key file, with the inode still matching and the file at least `size` bytes, the digest of those bytes is written (atomic, mode 0600, key unchanged) and `inbox-key-legacy-upgraded` is logged once with `role`. **That first look trusts whatever bytes are in the file at that moment**, the same trust the two-item slot already gave, because nothing could check them before. So upgrade while the inbox is quiet. If the file was shrunk or replaced before the first look, the slot is dropped, not blessed. A process that does not own the key (another user, a loose file, a symlink) never rewrites it and keeps the two-item rule in that process only; if another reader already upgraded it, it uses that digest. A restart of a non-owner loads the on-disk slot again.

## Events a reader emits

One JSON line on stderr per event: `t`, `event`, `level`, `component` (`oss-mcp` for the pump and pull reader, `bridged` for the daemon) and, for WARN and ERROR, `error_code` = `E_` (ERROR) or `W_` (WARN) plus the event name in capitals, non-alphanumerics as `_`, cut at 40 characters. A line carries no key, no message text or id and, for these events, no path.

| Event | Level | `error_code` | Fields | Meaning |
|---|---|---|---|---|
| `inbox-record-rejected` | WARN | `W_INBOX_RECORD_REJECTED` | `reason` (`bad-mac`, `unsigned`, `malformed`, `size`), `offset`; the daemon also logs `file` (the file name) | a record was dropped. `oss_inbox` with an id logs it exactly as the list path does (same event, level, component and fields) and still answers "no message", so the caller learns nothing about the rejection |
| `inbox-key-unusable` | ERROR | `E_INBOX_KEY_UNUSABLE` | `error` (the message, cut at `KEYLOG_TEXT_MAX` = 160 characters: room for every refusal text with the longest agent name, 48 characters); in the pump and the `oss_inbox` tool also `suppressed` | the key is missing while required (`AB_INBOX_SIGNED=1`, set from `agent.json` by the shim), removed (a lost key, text below), unreadable, not an owner-only regular file, or corrupt; nothing is consumed until it is usable again. The **channel pump** and the **`oss_inbox` tool** (list and by id) each log it at most once per 60 s per inbox for the same text, and the next line carries `suppressed` = how many were held back; a different text logs at once, and a successful read resets the count. The tool's answer to the caller is the same every time; only the log line is limited. The daemon's delivery check (`ClaudeChannel`) is not limited: it logs the line (first 80 characters) each time it scans and finds the key unusable |
| `inbox-key-create-failed` | ERROR | `E_INBOX_KEY_CREATE_FAILED` | `reason` (`link-unsupported`), `errno` (the name, e.g. `EPERM`) | the hard link that publishes a new key failed with an errno that means "no hard links here" (`EPERM`, `ENOTSUP`/`EOPNOTSUPP`, `ENOSYS`, `EXDEV`, `EMLINK`): no key and no marker was made and the temp file was removed. Any other error (`EIO`, `EACCES`, `ENOSPC`, ...) is not logged this way and is raised as it is. Logged by whichever process tried to create the key (`bridged` component: `oss join`, `oss recover-key`, the daemon) |
| `inbox-key-recreate-refused` | WARN | `W_INBOX_KEY_RECREATE_REFUSED` | `agent`, `recover` (the command); `why` (`signed` or `too-large`) when no marker proves the key existed | a key that existed is gone and an inbox file has bytes: nothing was created or delivered. Rate-limited to once per 60 s per key; logged wherever the lost key is first met (creation, join, the readers, the daemon) |
| `inbox-key-scan-refused` | WARN | `W_INBOX_KEY_SCAN_REFUSED` | `reason` (`too-large`), `file` (the file name), `bytes` (its size), `cap` (256 MiB) | an inbox or pull inbox over 256 MiB, with no key and no marker, cannot be checked for signed records, so every reader and the daemon refuse it like a lost key; see INBOX-RECOVERY.md "The hard cap" |
| `inbox-key-recreated` | INFO | none | `agent` | the key was gone but both inbox files were empty or absent, so a new key with no legacy slot was made |
| `inbox-key-recovered` | INFO | none | `agent`, `inbox_bytes`, `pull_bytes` | `oss recover-key --agent NAME --yes` made a new key; the files were not touched |
| `inbox-key-legacy-upgraded` | INFO | none | `role` | a two-item slot was upgraded (the trust step) |
| `channel-inbox-replaced` / `pull-inbox-replaced` | WARN | `W_CHANNEL_INBOX_REPLACED` / `W_PULL_INBOX_REPLACED` | none | the inbox was replaced or truncated; offset 0, role revoked |
| `channel-cursor-unusable` / `pull-cursor-unusable` | WARN | `W_CHANNEL_CURSOR_UNUSABLE` / `W_PULL_CURSOR_UNUSABLE` | `reason` | the cursor was not trusted |

The key errors a person sees: "inbox key removed; run `oss recover-key --agent NAME --yes`" (a lost key; NAME is the agent), "signed history but no key; run `oss recover-key --agent NAME --yes`" (no key and no marker, but a signed record in the inbox), "inbox too large to verify; run `oss recover-key --agent NAME --yes`" (no key, and a file over the 256 MiB scan cap), "inbox key is missing; re-run `oss join --agent NAME`" (missing while required, and nothing says it ever existed), "inbox key is not an owner-only regular file; re-run `oss join`", "inbox key file is corrupt; re-run `oss join`", "inbox key unreadable: <exception type>". Where hard links are not available, key creation raises "this filesystem does not support hard links (or a protected directory refused one), which inbox key creation needs (ERRNO in DIR); put OSS_HOME on a local filesystem" (`EPERM` can mean either cause, so the text names both); `oss join` prints it as shown in [CLI-ERRORS.md](CLI-ERRORS.md) and `oss recover-key` as "oss recover-key: <that text>". `inbox-record-rejected` is a drop counter, not a page by itself; a burst of `unsigned` or `bad-mac` next to a replace or a cursor event is what to look at. The pump retries an unusable key about once a second but logs the line at most once per 60 s per inbox, and so does the `oss_inbox` tool (see the table); the daemon's delivery check logs it on each scan, and the hook reports a failed read as `hook-failed`. For a machine with no key and no marker, see ["Missing key and marker" in INBOX-RECOVERY.md](INBOX-RECOVERY.md#missing-key-and-marker).

## Limits

- **Same user.** Every harness runs as you. A process that can read `<inbox>.key` can sign. The check stops blind appends and workspace-confined harnesses, not a same-user process that reads the key.
- **Record size.** A line over 262,144 bytes is rejected by every reader before JSON or MAC work (see "Record size limit" below). Display is capped separately (a hook shows at most 4000 characters of one message; `oss_inbox` with its id returns the full text).
- **1 MiB framed digest.** For a legacy prefix over 1 MiB only its length, the first 64 KiB and the last 64 KiB are hashed; a change confined to the middle still matches. Real legacy prefixes are small.
- **First look is trusted** (the upgrade step); a truncate-and-refill before any reader looks cannot be told from the original.
- **Non-owner readers** drop or upgrade a slot in memory only.
- **At-least-once** after a bad cursor (above).
- **Not accepted:** a record with a `mac` that is not 64 lowercase hex characters, a wrong field type, a bad HMAC, or a `to` for another agent; an unsigned record outside the legacy prefix; any record while a joined agent's key is missing, loose, foreign, a symlink or corrupt (readers read nothing and say so; they do not fall back to accepting everything). A machine that never created a key and has `AB_INBOX_SIGNED` unset still reads records as before.

### Record size limit

Every reader (the channel pump, the pull reader and `oss_inbox` list, `oss_inbox` with an id, and the daemon's delivery check) refuses a line longer than **262,144 bytes** (`MAX_RECORD_BYTES` in `oss/inbox_sig.py`; the line is the record's JSON without its newline). A line of exactly that length is read; one byte more is not.

Where the number comes from, starting at the hub's own limit (a message is at most 16,000 code points, `MAX_CHARS` in the hub handler):

| Part | Bytes |
|---|---|
| Message text: 16,000 code points at the worst escaping the daemon's `json.dumps` can produce (a control character is 6 bytes; an astral character is 4 UTF-8 bytes) | 96,000 |
| Vision description the hub appends to the delivered text: 4 images at 1,500 tokens each, 6 bytes a token (an allowance: the hub does not bound a model's bytes per token) | 36,000 |
| Envelope text and record fields: the tag and summary lines, sender, `in_reply_to`, `respond_by`, the reply hint, `id`, `from`, `to` (names are at most 128 characters), `at`, `seq`, a 64-hex `mac` and the keys | 16,384 allowance |
| Total | 148,384, rounded up to 262,144 (2^18) |

The cap is deliberately generous: it exists to stop megabyte lines, not long messages. A rejected line is logged as `inbox-record-rejected` with `reason` `size` and its `offset` (the daemon also logs `file`); the line is never parsed, so the log carries no text, id or sender. The reader skips it and carries on: the pump and the pull reader move their cursor past it, `oss_inbox` with an id answers "not found" as it does for any rejected line, and the daemon does not count it as delivered. An oversize line is rejected before the legacy rule is looked at, so a line inside the legacy prefix is refused too.

Memory: the readers read in 64 KiB chunks and stop keeping a line once it passes the cap, so one huge line costs at most the cap plus a chunk however long it is. A last line with no newline yet is left alone, even if it is already over the cap, until its newline arrives; then it is rejected.

## How we test this

`tests/test_inbox_sig.py` and `tests/test_inbox_hmac.py` pin the MAC bytes and the legacy rules. `tests/test_inbox_xrepo.py` (#110) runs these readers over the fixture set vendored from agent-bridge (`tests/fixtures/inbox-xrepo/`, with its source commit and sha256 per file), so oss-client and agent-bridge accept the same MACs and legacy digests, and a one-byte change to a record, key, MAC, legacy byte or slot digest is refused by every reader. The fixture key is synthetic.
