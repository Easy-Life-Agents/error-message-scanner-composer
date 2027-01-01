"""Judges a message on four points."""

from __future__ import annotations

import re

from .languages.base import mentions
from .model import SCREEN, Report

ACTION = "what was being done"
ITEM = "which item"
CAUSE = "the cause"
NEXT = "what to do next"
POINTS = (ACTION, ITEM, CAUSE, NEXT)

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
# The last word of a value that holds why something failed, such as `$reason` or `curl_error($ch)`.
WHY = frozenset(
    "cause causes detail details err error errors exception explanation message messages msg reason reasons stderr "
    "strerror why".split()
)
# Those that more often hold words written for a person than the text of the error itself.
TOLD = frozenset("cause causes explanation reason reasons why".split())
WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
CALL = re.compile(r"\([^()]*\)\s*$")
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
# The same for words that are also a part of others, such as `pin` in `mapping` and `tax` in `syntax`.
PRIVATE_WORDS = frozenset(
    "bic cvc cvv dsn encrypted encryption health iban insurance licence license medical national otp passport patient "
    "pin reset signature signed signing swift tax visa webhook".split()
)
PLUMBING = re.compile(
    r"^\$?(self|cls|this|request|response|form|form_?state|db|conn(ection)?|cursor|args|kwargs|logger|"
    r"context|ctx|req|res|next|event|evt|props|state|resolve|reject|model|config|settings|options|callback|container)$",
    re.IGNORECASE,
)


def can_judge(report: Report) -> bool:
    """False when the text is held in a variable, so it cannot be read here."""
    if not report.scored or report.message is None:
        return False
    return bool(report.message.literal.strip()) or _only_the_error(report)


def error_names(report: Report) -> set[str]:
    if report.handler is None:
        return set()
    return set().union(*(h.error_names for h in report.handler.chain()))


def _only_the_error(report: Report) -> bool:
    values = report.message.values
    return bool(values) and all(mentions(v, error_names(report)) for v in values)


def tells_why(value: str, names: frozenset[str] = WHY) -> bool:
    """True for a value that is named after the cause it holds."""
    value = value[-MAX_JUDGED:]
    last = re.search(r"[\w$]+\s*$", CALL.sub("", value))
    words = WORDS.findall(last[0]) if last else []
    return bool(words) and words[-1].lower() in names


def missing_from(literal: str, has_item: bool, has_cause: bool) -> list[str]:
    """What a text lacks. `literal` holds its words, without the values put into it."""
    literal = literal[:MAX_JUDGED]
    words = re.findall(r"[^\W\d_]{2,}", literal.lower())
    missing = []
    telling = {word for word in words if word not in EMPTY_WORDS}
    if not telling:
        missing.append(ACTION)
    if not has_item and not NAMED_ITEM.search(literal):
        missing.append(ITEM)
    if not (has_cause or REASON.search(literal) or len(telling) >= FULL_DESCRIPTION):
        missing.append(CAUSE)
    if not STEP.search(literal):
        missing.append(NEXT)
    return missing


def missing_points(report: Report) -> list[str]:
    names = error_names(report)
    has_item = any(not mentions(v, names) for v in report.message.values)
    # A person's message may leave the cause to a log line beside it.
    logged = report.goes_to == SCREEN and report.handler is not None and report.handler.is_logged
    # The text of the error itself explains nothing to the person in front of a screen.
    names = TOLD if report.goes_to == SCREEN else WHY
    has_cause = report.has_cause or logged or any(tells_why(value, names) for value in report.message.values)
    missing = missing_from(report.message.literal, has_item, has_cause)
    # Each text that is put into it says something as well. Only what all of those lack is missing.
    for filled in report.filled:
        also = missing_from(filled.literal, has_item, has_cause)
        missing = [point for point in missing if point in also]
    return missing


def shows_raw_error(report: Report) -> bool:
    if report.goes_to != SCREEN or report.message is None:
        return False
    names = error_names(report)
    return any(mentions(v, names) for v in report.message.values)
