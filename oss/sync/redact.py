"""Secret scan and redaction. Runs on every string in a record before anything is written or hashed.
Each hit becomes [REDACTED:<type>]; only counts per type are kept. Matched values are never logged or returned."""
import math, re
from collections import Counter

_P = [  # (type, compiled regex); order matters: specific shapes before generic ones
    ("private-key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|\Z)")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")),
    ("anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}")),
    ("openai-key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16}\b")),
    ("google-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("google-oauth", re.compile(r"\bya29\.[0-9A-Za-z_\-]{20,}")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("bearer", re.compile(r"(?i)\b(bearer)(\s+)[A-Za-z0-9._~+/\-]{16,}=*")),
    ("url-credential", re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]{3,}(?=@)")),
]
# name = value where the name mentions key/secret/token/password and the value looks random
_KV = re.compile(r"""(?ix)
    ( [\w.\-]*(?:key|secret|token|passw(?:or)?d|pwd)[\w.\-]* ["']? \s* [:=] \s* ["']? )
    ( [A-Za-z0-9+/_\-=.~]{16,} )""")


def _entropy(s):
    c = Counter(s)
    return -sum(n / len(s) * math.log2(n / len(s)) for n in c.values())


def _looks_random(v):
    if v[0] in "/~.$" or v.lower().startswith(("http", "[redacted")):
        return False
    classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    return classes >= 2 and re.search(r"[0-9]", v) is not None and _entropy(v) >= 3.3


class Redactor:
    def __init__(self):
        self.counts = Counter()

    def text(self, s):
        for name, rx in _P:
            if name == "bearer":
                s, n = rx.subn(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED:bearer]", s)
            else:
                s, n = rx.subn(f"[REDACTED:{name}]", s)
            self.counts[name] += n
        hits = 0

        def kv(m):
            nonlocal hits
            if _looks_random(m.group(2)):
                hits += 1
                return m.group(1) + "[REDACTED:high-entropy]"
            return m.group(0)
        s = _KV.sub(kv, s)
        self.counts["high-entropy"] += hits
        return s

    def clean(self, obj):
        """Redact every string (and dict key's value) in a JSON-like structure; returns a new structure."""
        if isinstance(obj, str):
            return self.text(obj)
        if isinstance(obj, list):
            return [self.clean(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self.clean(v) for k, v in obj.items()}
        return obj

    def summary(self):
        return {k: v for k, v in sorted(self.counts.items()) if v}
