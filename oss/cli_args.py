"""Pure argument checks for the oss CLI.

No parser construction and no filesystem or network access. cli.py turns these results into argparse errors and exits.
Message strings stay byte-identical to the ones that used to live in cli.py.
"""
import difflib
import unicodedata

from .bridged import NAME_RE

# Docs literals that match NAME_RE. Exact match after one <> or {} pair is unwrapped, not a substring.
PLACEHOLDER_NAMES = frozenset({"agent_name", "your-agent", "name", "example", "my-agent", "changeme", "agent", "test",
                               "my-agent-name", "your-agent-name"})   # the two long forms the CLI's own examples used to print (OC-PLACEHOLDER-EXAMPLE-01)
QUOTES = "\u201c\u201d\u201e\u201f\u2018\u2019\u201a\u201b\u00ab\u00bb\u2039\u203a\"'`"
DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d"
HIDDEN = "\u00a0\u1680\u180e\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u200b\u200c\u200d\u202f\u205f\u2060\u3000\ufeff"
JOIN_EXAMPLE = "oss join --harness claude --agent sunny"
JSON_COMMANDS = frozenset({"doctor", "status", "whoami"})
JSON_ONLY = "--json is supported only by doctor, status and whoami"
NAME_SHAPE = "oss: --agent must be 2-48 chars of a-z 0-9 _ - and start with a letter or digit"

CMD_ALIASES = {
    "diagnose": "doctor",
    "diag": "doctor",
    "check": "doctor",
    "health": "doctor",
    "statuses": "status",
    "agents": "status",
    "list": "status",
    "ls": "status",
    "ps": "status",
    "connect": "join",
    "register": "join",
    "add": "join",
    "disconnect": "leave",
    "remove": "leave",
    "rm": "leave",
    "upgrade": "update",
    "start": "run",
    "launch": "run",
    "exec": "run",
    "handoff": "capture",
}
# Extra words for a mistyped command whose real replacement is more than one step (suggest only; never run anything).
JOIN_WORDS = frozenset(("agent", "add", "new", "create", "setup", "init", "onboard", "enroll", "register", "connect"))
CMD_HINTS = {"handoff": "`oss capture` reads a harness's history into files, and `oss push` then uploads them to your scope"}


class ArgProblem(Exception):
    """A validation refusal whose text cli.py raises as argparse.ArgumentTypeError."""


def clean_agent_name(value):
    """Undo paste damage in a name without ever rewriting one silently: one surrounding pair of quotes is stripped; a smart quote,
    Unicode dash or invisible space left inside is refused by name and U+code, because a-b and a<en dash>b must not collide."""
    s = str(value)
    if len(s) >= 2 and s[0] in QUOTES and s[-1] in QUOTES:
        s = s[1:-1]
    for i, ch in enumerate(s):
        if ch in QUOTES and ch not in "\"'`" or ch in DASHES or ch in HIDDEN:
            nm = unicodedata.name(ch, "UNKNOWN CHARACTER")
            if ch in DASHES:
                fix = "type a plain hyphen-minus - (U+002D) instead"
            elif ch in QUOTES:
                fix = "remove it; names use only a-z 0-9 _ - (quotes around the whole name are fine and are stripped)"
            else:
                fix = "delete it, or use - between words"
            hint = " Smart quotes typed; use plain characters." if ch in QUOTES and ch not in "\"'`" else ""
            raise ArgProblem(f"--agent has {ch!r} (U+{ord(ch):04X} {nm}) at position {i + 1}; {fix}.{hint}")
    return s


def agent_name(value):
    """Every --agent value: an empty or whitespace-only name is refused; paste damage is cleaned or refused."""
    if not str(value).strip():
        raise ArgProblem("--agent needs a name (got an empty value)")
    return clean_agent_name(value)


def unicode_dash_flag(raw):
    """A flag typed with a Unicode dash (macOS autocorrect turns -- into an em dash): (token, ascii form) or None."""
    for t in raw:
        if t == "--":
            return None
        k = 0
        while k < len(t) and (t[k] in DASHES or t[k] == "-"):
            k += 1
        if k and any(c in DASHES for c in t[:k]) and k < len(t) and t[k].isascii() and t[k].isalpha():
            return t, "--" + t[k:]
    return None


def unicode_dash_message(token, ascii_form):
    lead = next(c for c in token if c in DASHES)
    return (f"unknown option {token!r}: it starts with {lead!r} (U+{ord(lead):04X} {unicodedata.name(lead, 'DASH')}), not a plain -. "
            f"Did you mean {ascii_form.split('=')[0]}? Type two hyphens; autocorrect often turns -- into a long dash.")


def placeholder_key(name):
    """The reserved placeholder key for `name`, or None. Does not look at disk."""
    text = str(name or "").strip()
    if len(text) >= 2 and ((text[0] == "<" and text[-1] == ">") or (text[0] == "{" and text[-1] == "}")):
        text = text[1:-1].strip()
    key = text.casefold()
    if key in PLACEHOLDER_NAMES:
        return key
    return None


def placeholder_message(name, key):
    return (f"oss: --agent {name!r} is a reserved placeholder name ({key}). "
            "Pick a specific name for this agent, for example lane-7 or review-bot.")


def name_shape_message(name):
    if NAME_RE.match(name or ""):
        return None
    return NAME_SHAPE


def suggest_command(word, commands):
    low = word.strip().lower()
    if low in commands:
        return low
    if low in CMD_ALIASES and CMD_ALIASES[low] in commands:
        return CMD_ALIASES[low]
    for stem in (low.rstrip("s"), low[:-2] if low.endswith("es") else ""):
        if stem and stem in commands:
            return stem
    candidates = sorted(set(commands) | {k for k, v in CMD_ALIASES.items() if v in commands})
    match = difflib.get_close_matches(low, candidates, n=1, cutoff=0.6)
    if match:
        return CMD_ALIASES.get(match[0], match[0])
    return None


def command_hint(word):
    return CMD_HINTS.get(str(word).strip().lower())


def is_join_word(word):
    return str(word).strip().lower() in JOIN_WORDS


def json_rejection(command, tokens_before_double_dash):
    """The --json refusal, or None when this command accepts --json or the tokens do not ask for it."""
    if command in JSON_COMMANDS:
        return None
    if any(t == "--json" or t.startswith("--json=") for t in tokens_before_double_dash):
        return JSON_ONLY
    return None


def unknown_flags(tokens, known, takes_value):
    """Return unrecognized option tokens in `tokens` before `--`."""
    bad, skip_next = [], False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok == "--":
            break
        if not tok.startswith("-") or tok == "-":
            continue
        flag = tok.split("=", 1)[0]
        if flag in known or (flag.startswith("--") and sum(k.startswith(flag) for k in known) == 1):
            if "=" not in tok and flag in takes_value:
                skip_next = True
        else:
            bad.append(tok)
    return bad


def flag_error_msg(bad, known, *, cmd=None, top_options=None, sub_options=None, raw=None):
    base = "unrecognized arguments: " + " ".join(bad)
    first = bad[0].split("=", 1)[0]
    if cmd and top_options is not None and first in top_options:
        return f"{base}. {first!r} is a top-level flag; did you mean 'oss {first}'?"
    if not cmd and sub_options and raw:
        target = next((t for t in raw if t in sub_options), None)
        if target and first in sub_options[target]:
            return f"{base}. Put subcommand options after {target!r}; did you mean 'oss {target} {bad[0]}'?"
    match = difflib.get_close_matches(first, list(known), n=1, cutoff=0.6)
    help_cmd = f"oss {cmd} --help" if cmd else "oss --help"
    tail = f" Run '{help_cmd}' for options." if cmd else ""   # the top-level hint line already says it
    if match:
        return f"{base}. Did you mean {match[0]!r}?{tail}"
    return f"{base}.{tail}"


def agent_command_hint(raw, cmd_idx):
    """`oss agent ...` is not a command. Point at `oss join --agent`, and name the token they typed."""
    tokens = [t for t in raw[cmd_idx + 1:] if t != "--" and not t.startswith("-")]
    if tokens and tokens[0] in ("add", "new", "create"):
        tokens = tokens[1:]
    name = tokens[0] if tokens else None
    base = ("unknown command 'agent'. Did you mean 'join'? Wiring an agent is "
            "`oss join --harness HARNESS --agent NAME`, "
            f"for example `{JOIN_EXAMPLE}`")
    if not name:
        return base + ". Run 'oss join --help' for options."
    if NAME_RE.match(name):
        tail = f" The name is the --agent value: `oss join --agent {name}`."
    else:   # GRM-170: a token that is not a name could be anything typed after the command (a message body): never echo it
        tail = (" `oss join --agent NAME` takes the name. That token is not an agent name: "
                "2-48 chars of a-z 0-9 _ -, starting with a letter or digit.")
    return base + "." + tail + " Run 'oss join --help' for options."
