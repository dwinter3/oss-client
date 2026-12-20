#!/usr/bin/env python3
"""Regenerate this directory with oss-client's own inbox_sig.py. Offline; reads only the file you name and writes only next to this script.

    python3 gen.py /path/to/oss-client/oss/inbox_sig.py

Use the file from the oss-client commit recorded in README.md (`git -C <oss-client> show <sha>:oss/inbox_sig.py > /tmp/x/inbox_sig.py`). The key is
SYNTHETIC: bytes 100..131, made for this fixture; it is not a real key and no real key file is read."""
import importlib.util, json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEY = bytes(range(100, 132))
AGENT = "xrepo-agent"
RECORDS = [
    {"id": "x0000001", "from": "bt-oss-pm", "to": AGENT, "text": "[ab:x0000001 from bt-oss-pm]\nplain ascii body", "at": 1800000100.5, "seq": 1800000100000000001},
    {"id": "x0000002", "from": "peer é名前", "to": AGENT, "text": "unicode → \"quotes\" \\ back\\slash\ttab\nline two 😀", "at": 1800000101.0, "seq": 1800000100000000002},
    {"id": "x0000003", "from": "", "to": AGENT, "text": "", "at": 1800000102, "seq": 3},
    {"id": "x0000004", "from": "bt-oss-qa", "to": AGENT, "text": "<>&'\u2028\u0000end", "at": 0, "seq": 9007199254740993},
    {"id": "x0000005", "from": "bt-oss-lead", "to": AGENT, "text": "x" * 300, "at": 1800000104.125, "seq": 5},
]
LEGACY = [
    {"id": "l0000001", "from": "old-peer", "to": AGENT, "text": "legacy one", "at": 1700000000.0},
    {"id": "l0000002", "from": "old-peer", "to": AGENT, "text": "legacy two é", "at": 1700000001.0},
    {"id": "l0000003", "from": "old-peer", "to": AGENT, "text": "legacy three", "at": 1700000002.0},
]


def main(sig_path):
    spec = importlib.util.spec_from_file_location("oss_client_inbox_sig", sig_path)
    sig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sig)
    lines, macs = [], []
    for rec in RECORDS:
        mac = sig.inbox_mac(KEY, rec)
        macs.append(mac)
        lines.append(json.dumps({**rec, "mac": mac}, ensure_ascii=False))
    (HERE / "inbox.ndjson").write_text("\n".join(lines) + "\n", encoding="utf-8")
    legacy_lines = [json.dumps(r, ensure_ascii=False) + "\n" for r in LEGACY]
    (HERE / "legacy.ndjson").write_text("".join(legacy_lines), encoding="utf-8")
    size = len((HERE / "legacy.ndjson").read_bytes())
    ends, off = [], 0
    for ln in legacy_lines:
        off += len(ln.encode())
        ends.append(off)
    digests = {str(e): sig.digest_prefix(HERE / "legacy.ndjson", e) for e in ends}
    slot = [0, size, digests[str(size)]]    # inode 0 is a placeholder: the test puts the copy's real inode there
    (HERE / "key.json").write_text(json.dumps({"v": 1, "key": KEY.hex(), "created": 1800000000.0, "legacy": {"inbox": slot, "pull": [0, 0, sig.digest_prefix(HERE / "legacy.ndjson", 0)]}}, indent=2) + "\n")
    (HERE / "expected.json").write_text(json.dumps({"label": sig.INBOX_MAC_LABEL, "agent": AGENT, "macs": macs, "legacy_size": size, "legacy_ends": ends,
                                                   "legacy_digests": digests, "empty_digest": sig.digest_prefix(HERE / "legacy.ndjson", 0)}, indent=2) + "\n")


if __name__ == "__main__":
    main(sys.argv[1])
