"""Dedicated tests for oss/sync/redact.py (TEST-34).

Covers all 12 secret pattern types with positive and negative corpora, overlap/precedence
behavior, a 600-case seeded property + idempotence test, and nested structure cleaning.
Every secret value in this file is purely synthetic and fake.
"""
import contextlib
import io
import json
import logging
from pathlib import Path
import random
import string
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _timing import assert_within  # noqa: E402
from oss.sync.redact import Redactor  # noqa: E402


# All 12 pattern types implemented in oss/sync/redact.py
ALL_TYPES = (
    "private-key",
    "jwt",
    "anthropic-key",
    "openai-key",
    "github-token",
    "aws-access-key",
    "google-key",
    "google-oauth",
    "slack-token",
    "bearer",
    "url-credential",
    "high-entropy",
)


def _fake_pem(label, body_seed):
    hdr = "-----" + "BEGIN " + label + "-----"
    ftr = "-----" + "END " + label + "-----"
    return f"{hdr}\n{body_seed}\n{ftr}"


def _make_positive_corpus():
    """Return list of (pattern_type, raw_secret, context_kind, sample_text, expected_summary)."""
    pem_rsa = _fake_pem("RSA PRIVATE KEY", "MIIEFAKE0000111122223333444455556666777788889999")
    pem_ec = _fake_pem("EC PRIVATE KEY", "MHcCAQEEIFAKEKEYDATA9999888877776666555544443333")
    jwt_1 = ".".join(["eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJ" + "zdWIiOiJmYWtlLXVzZXItMSJ9", "FakeSig0123456789abcdef"])
    jwt_2 = ".".join(["eyJ" + "hbGciOiJSUzI1NiJ9", "eyJ" + "pc3MiOiJmYWtlLXRlc3QifQ", "AnotherFakeSig_9876543210"])
    ant_1 = "sk-" + "ant-api03-FakeAnthropicKey0123456789ABCDEF"
    ant_2 = "sk-" + "ant-FakeAnthropicSecondKey9876543210"
    oai_1 = "sk-" + "proj-FakeOpenAIKey0123456789abcdefghij"
    oai_2 = "sk-" + "FakeLegacyOpenAIKey9876543210ABCDEF"
    gh_1 = "gh" + "p_FakeGitHubToken0123456789abcdefghijkl"
    gh_2 = "github_" + "pat_FakeFineGrainedToken_0123456789ABCDEFGH"
    aws_1 = "AK" + "IAFAKE0123456789AB"
    aws_2 = "AS" + "IAFAKE9876543210CD"
    gkey_1 = "AI" + "zaFakeGoogleApiKey0123456789ABCDEFGHI"
    gkey_2 = "AI" + "zaFakeSecondGoogleKey_9876543210JKLMN"
    goauth_1 = "ya" + "29.FakeGoogleOAuthToken_0123456789abcdef"
    goauth_2 = "ya" + "29.AnotherFakeOAuthToken9876543210ABCDEF"
    slack_1 = "xox" + "b-1111111111-2222222222-FakeSlackBotTok"
    slack_2 = "xox" + "p-3333333333-4444444444-FakeSlackUsrTok"
    bearer_1 = "FakeOpaqueBearerToken_0123456789abcdef=="
    bearer_2 = "AnotherFakeBearerValue.9876543210~xyz"
    urlcred_1 = "fakeuser:fakepass99"
    urlcred_2 = "ci_bot:FakeSecretPwd123"
    kv_1 = "aB3dE6gH9jK2mN5pQ8rS"
    kv_2 = "Zx9Cv8Bn7Ml6Kj5Hg4Fd"

    return [
        # 1. private-key
        ("private-key", pem_rsa, "prose", f"Found key material:\n{pem_rsa}\nrotate immediately.", {"private-key": 1}),
        ("private-key", pem_ec, "json", json.dumps({"pem": pem_ec, "note": "synthetic"}), {"private-key": 1}),
        # 2. jwt
        ("jwt", jwt_1, "prose", f"Session token {jwt_1} expired.", {"jwt": 1}),
        ("jwt", jwt_2, "url", f"https://app.example.invalid/cb?id_token={jwt_2}&ok=1", {"jwt": 1}),
        # 3. anthropic-key
        ("anthropic-key", ant_1, "shell", f"export ANTHROPIC_API_KEY={ant_1}", {"anthropic-key": 1}),
        ("anthropic-key", ant_2, "json", json.dumps({"provider": "anthropic", "val": ant_2}), {"anthropic-key": 1}),
        # 4. openai-key
        ("openai-key", oai_1, "shell", f"OPENAI_API_KEY={oai_1} python3 app.py", {"openai-key": 1}),
        ("openai-key", oai_2, "prose", f"Replace old key {oai_2} in staging.", {"openai-key": 1}),
        # 5. github-token
        ("github-token", gh_1, "shell", f"export GH_TOKEN={gh_1}", {"github-token": 1}),
        ("github-token", gh_2, "json", json.dumps({"github": gh_2}), {"github-token": 1}),
        # 6. aws-access-key
        ("aws-access-key", aws_1, "shell", f"AWS_ACCESS_KEY_ID={aws_1} aws sts get-caller-identity", {"aws-access-key": 1}),
        ("aws-access-key", aws_2, "prose", f"Temporary key {aws_2} was rotated.", {"aws-access-key": 1}),
        # 7. google-key
        ("google-key", gkey_1, "url", f"https://maps.example.invalid/v1?key={gkey_1}", {"google-key": 1}),
        ("google-key", gkey_2, "json", json.dumps({"gcp": gkey_2}), {"google-key": 1}),
        # 8. google-oauth
        ("google-oauth", goauth_1, "prose", f"OAuth access value {goauth_1} seen in trace.", {"google-oauth": 1}),
        ("google-oauth", goauth_2, "url", f"https://oauth.example.invalid/info?access_token={goauth_2}", {"google-oauth": 1}),
        # 9. slack-token
        ("slack-token", slack_1, "shell", f"SLACK_TOKEN={slack_1} ./notify.sh", {"slack-token": 1}),
        ("slack-token", slack_2, "json", json.dumps({"slack": slack_2}), {"slack-token": 1}),
        # 10. bearer
        ("bearer", bearer_1, "shell", f"curl -H 'Authorization: Bearer {bearer_1}' https://api.example.invalid/v1", {"bearer": 1}),
        ("bearer", bearer_2, "json", json.dumps({"authorization": f"bearer {bearer_2}"}), {"bearer": 1}),
        # 11. url-credential
        ("url-credential", urlcred_1, "url", f"https://{urlcred_1}@git.example.invalid/org/repo.git", {"url-credential": 1}),
        ("url-credential", urlcred_2, "shell", f"git clone https://{urlcred_2}@example.invalid/app.git", {"url-credential": 1}),
        # 12. high-entropy (key=value rule)
        ("high-entropy", kv_1, "shell", f"export app_secret={kv_1}", {"high-entropy": 1}),
        ("high-entropy", kv_2, "json", json.dumps({"db_password": kv_2}), {"high-entropy": 1}),
    ]


def _gen_secret(rng, kind):
    """Generate a clearly synthetic secret matching `kind` using seeded `rng`."""
    alnum = string.ascii_letters + string.digits
    url64 = alnum + "_-"
    upper_alnum = string.ascii_uppercase + string.digits

    def pick(chars, n):
        return "".join(rng.choice(chars) for _ in range(n))

    if kind == "private-key":
        label = rng.choice(["PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY", "PGP PRIVATE KEY BLOCK"])
        body = "\n".join(pick(alnum + "+/", 40) for _ in range(2))
        return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----"
    if kind == "jwt":
        return f"eyJ{pick(url64, 14)}.eyJ{pick(url64, 16)}.{pick(url64, 22)}"
    if kind == "anthropic-key":
        return "sk-ant-" + pick(url64, 24)
    if kind == "openai-key":
        prefix = rng.choice(["sk-", "sk-proj-", "sk-svcacct-", "sk-admin-"])
        return prefix + pick(url64, 24)
    if kind == "github-token":
        if rng.random() < 0.5:
            return rng.choice(["ghp_", "gho_", "ghu_", "ghs_", "ghr_"]) + pick(alnum, 36)
        return "github_pat_" + pick(alnum + "_", 36)
    if kind == "aws-access-key":
        return rng.choice(["AKIA", "ASIA", "AGPA", "AIDA", "AROA", "ANPA", "ANVA", "AIPA"]) + pick(upper_alnum, 16)
    if kind == "google-key":
        return "AIza" + pick(url64, 35)
    if kind == "google-oauth":
        return "ya29." + pick(url64, 28)
    if kind == "slack-token":
        return rng.choice(["xoxa-", "xoxb-", "xoxp-", "xoxr-", "xoxs-"]) + pick(alnum + "-", 20)
    if kind == "bearer":
        return "FakeTok" + pick(alnum + "._~+-", 20)
    if kind == "url-credential":
        return f"usr{pick(string.ascii_lowercase + string.digits, 5)}:pwd{pick(alnum, 10)}"
    if kind == "high-entropy":
        # Guarantee >= 2 character classes, at least one digit, and high Shannon entropy (>= 3.3)
        pool = list("aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uVwXyZ")
        rng.shuffle(pool)
        return "".join(pool[:24])
    raise ValueError(kind)


def _wrap_secret(rng, kind, secret):
    """Embed a generated secret in random prose, JSON, shell, or URL framing."""
    if kind == "bearer":
        tpl = rng.choice([
            f"Authorization: Bearer {secret}",
            f"curl -H 'authorization: bearer {secret}' https://api.example.invalid/x",
            json.dumps({"auth": f"Bearer {secret}"}),
        ])
        return tpl
    if kind == "url-credential":
        return rng.choice([
            f"https://{secret}@repo.example.invalid/team/proj.git",
            f"postgres://{secret}@db.example.invalid:5432/app",
        ])
    if kind == "high-entropy":
        kname = rng.choice(["api_key", "client_secret", "auth_token", "db_password", "service_pwd"])
        return rng.choice([
            f"{kname}={secret}",
            f"export {kname}='{secret}'",
            json.dumps({kname: secret, "env": "test"}),
        ])
    return rng.choice([
        f"Note from debug log: {secret} (rotated).",
        json.dumps({"value": secret, "ok": True}),
        f"export CRED={secret} && ./run.sh",
        f"https://example.invalid/callback?v={secret}&step=1",
    ])


class PositiveCorpusTests(unittest.TestCase):
    def test_all_12_types_have_at_least_two_positive_examples(self):
        corpus = _make_positive_corpus()
        by_type = {}
        for kind, *_ in corpus:
            by_type[kind] = by_type.get(kind, 0) + 1
        self.assertEqual(set(by_type.keys()), set(ALL_TYPES))
        for kind in ALL_TYPES:
            self.assertGreaterEqual(by_type[kind], 2, f"{kind} needs >= 2 positive examples")

    def test_positive_corpus_redacts_counts_and_never_leaks_raw_value(self):
        corpus = _make_positive_corpus()
        for idx, (kind, raw_secret, ctx, sample, expected_summary) in enumerate(corpus):
            with self.subTest(idx=idx, kind=kind, ctx=ctx):
                log_buf = io.StringIO()
                handler = logging.StreamHandler(log_buf)
                root_logger = logging.getLogger()
                root_logger.addHandler(handler)
                stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
                try:
                    with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                        r = Redactor()
                        out = r.text(sample)
                        summary = r.summary()
                finally:
                    root_logger.removeHandler(handler)

                self.assertIn(f"[REDACTED:{kind}]", out)
                self.assertEqual(summary, expected_summary)
                # Raw secret must never appear in output, counts, or any stdout/stderr/logging stream
                for leak_surface_name, text in (
                    ("output", out),
                    ("summary", json.dumps(summary)),
                    ("counts", repr(dict(r.counts))),
                    ("stdout", stdout_buf.getvalue()),
                    ("stderr", stderr_buf.getvalue()),
                    ("logging", log_buf.getvalue()),
                ):
                    self.assertNotIn(raw_secret, text, f"raw secret leaked into {leak_surface_name}")

    def test_clean_redacts_nested_structures_without_mutating_input(self):
        secret = "gh" + "p_FakeNestedStructToken0123456789abcdef"
        kv_secret = "aB3dE6gH9jK2mN5pQ8rS"
        original = {
            "meta": {"count": 3, "flag": True, "empty": None, "ratio": 0.5},
            "lines": [f"token={kv_secret}", {"nested": f"export GH_TOKEN={secret}"}],
        }
        snapshot = json.dumps(original, sort_keys=True)
        r = Redactor()
        cleaned = r.clean(original)
        self.assertEqual(json.dumps(original, sort_keys=True), snapshot, "input must not be mutated")
        self.assertNotIn(secret, json.dumps(cleaned))
        self.assertNotIn(kv_secret, json.dumps(cleaned))
        self.assertEqual(cleaned["meta"], original["meta"])
        self.assertEqual(cleaned["lines"][0], "token=[REDACTED:high-entropy]")
        self.assertEqual(cleaned["lines"][1]["nested"], "export GH_TOKEN=[REDACTED:github-token]")
        self.assertEqual(r.summary(), {"github-token": 1, "high-entropy": 1})


class NegativeCorpusTests(unittest.TestCase):
    def test_negative_corpus_is_never_redacted(self):
        samples = [
            # File paths (including paths with key/secret/token in names or assignments)
            ("path-abs", "/Users/alice/workspace/project/src/secret_key.py"),
            ("path-kv-abs", "key=/Users/alice/.ssh/id_ed25519_workstation"),
            ("path-kv-tilde", "token_file=~/.oss/agents/agent-1/token"),
            ("path-kv-rel", "secret_path=./config/credentials/dev_bundle.json"),
            ("path-kv-envvar", "api_key=$HOME/.config/oss/hub_key_file"),
            # Commit SHAs (full 40-char and short)
            ("sha-full", "Merged commit 823f898094777a7eede33c21b7396b4d9197763a into main"),
            ("sha-short", "git cherry-pick cb4151c 4f2b297 eb13058"),
            # UUIDs
            ("uuid-bare", "Conversation ec97bfe4-7448-4bfc-b7b8-3bc33a4b2ce6 finished"),
            ("uuid-kv", "request_id=550e8400-e29b-41d4-a716-446655440000"),
            # Base64 words below threshold (too short, low entropy, no digits, or plain prose)
            ("b64-short", "token=YWJjZGVmMTIz"),
            ("b64-low-entropy", "secret=AAAAAAAAAAAAAAAA1111"),
            ("b64-no-digits", "api_token=QWxwaGFCZXRhRXFtbWFEZWxYYQ=="),
            ("b64-bare-word", "Decoded payload aGVsbG93b3JsZDEyMzQ1Njc4OTA= in test output"),
            # Normal prose with "token" or "password"
            ("prose-password", "The user reset their password after the session token expired."),
            ("prose-token-flag", "Pass --token to authenticate with the password manager."),
            ("prose-kv-words", "password: see-the-operator-handbook-for-instructions"),
            # Version strings
            ("version-semver", "oss 1.2.3 (Python 3.13.5)"),
            ("version-prerelease", "release_version=2.10.1-beta.4+build.123"),
            ("version-kv-digits", "token_version=1.2.3.4.5.6.7.8.9.0"),
            # Non-credential URLs and git SSH remotes
            ("url-plain", "https://app.opensubspace.dev/console/agents"),
            ("url-ssh-git", "git@github.com:dwinter3/oss-client.git"),
            ("email-plain", "Contact support@example.invalid for onboarding."),
            # Short / non-matching prefixes
            ("short-sk", "sk-short-12345"),
            ("short-bearer", "Authorization: Bearer short123"),
        ]
        for label, sample in samples:
            with self.subTest(label=label):
                r = Redactor()
                out = r.text(sample)
                self.assertEqual(out, sample, f"negative sample {label!r} was unexpectedly redacted")
                self.assertEqual(r.summary(), {}, f"negative sample {label!r} produced non-empty counts")


class OverlapAndOrderTests(unittest.TestCase):
    def test_jwt_inside_bearer_header_prefers_jwt_and_is_idempotent(self):
        jwt = ".".join(["eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJ" + "zdWIiOiJmYWtlLXVzZXIifQ", "FakeSig_0123456789abc"])
        sample = f"Authorization: Bearer {jwt}"
        r = Redactor()
        out = r.text(sample)
        self.assertEqual(out, "Authorization: Bearer [REDACTED:jwt]")
        self.assertEqual(r.summary(), {"jwt": 1})
        self.assertNotIn(jwt, out)
        # Idempotent on second pass
        r2 = Redactor()
        self.assertEqual(r2.text(out), out)
        self.assertEqual(r2.summary(), {})

    def test_specific_key_inside_bearer_header_prefers_specific_type(self):
        ant = "sk-" + "ant-api03-FakeAnthropicBearer0123456789AB"
        r = Redactor()
        out = r.text(f"Authorization: Bearer {ant}")
        self.assertEqual(out, "Authorization: Bearer [REDACTED:anthropic-key]")
        self.assertEqual(r.summary(), {"anthropic-key": 1})
        self.assertNotIn(ant, out)

    def test_key_inside_url_credential_redacts_both_key_and_username(self):
        gh = "gh" + "p_FakeUrlCredToken0123456789abcdefghijk"
        sample = f"https://x-access-token:{gh}@github.com/dwinter3/oss-client.git"
        r = Redactor()
        out = r.text(sample)
        self.assertEqual(out, "https://[REDACTED:url-credential]@github.com/dwinter3/oss-client.git")
        self.assertNotIn(gh, out)
        self.assertNotIn("x-access-token", out)
        self.assertEqual(r.summary(), {"github-token": 1, "url-credential": 1})
        # Output text is idempotent on second pass
        self.assertEqual(Redactor().text(out), out)

    def test_anthropic_key_matches_before_generic_openai_key(self):
        ant = "sk-" + "ant-FakeAnthropicPrecedence0123456789"
        r = Redactor()
        out = r.text(ant)
        self.assertEqual(out, "[REDACTED:anthropic-key]")
        self.assertEqual(r.summary(), {"anthropic-key": 1})

    def test_specific_key_in_kv_assignment_does_not_double_count_high_entropy(self):
        oai = "sk-" + "proj-FakeOpenAIKvPrecedence0123456789"
        r = Redactor()
        out = r.text(f"api_key={oai}")
        self.assertEqual(out, "api_key=[REDACTED:openai-key]")
        self.assertEqual(r.summary(), {"openai-key": 1})

    def test_multiple_private_keys_and_truncated_private_key(self):
        k1 = _fake_pem("RSA PRIVATE KEY", "FAKEBODYONE0000111122223333")
        k2 = _fake_pem("EC PRIVATE KEY", "FAKEBODYTWO9999888877776666")
        r = Redactor()
        out = r.text(f"first:\n{k1}\nbetween-text\nsecond:\n{k2}\ndone")
        self.assertEqual(out, "first:\n[REDACTED:private-key]\nbetween-text\nsecond:\n[REDACTED:private-key]\ndone")
        self.assertEqual(r.summary(), {"private-key": 2})

        trunc = "-----" + "BEGIN OPENSSH PRIVATE KEY-----\nTRUNCATEDFAKEBODY1234567890"
        r_trunc = Redactor()
        out_trunc = r_trunc.text(f"prefix {trunc}")
        self.assertEqual(out_trunc, "prefix [REDACTED:private-key]")
        self.assertEqual(r_trunc.summary(), {"private-key": 1})


class PropertyTests(unittest.TestCase):
    def test_seeded_600_cases_never_leak_and_are_idempotent(self):
        t0 = time.monotonic()
        rng = random.Random(20261218)
        cases_per_type = 50  # 12 * 50 = 600 cases (> 500 required)
        total = 0

        for kind in ALL_TYPES:
            for _ in range(cases_per_type):
                total += 1
                secret = _gen_secret(rng, kind)
                sample = _wrap_secret(rng, kind, secret)

                r1 = Redactor()
                out1 = r1.text(sample)
                summary1 = r1.summary()

                self.assertNotIn(secret, out1, f"leak in case #{total} ({kind})")
                self.assertNotIn(secret, json.dumps(summary1), f"leak in summary #{total} ({kind})")
                self.assertIn("[REDACTED:", out1, f"missing redaction marker in case #{total} ({kind})")
                self.assertGreaterEqual(sum(summary1.values()), 1)

                # Idempotence: redacting an already-redacted string yields the exact same output
                r2 = Redactor()
                out2 = r2.text(out1)
                self.assertEqual(out2, out1, f"non-idempotent output in case #{total} ({kind})")

        self.assertEqual(total, 600)
        assert_within(self, 5.0, time.monotonic() - t0, "property test exceeded 5s budget")


if __name__ == "__main__":
    unittest.main()
