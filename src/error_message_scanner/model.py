"""The facts a language pack reads from a file, and the findings made from them."""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING

from .linked import Key, Links, Step
from .search import MOST, WORD, texts_on_line

if TYPE_CHECKING:
    from tree_sitter import Node

    from .languages.follow import Held, Names, Valued
    from .search import Hit, Search

LOG = "log"
SCREEN = "screen"
CALLER = "caller"
CONSOLE = "console"

SEVERITIES = ("low", "medium", "high")

# What one file may add to a report, in characters, and what each record costs beside its source.
MAX_KEPT = 10_000_000
RECORD_SIZE = 700
# A longer name is not one that a person wrote.
MAX_NAME = 200


class Message:
    """An error message as written in the source.

    `text` shows each inserted expression in braces. `literal` is the fixed
    text alone. `values` holds the source of each inserted expression.
    """

    def __init__(self) -> None:
        # Parts, put together when asked for: adding to one long text copies all of it each time.
        self._text: list[str] = []
        self._literal: list[str] = []
        self.values: list[str] = []
        # True to keep the signs that stand for a value, such as `%s` in a script.
        self.with_signs = False

    @property
    def text(self) -> str:
        self._text = ["".join(self._text)]
        return self._text[0]

    @text.setter
    def text(self, text: str) -> None:
        self._text = [text]

    @property
    def literal(self) -> str:
        self._literal = ["".join(self._literal)]
        return self._literal[0]

    @literal.setter
    def literal(self, text: str) -> None:
        self._literal = [text]

    def add_literal(self, text: str) -> None:
        self._text.append(text)
        self._literal.append(text)

    def add_value(self, source: str) -> None:
        self._text.append("{" + source + "}")
        # A space keeps the words on each side of a value apart.
        self._literal.append(" ")
        self.values.append(source)


@dataclass
class Function:
    name: str
    parameters: list[str]
    # Where a caller puts each one, for those that have a place of their own.
    positions: dict[str, int | None] = field(default_factory=dict)
    # How many a call can give it, where two functions of one name are told apart by that.
    counts: tuple[int | None, ...] = (None,)
    node_id: int | None = None

    def __post_init__(self) -> None:
        self.name = self.name[:MAX_NAME]
        self.parameters = [name[:MAX_NAME] for name in self.parameters[:MAX_NAME]]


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
    # The name the catch itself gives the error, or an empty text. `error_names` gets others later.
    caught: str | None = None

    def __post_init__(self) -> None:
        if self.caught is None:
            self.caught = next(iter(self.error_names)) if len(self.error_names) == 1 else ""

    @cached_property
    def is_logged(self) -> bool:
        """True when a report that nobody is shown holds the cause. Asked once the whole file is read."""
        return any(report.has_cause and report.goes_to != SCREEN for report in self.reports)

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
    # The tests that led here, nearest first.
    conditions: list[str] = field(default_factory=list)
    # Where the text is written, when that is not here. An empty path is this file.
    written: tuple[str, int] | None = None
    # Why its text is not judged here, when more is known than that it is not in the call.
    reason: str | None = None
    # True for a call to a function that passes its text on, which is a report of its own already.
    passes: bool = False
    # True for one more text that the same call can report.
    again: bool = False
    # The class of the error as the code names it, with what stands before it.
    made_by: str = ""
    # True when a comment beside the text gives a reason for it.
    accepted: bool = False
    # The function that this call hands its text to, with its file.
    leads_to: Key | None = None
    # The texts that its values can hold.
    filled: list[Filled] = field(default_factory=list)


@dataclass(frozen=True)
class Filled:
    """A text that a value in a message can hold. An empty path is the file of the message."""

    value: str
    text: str
    literal: str
    path: str
    line: int


@dataclass
class Suppression:
    """An operator or call that hides an error without a catch."""

    line: int
    source: str
    function: Function | None
    # What is wrong and the ways to fix it, for one that is not the usual kind of its language.
    words: tuple[str, str] | None = None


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
    status: str | None
    reason: str | None = None
    score: int | None = None
    missing: list[str] = field(default_factory=list)
    # Where the text is written, when that is not on this line.
    written_path: str = ""
    written_line: int | None = None
    findings: list[str] = field(default_factory=list)
    fingerprint: str = ""
    # As for a finding.
    passed_through: list[Step] = field(default_factory=list)
    other_ends: int = 0
    leads_to: Key | None = None
    filled: list[Filled] = field(default_factory=list)
    # How it fits what somebody looks for. Not in a report as it is.
    hits: list[Hit] = field(default_factory=list)


@dataclass
class PlainText:
    """A text that is looked for and is no error message, such as one that a function returns."""

    line: int
    text: str
    source: str
    function: str
    hits: list[Hit]


@dataclass
class Call:
    """A call to a function whose callers are looked for."""

    line: int
    name: str
    function: str


@dataclass
class Told:
    """What the comment above a function or a class says. `first` to `last` are the lines of its code."""

    first: int
    last: int
    kind: str
    name: str
    text: str
    # Where the comment begins.
    line: int


@dataclass
class FileFacts:
    handlers: list[Handler] = field(default_factory=list)
    reports: list[Report] = field(default_factory=list)
    suppressions: list[Suppression] = field(default_factory=list)
    # Lines that a comment giving a reason covers.
    accepted: set[int] = field(default_factory=set)
    partly_read: bool = False
    # A program wrote this file, as it says itself.
    by_program: bool = False
    # How much has been recorded, and whether that is all one file may add.
    kept: int = 0
    full: bool = False
    # What a language pack works out once for a node, by the node's id.
    known: dict[int, object] = field(default_factory=dict)
    links: Links = field(default_factory=Links)
    # The names given a value here, the reports held by one, and the members listed as messages themselves.
    names: Names | None = None
    root: Node | None = None
    held: list[Held] = field(default_factory=list)
    # The reports with values in their text, and the code that gives those.
    valued: list[Valued] = field(default_factory=list)
    judged: set[tuple[str, str]] = field(default_factory=set)
    # Only filled when somebody looks for a text or a place.
    texts: list[PlainText] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    told: list[Told] = field(default_factory=list)
    # The innermost function around each line looked for.
    around: dict[int, str] = field(default_factory=dict)
    # How long all those texts are, and whether there was room for them.
    texts_size: int = 0
    texts_full: bool = False

    def note_text(self, search: Search, line: int, text: str, source: str, function: str) -> None:
        """Notes a text that is no error message when somebody looks for it."""
        lines = [part for part in text.split("\n") if part.strip()] if "\n" in text else []
        if len(lines) > 1:
            # One line of a longer text can be what somebody saw.
            for number, part in enumerate(text.split("\n")):
                if part.strip():
                    self.note_text(search, line + number, part, part.strip(), function)
        text, source = text[:MOST], source[:MOST]
        if search.everything:
            self.texts_size += len(text) + len(source) + RECORD_SIZE // 10
            self.texts_full |= self.texts_size > MAX_KEPT
            if not self.texts_full and WORD.search(text):
                self.texts.append(PlainText(line, text, source, function, []))
            return
        hits = search.hits(text)
        if hits and self.has_room(len(source)):
            self.texts.append(PlainText(line, text, source, function, hits))

    def note_page(self, search: Search, source: str) -> None:
        """Notes the texts of a page, which stand in it without a mark around them."""
        for line, code in enumerate(source.split("\n"), 1):
            for text in texts_on_line(code[:MOST]) if code.strip() else ():
                self.note_text(search, line, text, code.strip(), "")

    def has_room(self, size: int) -> bool:
        """Counts one more record. Nested code repeats the text inside it, so a small file can ask for gigabytes."""
        self.kept += size + RECORD_SIZE
        if self.kept > MAX_KEPT:
            self.full = self.partly_read = True
        return not self.full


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
    # A better message as a whole, or empty when the code does not tell enough to write one.
    suggested_message: str = ""
    # Where the text of the message is written, when that is not on this line.
    written_path: str = ""
    written_line: int | None = None
    fingerprint: str = ""
    # The name that versions before 0.4.0 gave it. Only for a baseline written by one of them, and not in a report.
    old_fingerprint: str = ""
    # The places from where the text is written to where it is reported, when functions hand it on, and how many other
    # places report it as well.
    passed_through: list[Step] = field(default_factory=list)
    other_ends: int = 0
    # The function it is handed to first. Only until the way is known, and not in a report.
    leads_to: Key | None = None
    # The texts that the values in the message can hold.
    filled: list[Filled] = field(default_factory=list)
    # The name it had when it was called vague. For a baseline written then, and not in a report.
    vague_fingerprint: str = ""
