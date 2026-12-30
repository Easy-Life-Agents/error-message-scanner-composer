"""Judges a message on four points and suggests a better one."""

from __future__ import annotations

import re

from .languages.base import mentions
from .model import SCREEN, Report

ACTION = "what was being done"
ITEM = "which item"
CAUSE = "the cause"
NEXT = "what to do next"

# Words that say an error happened and nothing about which one.
EMPTY_WORDS = frozenset(
    """a an and any are as at be been but by can could did do does error errors exception fail failed fails
    failure for from function general generic had has have i in internal invalid is issue it its just method no
    not occurred of on oops operation or our please problem process server something sorry that the there
    this to try unable unexpected unknown value was we went were with wrong you your again later""".split()
)
REASON = re.compile(
    r"\b(not (be )?found|missing|required|must|already|because|expected|too (long|short|large|small|many|few)|"
    r"(is|are|was|were|does|do|did|has|have) not|(is|are|does|do|has|have)n't|no such|no longer|cannot be|"
    r"can't be|not (set|allowed|supported|installed|valid|available|authori[sz]ed)|expired|denied|refused|"
    r"timed out|empty|unsupported|has no|only|there (is|are|was|were) no|no \w+( \w+)? (is|are|was|were|to)|"
    r"has to|have to|needs?|nothing|stopped)\b",
    re.IGNORECASE,
)
STEP = re.compile(
    r"\b(try|check|please|must|should|use|run|install|set|see|choose|pick|enter|add|remove|make sure|"
    r"contact|open|go to|sign in|log in|wait|update|enable|create|select|give|start|say|type|write|save|"
    r"has to be|need to|have to)\b(?!\s+(failed|failure|error|was|is|could|did))",
    re.IGNORECASE,
)
# This many telling words make a full description, so it is not called causeless.
FULL_DESCRIPTION = 4
# Longer text is judged on its start, so an odd file cannot slow the scan down.
MAX_JUDGED = 2000
NAMED_ITEM = re.compile(r"'[^']+'|\"[^\"]+\"|`[^`]+`|\w_\w|\d|\w\.\w{2,4}\b|--\w+")

# Never put these in a suggested message: credentials and personal details.
PRIVATE = re.compile(
    r"pass(word|wd|phrase)|\bpass\b|pwd|secret|token|credential|api_?key|private|auth|cookie|session|ssn|"
    r"e?mail|phone|address|birth|dob|account|routing|card|balance|salary|user_?name",
    re.IGNORECASE,
)
PLUMBING = re.compile(
    r"^\$?(self|cls|this|request|response|form|form_?state|db|conn(ection)?|cursor|args|kwargs|logger|"
    r"context|ctx|req|res|next|event|evt|props|state|resolve|reject|model|config|settings|options|callback|container)$",
    re.IGNORECASE,
)
GOOD_ITEM = re.compile(r"(id|name|path|file|url|slug|number|type|title|code)$", re.IGNORECASE)
NO_ACTION = {"__init__", "__construct", "main", "__call__", "__invoke", "run", "execute", "handle", ""}


def can_judge(report: Report) -> bool:
    """False when the text is held in a variable, so it cannot be read here."""
    if not report.scored or report.message is None:
        return False
    return bool(report.message.literal.strip()) or _only_the_error(report)


def _error_names(report: Report) -> set[str]:
    if report.handler is None:
        return set()
    return set().union(*(h.error_names for h in report.handler.chain()))


def _only_the_error(report: Report) -> bool:
    values = report.message.values
    return bool(values) and all(mentions(v, _error_names(report)) for v in values)


def missing_points(report: Report) -> list[str]:
    message = report.message
    literal = message.literal[:MAX_JUDGED]
    words = re.findall(r"[^\W\d_]{2,}", literal.lower())
    missing = []
    telling = {word for word in words if word not in EMPTY_WORDS}
    if not telling:
        missing.append(ACTION)
    names = _error_names(report)
    if not any(not mentions(v, names) for v in message.values) and not NAMED_ITEM.search(literal):
        missing.append(ITEM)
    # A person's message may leave the cause to a log line beside it.
    logged = report.goes_to == SCREEN and any(
        r.has_cause and r.goes_to != SCREEN for r in (report.handler.reports if report.handler else ())
    )
    if not (report.has_cause or logged or REASON.search(literal) or len(telling) >= FULL_DESCRIPTION):
        missing.append(CAUSE)
    if not STEP.search(literal):
        missing.append(NEXT)
    return missing


def shows_raw_error(report: Report) -> bool:
    if report.goes_to != SCREEN or report.message is None:
        return False
    names = _error_names(report)
    return any(mentions(v, names) for v in report.message.values)


def _action(report: Report) -> str:
    name = report.function.name if report.function else ""
    if name in NO_ACTION:
        return "[what was being done]"
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).replace("_", " ")
    return " ".join(spaced.lower().split()) or "[what was being done]"


def _item(report: Report) -> str:
    offered = [
        p for p in (report.function.parameters if report.function else ())
        if not PRIVATE.search(p) and not PLUMBING.match(p)
    ]
    best = next((p for p in offered if GOOD_ITEM.search(p)), offered[0] if offered else None)
    return "{" + best + "}" if best else "[which item]"


def suggest(report: Report) -> str:
    """A pattern to fill in. Square brackets mark what the code cannot tell."""
    start = f"Could not {_action(report)} {_item(report)}"
    if report.goes_to == SCREEN:
        return f"{start}. [what to do next] -- and put the cause in the log."
    names = sorted(report.handler.error_names) if report.handler else []
    cause = "{" + names[0] + "}" if names else "[the cause]"
    return f"{start}: {cause}. [what to do next]"
