"""Patch bump, release-loop guard, and idempotent re-run. No git and no network."""
import subprocess, sys, tempfile, unittest  # noqa: E401
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oss.release_cut import (  # noqa: E402
    apply_version, bump_patch, decide, read_version, release_subject, release_version,
)

ROOT = Path(__file__).resolve().parents[1]
PYPROJECT = '''[project]
name = "oss-client"
version = "0.1.4"
description = "x"
'''


class Version(unittest.TestCase):
    def test_bump_patch_increments_only_the_patch(self):
        self.assertEqual(bump_patch("0.1.4"), "0.1.5")
        self.assertEqual(bump_patch("0.1.9"), "0.1.10")
        self.assertEqual(bump_patch("1.9.9"), "1.9.10")
        for bad in ("1.2", "v0.1.4", "01.2.3", "0.1.4.post1", ""):
            with self.assertRaises(ValueError):
                bump_patch(bad)

    def test_release_subject_round_trips(self):
        self.assertEqual(release_subject("0.1.5"), "release: v0.1.5")
        self.assertEqual(release_version("release: v0.1.5"), "0.1.5")
        self.assertIsNone(release_version("release: v0.1.5\nextra"))
        self.assertIsNone(release_version("feat: release: v0.1.5"))

    def test_apply_version_changes_the_one_assignment(self):
        self.assertEqual(read_version(PYPROJECT), "0.1.4")
        updated = apply_version(PYPROJECT, "0.1.5")
        self.assertEqual(read_version(updated), "0.1.5")
        self.assertIn('name = "oss-client"', updated)
        self.assertEqual(apply_version(updated, "0.1.5"), updated)
        with self.assertRaises(ValueError):
            apply_version(PYPROJECT + 'version = "9.9.9"\n', "0.1.5")


class Decide(unittest.TestCase):
    def test_green_tip_cuts_the_next_patch(self):
        self.assertEqual(decide("abc", "abc", "aaa", "0.1.4", "Add the feed", ["v0.1.4"], ["v0.1.4"]),
                         ("cut", "0.1.5"))

    def test_a_release_commit_is_not_bumped_again(self):
        subject = release_subject("0.1.5")
        self.assertEqual(decide("def", "def", "abc", "0.1.5", subject, ["v0.1.5"], ["v0.1.5"]),
                         ("skip", "already published"))
        self.assertNotEqual(decide("def", "def", "abc", "0.1.5", subject, [], [])[0], "cut")

    def test_rerun_after_the_commit_was_pushed_does_not_cut_a_second_patch(self):
        # The workflow that cut v0.1.5 is re-run. main has moved to that release commit.
        subject = release_subject("0.1.5")
        self.assertEqual(decide("abc", "def", "abc", "0.1.5", subject, ["v0.1.5"], ["v0.1.5"]),
                         ("skip", "already published"))

    def test_rerun_publishes_when_the_tag_exists_and_the_release_does_not(self):
        subject = release_subject("0.1.5")
        self.assertEqual(decide("abc", "def", "abc", "0.1.5", subject, ["v0.1.5"], []),
                         ("publish", "0.1.5"))

    def test_a_release_commit_without_a_tag_is_tagged_without_another_bump(self):
        subject = release_subject("0.1.5")
        self.assertEqual(decide("def", "def", "abc", "0.1.5", subject, [], []),
                         ("tag-and-publish", "0.1.5"))

    def test_an_older_green_sha_is_not_cut_once_main_has_moved(self):
        self.assertEqual(decide("old", "new", "old", "0.1.6", "A later fix", ["v0.1.4"], ["v0.1.4"]),
                         ("skip", "not the tip of main"))

    def test_an_existing_next_tag_is_not_cut_again(self):
        self.assertEqual(decide("abc", "abc", "aaa", "0.1.4", "Add the feed", ["v0.1.5"], []),
                         ("skip", "tag already exists"))

    def test_a_release_subject_that_lies_about_the_version_fails(self):
        self.assertEqual(decide("def", "def", "abc", "0.1.4", "release: v0.1.5", [], []),
                         ("fail", "release subject does not match pyproject"))

    def test_someone_elses_release_commit_is_ignored(self):
        subject = release_subject("0.1.5")
        self.assertEqual(decide("other", "def", "abc", "0.1.5", subject, [], []),
                         ("skip", "not this run's release commit"))


class Command(unittest.TestCase):
    def test_plan_and_apply_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "subject.txt").write_text("Add the feed\n")
            (root / "tags.txt").write_text("v0.1.4\n")
            (root / "rels.txt").write_text("v0.1.4\n")
            (root / "pyproject.toml").write_text(PYPROJECT)
            plan = subprocess.run([sys.executable, "-m", "oss.release_cut", "plan",
                                   "--version", "0.1.4", "--subject-file", str(root / "subject.txt"),
                                   "--trigger-sha", "abc", "--tip-sha", "abc", "--tip-parent", "aaa",
                                   "--tags-file", str(root / "tags.txt"), "--releases-file", str(root / "rels.txt")],
                                  cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertEqual(plan.returncode, 0, plan.stderr)
            self.assertEqual(plan.stdout, "cut 0.1.5\n")
            applied = subprocess.run([sys.executable, "-m", "oss.release_cut", "apply", "0.1.5",
                                      "--pyproject", str(root / "pyproject.toml")],
                                     cwd=ROOT, capture_output=True, text=True, check=False)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertEqual(read_version((root / "pyproject.toml").read_text()), "0.1.5")
            subject = subprocess.run([sys.executable, "-m", "oss.release_cut", "subject", "0.1.5"],
                                     cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertEqual(subject.stdout, "release: v0.1.5\n")

    def test_workflow_cuts_only_after_the_ci_check_and_uses_the_release_subject(self):
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn("python -m unittest discover -s tests", text)
        self.assertIn("needs: ci", text)
        self.assertIn("github.ref == 'refs/heads/main'", text)
        self.assertIn("oss.release_cut", text)
        self.assertIn("oss-client-release-cut", text)
        self.assertIn('git commit -m "$msg"', text)
        self.assertIn("gh release view", text)
        self.assertNotIn("macos-latest", text)
        self.assertNotIn(".pkg", text)
