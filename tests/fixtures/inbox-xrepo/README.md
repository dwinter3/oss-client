# inbox-xrepo: vendored from the hosted service repo

A copy of the hosted service's `tests/fixtures/inbox-xrepo/`, so oss-client's own inbox readers are held to the same MACs and digests that the hosted service's readers accept (hosted-service #414). Nothing here is a real key, token or record: the key is SYNTHETIC (bytes 100..131).

## Provenance

- source repo: the hosted service repo, directory `tests/fixtures/inbox-xrepo/`
- source commit: `b83dd76` (main, after #414)
- those files were generated with this repo's `oss/inbox_sig.py` at commit `e0d5493402d5a0c17b8cc23e40aea2875b1e6080` (`inbox_mac`, `digest_prefix`)

| File | sha256 |
|---|---|
| `key.json` | `36a4329dfabc64cd7d10a85a718ec37a3ac48c51fe2ea64effc345ba97684bd6` |
| `inbox.ndjson` | `8bf32a69e2c3309d9405ec48630f33616ba459ddb656abde171d74c57545c14e` |
| `legacy.ndjson` | `a7f2934d530ae8de5c8b2ce20a7367e2a0c1d09b3264e46062b634140f95ca0a` |
| `expected.json` | `bd8ae3db8287028b2a6a98d1c253f425634982d3421fd57c396d03a121660add` |
| `gen.py` | `627fadaef2a74317dcc5d7e0476b30087e34a3cbd673c56595f64eab61142f85` |

`gen.py` is **reference only**: it is the hosted service's generator, kept so the data can be traced. Nothing runs it here. It is also in the table, so a changed copy is caught.

## Drift guard

`tests/test_inbox_xrepo.py` fails if any file above no longer matches its sha256. If the hosted service repo changes these files on purpose, **re-vendor from the hosted service repo**: copy the directory from its main, update the commit and the table here, and check that both repos' readers still accept every MAC. Do not edit a vendored file by hand, and do not regenerate it from this side alone.

## What reads them

`tests/test_inbox_xrepo.py` runs every oss-client reader of inbox records over these files: `oss/inbox_sig.py` (`inbox_rec_ok`, `inbox_mac`, `reject_reason`, `digest_prefix`), the channel pump's `Verifier` in `oss/oss_mcp.py`, and the daemon's delivery check `ClaudeChannel.has` in `oss/bridged.py`.
