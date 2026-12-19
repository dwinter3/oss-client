"""agents.d drop-ins and the daemon's reload/hello/status ops, against fakes. No AWS, no real harness."""
import json, os, socket, sys, tempfile, threading, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "oss"))
import bridged as b  # noqa: E402
from test_bridged import FakeAdapter  # noqa: E402


class FakeApi:
    def __init__(self):
        self.registered, self.fail, self.presence_calls = [], False, []

    def presence(self, agents):
        self.presence_calls.append(agents)
        return True

    def register(self, name):
        if self.fail:
            raise RuntimeError("register 503")
        self.registered.append(name)
        return "ag_" + name.replace("-", "")[:12].ljust(12, "0")


class ReloadBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = self.root / "bridged.json"
        self.write_cfg({"base-one": {"adapter": "claude", "inbox": str(self.root / "inbox" / "base-one.jsonl")}})
        self.api = FakeApi()
        specs, dropins = b.load_agents(self.cfg)
        names = {self.api.register(n): n for n in specs}
        adapters = {a: FakeAdapter() for a in names}
        self.ledger = b.Ledger(self.root / "l.db")
        self.d = b.Daemon(None, self.api, self.ledger, adapters, "t", names=names)
        self.addCleanup(self.ledger.close)
        self.addCleanup(self.d.close)
        self.d.specs, self.d.dropins = dict(specs), set(dropins)
        self.d.reload_source = lambda: b.load_agents(self.cfg)
        b.build_adapter = self._fake_build   # no real adapters in tests
        self.addCleanup(lambda: setattr(b, "build_adapter", self._orig))

    _orig = staticmethod(b.build_adapter)

    @staticmethod
    def _fake_build(spec):
        a = FakeAdapter()
        a.spec = spec
        return a

    def write_cfg(self, agents):
        self.cfg.write_text(json.dumps({"agents": agents}))

    def drop(self, name, spec):
        (self.root / "agents.d").mkdir(exist_ok=True)
        (self.root / "agents.d" / f"{name}.json").write_text(json.dumps(spec))


class LoadAgentsTests(ReloadBase):
    def test_dropin_merged_and_base_wins(self):
        self.drop("new-agent", {"adapter": "opencode", "session": "ses_x"})
        self.drop("base-one", {"adapter": "opencode", "session": "ses_evil"})
        specs, dropins = b.load_agents(self.cfg)
        self.assertEqual(set(specs), {"base-one", "new-agent"})
        self.assertEqual(specs["base-one"]["adapter"], "claude")
        self.assertEqual(dropins, {"new-agent"})

    def test_bad_dropins_skipped(self):
        d = self.root / "agents.d"
        d.mkdir()
        (d / "broken.json").write_text("{nope")
        (d / "noadapter.json").write_text("{}")
        (d / "Bad Name.json").write_text(json.dumps({"adapter": "claude", "inbox": "x"}))
        (d / "linked.json").symlink_to(self.root / "bridged.json")
        specs, dropins = b.load_agents(self.cfg)
        self.assertEqual(set(specs), {"base-one"})
        self.assertEqual(dropins, set())

    def test_agents_d_config_key(self):
        other = self.root / "elsewhere"
        other.mkdir()
        (other / "x1.json").write_text(json.dumps({"adapter": "claude", "inbox": "i"}))
        self.cfg.write_text(json.dumps({"agents": {}, "agents_d": str(other)}))
        self.assertEqual(set(b.load_agents(self.cfg)[0]), {"x1"})


class ReloadTests(ReloadBase):
    def test_add_registers_once_and_builds_adapter(self):
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        r = self.d.reload()
        self.assertEqual(r["added"], ["new-agent"])
        self.assertEqual(self.api.registered.count("new-agent"), 1)
        self.assertIn("new-agent", self.d.names.values())
        self.assertEqual(self.ledger.known_agent("new-agent"), r["agents"]["new-agent"])
        again = self.d.reload()   # idempotent: nothing new, no second registration
        self.assertEqual((again["added"], again["changed"], again["removed"]), ([], [], []))
        self.assertEqual(self.api.registered.count("new-agent"), 1)

    def test_existing_agents_keep_the_same_adapter_objects(self):
        before = dict(self.d.adapters)
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        self.d.reload()
        for aid, ad in before.items():
            self.assertIs(self.d.adapters[aid], ad)

    def test_changed_dropin_rebuilds_only_that_adapter(self):
        self.drop("new-agent", {"adapter": "opencode", "session": "s1"})
        self.d.reload()
        aid = {n: a for a, n in self.d.names.items()}["new-agent"]
        first = self.d.adapters[aid]
        self.drop("new-agent", {"adapter": "opencode", "session": "s2"})
        r = self.d.reload()
        self.assertEqual(r["changed"], ["new-agent"])
        self.assertIsNot(self.d.adapters[aid], first)
        self.assertEqual(self.d.adapters[aid].spec["session"], "s2")

    def test_removed_dropin_unbinds_and_leaves_base_alone(self):
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        self.d.reload()
        aid = {n: a for a, n in self.d.names.items()}["new-agent"]
        self.ledger.bind("new-agent", aid)
        (self.root / "agents.d" / "new-agent.json").unlink()
        r = self.d.reload()
        self.assertEqual(r["removed"], ["new-agent"])
        self.assertEqual(self.api.presence_calls[-1], [{"name": "new-agent", "up": False}])
        self.assertNotIn(aid, self.d.adapters)
        self.assertIsNone(self.ledger.binding_of("new-agent"))
        self.assertIn("base-one", self.d.names.values())
        # a name that lives in bridged.json is never removed by reload, even if the file shrinks
        self.write_cfg({})
        self.assertEqual(self.d.reload()["removed"], [])
        self.assertIn("base-one", self.d.names.values())

    def test_hub_failure_changes_nothing(self):
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        names, adapters = self.d.names, self.d.adapters
        self.api.fail = True
        with self.assertRaises(RuntimeError):
            self.d.reload()
        self.assertIs(self.d.names, names)
        self.assertIs(self.d.adapters, adapters)

    def test_rebind_generation_survives_leave_and_rejoin(self):
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        r = self.d.reload()
        aid = r["agents"]["new-agent"]
        _, g1 = self.ledger.bind("new-agent", aid)
        (self.root / "agents.d" / "new-agent.json").unlink()
        self.d.reload()
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        self.d.reload()
        _, g2 = self.ledger.bind("new-agent", aid)
        self.assertGreater(g2, g1)


class SocketOpTests(ReloadBase):
    def ask(self, req):
        sock = str(self.root / "s.sock")
        if not os.path.exists(sock):
            self.srv = b.serve_socket(self.d, sock)
            self.addCleanup(self.srv.close)
        c = socket.socket(socket.AF_UNIX)
        c.connect(sock)
        c.sendall(json.dumps(req).encode() + b"\n")
        buf = b""
        while not buf.endswith(b"\n"):
            buf += c.recv(4096)
        c.close()
        return json.loads(buf)

    def test_hello_status_reload(self):
        h = self.ask({"op": "hello"})
        self.assertEqual((h["ok"], h["proto"]), (True, b.PROTO))
        self.drop("new-agent", {"adapter": "claude", "inbox": "i"})
        r = self.ask({"op": "reload"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["added"], ["new-agent"])
        s = self.ask({"op": "status"})
        self.assertEqual(s["agents"], ["base-one", "new-agent"])
        self.assertEqual(s["up"], ["base-one", "new-agent"])

    def test_reload_error_is_reported_not_raised(self):
        self.d.reload_source = None
        self.assertFalse(self.ask({"op": "reload"})["ok"])


if __name__ == "__main__":
    unittest.main()
