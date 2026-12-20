"""REF-INBOX-OWNER-HOOK-01: inbox_keyfile no longer reaches back into its importer (`_owner`, None when imported alone). Its events go through set_event_hook and
its legacy slot through set_legacy_slot_hook, both with safe defaults. Fakes only: temp dirs, synthetic keys, sparse files."""
import errno, json, os, subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
import inbox_sig as sig  # noqa: E402
import inbox_keyfile as kf  # noqa: E402

KF_DIR = str(Path(kf.__file__).parent)

# Every path that used to call `_owner`: refuse, recover, recreate, over-cap scan, link failure, and key creation with a legacy slot. Runs against whatever
# `ev` collects; used both in-process (through inbox_sig, the real wiring) and in a subprocess with inbox_keyfile imported ALONE.
SCENARIO = r'''
def scenario(kf, sig_like, tmp):
    import errno, os
    from pathlib import Path
    from unittest import mock
    kf._MAC_CACHE.clear(); kf._REFUSED_AT.clear()
    a = Path(tmp) / "agent-x"; a.mkdir(); inbox = a / "inbox.jsonl"
    key = Path(kf.inbox_key_path(inbox))
    inbox.write_text('{"id":"old","text":"legacy"}\n')                 # an unsigned legacy inbox: creation takes a legacy slot
    kf.ensure_inbox_key(inbox)
    key.unlink()
    for m in (kf.keyed_marker_path(str(key)), kf.central_marker_path(str(key))):
        if m: Path(m).unlink(missing_ok=True)
    inbox.write_text('{"id":"s","mac":"00"}\n')
    try: kf.inbox_key_preflight(inbox)                                 # refuse (signed)
    except kf.InboxKeyLost: pass
    kf.recover_inbox_key(inbox)                                        # recovered
    inbox.unlink(); key.unlink()
    kf.ensure_inbox_key(inbox)                                         # recreated (marker, empty inbox)
    key.unlink(); big = a / "b.jsonl"
    with open(big, "wb") as fh: fh.truncate(kf.MAC_SCAN_HARD_CAP + 1)
    kf._carries_mac(big)                                               # over-cap scan
    key.unlink(missing_ok=True)
    for m in (kf.keyed_marker_path(str(key)), kf.central_marker_path(str(key))):
        if m: Path(m).unlink(missing_ok=True)
    real = os.link
    def nolink(s, t, *x, **y):
        if str(t).endswith(".key"): raise OSError(errno.EPERM, "x", str(t))
        return real(s, t, *x, **y)
    with mock.patch.object(os, "link", nolink):
        try: kf.ensure_inbox_key(inbox)
        except kf.InboxKeyError: pass                                  # create-failed
'''

EXPECTED = [
    ("inbox-key-recreate-refused", {"agent": "agent-x", "recover": "oss recover-key --agent agent-x --yes", "why": "signed"}),
    ("inbox-key-recovered", {"agent": "agent-x", "inbox_bytes": 22, "pull_bytes": 0}),
    ("inbox-key-recreated", {"agent": "agent-x"}),
    ("inbox-key-scan-refused", {"reason": "too-large", "file": "b.jsonl", "bytes": kf.MAC_SCAN_HARD_CAP + 1, "cap": kf.MAC_SCAN_HARD_CAP}),
    ("inbox-key-create-failed", {"reason": "link-unsupported", "errno": "EPERM"}),
]


class Hook(unittest.TestCase):
    def test_imported_alone_every_path_that_used_to_call_owner_runs_and_emits_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = (SCENARIO + "import sys; sys.path.insert(0, sys.argv[1]); import inbox_keyfile as kf\n"
                    "assert not hasattr(kf, '_owner')\nscenario(kf, kf, sys.argv[2])\nprint('ok')\n")
            r = subprocess.run([sys.executable, "-I", "-c", code, KF_DIR, tmp], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip(), r.stderr.strip()), (0, "ok", ""), r.stderr)

    def test_imported_alone_the_hook_receives_exactly_the_events_through_set_event_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            code = (SCENARIO + "import sys, json; sys.path.insert(0, sys.argv[1]); import inbox_keyfile as kf\n"
                    "ev = []\nkf.set_event_hook(lambda e, **k: ev.append([e, k]))\nscenario(kf, kf, sys.argv[2])\nprint(json.dumps(ev))\n")
            r = subprocess.run([sys.executable, "-I", "-c", code, KF_DIR, tmp], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([(e, k) for e, k in json.loads(r.stdout)], EXPECTED)

    def test_through_inbox_sig_the_events_are_identical_to_before_the_refactor(self):
        ns = {}
        exec(SCENARIO, ns)
        ev = []
        old = sig.on_event
        sig.on_event = lambda e, **k: ev.append((e, k))
        self.addCleanup(setattr, sig, "on_event", old)
        with tempfile.TemporaryDirectory() as tmp:
            ns["scenario"](kf, sig, tmp)
        self.assertEqual(ev, EXPECTED, "same events, names, fields and order as before (captured from the pre-refactor code with the same scenario)")

    def test_the_wiring_still_looks_the_hooks_up_at_call_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            inbox = Path(tmp) / "agent-y" / "inbox.jsonl"
            inbox.parent.mkdir()
            inbox.write_text('{"id":"old","text":"x"}\n')
            with mock.patch.object(sig, "legacy_slot", return_value=[1, 2, "digest"]) as slot:
                sig.ensure_inbox_key(inbox)
            self.assertTrue(slot.called, "a test that replaces inbox_sig.legacy_slot is still seen")
            self.assertEqual(json.loads(Path(sig.inbox_key_path(inbox)).read_text())["legacy"]["inbox"], [1, 2, "digest"])

    def test_the_defaults_drop_events_and_record_no_legacy_slot(self):
        kf.set_event_hook(None)
        kf.set_legacy_slot_hook(None)
        self.addCleanup(lambda: (kf.set_event_hook(lambda e, **k: sig._say(e, **k)), kf.set_legacy_slot_hook(lambda p: sig.legacy_slot(p))))
        self.assertIsNone(kf._emit("anything", x=1))
        self.assertIsNone(kf._legacy_slot_hook("/nonexistent"))

    def test_there_is_no_owner_left(self):
        self.assertFalse(hasattr(kf, "_owner"))
        src = Path(kf.__file__).read_text(encoding="utf-8")
        self.assertNotIn("_owner", src.replace("_owner-", ""))        # the word only appears in prose, if at all
        self.assertNotIn("_owner", Path(sig.__file__).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
