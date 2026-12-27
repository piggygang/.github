"""Which runner does each GitHub Actions job get, and may it have it?

Reads a checkout's workflows and works out every job's `runs-on` for each event
that starts it, through expressions, matrices, `if:` and called workflows with
their inputs' defaults. Then it holds the answer to the organization's rules:

- Code the organization trusts runs on RunsOn, on a runner the policy names.
- Code from a fork runs on GitHub's runners, never on RunsOn.
- What can't be worked out from the files is for a person to review.

The exceptions are in the checkout's .github/runner-policy.toml. README.md has
the rules, the file's format and the rollback.

    python3 -I policy.py --repository piggygang/<name> [--root <checkout>]

Exit 0: every job has a runner it may have. 1: a job is rejected or needs a
review. 2: the policy could not be applied. Needs Python 3.11 and PyYAML, which
GitHub's and RunsOn's Ubuntu 24.04 images have.
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import itertools
import json
import math
import os
import re
import secrets
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import yaml

OWNER = "piggygang"
CONFIG = ".github/runner-policy.toml"
DEFAULT_RUNNERS = ("2cpu-linux-x64",)
# What a RunsOn label may set besides its runner. Any other option can change
# what is launched (family, image, ami, ...), so it needs a review.
LABEL_OPTIONS = {"runner", "volume", "spot"}
ROLLBACK_MAX_DAYS = 14

# Events that run a fork's code with this repository's secrets and a token that
# can write.
FORBIDDEN_EVENTS = ("pull_request_target", "workflow_run")
# Events that can run a fork's code, and whose payload the fork check in
# `runs-on` doesn't cover.
FORK_EVENTS = ("merge_group", "pull_request_review", "pull_request_review_comment")

MAX_VALUES = 256
MAX_TEXT = 100_000
MAX_CALLS = 10


class PolicyError(Exception):
    """The policy can't be applied: a bad config file or a bad checkout."""


# ---------------------------------------------------------------------------
# YAML. A plain scalar is what it is to GitHub, which follows YAML 1.2. PyYAML
# follows 1.1, where `on` is true, 010 is 8, and 1_0 and 1:30 are numbers.


class _Loader(yaml.SafeLoader):
    yaml_implicit_resolvers = {}

    def construct_mapping(self, node, deep=False):
        names = [key.value.upper() for key, _ in node.value if isinstance(key, yaml.ScalarNode)]
        if twice := sorted({name for name in names if names.count(name) > 1}):
            raise yaml.YAMLError(f"{', '.join(twice)}: there twice, on line {node.start_mark.line + 1} or below it")
        return super().construct_mapping(node, deep)

    def construct_number(self, node):
        text = self.construct_scalar(node)
        if text[:2] in ("0x", "0o"):
            if (number := int(text[2:], 16 if text[1] == "x" else 8)) >= 2**31:
                raise yaml.YAMLError(f"{text} has more than 31 bits")
            return number
        return int(text) if re.fullmatch(r"[-+]?[0-9]+", text) else float(re.sub(r"\.(?=[inIN])", "", text))


for _name, _pattern, _first in (
    ("null", r"(?:~|null|Null|NULL|)\Z", ["~", "n", "N", ""]),
    ("bool", r"(?:true|True|TRUE|false|False|FALSE)\Z", list("tTfF")),
    ("int", r"(?:[-+]?[0-9]+|0o[0-7]+|0x[0-9a-fA-F]+)\Z", list("-+0123456789")),
    ("float", r"(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
              r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))\Z", list("-+.0123456789")),
):
    _Loader.add_implicit_resolver(f"tag:yaml.org,2002:{_name}", re.compile(_pattern), _first)
for _name in ("int", "float"):
    _Loader.add_constructor(f"tag:yaml.org,2002:{_name}", _Loader.construct_number)


def load_workflow(text: str) -> dict:
    try:
        if any(getattr(event, "tag", None) for event in yaml.parse(text, Loader=_Loader)):
            raise ValueError("it gives a value a YAML tag, which can make it another value")
        doc = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as err:
        raise ValueError(f"not valid YAML: {' '.join(str(err).split())}") from err
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict) or not doc["jobs"]:
        raise ValueError("not a workflow: it has no jobs")
    return doc


def job_lines(text: str) -> dict[str, int]:
    """The line each job's name is on, for annotations."""
    root = yaml.compose(text, Loader=_Loader)
    for key, value in root.value if isinstance(root, yaml.MappingNode) else []:
        if key.value == "jobs" and isinstance(value, yaml.MappingNode):
            return {name.value: name.start_mark.line + 1 for name, _ in value.value}
    return {}


# ---------------------------------------------------------------------------
# Expressions. Evaluating one gives every value it can take: one when all of it
# is known, several when a manual run's input or something unknown decides.


class _Unknown:
    def __repr__(self) -> str:
        return "UNKNOWN"


UNKNOWN = _Unknown()
UNKNOWN_TEXT = "<unknown>"  # an unknown value inside a longer text

# Text that is only known on GitHub, but not just any text: a label has to have
# this run's id, and a fork isn't a repository of ours. Each run of the policy
# makes the marks anew, so no workflow can have one in it.
_MARK = f" {secrets.token_hex(8)}"
RUN_ID = f"<run id{_MARK}>"
FORK_OWNER = f"<fork{_MARK}>"
FORK_NAME = f"<fork's name{_MARK}>"
FORK = f"{FORK_OWNER}/{FORK_NAME}"
CALLER_NAME = f"<caller{_MARK}>"
CALLER = f"{OWNER}/{CALLER_NAME}"  # a repository of ours that calls a workflow of this one
_MARKS = re.compile(f"({'|'.join(map(re.escape, (RUN_ID, FORK_OWNER, FORK_NAME, CALLER_NAME)))})")


class Open(dict):
    """A context known in part: a key it doesn't have is unknown, not null."""


class AnyOf(list):
    """A context entry with several possible values."""


def is_unknown(value, text: str = UNKNOWN_TEXT) -> bool:
    if value is UNKNOWN:
        return True
    if isinstance(value, str):
        return text in value
    if isinstance(value, dict):
        return any(is_unknown(item, text) for item in value.values())
    return isinstance(value, list) and any(is_unknown(item, text) for item in value)


def has_mark(value) -> bool:
    return is_unknown(value, _MARK)


def _distinct(values) -> list:
    out, seen = [], set()
    for value in values:
        key = "?" if value is UNKNOWN else type(value).__name__ + json.dumps(value, default=repr, sort_keys=True)
        if key not in seen:
            seen.add(key)
            out.append(value)
    # Too many to follow: say so instead of dropping some.
    return out if len(out) <= MAX_VALUES else [UNKNOWN]


def _combine(options: list[list]) -> list[tuple] | None:
    """Every way to pick one value from each list, or None if they are too many."""
    return list(itertools.product(*options)) if math.prod(map(len, options)) <= MAX_VALUES else None


_TOKEN = re.compile(
    r"\s*(?:(?P<text>'(?:[^']|'')*')"
    r"|(?P<number>0x[0-9a-fA-F]+|-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    r"|(?P<op>&&|\|\||==|!=|<=|>=|[<>!()\[\],.*])"
    r"|(?P<name>[A-Za-z_][\w-]*))"
)
_BINARY = (("||",), ("&&",), ("==", "!="), ("<", "<=", ">", ">="))  # loosest first


class _Expression:
    """Parses and evaluates one expression, the text between ${{ and }}."""

    def __init__(self, source: str, context: dict):
        self.context, self.tokens, self.at = context, [], 0
        source, position = source.strip(), 0
        while position < len(source):
            match = _TOKEN.match(source, position)
            if not match:
                raise ValueError(f"can't read {source[position:position + 20]!r}")
            self.tokens.append((match.lastgroup, match[match.lastgroup]))
            position = match.end()

    def values(self) -> list:
        tree = self._binary(0)
        if self.at != len(self.tokens):
            raise ValueError(f"unexpected {self.tokens[self.at][1]!r}")
        return self._evaluate(tree)

    def _next_is(self, *texts: str) -> bool:
        return self.at < len(self.tokens) and self.tokens[self.at][0] == "op" and self.tokens[self.at][1] in texts

    def _take(self, *expected: str) -> tuple[str, str]:
        if self.at >= len(self.tokens) or (expected and self.tokens[self.at][1] not in expected):
            raise ValueError(f"expected {' or '.join(expected) or 'more'}")
        self.at += 1
        return self.tokens[self.at - 1]

    def _binary(self, level: int):
        if level == len(_BINARY):
            return self._unary()
        tree = self._binary(level + 1)
        while self._next_is(*_BINARY[level]):
            operator = self._take()[1]
            tree = (operator, tree, self._binary(level + 1))
        return tree

    def _unary(self):
        if self._next_is("!"):
            self._take()
            return ("!", self._unary())
        tree = self._primary()
        while self._next_is(".", "["):
            if self._take()[1] == ".":
                kind, name = self._take()
                if kind != "name" and name != "*":
                    raise ValueError(f"{name!r} isn't a property")
                tree = ("member", tree, ("value", name))
            else:
                tree = ("member", tree, self._binary(0))
                self._take("]")
        return tree

    def _primary(self):
        kind, text = self._take()
        if kind == "text":
            return ("value", text[1:-1].replace("''", "'"))
        if kind == "number":
            return ("value", _number(text))
        if text == "(":
            tree = self._binary(0)
            self._take(")")
            return tree
        if kind != "name":
            raise ValueError(f"unexpected {text!r}")
        if text in ("true", "false", "null"):
            return ("value", {"true": True, "false": False, "null": None}[text])
        name = text.lower()
        if not self._next_is("("):
            return ("context", name)
        self._take()
        arguments = []
        while not self._next_is(")"):
            if arguments:
                self._take(",")
            arguments.append(self._binary(0))
        self._take(")")
        return ("call", name, arguments)

    def _evaluate(self, tree) -> list:
        kind = tree[0]
        if kind == "value":
            return [tree[1]]
        if kind == "context":
            return _entry(self.context.get(tree[1], UNKNOWN))
        if kind == "!":
            return _distinct(
                choice for value in self._evaluate(tree[1])
                for choice in ((True, False) if _undecided(value) else (not truthy(value),))
            )
        if kind in ("&&", "||"):
            out = []
            for value in self._evaluate(tree[1]):
                if _undecided(value):
                    out += [value, *self._evaluate(tree[2])]
                else:
                    out += [value] if truthy(value) == (kind == "||") else self._evaluate(tree[2])
            return _distinct(out)
        if kind == "member":
            pairs = _combine([self._evaluate(tree[1]), self._evaluate(tree[2])])
            return [UNKNOWN] if pairs is None else _distinct(v for base, key in pairs for v in _member(base, key))
        if kind == "call":
            picks = _combine([self._evaluate(argument) for argument in tree[2]])
            return [UNKNOWN] if picks is None else _distinct(_call(tree[1], pick) for pick in picks)
        pairs = _combine([self._evaluate(tree[1]), self._evaluate(tree[2])])
        if pairs is None:
            return [True, False]
        return _distinct(choice for a, b in pairs for choice in _compare(kind, a, b))


def _undecided(value) -> bool:
    """Whether nobody can tell if it counts as true. An object always does."""
    return value is UNKNOWN or (isinstance(value, str) and is_unknown(value))


def _entry(value) -> list:
    return list(value) if isinstance(value, AnyOf) else [value]


def _member(base, key) -> list:
    if base is UNKNOWN or is_unknown(key) or has_mark(key) or key == "*":
        return [UNKNOWN]
    if isinstance(base, list):
        # Any key counts as a number here: '0', null and false are the first.
        place = _number(key)
        if place is UNKNOWN:
            return [UNKNOWN]
        return [base[math.floor(place)] if 0 <= place < len(base) else None]
    if isinstance(base, dict) and not isinstance(key, (dict, list)):
        same = [(name, _compare("==", as_text(name), as_text(key))) for name in base]
        same = [(name, answers) for name, answers in same if True in answers]
        if len(same) == 1 and same[0][1] == [True]:
            return _entry(base[same[0][0]])
        return [UNKNOWN if same or isinstance(base, Open) else None]
    return [None]


def truthy(value) -> bool:
    if isinstance(value, float) and math.isnan(value):
        return False
    return value not in (None, False, 0, "") or isinstance(value, (dict, list))


def _number(value):
    """What GitHub makes of a value it needs a number for (ParseNumber in the
    ExpressionUtility.cs of actions/runner). Python's float() takes more: 1_0,
    and the digits of every script."""
    if value is None:
        return 0.0
    if isinstance(value, (bool, int, float)):
        return float(value)
    if not isinstance(value, str):
        return math.nan
    text = value.strip(" \t\r\n")
    if re.fullmatch(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?", text):
        number = float(text)
        return number if math.isfinite(number) else UNKNOWN
    if re.fullmatch(r"0x[0-9a-fA-F]+|0o[0-7]+", text):  # 32 bits, and what is over comes out negative
        number = int(text[2:], 16 if text[1] == "x" else 8)
        return float(number) if number < 2**31 else UNKNOWN
    if text in ("", "Infinity", "-Infinity"):
        return float(text or 0)
    # The .NET versions differ on infinity in other spellings, and on white
    # space and control characters.
    odd = re.fullmatch(r"[-+]?infinity", text, re.IGNORECASE) or not re.fullmatch(r"[ -~]*", text)
    return UNKNOWN if odd else math.nan


def _apart(a: str, b: str) -> bool:
    """Whether one is a fork's name or owner, and the other is ours."""
    return any(one in (FORK, FORK_OWNER) and other.lower().split("/")[0] == OWNER for one, other in ((a, b), (b, a)))


def _same_text(a: str, b: str) -> list[bool]:
    if a == b:
        return [True]
    if _apart(a, b):
        return [False]
    one, other = ([piece for piece in _MARKS.split(text) if piece] for text in (a, b))
    same = sum(1 for _ in itertools.takewhile(lambda pair: pair[0] == pair[1], zip(one, other)))
    one, other = one[same:], other[same:]  # what both start with says nothing
    if sum(map(has_mark, one)) < sum(map(has_mark, other)):
        one, other = other, one
    marks = [piece for piece in one if has_mark(piece)]
    # GitHub ignores case, and .NET's rules for that aren't Python's past ASCII.
    if len(marks) > 1 or has_mark(other) or not "".join(one + other).isascii():
        return [True, False]
    text = "".join(other).upper()
    if not marks:
        return ["".join(one).upper() == text]
    place = one.index(marks[0])
    before, after = ("".join(pieces).upper() for pieces in (one[:place], one[place + 1:]))
    between = text[len(before):len(text) - len(after)]
    fits = (text == before + between + after and between
            and (marks[0] != RUN_ID or between.isdigit()))
    return [True, False] if fits else [False]


def _compare(operator: str, a, b) -> list[bool]:
    """The answers GitHub can give: one when that is certain, else both."""
    either = [True, False]
    if is_unknown(a) or is_unknown(b):
        return either
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return either if type(a) is type(b) else [operator == "!="]
    if isinstance(a, str) and isinstance(b, str):
        if operator in ("==", "!="):
            return [answer == (operator == "==") for answer in _same_text(a, b)]
        if has_mark(a + b) or not (a + b).isascii():
            return either
        a, b = a.upper(), b.upper()
    elif type(a) is not type(b) or not isinstance(a, bool):
        if has_mark(a) or has_mark(b):
            return either
        a, b = _number(a), _number(b)
        if a is UNKNOWN or b is UNKNOWN:
            return either
    return [{"==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[operator]]


def as_text(value) -> str:
    if value is UNKNOWN:
        return UNKNOWN_TEXT
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)):
        # GitHub writes 15 digits, and an exponent sooner than Python does.
        if value and 1e-4 <= abs(value) < 1e15 or str(value) in ("0", "0.0"):
            text = str(int(value)) if value == int(value) else repr(value)
            if len(text.strip("-0.").replace(".", "")) <= 15:
                return text
        return UNKNOWN_TEXT
    if isinstance(value, (dict, list)):
        return "Object" if isinstance(value, dict) else "Array"
    return str(value)


def _joined(separator: str, parts: list[str]):
    """No label or name is near the limit, and calls inside each other could
    make a text grow without end."""
    size = sum(map(len, parts)) + len(separator) * len(parts)
    return separator.join(parts) if size <= MAX_TEXT else UNKNOWN


def _json_number(text: str) -> float:
    if not math.isfinite(number := float(text)):
        raise ValueError(f"{text} isn't a number in JSON, or is too large")
    return number


def _call(name: str, arguments: tuple):
    if any(is_unknown(argument) for argument in arguments) and name != "format":
        return UNKNOWN
    try:
        if name == "format":
            template, rest = as_text(arguments[0]), [as_text(argument) for argument in arguments[1:]]
            if not re.fullmatch(r"(?:[^{}]|\{\{|\}\}|\{[0-9]+\})*", template):
                return UNKNOWN  # an error on GitHub
            parts = re.split(r"(\{\{|\}\}|\{[0-9]+\})", template)
            parts[1::2] = [part[0] if part in ("{{", "}}") else rest[int(part[1:-1])] for part in parts[1::2]]
            return _joined("", parts)
        if name == "fromjson":
            return json.loads(arguments[0], parse_int=_json_number, parse_float=_json_number,
                              parse_constant=_json_number)
        if name == "contains" and isinstance(arguments[0], list):
            answers = [_compare("==", item, arguments[1]) for item in arguments[0]]
            return True if [True] in answers else UNKNOWN if [True, False] in answers else False
        if name == "join":
            items, separator = arguments if len(arguments) == 2 else (*arguments, ",")
            if isinstance(items, dict):
                return ""
            separator = "," if isinstance(separator, (dict, list)) else as_text(separator)
            return _joined(separator, [as_text(item) for item in (items if isinstance(items, list) else [items])])
        if name in ("contains", "startswith", "endswith"):
            text, part = map(as_text, arguments)
            if any(isinstance(argument, (dict, list)) for argument in arguments):
                return UNKNOWN
            if has_mark(text + part) or not (text + part).isascii():
                return UNKNOWN
            text, part = text.upper(), part.upper()
            return {"contains": part in text, "startswith": text.startswith(part),
                    "endswith": text.endswith(part)}[name]
    except (IndexError, TypeError, ValueError):
        return UNKNOWN
    return UNKNOWN  # success(), hashFiles(), toJSON() and whatever comes later


def _template(text: str) -> list[tuple[bool, str]]:
    """The parts of a text in order, each with whether it is an expression."""
    parts, position = [], 0
    while (start := text.find("${{", position)) >= 0:
        end, quoted = start + 3, False
        while end < len(text) and (quoted or not text.startswith("}}", end)):
            quoted ^= text[end] == "'"
            end += 1
        if end >= len(text):
            raise ValueError("an expression has no end")
        parts += [(False, text[position:start]), (True, text[start + 3:end])]
        position = end + 2
    return [part for part in [*parts, (False, text[position:])] if part[0] or part[1]]


def resolve(value, context: dict) -> list:
    """Every value a YAML value can take once its expressions are evaluated."""
    if isinstance(value, str):
        if "${{" not in value:
            return [value]
        try:
            parts = _template(value)
            options = [_Expression(text, context).values() if code else [text] for code, text in parts]
        except ValueError:
            return [UNKNOWN]
        if len(parts) == 1:
            return options[0]
        picks = _combine(options)
        if picks is None:
            return [UNKNOWN]
        return _distinct(_joined("", [as_text(item) for item in pick]) for pick in picks)
    if isinstance(value, (list, dict)):
        if isinstance(value, dict) and any("${{" in as_text(key) for key in value):
            return [UNKNOWN]
        items = value if isinstance(value, list) else list(value.values())
        picks = _combine([resolve(item, context) for item in items])
        if picks is None:
            return [UNKNOWN]
        return [list(pick) if isinstance(value, list) else dict(zip(value, pick, strict=True)) for pick in picks]
    return [value]


# ---------------------------------------------------------------------------
# Matrices


def matrix_legs(job: dict, context: dict) -> list[dict]:
    """The `matrix` context of each job the matrix starts."""
    strategy = job.get("strategy")
    if strategy is None:
        return [{}]
    legs = []
    for candidate in resolve(strategy, context):
        matrix = candidate.get("matrix") if isinstance(candidate, dict) else UNKNOWN
        legs += [{}] if matrix is None else _expand(matrix)
    return _distinct(legs) if len(legs) <= MAX_VALUES else [Open()]


def _fits(entry, value) -> list[bool]:
    """Whether a value is the one an `include` or `exclude` entry names: every
    answer GitHub can give. It compares each value inside the entry with ==
    (MatrixFilter in actions/runner), so 1 is '1', and an object may have more."""
    if not isinstance(entry, (dict, list)):
        return _compare("==", value, entry)
    answers = [
        _distinct(answer for inner in _member(value, key) for answer in _fits(item, inner))
        for key, item in (entry.items() if isinstance(entry, dict) else enumerate(entry))
    ]
    if [False] in answers:
        return [False]
    return [True] if all(answer == [True] for answer in answers) else [True, False]


def _lower_keys(mapping: dict) -> dict:
    """GitHub finds a matrix's names in any case."""
    lower = {as_text(key).lower(): value for key, value in mapping.items()}
    if len(lower) != len(mapping) or not "".join(lower).isascii():
        raise ValueError("two names are the same to GitHub, or could be")
    return lower


def _expand(matrix) -> list[dict]:
    if not isinstance(matrix, dict):
        return [Open()]
    axes = {key: value for key, value in matrix.items() if key not in ("include", "exclude")}
    include, exclude = matrix.get("include") or [], matrix.get("exclude") or []
    # An axis nobody can know has one leg, whose value is unknown. An unknown
    # include can put anything in any leg.
    if include is UNKNOWN or (include and is_unknown(matrix)):
        return [Open()]
    if not isinstance(include, list) or not all(isinstance(entry, dict) for entry in include):
        return [Open()]
    exclude = [entry for entry in exclude if isinstance(entry, dict) and entry] if isinstance(exclude, list) else []
    try:
        axes = _lower_keys(axes)
        include, exclude = [[_lower_keys(entry) for entry in entries] for entries in (include, exclude)]
    except ValueError:
        return [Open()]
    picks = _combine([value if isinstance(value, list) else [value] for value in axes.values()])
    if picks is None:
        return [Open()]
    legs = []
    for pick in picks if axes else []:
        leg = dict(zip(axes, pick, strict=True))
        answers = [_fits(entry, leg) for entry in exclude if entry.keys() <= axes.keys()]
        # A leg goes only when it is certain that an entry names it.
        if [True] in answers:
            continue
        if include and [True, False] in answers:
            return [Open()]
        legs.append(leg)
    # An entry gives what is new in it to every leg it names, and is a leg of
    # its own when it names none.
    added, alone = [{} for _ in legs], []
    for entry in include:
        named = {key: value for key, value in entry.items() if key in axes}
        answers = [_fits(named, leg) for leg in legs]
        if [True, False] in answers:
            return [Open()]
        for more, answer in zip(added, answers, strict=True):
            if answer == [True]:
                more.update({key: value for key, value in entry.items() if key not in axes})
        if [True] not in answers:
            alone.append(entry)
    return [leg | more for leg, more in zip(legs, added, strict=True)] + alone or [{}]


# ---------------------------------------------------------------------------
# Runners

GITHUB_HOSTED = re.compile(r"(?:ubuntu|windows|macos)-.+", re.IGNORECASE)


@dataclass(frozen=True)
class Target:
    kind: str  # "github", "runs-on" or "unknown"
    label: str
    problem: str = ""  # why it needs a review, or what is wrong with a RunsOn label


def target(value, runners: tuple[str, ...]) -> Target:
    """What one resolved `runs-on` asks for."""
    if isinstance(value, dict):
        shown = ", ".join(f"{key}: {as_text(item)}" for key, item in value.items()).replace(_MARK, "")
        return Target("unknown", f"{{{shown}}}", "a runner group: what is in it is set outside the workflow")
    labels = [as_text(item) for item in value] if isinstance(value, list) else [as_text(value)]
    shown = (labels[0] if len(labels) == 1 else f"[{', '.join(labels)}]").replace(_MARK, "")
    if len(labels) == 1 and labels[0].lower().startswith("runs-on="):
        return Target("runs-on", shown, _label_problem(labels[0], runners).replace(_MARK, ""))
    known = not is_unknown(value) and not has_mark(value)
    if len(labels) == 1 and GITHUB_HOSTED.fullmatch(labels[0].strip()) and known:
        return Target("github", shown)
    if is_unknown(value):
        return Target("unknown", shown, "it can't be worked out from the workflow files")
    if not "".join(labels).strip():
        return Target("unknown", "(none)", "the job has no runs-on, or one that comes out empty")
    if len(labels) > 1:
        return Target("unknown", shown, "only a self-hosted runner has several labels, and it needs all of these")
    return Target("unknown", shown, "it isn't a runner this policy knows")


def _label_problem(label: str, runners: tuple[str, ...]) -> str:
    first, *rest = label.split("/")
    if first != f"runs-on={RUN_ID}":
        return "a RunsOn label starts with runs-on=${{ github.run_id }}, so that no other run takes its runner"
    options = [part.partition("=")[::2] for part in rest]
    names = [name for name, _ in options]
    if is_unknown(label):
        return "part of the RunsOn label can't be worked out from the workflow files"
    if len(set(names)) != len(names):
        return "the RunsOn label sets an option twice"
    if unknown := sorted(set(names) - LABEL_OPTIONS):
        return f"the RunsOn label sets {', '.join(unknown)}, which this policy doesn't know"
    runner = dict(options).get("runner")
    if runner not in runners:
        return f"the runner is {runner or 'not named'}, and this repository may use {', '.join(runners)}"
    return ""


# ---------------------------------------------------------------------------
# Events: the ways a workflow starts, and whose code each one runs.


@dataclass(frozen=True)
class Scenario:
    event: str
    name: str
    trusted: bool
    github: dict = field(hash=False, compare=False)


def _github(event: str, repository: str, *, ref_type=UNKNOWN, fork: bool | None = None) -> Open:
    owner = repository.split("/")[0]
    payload = Open(repository=Open(full_name=repository, owner=Open(login=owner)))
    if fork is None:
        payload["pull_request"] = None if event not in FORK_EVENTS else UNKNOWN
    else:
        head = FORK if fork else repository
        payload["pull_request"] = Open(
            # Not their `fork`: that says whether a repository is one of any other,
            # which this one can be too.
            head=Open(repo=Open(full_name=head, owner=Open(login=head.split("/")[0]))),
            base=Open(repo=Open(full_name=repository, owner=Open(login=owner))),
        )
    return Open(event_name=event, repository=repository, repository_owner=owner, run_id=RUN_ID,
                ref_type=ref_type, event=payload)


def triggers(doc: dict) -> dict[str, dict]:
    on = doc.get("on")
    if isinstance(on, str):
        on = [on]
    if isinstance(on, list):
        on = dict.fromkeys(map(as_text, on))
    if not isinstance(on, dict) or not on:
        raise ValueError("it has no events")
    return {as_text(event).lower(): config if isinstance(config, dict) else {} for event, config in on.items()}


def scenarios(event: str, config: dict, repository: str) -> list[Scenario]:
    def on_ref(ref_type: str) -> Scenario:
        return Scenario(event, f"{event} ({ref_type})", True, _github(event, repository, ref_type=ref_type))

    if event == "pull_request":
        ours = Scenario(event, event, True, _github(event, repository, ref_type="branch", fork=False))
        fork = Scenario(event, "pull_request (fork)", False,
                        _github(event, repository, ref_type="branch", fork=True))
        return [ours, fork]
    if event in FORK_EVENTS:
        return [Scenario(event, event, False, _github(event, repository))]
    if event == "push":
        # A filter for branches alone leaves tags out, and the other way round.
        branches = "branches" in config or "branches-ignore" in config
        tags = "tags" in config or "tags-ignore" in config
        return [on_ref(ref) for ref, own, other in (("branch", branches, tags), ("tag", tags, branches))
                if own or not other]
    if event == "release":
        return [on_ref("tag")]
    if event in ("workflow_dispatch", "create", "delete", "repository_dispatch"):
        return [on_ref("branch"), on_ref("tag")]
    if event == "schedule":
        return [Scenario(event, event, True, _github(event, repository, ref_type="branch"))]
    return [Scenario(event, event, True, _github(event, repository))]


def typed(value, kind: str | None):
    """What an input is in the workflow that has it."""
    if value is UNKNOWN or kind == "boolean" and isinstance(value, bool):
        return value
    if kind in ("boolean", "number"):
        return value if kind == "number" and type(value) in (int, float) else UNKNOWN
    return as_text(value)


def input_specs(config: dict):
    """The inputs of an event and what they say about each, in lower case."""
    for name, spec in (config.get("inputs") or {}).items():
        yield name, {as_text(key).lower(): value for key, value in spec.items()} if isinstance(spec, dict) else {}


def dispatch_inputs(config: dict) -> dict:
    """What a manual run can give each input."""
    values = {}
    for name, spec in input_specs(config):
        if spec.get("type") == "boolean":
            values[name] = AnyOf([True, False])
        elif spec.get("type") == "choice" and isinstance(spec.get("options"), list):
            values[name] = AnyOf(map(as_text, spec["options"]))
        else:  # whatever the person types
            values[name] = AnyOf([*([typed(spec["default"], spec.get("type"))] if "default" in spec else []), UNKNOWN])
    return values


# ---------------------------------------------------------------------------
# Jobs


@dataclass(frozen=True)
class Use:
    """A job, in one scenario, and a runner it can ask for there."""

    workflow: str
    job: str  # "caller/called" for the job of a called workflow
    scenario: Scenario
    target: Target


REMOTE_CALL = re.compile(r"([\w.-]+/[\w.-]+)/(\.github/workflows/[^/@]+\.ya?ml)@(.+)")
LOCAL_CALL = re.compile(r"\./(\.github/workflows/[^/@]+\.ya?ml)")


def fetch(repository: str, path: str, sha: str) -> str:
    """A called workflow's text from GitHub, at a commit."""
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repository}/contents/{urllib.parse.quote(path)}?ref={sha}",
        headers={"Accept": "application/vnd.github.raw+json", "User-Agent": "runner-policy"},
    )
    if token := os.environ.get("GITHUB_TOKEN"):
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.read().decode()
    except (OSError, urllib.error.URLError, UnicodeDecodeError) as err:
        raise ValueError(f"GitHub didn't give it: {err}") from err


class Reader:
    """Follows a workflow's jobs, and those of the workflows it calls."""

    def __init__(self, files: dict[str, str], runners: tuple[str, ...], get=fetch):
        self.files, self.runners, self.get = files, runners, get
        self.given: dict[tuple[str, str, str], str | ValueError] = {}

    def text(self, repository: str, path: str, sha: str) -> str:
        """A called workflow's text. Every event and matrix leg needs it, and a commit doesn't change: ask once."""
        where = (repository, path, sha)
        if where not in self.given:
            try:
                self.given[where] = self.get(*where)
            except ValueError as err:
                # Its first use fails the check, so asking again can't help.
                self.given[where] = err
        if isinstance(given := self.given[where], ValueError):
            raise ValueError(str(given))
        return given

    def called(self, uses: str, source: tuple[str, str] | None) -> tuple[dict, tuple[str, str] | None]:
        """A called workflow and where its own ./ calls are read from."""
        if local := LOCAL_CALL.fullmatch(uses):
            if source:
                return load_workflow(self.text(source[0], local[1], source[1])), source
            if local[1] not in self.files:
                raise ValueError("no such file")
            return load_workflow(self.files[local[1]]), None
        remote = REMOTE_CALL.fullmatch(uses)
        if not remote:
            raise ValueError("it isn't the path of a workflow")
        if not re.fullmatch(r"[0-9a-f]{40}", remote[3]):
            raise ValueError(f"@{remote[3]} can move after this check: pin a full commit SHA")
        return load_workflow(self.text(remote[1], remote[2], remote[3])), (remote[1], remote[3])

    def uses(self, path: str, doc: dict, scenario: Scenario, inputs: dict, *, prefix: str = "",
             source: tuple[str, str] | None = None, depth: int = 0) -> list[Use]:
        found = []

        def add(job_path: str, what: Target) -> None:
            found.append(Use(path, job_path, scenario, what))

        for job_id, job in doc["jobs"].items():
            job_path = f"{prefix}{job_id}"
            if not isinstance(job, dict):
                add(job_path, Target("unknown", "(none)", "the job isn't a mapping"))
                continue
            context = {"github": scenario.github, "inputs": inputs}
            if not self.can_run(job.get("if"), context):
                continue
            for leg in matrix_legs(job, context):
                context = {"github": scenario.github, "inputs": inputs, "matrix": leg}
                if "uses" not in job:
                    for value in resolve(job.get("runs-on"), context):
                        add(job_path, target(value, self.runners))
                    continue
                uses = as_text(job["uses"])
                try:
                    if depth >= MAX_CALLS:
                        raise ValueError("the calls go too deep")
                    called, called_source = self.called(uses, source)
                    config = triggers(called).get("workflow_call")
                    if config is None:
                        raise ValueError("it has no workflow_call event")
                except ValueError as err:
                    add(job_path, Target("unknown", uses, f"the called workflow can't be read: {err}"))
                    continue
                found += self.uses(path, called, scenario, self.call_inputs(config, job.get("with"), context),
                                   prefix=f"{job_path}/", source=called_source, depth=depth + 1)
        return found

    @staticmethod
    def can_run(condition, context: dict) -> bool:
        if condition is None:
            return True
        text = as_text(condition)
        return any(_undecided(value) or truthy(value)
                   for value in resolve(text if "${{" in text else f"${{{{ {text} }}}}", context))

    @staticmethod
    def call_inputs(config: dict, given, context: dict) -> dict:
        given = {as_text(name).upper(): value for name, value in given.items()} if isinstance(given, dict) else {}
        empty = {"boolean": False, "number": 0.0}
        values = {}
        for name, spec in input_specs(config):
            value = given.get(as_text(name).upper(), spec.get("default", empty.get(spec.get("type"), "")))
            values[name] = AnyOf(typed(choice, spec.get("type")) for choice in resolve(value, context))
        return values


# ---------------------------------------------------------------------------
# The config file


@dataclass
class Exemption:
    workflow: str
    jobs: list[str]
    events: list[str] | None
    reason: str
    used: set[str] = field(default_factory=set)  # the job patterns that let something through


@dataclass
class Config:
    runners: tuple[str, ...] = DEFAULT_RUNNERS
    hosted: list[Exemption] = field(default_factory=list)
    rollback_until: datetime.date | None = None
    rollback_reason: str = ""


def _table(value, where: str, required: dict[str, type], optional: dict[str, type]) -> dict:
    if not isinstance(value, dict):
        raise PolicyError(f"{CONFIG}: {where} isn't a table")
    known = required | optional
    if extra := sorted(set(value) - set(known)):
        raise PolicyError(f"{CONFIG}: {where} has {', '.join(extra)}, which means nothing here")
    if missing := sorted(set(required) - set(value)):
        raise PolicyError(f"{CONFIG}: {where} has no {', '.join(missing)}")
    for name, item in value.items():
        if type(item) is not known[name] or not item:
            raise PolicyError(f"{CONFIG}: {where}: {name} isn't a {known[name].__name__} with something in it")
        if known[name] is list and not all(isinstance(entry, str) and entry for entry in item):
            raise PolicyError(f"{CONFIG}: {where}: {name} isn't a list of names")
    return value


def read_config(text: str, today: datetime.date) -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise PolicyError(f"{CONFIG}: {err}") from err
    if extra := sorted(set(raw) - {"hosted", "runner", "rollback"}):
        raise PolicyError(f"{CONFIG}: the file has {', '.join(extra)}, which means nothing here")
    if any(not isinstance(raw.get(key, []), list) for key in ("hosted", "runner")):
        raise PolicyError(f"{CONFIG}: hosted and runner are lists of tables: [[hosted]], [[runner]]")
    config = Config()
    for entry in raw.get("runner", []):
        _table(entry, "[[runner]]", {"name": str, "reason": str}, {})
        config.runners += (entry["name"],)
    for entry in raw.get("hosted", []):
        _table(entry, "[[hosted]]", {"workflow": str, "jobs": list, "reason": str}, {"events": list})
        config.hosted.append(Exemption(entry["workflow"], entry["jobs"], entry.get("events"), entry["reason"]))
    if "rollback" in raw:
        rollback = _table(raw["rollback"], "[rollback]", {"reason": str, "until": datetime.date}, {})
        if rollback["until"] > today + datetime.timedelta(days=ROLLBACK_MAX_DAYS):
            raise PolicyError(f"{CONFIG}: [rollback] ends more than {ROLLBACK_MAX_DAYS} days from now")
        config.rollback_until, config.rollback_reason = rollback["until"], rollback["reason"]
    return config


# ---------------------------------------------------------------------------
# The verdict


@dataclass(frozen=True)
class Finding:
    level: str  # "reject" or "review"
    workflow: str
    job: str
    message: str


@dataclass
class Report:
    uses: list[Use] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    waived: list[str] = field(default_factory=list)


def check(files: dict[str, str], config: Config, *, repository: str, today: datetime.date, tag: bool = False,
          get=fetch) -> Report:
    """Every job of a checkout's workflows, and what is wrong with its runner."""
    report = Report()
    reader = Reader(files, config.runners, get)
    # What is wrong, once, with the scenarios it is wrong in.
    wrong: dict[tuple[str, str, str, str], list[str]] = {}
    # A tag keeps its files, so nobody could give its [rollback] another day.
    rolling_back = config.rollback_until is not None and (tag or today <= config.rollback_until)
    rollback_used = False

    documents, called = {}, set()
    for path, text in files.items():
        try:
            documents[path] = load_workflow(text)
            triggers(documents[path])
        except ValueError as err:
            documents.pop(path, None)
            report.findings.append(Finding("review", path, "", f"the workflow can't be read: {err}"))
            continue
        for job in documents[path]["jobs"].values():
            if isinstance(job, dict) and (local := LOCAL_CALL.fullmatch(as_text(job.get("uses")))):
                called.add(local[1])

    for path, doc in documents.items():
        events = triggers(doc)
        if set(events) == {"workflow_call"}:
            if path in called:
                continue  # judged as part of the workflows that call it
            # Only other repositories call it: with any input, on their pushes
            # and pull requests. Each caller's own check covers its call, so
            # this is to find out before they do.
            inputs = dict.fromkeys(events["workflow_call"].get("inputs") or {}, UNKNOWN)
            starts = [(scenario, inputs) for event in ("push", "pull_request")
                      for scenario in scenarios(event, {"branches": []}, CALLER)]
        else:
            starts = [(scenario, dispatch_inputs(config_) if event == "workflow_dispatch" else {})
                      for event, config_ in events.items() if event not in ("workflow_call", *FORBIDDEN_EVENTS)
                      for scenario in scenarios(event, config_, repository)]
        for event in FORBIDDEN_EVENTS:
            if event in events:
                report.findings.append(Finding(
                    "reject", path, "", f"{event} runs a fork's code with this repository's secrets and token"))

        for scenario, inputs in starts:
            for use in reader.uses(path, doc, scenario, inputs):
                if use not in report.uses:
                    report.uses.append(use)
                level, message = verdict(use)
                if not level:
                    continue
                if use.target.kind == "github":
                    # The lasting exemptions first: what they let through is no
                    # sign that a rollback is still needed.
                    exemption = exempt(config.hosted, use)
                    if exemption or rolling_back:
                        rollback_used |= not exemption
                        reason = exemption.reason if exemption else f"rolled back: {config.rollback_reason}"
                        report.waived.append(f"{Path(path).name} {use.job}: {use.target.label}, {reason}")
                        continue
                names = wrong.setdefault((level, path, use.job, message), [])
                if scenario.name not in names:
                    names.append(scenario.name)

    for (level, path, job, message), names in wrong.items():
        report.findings.append(Finding(level, path, job, f"on {', '.join(names)}: {message}"))
    report.waived = list(dict.fromkeys(report.waived))

    # What the file allows and nothing uses would let a job in later, unseen.
    for entry in config.hosted:
        for unused in [job for job in entry.jobs if job not in entry.used]:
            report.findings.append(Finding(
                "reject", CONFIG, "", f"[[hosted]] for {entry.workflow} {unused} lets nothing through: remove it"))
    if config.rollback_until and not rolling_back:
        report.findings.append(Finding(
            "reject", CONFIG, "", f"the [rollback] ended on {config.rollback_until}: move the jobs back and remove it,"
                                  " or give it a new date"))
    elif rolling_back and not rollback_used:
        report.findings.append(Finding(
            "reject", CONFIG, "", "the [rollback] lets nothing through: every job is back, so remove it,"
                                  " or [[hosted]] covers the others, so take them out of it"))
    return report


def verdict(use: Use) -> tuple[str, str]:
    what = use.target
    if what.kind == "unknown":
        return "review", f"{what.label}: {what.problem}"
    if what.kind == "runs-on":
        if not use.scenario.trusted:
            return "reject", f"{what.label}: a fork's code would run on RunsOn"
        return ("review", f"{what.label}: {what.problem}") if what.problem else ("", "")
    if use.scenario.trusted:
        return "reject", f"{what.label} is a GitHub-hosted runner"
    return "", ""


def exempt(exemptions: list[Exemption], use: Use) -> Exemption | None:
    for entry in exemptions:
        if entry.workflow != Path(use.workflow).name or (entry.events and use.scenario.event not in entry.events):
            continue
        for pattern in entry.jobs:
            if fnmatch.fnmatchcase(use.job, pattern):
                entry.used.add(pattern)
                return entry
    return None


# ---------------------------------------------------------------------------
# Output


def _one_line(text: str) -> str:
    """Text from a pull request, unable to start a line of its own or to be a
    command inside one, which GitHub's older ##[command] can be."""
    return "".join(c if c.isprintable() else "?" for c in " ".join(text.split())).replace("##[", "## [")


def _escape(text: str, *, value: bool = False) -> str:
    text = _one_line(text).replace("%", "%25")
    return text.replace(":", "%3A").replace(",", "%2C") if value else text


def show(report: Report, files: dict[str, str], repository: str) -> str:
    """The report for the log. Each line starts with a word of ours: GitHub runs
    a line that starts with :: as a command, whatever spaces are before it."""
    jobs: dict[str, dict[str, list[str]]] = {}
    for use in report.uses:
        labels = jobs.setdefault(f"{Path(use.workflow).name} {use.job}", {}).setdefault(use.scenario.name, [])
        if use.target.label not in labels:
            labels.append(use.target.label)
    lines = [f"{repository}: {len(files)} workflows, {len(jobs)} jobs"]
    for job, labels in jobs.items():
        lines.append(f"job {_one_line(job)}")
        lines += [f"  on {_one_line(name)}: {_one_line(' or '.join(choices))}" for name, choices in labels.items()]
    lines += [f"allowed: {_one_line(text)}" for text in report.waived]
    lines += [f"{f.level}: {_one_line(f'{f.workflow} {f.job}'.strip())}: {_one_line(f.message)}"
              for f in report.findings]
    return "\n".join(lines)


def annotations(report: Report, files: dict[str, str]) -> str:
    out = []
    for finding in report.findings:
        line = job_lines(files[finding.workflow]).get(finding.job.split("/")[0], 1) if finding.job else 1
        title = "Runner rejected" if finding.level == "reject" else "Runner needs a review"
        job = f"{finding.job}: " if finding.job else ""
        out.append(f"::error file={_escape(finding.workflow, value=True)},line={line},title={title}::"
                   f"{_escape(job + finding.message)}")
    return "\n".join(out)


def no_link(root: Path, path: Path) -> Path:
    """The path, unless a symbolic link in it could lead out of the checkout."""
    if any(part.is_symlink() for part in (path, *path.parents) if part != root and part.is_relative_to(root)):
        raise PolicyError(f"{path.relative_to(root)} is a symbolic link, or in one")
    return path


def read_checkout(root: Path) -> dict[str, str]:
    folder = no_link(root, root / ".github" / "workflows")
    paths = [p for p in sorted(folder.glob("*")) if p.suffix in (".yml", ".yaml")] if folder.is_dir() else []
    try:
        return {p.relative_to(root).as_posix(): no_link(root, p).read_text(encoding="utf-8") for p in paths}
    except (OSError, UnicodeDecodeError) as err:
        raise PolicyError(f"a workflow can't be read: {err}") from err


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hold a checkout's workflows to the organization's runners.")
    parser.add_argument("--repository", required=True, help="owner/name")
    parser.add_argument("--root", type=Path, default=Path("."), help="the checkout (default: here)")
    parser.add_argument("--tag", action="store_true", help="a tag's checkout, whose [rollback] has no last day")
    options = parser.parse_args(arguments)
    if options.repository.split("/")[0].casefold() != OWNER:
        print(f"{options.repository} is a copy under another owner: these are {OWNER}'s runners, so nothing to check")
        return 0
    today = datetime.datetime.now(datetime.timezone.utc).date()
    try:
        files = read_checkout(options.root)
        path = no_link(options.root, options.root / CONFIG)
        config = read_config(path.read_text(encoding="utf-8") if path.is_file() else "", today)
        report = check(files, config, repository=options.repository, today=today, tag=options.tag)
    except (PolicyError, OSError, UnicodeDecodeError) as err:
        print(f"::error::{_escape(str(err))}" if os.environ.get("GITHUB_ACTIONS") else f"error: {err}")
        return 2
    print(show(report, files, options.repository))
    if os.environ.get("GITHUB_ACTIONS"):
        if report.findings:
            print(annotations(report, files))
        if config.rollback_until and not report.findings:
            print(f"::warning file={CONFIG},title=Rolled back to GitHub's runners::"
                  f"{_escape(f'until {config.rollback_until}: {config.rollback_reason}')}")
    return 1 if report.findings else 0


if __name__ == "__main__":
    sys.exit(main())
