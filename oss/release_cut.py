"""Decide the next patch release for oss-client. Pure: no git, no network.

A merge to main, once CI is green, cuts the next patch (0.1.4 -> 0.1.5), tags vX.Y.Z and
publishes that tag. The commit that does the bump uses the subject from release_subject().
A later run that sees that subject does not bump again. A re-run that finds the tag already
published does nothing; a re-run that finds the tag but no GitHub release only publishes.
"""
import argparse, re  # noqa: E401
from pathlib import Path

_PART = r"(0|[1-9]\d*)"
VERSION_RE = re.compile(rf"^{_PART}\.{_PART}\.{_PART}$")
_VERSION_LINE = re.compile(rf'(?m)^(version\s*=\s*")({_PART}\.{_PART}\.{_PART})(")\s*$')
RELEASE_RE = re.compile(rf"^release: v({_PART}\.{_PART}\.{_PART})$")


def parse_version(text):
    if not isinstance(text, str) or VERSION_RE.fullmatch(text) is None:
        raise ValueError(f"not a patch version: {text!r}")
    return tuple(int(part) for part in text.split("."))


def bump_patch(version):
    major, minor, patch = parse_version(version)
    return f"{major}.{minor}.{patch + 1}"


def release_subject(version):
    parse_version(version)
    return f"release: v{version}"


def release_version(subject):
    match = RELEASE_RE.fullmatch(subject.strip())
    return match.group(1) if match else None


def read_version(text):
    found = _VERSION_LINE.findall(text)
    if len(found) != 1:
        raise ValueError("pyproject must contain exactly one version assignment")
    return found[0][1]


def apply_version(text, new):
    """Return text with the single version assignment set to new. Same version is a no-op."""
    parse_version(new)
    current = read_version(text)
    if current == new:
        return text
    return _VERSION_LINE.sub(lambda m: f"{m.group(1)}{new}{m.group(6)}", text, count=1)


def decide(trigger_sha, tip_sha, tip_parent, tip_version, tip_subject, tags, releases):
    """(action, detail). action is cut, publish, tag-and-publish, skip or fail.

    cut means bump tip_version and publish that new patch. The other publish actions never bump.
    """
    parse_version(tip_version)
    tags, releases = set(tags), set(releases)
    marked = release_version(tip_subject)
    if marked is not None:
        if marked != tip_version:
            return ("fail", "release subject does not match pyproject")
        if trigger_sha != tip_sha and trigger_sha != tip_parent:
            return ("skip", "not this run's release commit")
        tag = f"v{marked}"
        if tag in releases:
            return ("skip", "already published")
        if tag in tags:
            return ("publish", marked)
        return ("tag-and-publish", marked)
    if trigger_sha != tip_sha:
        return ("skip", "not the tip of main")
    nxt = bump_patch(tip_version)
    if f"v{nxt}" in tags or f"v{nxt}" in releases:
        return ("skip", "tag already exists")
    return ("cut", nxt)


def format_decision(decision):
    action, detail = decision
    return f"{action} {detail}"


def _lines(path):
    if not path:
        return []
    return [ln.strip() for ln in Path(path).read_text().splitlines() if ln.strip()]


def main(argv):
    parser = argparse.ArgumentParser(prog="oss.release_cut")
    sub = parser.add_subparsers(dest="cmd", required=True)
    plan = sub.add_parser("plan")
    plan.add_argument("--version", required=True)
    plan.add_argument("--subject-file", required=True)
    plan.add_argument("--trigger-sha", required=True)
    plan.add_argument("--tip-sha", required=True)
    plan.add_argument("--tip-parent", default="")
    plan.add_argument("--tags-file", default="")
    plan.add_argument("--releases-file", default="")
    sub.add_parser("subject").add_argument("version")
    applyp = sub.add_parser("apply")
    applyp.add_argument("version")
    applyp.add_argument("--pyproject", default="pyproject.toml")
    args = parser.parse_args(argv)
    if args.cmd == "subject":
        print(release_subject(args.version))
        return 0
    if args.cmd == "apply":
        path = Path(args.pyproject)
        path.write_text(apply_version(path.read_text(), args.version))
        return 0
    subject = Path(args.subject_file).read_text().splitlines()[0]
    decision = decide(args.trigger_sha, args.tip_sha, args.tip_parent, args.version, subject,
                      _lines(args.tags_file), _lines(args.releases_file))
    print(format_decision(decision))
    return 2 if decision[0] == "fail" else 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
