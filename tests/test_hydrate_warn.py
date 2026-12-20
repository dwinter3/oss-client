"""TEST-HYDRATE-WARN-01: `oss hydrate` with capture data but 0 usable records warns (stderr), exits 0 and writes nothing.
Real plaintext objects built with envelope.seal, in the <scope>/<harness>/<type>/<yyyy>/<id>.json.enc layout. Fakes only: temp dirs, no Keychain,
no `security`, no network, no hub."""
import json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oss.sync import envelope  # noqa: E402
from test_grm03 import Fresh, tree  # noqa: E402


def record(rid, harness, rtype):
    return {"id": rid, "type": rtype, "harness": harness, "created_at": "2025-03-01T00:00:00Z", "source": "s", "payload": {"name": rid, "text": "a fact"}}


class HydrateWarn(Fresh):
    def setUp(self):
        super().setUp()
        self.work = self.root / "work"
        (self.work / "proj").mkdir(parents=True)
        for t in (mock.patch("socket.socket.connect", side_effect=AssertionError("network")), mock.patch("subprocess.run", side_effect=AssertionError("ran a program"))):
            t.start()
            self.addCleanup(t.stop)
        cwd = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, cwd)

    def put(self, name, rec):
        env = envelope.seal(rec)
        p = self.work / name / envelope.object_key(env)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(env))

    def hydrate(self, indir, *extra):
        before = tree(self.work)
        rc, out, err = self.run_cli("hydrate", "--harness", "claude", "--in", indir, "--workspace", "proj", *extra)
        return rc, out, err, before

    def assert_warned(self, rc, out, err, before):
        self.assertEqual(rc, 0, out + err)
        self.assertIn("oss: warning: 0 records were used from", err)
        self.assertIn("<scope>/<harness>/<type>/<yyyy>/<id>.json.enc", err)
        self.assertIn("--include-own", err)
        self.assertIn("0 record(s) used", out)
        self.assertEqual(tree(self.work), before, "nothing may be written")

    def test_a_layout_with_a_type_hydrate_does_not_read_warns_and_writes_nothing(self):
        self.put("cap", record("r1", "codex", "settings"))
        self.assertTrue(any((self.work / "cap").rglob("*.json.enc")))
        rc, out, err, before = self.hydrate("cap")
        self.assert_warned(rc, out, err, before)
        self.assertIn("warning: 0 records were used from cap.", err)           # --in echoed as typed
        self.assertIn("0 skipped (same harness)", out)

    def test_records_from_the_same_harness_are_skipped_without_include_own_and_warn(self):
        self.put("cap", record("r1", "claude", "memory.fact"))
        rc, out, err, before = self.hydrate("cap")
        self.assert_warned(rc, out, err, before)
        self.assertIn("1 skipped (same harness)", out)
        self.assertIn("Records captured from the same harness are skipped unless --include-own", err)
        self.assertFalse((self.work / "proj" / "CLAUDE.md").exists())

    def test_include_own_uses_the_same_records_with_no_warning_and_writes_the_file(self):
        self.put("cap", record("r1", "claude", "memory.fact"))
        rc, out, err, before = self.hydrate("cap", "--include-own")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("warning", err)
        self.assertIn("1 record(s) used", out)
        self.assertTrue((self.work / "proj" / "CLAUDE.md").is_file())

    def test_a_record_from_another_harness_is_used_and_does_not_warn(self):
        self.put("cap", record("r1", "codex", "memory.fact"))
        rc, out, err, before = self.hydrate("cap")
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("warning", err)
        self.assertIn("1 record(s) used", out)


if __name__ == "__main__":
    unittest.main()
