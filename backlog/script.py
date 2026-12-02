"""Scripts and parameters (PLAN section 6).

Terminology:

- A **script** is ``list[Argument]``: the argv template given to
  ``type create`` after ``--``.
- An **argument** is ``list[Text | Parameter]``: one argv element, parsed
  into literal text and parameters.
- A **parameter** is an optional number and a rewrite rule, spelled the GNU
  parallel way: ``{}`` ``{.}`` ``{/}`` ``{//}`` ``{/.}`` and the positional
  forms ``{N}`` ``{N.}`` ``{N/}`` ``{N//}`` ``{N/.}``.
- **Hydrating** a script applies the rewrite rules to a batch's inputs and
  yields the ``list[str]`` handed to the subprocess.

Each argument is parsed once, at ``type create``.  The batching rules are
predicates over the parsed parts, and ``hydrate`` walks them.  Anything in
braces that is not exactly a parameter is literal text, so ``awk '{print
$1}'`` passes through untouched.  Parsing an argument never fails.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from re import compile as re_compile
from typing import Union

from parsemonad import (
    ParseError,
    ParseResult,
    Position,
    adapt,
    chain,
    either,
    eof,
    literal,
    offset_of,
    optional,
    regex,
    start_of,
    zero_or_more,
)


class ScriptError(ValueError):
    """A script that cannot be used with the given arity and batching."""


# --------------------------------------------------------------------------
# Rewrite rules
# --------------------------------------------------------------------------


class RewriteRule(Enum):
    NO_CHANGE = ""
    REMOVE_EXT = "."
    BASENAME_ONLY = "/"
    DIRNAME_ONLY = "//"
    BASENAME_REMOVE_EXT = "/."

    def apply(self, s: str) -> str:
        if self is RewriteRule.NO_CHANGE:
            return s
        if self is RewriteRule.REMOVE_EXT:
            return _remove_ext(s)
        if self is RewriteRule.BASENAME_ONLY:
            return os.path.basename(s)
        if self is RewriteRule.DIRNAME_ONLY:
            return os.path.dirname(s) or "."
        return _remove_ext(os.path.basename(s))


def _remove_ext(s: str) -> str:
    """parallel's ``{.}``: drop the last extension of the basename.

    ``dir/a.tar.gz`` -> ``dir/a.tar``; ``dir/a`` unchanged; a leading dot
    (``.bashrc``) is not an extension.
    """
    head, _, base = s.rpartition("/")
    stem, dot, _ext = base.rpartition(".")
    if not dot or not stem:
        return s
    return f"{head}/{stem}" if head or s.startswith("/") else stem


# --------------------------------------------------------------------------
# Parts
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Parameter:
    number: int | None  # None for {} forms, N for {N} forms
    rule: RewriteRule


@dataclass(frozen=True)
class Text:
    s: str


Part = Union[Parameter, Text]
Argument = list[Part]
Script = list[Argument]


# --------------------------------------------------------------------------
# Grammar (one argument)
# --------------------------------------------------------------------------


def attempt(parser):
    """Parsec's ``try``: a failure inside ``parser`` is reported at the
    branch's start, with no cause chain, so ``either`` treats it as
    "no progress" and moves on to the next alternative.

    ``made_progress`` reads the deepest frame of ``.cause``, so the inner
    error must be dropped, not wrapped.  Candidate for parsemonad itself.
    """

    def parse_attempt(p: Position) -> ParseResult:
        r = parser(p)
        if r.is_success():
            return r
        return ParseResult(ParseError("attempt failed", offset_of(p), generic=True), p)

    return parse_attempt


_rule = either(
    *(
        adapt(lambda _, r=r: r, literal(r.value))
        for r in (
            RewriteRule.DIRNAME_ONLY,  # "//" and "/." before "/"
            RewriteRule.BASENAME_REMOVE_EXT,
            RewriteRule.BASENAME_ONLY,
            RewriteRule.REMOVE_EXT,
        )
    )
)
_opt_rule = optional(_rule, lambda: RewriteRule.NO_CHANGE)
_number = adapt(lambda bs: int(bs.slice()), regex(re_compile(r"[1-9][0-9]*")))
_opt_number = optional(_number, lambda: None)

_parameter = attempt(
    adapt(
        lambda t: Parameter(t[1], t[2]),
        chain(literal("{"), _opt_number, _opt_rule, literal("}")),
    )
)
_text = adapt(lambda bs: Text(bs.slice()), regex(re_compile(r"[^{]+|\{")))
_argument = adapt(
    lambda t: _merge_text(list(t[0].slice())),
    chain(zero_or_more(either(_parameter, _text)), eof),
)


def _merge_text(parts: list[Part]) -> Argument:
    out: Argument = []
    for p in parts:
        if isinstance(p, Text) and out and isinstance(out[-1], Text):
            out[-1] = Text(out[-1].s + p.s)
        else:
            out.append(p)
    return out


def parse_argument(s: str) -> Argument:
    result = _argument(start_of(s))
    assert result.is_success(), result.get_error()  # grammar is total
    return result.get_value()[0]


def parse_script(argv: list[str]) -> Script:
    return [parse_argument(e) for e in argv]


def parameters(script: Script) -> list[Parameter]:
    return [p for argument in script for p in argument if isinstance(p, Parameter)]


def is_standalone(argument: Argument) -> bool:
    """Exactly one ``{}``-form parameter and nothing else."""
    return len(argument) == 1 and isinstance(argument[0], Parameter) and argument[0].number is None


# --------------------------------------------------------------------------
# Arity (6.2)
# --------------------------------------------------------------------------


def inferred_arity(script: Script) -> int:
    """Highest ``N`` in any ``{N...}``, else 1."""
    return max((p.number for p in parameters(script) if p.number is not None), default=1)


def resolve_arity(script: Script, declared: int | None) -> int:
    inferred = inferred_arity(script)
    if declared is None:
        return inferred
    if declared < 1:
        raise ScriptError("-N must be at least 1")
    if declared < inferred:
        raise ScriptError(f"-N {declared} is below the script's highest positional {{{inferred}}}")
    return declared


# --------------------------------------------------------------------------
# Batching (6.3)
# --------------------------------------------------------------------------


def tasks_per_invocation(arity: int, max_args: int | None, fill: bool) -> int | None:
    """``None`` means unbounded (``-m``)."""
    if fill:
        return None
    if max_args is None:
        return 1
    return max_args // arity


def validate(script: Script, arity: int, max_args: int | None, fill: bool) -> None:
    if max_args is not None and fill:
        raise ScriptError("-n and -m cannot be combined")
    if max_args is not None and max_args % arity:
        raise ScriptError(f"-n {max_args} is not a multiple of the arity {arity}")
    per = tasks_per_invocation(arity, max_args, fill)
    if per == 1:
        return
    # Batching: several tasks per invocation.
    if any(p.number is not None for p in parameters(script)):
        raise ScriptError("positional parameters like {1} cannot be used with batching (-n/-m)")
    if not parameters(script):
        raise ScriptError("batching (-n/-m) needs a {} parameter, or the extra tasks would be dropped")
    for argument in script:
        if any(isinstance(p, Parameter) for p in argument) and not is_standalone(argument):
            raise ScriptError(
                f"{argument_source(argument)!r}: {{}} must be a standalone argument when batching"
            )


def argument_source(argument: Argument) -> str:
    return "".join(
        p.s if isinstance(p, Text) else f"{{{p.number if p.number else ''}{p.rule.value}}}"
        for p in argument
    )


# --------------------------------------------------------------------------
# Hydration (6.4)
# --------------------------------------------------------------------------


def hydrate(script: Script, batch: list[list[str]]) -> list[str]:
    """``batch`` is the argument lists of the tasks in one invocation, head first."""
    flat = [a for task in batch for a in task]
    out: list[str] = []
    for argument in script:
        if is_standalone(argument):
            rule = argument[0].rule  # type: ignore[union-attr]
            out.extend(rule.apply(a) for a in flat)
            continue
        parts = []
        for p in argument:
            if isinstance(p, Text):
                parts.append(p.s)
            elif p.number is None:
                assert len(flat) == 1, "embedded {} with a batch; validate() should have refused this"
                parts.append(p.rule.apply(flat[0]))
            else:
                assert p.number <= len(batch[0]), f"{{{p.number}}} with a {len(batch[0])}-argument task"
                parts.append(p.rule.apply(batch[0][p.number - 1]))
        out.append("".join(parts))
    return out


# --------------------------------------------------------------------------
# ARG_MAX trimming (6.5)
# --------------------------------------------------------------------------

_MARGIN = 20 * 1024
_POINTER = 8


def argv_bytes(argv: list[str], env: dict[str, str]) -> int:
    """Roughly how the kernel counts argv + envp: strings with NULs, plus pointers."""
    n = sum(len(a.encode()) + 1 for a in argv)
    n += sum(len(k.encode()) + len(v.encode()) + 2 for k, v in env.items())
    n += (len(argv) + len(env) + 2) * _POINTER
    return n


def fit_batch(
    script: Script,
    batch_args: list[list[str]],
    env: dict[str, str] | None = None,
    limit: int | None = None,
) -> int:
    """How many tasks of ``batch_args`` (head first) fit under ARG_MAX.

    Always returns at least 1; the caller treats a head task that does not fit
    alone as a spawn failure (exit 126).
    """
    env = os.environ if env is None else env
    limit = (os.sysconf("SC_ARG_MAX") if limit is None else limit) - _MARGIN
    n = len(batch_args)
    while n > 1 and argv_bytes(hydrate(script, batch_args[:n]), env) > limit:
        n -= 1
    return n


def fits(script: Script, batch_args: list[list[str]], env: dict[str, str] | None = None,
         limit: int | None = None) -> bool:
    """Whether this exact batch fits under ARG_MAX with the safety margin."""
    env = os.environ if env is None else env
    limit = (os.sysconf("SC_ARG_MAX") if limit is None else limit) - _MARGIN
    return argv_bytes(hydrate(script, batch_args), env) <= limit
