"""The facts a language pack reads from a file, and the findings made from them."""

from __future__ import annotations

from dataclasses import dataclass, field

LOG = "log"
SCREEN = "screen"
CALLER = "caller"
CONSOLE = "console"

SEVERITIES = ("low", "medium", "high")


@dataclass
class Message:
    """An error message as written in the source.

    `text` shows each inserted expression in braces. `literal` is the fixed
    text alone. `values` holds the source of each inserted expression.
    """

    text: str = ""
    literal: str = ""
    values: list[str] = field(default_factory=list)

    def add_literal(self, text: str) -> None:
        self.text += text
        self.literal += text

    def add_value(self, source: str) -> None:
        self.text += "{" + source + "}"
        # A space keeps the words on each side of a value apart.
        self.literal += " "
        self.values.append(source)


@dataclass
class Function:
    name: str
    parameters: list[str]


@dataclass
class Handler:
    """One place that catches an error."""

    line: int
    source: str
    function: Function | None
    broad: bool
    empty: bool
    # True when what is caught comes from the language or a library, so its text is technical.
    technical: bool = False
    error_names: set[str] = field(default_factory=set)
    raises: bool = False
    uses_error: bool = False
    reports: list[Report] = field(default_factory=list)
    # Where a new error is raised without this one: the line and its source.
    unchained: list[tuple[int, str]] = field(default_factory=list)
    # The line of the first statement in the body, 0 when there is none.
    first_statement: int = 0
    # Where the body starts in the file, so the name of the caught error is not taken for a use of it.
    body_start: int = 0
    accepted: bool = False
    parent: Handler | None = None

    def chain(self):
        handler = self
        while handler is not None:
            yield handler
            handler = handler.parent


@dataclass
class Report:
    """One place that reports an error. `message` is None when there is none."""

    line: int
    source: str
    call: str
    goes_to: str
    message: Message | None
    has_cause: bool
    function: Function | None
    handler: Handler | None
    scored: bool = True
    # An error message, even when its text cannot be judged. False for notices and debug lines.
    listed: bool = True
    level: str | None = None


@dataclass
class Suppression:
    """An operator or call that hides an error without a catch."""

    line: int
    source: str
    function: Function | None
    problem: str = "Any error from this call is hidden."
    suggestion: str = "Check the result and report a failure, or add a comment: error-scan: ok <reason>"


GOOD = "good"
PROBLEM = "problem"
NOT_JUDGED = "not-judged"


@dataclass
class MessageEntry:
    """One error message, good or not. `text` is None when the code builds it from a variable."""

    text: str | None
    source: str
    language: str
    path: str
    line: int
    function: str
    call: str
    level: str | None
    goes_to: str
    status: str
    reason: str | None = None
    score: int | None = None
    missing: list[str] = field(default_factory=list)
    findings: list[str] = field(default_factory=list)
    fingerprint: str = ""


@dataclass
class FileFacts:
    handlers: list[Handler] = field(default_factory=list)
    reports: list[Report] = field(default_factory=list)
    suppressions: list[Suppression] = field(default_factory=list)
    # Lines that a comment giving a reason covers.
    accepted: set[int] = field(default_factory=set)
    partly_read: bool = False


@dataclass
class Finding:
    rule: str
    severity: str
    path: str
    line: int
    function: str
    source: str
    problem: str
    suggestion: str = ""
    goes_to: str = ""
    score: int | None = None
    missing: list[str] = field(default_factory=list)
    language: str = ""
    fingerprint: str = ""
