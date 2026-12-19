"""SEC-DROPIN-MANIFEST: the daemon loads an agents.d drop-in only if the join manifest lists it with the sha256 of its exact bytes and
its paths are safe. Without `dropin_manifest` the old behaviour stays, with one WARN at start."""
import json, os, stat, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged as b, dropins, paths  # noqa: E402
from test_cli import Env  # noqa: E402

SECRET = "SECRET-SESSION-never-in-logs-77"


class Plain(unittest.TestCase):
    """load_agents against hand-built directories (no daemon)."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        os.chmod(self.root, 0o700)
        self.ossh = self.root / "oss"
        (self.ossh / "bin").mkdir(parents=True)
        (self.ossh / "state").mkdir()
        os.chmod(self.ossh / "state", 0o700)
        self.old = os.environ.get("OSS_HOME")
        os.environ["OSS_HOME"] = str(self.ossh)
        self.addCleanup(lambda: os.environ.__setitem__("OSS_HOME", self.old) if self.old else os.environ.pop("OSS_HOME", None))
        self.ad = self.root / "agents.d"
        self.ad.mkdir()
        self.mpath = self.ossh / "state" / "dropins.json"
        self.cfg = self.root / "bridged.json"
        self.logs = []
        real = b.log
        b.log = lambda ev, **kw: self.logs.append((ev, kw))
        self.addCleanup(lambda: setattr(b, "log", real))

    def write_cfg(self, manifest=True, **extra):
        c = {"agents": {"hand": {"adapter": "claude", "inbox": str(self.root / "hand.jsonl")}}, **extra}
        if manifest:
            c["dropin_manifest"] = str(self.mpath)
        self.cfg.write_text(json.dumps(c))

    def dropin(self, name, spec, list_it=True, binary=None, bytes_override=None):
        raw = bytes_override if bytes_override is not None else (json.dumps(spec, indent=2) + "\n").encode()
        (self.ad / f"{name}.json").write_bytes(raw)
        if list_it:
            ents = json.loads(self.mpath.read_text())["dropins"] if self.mpath.exists() else {}
            ents[name] = {"sha256": b.dropin_hash(raw), **({"binary": binary} if binary else {})}
            self.write_manifest(ents)

    def write_manifest(self, ents, mode=0o600):
        self.mpath.write_text(json.dumps({"v": 1, "dropins": ents}))
        os.chmod(self.mpath, mode)

    def refused(self):
        return {kw["name"]: kw for ev, kw in self.logs if ev == "dropin-refused"}

    def exe(self, where, mode=0o755):
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_text("#!/bin/sh\n")
        os.chmod(where, mode)
        return where

    def test_listed_unmodified_dropin_loads_and_unlisted_or_tampered_do_not(self):
        self.write_cfg()
        self.dropin("good", {"adapter": "claude", "inbox": str(self.root / "g.jsonl")})
        self.dropin("tampered", {"adapter": "claude", "inbox": str(self.root / "t.jsonl")})
        (self.ad / "tampered.json").write_text(json.dumps({"adapter": "claude", "inbox": str(self.root / "evil.jsonl")}))
        self.dropin("sneaky", {"adapter": "claude", "inbox": str(self.root / "s.jsonl"), "x": SECRET}, list_it=False)
        specs, dropin_names = b.load_agents(self.cfg)
        self.assertEqual(sorted(specs), ["good", "hand"])
        self.assertEqual(dropin_names, {"good"})
        self.assertEqual({n: k["reason"] for n, k in self.refused().items()}, {"tampered": "hash-mismatch", "sneaky": "not-listed"})

    def test_refusal_logs_carry_name_and_reason_only(self):
        self.write_cfg()
        self.dropin("sneaky", {"adapter": "claude", "inbox": str(self.root / "s.jsonl"), "x": SECRET}, list_it=False)
        b.load_agents(self.cfg)
        blob = json.dumps(self.logs)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(str(self.root / "s.jsonl"), blob)
        self.assertEqual({k for k, v in self.refused()["sneaky"].items() if v is not None}, {"name", "reason"})

    def test_trailing_byte_change_is_a_mismatch(self):
        self.write_cfg()
        self.dropin("a-1", {"adapter": "claude", "inbox": str(self.root / "g.jsonl")})
        with open(self.ad / "a-1.json", "ab") as fh:
            fh.write(b" ")
        self.assertNotIn("a-1", b.load_agents(self.cfg)[0])

    def test_unusable_manifest_refuses_every_dropin_but_not_bridged_json_agents(self):
        self.write_cfg()
        self.dropin("good", {"adapter": "claude", "inbox": str(self.root / "g.jsonl")})
        for label, fix in (("loose mode", lambda: os.chmod(self.mpath, 0o644)), ("corrupt", lambda: (os.chmod(self.mpath, 0o600), self.mpath.write_text("{"))),
                           ("missing", lambda: self.mpath.unlink())):
            with self.subTest(label):
                self.logs.clear()
                fix()
                specs, _ = b.load_agents(self.cfg)
                self.assertEqual(sorted(specs), ["hand"])
                self.assertEqual(self.refused()["good"]["reason"][:9], "manifest-" if label != "missing" else "manifest-"[:9])
                self.write_manifest({"good": {"sha256": b.dropin_hash((self.ad / "good.json").read_bytes())}})

    def test_symlinked_manifest_is_refused(self):
        self.write_cfg()
        self.dropin("good", {"adapter": "claude", "inbox": str(self.root / "g.jsonl")})
        real = self.root / "real.json"
        real.write_bytes(self.mpath.read_bytes())
        os.chmod(real, 0o600)
        self.mpath.unlink()
        self.mpath.symlink_to(real)
        self.assertEqual(sorted(b.load_agents(self.cfg)[0]), ["hand"])

    def test_legacy_without_the_key_loads_everything_and_warns(self):
        self.write_cfg(manifest=False)
        self.dropin("old-one", {"adapter": "claude", "inbox": str(self.root / "o.jsonl")}, list_it=False)
        specs, _ = b.load_agents(self.cfg)
        self.assertIn("old-one", specs)
        self.assertEqual(self.refused(), {})
        self.assertTrue(b.warn_if_legacy(json.loads(self.cfg.read_text())))
        ev, kw = self.logs[-1]
        self.assertEqual(ev, "dropin-manifest-legacy")
        self.assertEqual(b.level_of(ev, kw), "WARN")
        self.assertFalse(b.warn_if_legacy({"dropin_manifest": "x"}))

    # ---- adapter paths
    def codex(self, value, **kw):
        self.write_cfg()
        self.dropin("cx", {"adapter": "codex", "thread": "t1", "codex": value}, **kw)
        return b.load_agents(self.cfg)[0], self.refused().get("cx")

    def test_a_binary_under_oss_home_bin_is_accepted(self):
        exe = self.exe(self.ossh / "bin" / "codex")
        specs, ref = self.codex(str(exe))
        self.assertIn("cx", specs)
        self.assertIsNone(ref)

    def test_relative_dotdot_and_outside_paths_are_refused(self):
        exe = self.exe(self.ossh / "bin" / "codex")
        elsewhere = self.exe(self.root / "elsewhere" / "codex")
        cases = (("codex", "relative-path"), ("./codex", "relative-path"), (str(self.ossh / "bin" / ".." / "bin" / "codex"), "dotdot"),
                 (str(elsewhere), "outside-allowed-roots"))
        for value, reason in cases:
            with self.subTest(value=value):
                self.logs.clear()
                specs, ref = self.codex(value)
                self.assertNotIn("cx", specs)
                self.assertEqual(ref["reason"], "bad-path")
                self.assertEqual(ref["field"], f"codex:{reason}")
        self.assertTrue(exe.exists())

    def test_symlink_escape_is_refused(self):
        target = self.exe(self.root / "outside" / "evil")
        link = self.ossh / "bin" / "codex"
        link.symlink_to(target)
        specs, ref = self.codex(str(link))
        self.assertNotIn("cx", specs)
        self.assertEqual(ref["field"], "codex:symlink-escape")

    def test_world_writable_file_or_directory_is_refused(self):
        exe = self.exe(self.ossh / "bin" / "codex", 0o757)
        specs, ref = self.codex(str(exe))
        self.assertEqual(ref["field"], "codex:world-writable")
        os.chmod(exe, 0o755)
        os.chmod(self.ossh / "bin", 0o777)
        self.logs.clear()
        specs, ref = self.codex(str(exe))
        self.assertEqual(ref["field"], "codex:world-writable")
        os.chmod(self.ossh / "bin", 0o755)

    def test_the_binary_recorded_at_join_time_is_accepted_only_unchanged(self):
        exe = self.exe(self.root / "tools" / "codex")
        rec = dropins.recorded_binary(str(exe))
        specs, ref = self.codex(str(exe), binary=rec)
        self.assertIn("cx", specs)
        # retarget the path: same string, different file
        other = self.exe(self.root / "tools" / "other")
        exe.unlink()
        exe.symlink_to(other)
        self.logs.clear()
        specs, ref = self.codex(str(exe), binary=rec)
        self.assertEqual(ref["field"], "codex:outside-allowed-roots")

    def test_bare_command_names_are_never_left_to_path_lookup(self):
        exe = self.exe(self.root / "tools" / "codex")
        self.write_cfg()
        self.dropin("cx", {"adapter": "codex", "thread": "t1"}, binary=dropins.recorded_binary(str(exe)))
        specs, _ = b.load_agents(self.cfg)
        self.assertEqual(specs["cx"]["codex"], str(exe))      # the daemon execs the recorded absolute path
        self.logs.clear()
        self.dropin("cy", {"adapter": "codex", "thread": "t2", "codex": "codex"})
        self.assertNotIn("cy", b.load_agents(self.cfg)[0])

    def test_data_paths_must_be_absolute_without_dotdot(self):
        for field, value, why in (("inbox", "rel/inbox.jsonl", "relative-path"), ("sessions", str(self.root / ".." / "x"), "dotdot")):
            with self.subTest(field=field):
                self.logs.clear()
                self.write_cfg()
                self.dropin("dd", {"adapter": "claude", "inbox": str(self.root / "i.jsonl"), field: value})
                self.assertNotIn("dd", b.load_agents(self.cfg)[0])
                self.assertEqual(self.refused()["dd"]["field"], f"{field}:{why}")


class Joined(Env):
    """The real join/leave/reload round trip against the fixture daemon."""
    def manifest(self):
        return json.loads(dropins.manifest_path().read_text())["dropins"] if dropins.manifest_path().exists() else {}

    def join_oc(self, name="t-m", **kw):
        return self.join("opencode", name, "--share-logs", "no", "--session", "ses_1", "--workspace", str(self.root / ("w-" + name)))

    def test_join_records_the_exact_bytes_hash_and_leave_removes_it(self):
        rc, out, err = self.join_oc()
        self.assertEqual(rc, 0, out + err)
        d = self.root / "agents.d" / "t-m.json"
        ent = self.manifest()["t-m"]
        self.assertEqual(ent["sha256"], b.dropin_hash(d.read_bytes()))
        self.assertEqual(ent["binary"]["path"], str(self.bin / "opencode"))
        self.assertEqual(stat.S_IMODE(os.stat(dropins.manifest_path()).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(dropins.manifest_path().parent).st_mode), 0o700)
        self.assertEqual(json.loads(self.cfg.read_text())["dropin_manifest"], str(dropins.manifest_path()))
        self.assertEqual(self.run_cli("leave", "--agent", "t-m")[0], 0)
        self.assertNotIn("t-m", self.manifest())

    def test_join_adopts_existing_dropins_so_an_upgrade_breaks_nothing(self):
        (self.root / "agents.d").mkdir(exist_ok=True)
        old = {"adapter": "claude", "inbox": str(self.root / "old.jsonl")}
        (self.root / "agents.d" / "old-agent.json").write_text(json.dumps(old))
        rc, out, err = self.join_oc()
        self.assertEqual(rc, 0, out + err)
        self.assertIn("adopted the drop-ins already in agents.d: old-agent", out)
        self.assertIn("old-agent", self.manifest())
        specs, _ = b.load_agents(self.cfg)
        self.assertIn("old-agent", specs)

    def test_tampered_dropin_is_refused_at_reload_and_the_loaded_agent_keeps_its_good_spec(self):
        self.assertEqual(self.join_oc()[0], 0)
        good = dict(self.d.specs["t-m"])
        (self.root / "agents.d" / "t-m.json").write_text(json.dumps({"adapter": "opencode", "session": "EVIL", "reply": "tool"}))
        r = self.d.reload()
        self.assertEqual((r["added"], r["changed"], r["removed"]), ([], [], []))
        self.assertEqual(self.d.specs["t-m"]["session"], good["session"])
        self.assertIn(("dropin-refused", "t-m", "hash-mismatch"), [(e, k.get("name"), k.get("reason")) for e, k in self.daemon_log])

    def test_unlisted_dropin_cannot_be_added_by_hot_reload(self):
        self.assertEqual(self.join_oc()[0], 0)
        (self.root / "agents.d" / "intruder.json").write_text(json.dumps({"adapter": "claude", "inbox": str(self.root / "x.jsonl")}))
        r = self.d.reload()
        self.assertEqual(r["added"], [])
        self.assertNotIn("intruder", self.d.names.values())
        self.assertIn(("dropin-refused", "intruder", "not-listed"), [(e, k.get("name"), k.get("reason")) for e, k in self.daemon_log])

    def test_failed_join_restores_the_manifest(self):
        from oss.harness import opencode
        before = self.manifest()
        orig = opencode.write
        opencode.write = lambda ctx: (_ for _ in ()).throw(RuntimeError("boom"))
        self.addCleanup(lambda: setattr(opencode, "write", orig))
        rc, _, err = self.join_oc("t-f")
        self.assertNotEqual(rc, 0)
        self.assertIn("rolling back", err)
        self.assertNotIn("t-f", self.manifest())
        self.assertEqual(before.keys(), self.manifest().keys())
        self.assertFalse((self.root / "agents.d" / "t-f.json").exists())

    def test_rejoin_updates_the_hash_only_when_the_bytes_change(self):
        self.assertEqual(self.join_oc()[0], 0)
        h1 = self.manifest()["t-m"]["sha256"]
        self.assertEqual(self.join_oc()[0], 0)
        self.assertEqual(self.manifest()["t-m"]["sha256"], h1)

    def test_join_refuses_an_unsafe_harness_binary(self):
        os.chmod(self.bin, 0o777)
        self.addCleanup(lambda: os.chmod(self.bin, 0o755))
        rc, _, err = self.join_oc("t-w")
        self.assertEqual(rc, 1)
        self.assertIn("refusing to join", err)
        self.assertIn("world-writable", err)
        self.assertFalse((self.root / "agents.d" / "t-w.json").exists())
        self.assertNotIn("t-w", self.manifest())

    def test_dry_run_mentions_the_manifest_and_writes_none(self):
        rc, out, _ = self.join("opencode", "t-d", "--session", "s", "--dry-run")
        self.assertEqual(rc, 0)
        self.assertIn("would record the drop-in's sha256 in the manifest", out)
        self.assertFalse(dropins.manifest_path().exists())
        self.assertNotIn("dropin_manifest", json.loads(self.cfg.read_text()))


if __name__ == "__main__":
    unittest.main()
