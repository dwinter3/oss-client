"""TEST-KEYCREATE-TEXT-NOLOG-01: the read-side key-error log sites keep up to KEYLOG_TEXT_MAX characters of str(e) (OC-KEYLOG-CUT-01). That is safe only because
those sites never see the one InboxKeyError text that names a DIRECTORY, the key-creation hard-link text ("... in <dir>); put OSS_HOME on a local filesystem"),
which is raised only on key creation (join, recover-key, inject). Two pins: (1) static: no read-side try body can reach a key-creation function; (2) dynamic:
with os.link failing, every reader over a missing/unusable key logs no path and no creation text, while join and recover-key still show it to the USER and
the inbox-key-create-failed event carries only reason and errno. Fakes only: temp dirs, synthetic keys, a patched os.link."""
import ast, contextlib, errno, io, json, os, sys, unittest  # noqa: E401
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_inbox_nomarker_readpath import NoMarker  # noqa: E402
from test_key_link_fallback import no_links  # noqa: E402
from test_cli import Env  # noqa: E402
from oss import paths  # noqa: E402
import test_evidence_text as ev  # noqa: E402  (the module, so its test classes are not collected here)
import bridged as b  # noqa: E402
import inbox_sig as sig  # noqa: E402

OSS = Path(__file__).resolve().parents[1] / "oss"
CREATORS = {"_create_key", "_create_new", "ensure_inbox_key", "recover_inbox_key"}
HARD_LINK_TEXT = "does not support hard links"


def parse(name):
    return ast.parse((OSS / name).read_text(encoding="utf-8"), filename=name)


def functions(tree):
    """{name: [FunctionDef...]} for every function and method in the module (names can repeat across classes)."""
    out = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.setdefault(n.name, []).append(n)
    return out


def calls_in(nodes):
    """Names called (f(...), x.f(...)) anywhere inside the given statements, nested functions included."""
    names = set()
    for stmt in nodes:
        for n in ast.walk(stmt):
            if isinstance(n, ast.Call):
                f = n.func
                names.add(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None)
    names.discard(None)
    return names


def reachable_from(entries):
    """Names reachable from `entries` through calls, following only names defined exactly once in oss/ (a name defined twice, like run or write, cannot be
    resolved by name, so it is not followed: that is the walk's known blind spot, covered by the allow-list and the dynamic tests below)."""
    defs = {}
    for p in sorted(OSS.glob("*.py")):
        for name, ds in functions(ast.parse(p.read_text(encoding="utf-8"))).items():
            defs.setdefault(name, []).extend(ds)
    uniq = {n for n, d in defs.items() if len(d) == 1}
    seen, todo = set(), list(entries)
    while todo:
        n = todo.pop()
        for d in defs.get(n, []):
            for c in calls_in(d.body):
                if c in CREATORS:
                    seen.add(c)
                elif c in uniq and c not in seen:
                    seen.add(c)
                    todo.append(c)
    return seen


def read_side_sites():
    """The try bodies guarded by `except InboxKeyError` in bridged.py and oss_mcp.py whose handler logs inbox-key-unusable (directly or through keylog/limiter)."""
    found = []
    for fname in ("bridged.py", "oss_mcp.py"):
        for n in ast.walk(parse(fname)):
            if not isinstance(n, ast.Try):
                continue
            for h in n.handlers:
                names = h.type and [x.id for x in ast.walk(h.type) if isinstance(x, ast.Name)]
                if names and "InboxKeyError" in names:
                    src = " ".join(ast.dump(s) for s in h.body)
                    if "inbox-key-unusable" in src or any(f in src for f in ("'fail'",)):
                        found.append((fname, n.lineno, n.body))
    return found


class Static(unittest.TestCase):
    def test_the_three_read_side_sites_are_found(self):
        got = sorted((f, len(body) > 0) for f, _, body in read_side_sites())
        self.assertEqual([f for f, _ in got], ["bridged.py", "oss_mcp.py", "oss_mcp.py"], "the daemon's read_inbox_key site, the pump's and the tool's")

    # What each try body calls today, by site. A new call here must be looked at: could it reach a creator?
    def test_no_read_side_try_body_calls_or_reaches_a_key_creation_function(self):
        sites = read_side_sites()
        allow = [{"inbox_key_path", "read_inbox_key"}, {"load"}, {"_inbox_tool"}]
        self.assertEqual([calls_in(body) for _, _, body in sorted(sites, key=lambda x: (x[0], x[1]))], [allow[0], allow[1], allow[2]],
                         "a read-side try body calls something new: check it cannot reach key creation (whose error text names a directory), then update this list")
        for fname, line, body in sites:
            with self.subTest(site=f"{fname}:try near line {line}"):
                direct = calls_in(body)
                self.assertEqual(sorted(direct & CREATORS), [], "this site's try body calls a key-creation function")
                self.assertEqual(sorted(reachable_from(direct) & CREATORS), [], "this site's try body can reach key creation through a uniquely-named call chain")

    def test_the_creation_text_is_raised_in_one_place_only(self):
        hits = [p.name for p in sorted(OSS.glob("*.py")) if HARD_LINK_TEXT in p.read_text(encoding="utf-8")]
        self.assertEqual(hits, ["inbox_keyfile.py"])
        funcs = [d.name for d in ast.walk(parse("inbox_keyfile.py")) if isinstance(d, ast.FunctionDef) and HARD_LINK_TEXT in ast.get_source_segment(
            (OSS / "inbox_keyfile.py").read_text(encoding="utf-8"), d)]
        self.assertEqual(funcs, ["_create_key"])


class Readers(NoMarker):
    """Every reader over an agent whose key is missing or unusable, with os.link failing for key files. Nothing may carry the agent directory or the creation text."""
    sparse = ev.Texts.sparse
    every_text = ev.Texts.every_text

    def setUp(self):
        super().setUp()
        self.events = []
        old = sig.on_event
        sig.on_event = lambda event, **kw: self.events.append((event, kw))
        self.addCleanup(setattr, sig, "on_event", old)
        self.links = []

    def failing_links(self):
        real = os.link

        def link(src, dst, *a, **k):
            if str(dst).endswith(".key"):
                self.links.append(str(dst))
                raise OSError(errno.EPERM, os.strerror(errno.EPERM), str(dst))
            return real(src, dst, *a, **k)
        return mock.patch.object(os, "link", link)

    def everything(self):
        """Run all five readers; return every string they logged, printed or answered."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.failing_links():
            texts = self.every_text()
        pool = [t for ts in texts.values() for t in ts] + [err.getvalue(), getattr(self, "pump_err", "")]
        pool += [json.dumps(kw, default=str) for _, kw in self.logs] + [json.dumps(kw, default=str) + e for e, kw in self.events]
        return texts, pool

    def check(self, texts, pool):
        self.assertTrue(texts.get("pump") and texts.get("daemon"), "the refusal was exercised, not skipped")
        root = str(self.d)
        for s in pool:
            self.assertNotIn(root, s, "a read-side log, stderr line, event or answer carries the agent directory")
            self.assertNotIn(str(self.inbox.parent), s)
            self.assertNotIn(HARD_LINK_TEXT, s)
            self.assertNotIn("OSS_HOME", s)
        self.assertEqual(self.links, [], "no reader tried to create a key")
        self.assertFalse(Path(str(self.inbox) + ".key").exists())

    def test_signed_history_without_a_key_logs_no_path_and_no_creation_text(self):
        self.history("signed")
        self.check(*self.everything())

    def test_a_lost_key_with_its_marker_logs_no_path_and_no_creation_text(self):
        self.history("signed")
        sig._write_marker(str(self.inbox) + ".key")
        self.check(*self.everything())

    def test_an_over_cap_inbox_logs_no_path_and_no_creation_text(self):
        self.sparse()
        self.check(*self.everything())

    def test_an_unusable_key_file_logs_no_path_and_no_creation_text(self):
        self.history("signed")
        Path(str(self.inbox) + ".key").write_text("not json")          # corrupt: classified, never recreated
        err, pool = io.StringIO(), []
        self.pump_err = ""
        with contextlib.redirect_stderr(err), self.failing_links():
            self.r_pump()
            for fn in (lambda: self.pulls(), lambda: self.mcp.find_message(str(self.inbox), "s-1")):
                with self.assertRaises(sig.InboxKeyError) as cm:       # corrupt is an InboxKeyError, not InboxKeyLost
                    fn()
                pool.append(str(cm.exception))
            pool.append(self.mcp.inbox_tool({"id": "s-1"})[1])
            self.r_daemon("s-1")
        pool += [err.getvalue(), self.pump_err] + [json.dumps(kw, default=str) for _, kw in self.logs]
        self.assertIn("inbox-key-unusable", self.pump_err, "the pump reported the unusable key")
        self.assertEqual(self.links, [], "no reader tried to create a key")
        for s_ in pool:
            self.assertNotIn(str(self.d), s_)
            self.assertNotIn(HARD_LINK_TEXT, s_)


class Creators(Env):
    def captured(self, *argv):
        events = []
        old = sig.on_event
        sig.on_event = lambda event, **kw: events.append((event, kw))
        try:
            with no_links(errno.EPERM):
                rc, out, err = self.join(*argv[1:]) if argv[0] == "join" else self.run_cli(*argv)
        finally:
            sig.on_event = old
        return rc, out + err, events

    def check_event(self, events, text):
        failed = [kw for e, kw in events if e == "inbox-key-create-failed"]
        self.assertEqual(failed, [{"reason": "link-unsupported", "errno": "EPERM"}], "only reason and errno, no path")
        for e, kw in events:
            self.assertNotIn(str(self.root), json.dumps(kw, default=str), "no event field carries a path")
        self.assertIn(HARD_LINK_TEXT, text)

    def test_join_prints_the_creation_text_to_the_user_and_the_event_has_no_path(self):
        rc, text, events = self.captured("join", "claude", "t-nolog1", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 1, text)
        self.assertIn("OSS_HOME", text)
        self.assertIn("EPERM in ", text)
        self.assertIn(str(paths.agent_dir("t-nolog1")), text, "the user-facing text names the directory, unchanged")
        self.check_event(events, text)

    def test_recover_key_prints_the_creation_text_to_the_user_and_the_event_has_no_path(self):
        rc, out, err = self.join("claude", "t-nolog2", "--workspace", str(self.root / "ws"))
        self.assertEqual(rc, 0, out + err)
        adir = paths.agent_dir("t-nolog2")
        (adir / "inbox.jsonl").write_text('{"id":"old","text":"x"}\n')
        (adir / "inbox.jsonl.key").unlink()
        rc, text, events = self.captured("recover-key", "--agent", "t-nolog2", "--yes")
        self.assertEqual(rc, 1, text)
        self.assertIn("oss recover-key:", text)
        self.assertIn("OSS_HOME", text)
        self.assertIn(str(adir), text)
        self.check_event(events, text)


if __name__ == "__main__":
    unittest.main()
