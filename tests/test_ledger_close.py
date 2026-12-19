"""LEDGER-CLOSE-01: every bridged.Ledger the CLI opens is closed again (no ResourceWarning: unclosed database)."""
import gc, sqlite3, sys, unittest, warnings  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss import bridged  # noqa: E402
from test_cli import Env  # noqa: E402


def is_closed(ledger):
    try:
        ledger.db.execute("select 1")
        return False
    except sqlite3.ProgrammingError:
        return True


class LedgerClose(Env):
    def tracked(self, fn):
        """Run fn; return (result, the Ledgers opened while it ran). The fixture's own daemon ledger was opened before."""
        opened = []
        real = bridged.Ledger.__init__

        def spy(self_, *a, **k):
            real(self_, *a, **k)
            opened.append(self_)
        with mock.patch.object(bridged.Ledger, "__init__", spy):
            return fn(), opened

    def join_t(self, name="t-lc", *extra):
        return self.join("opencode", name, "--session", "s", "--share-logs", "no", "--workspace", str(self.root / ("p-" + name)), *extra)

    def test_ledger_supports_close_and_with(self):
        led = bridged.Ledger(self.root / "x.db")
        self.assertFalse(is_closed(led))
        with led as same:
            self.assertIs(same, led)
        self.assertTrue(is_closed(led))
        with self.assertRaises(sqlite3.ProgrammingError):
            led.binding_of("x")

    def test_ledger_is_closed_when_the_with_body_raises(self):
        led = bridged.Ledger(self.root / "y.db")
        with self.assertRaises(RuntimeError):
            with led:
                raise RuntimeError("boom")
        self.assertTrue(is_closed(led))

    def test_join_closes_every_ledger_it_opens(self):
        (rc, out, err), opened = self.tracked(lambda: self.join_t())
        self.assertEqual(rc, 0, out + err)
        self.assertGreaterEqual(len(opened), 2)               # the binding probe and bridged.bind_agent
        self.assertTrue(all(is_closed(l) for l in opened), [is_closed(l) for l in opened])

    def test_a_rejoin_that_finds_the_binding_closes_its_probe(self):
        self.assertEqual(self.join_t()[0], 0)
        (rc, out, err), opened = self.tracked(lambda: self.join_t())
        self.assertEqual(rc, 0, out + err)
        self.assertIn("already bound", out)
        self.assertTrue(opened and all(is_closed(l) for l in opened))

    def test_join_dry_run_opens_no_ledger(self):
        (rc, out, err), opened = self.tracked(lambda: self.join_t("t-dry", "--dry-run"))
        self.assertEqual(rc, 0, out + err)
        self.assertEqual(opened, [])

    def test_doctor_closes_its_ledger(self):
        self.assertEqual(self.join_t()[0], 0)
        for argv in (("doctor",), ("doctor", "--json"), ("doctor", "--agent", "t-lc")):
            with self.subTest(argv=argv):
                (rc, out, err), opened = self.tracked(lambda: self.run_cli(*argv))
                self.assertGreaterEqual(len(opened), 1)
                self.assertTrue(all(is_closed(l) for l in opened))

    def test_doctor_closes_its_ledger_even_when_the_hub_check_fails(self):
        self.assertEqual(self.join_t()[0], 0)
        with mock.patch.object(bridged.Api, "policy", side_effect=OSError("down")):
            (rc, out, err), opened = self.tracked(lambda: self.run_cli("doctor"))
        self.assertTrue(opened and all(is_closed(l) for l in opened))

    def test_leave_closes_its_ledger(self):
        self.assertEqual(self.join_t()[0], 0)
        (rc, out, err), opened = self.tracked(lambda: self.run_cli("leave", "--agent", "t-lc"))
        self.assertEqual(rc, 0, out + err)
        self.assertTrue(opened and all(is_closed(l) for l in opened))

    def test_a_failed_bind_still_closes_the_ledger(self):
        self.assertEqual(self.join_t()[0], 0)
        (token,) = (self.ossh / "agents" / "t-lc" / "token",)
        token.unlink()                                            # force a fresh bind next time
        with mock.patch.object(bridged, "stage_token", side_effect=OSError("disk full")):
            (rc, _, _), opened = self.tracked(lambda: self.join_t())
        self.assertEqual(rc, 1)
        self.assertTrue(opened and all(is_closed(l) for l in opened))

    def test_join_doctor_and_leave_raise_no_resource_warning(self):
        """The whole lifecycle with ResourceWarning promoted to an error, collecting garbage after each step."""
        gc.collect()
        with warnings.catch_warnings(record=True) as seen:
            warnings.simplefilter("always", ResourceWarning)
            for step in (lambda: self.join_t("t-rw"), lambda: self.run_cli("doctor"), lambda: self.run_cli("doctor", "--json"),
                         lambda: self.run_cli("leave", "--agent", "t-rw")):
                step()
                gc.collect()
        unclosed = [str(w.message) for w in seen if issubclass(w.category, ResourceWarning) and "sqlite" in str(w.message)]
        self.assertEqual(unclosed, [])


if __name__ == "__main__":
    unittest.main()
