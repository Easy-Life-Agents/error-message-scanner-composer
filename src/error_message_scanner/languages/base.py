"""What every language pack shares: the walk over the tree and the bookkeeping."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Language, Node, Parser

from ..model import CALLER, CONSOLE, LOG, SCREEN, FileFacts, Function, Handler, Message, Report, Suppression
from ..rules import CallRule, Rules

ACCEPT = re.compile(r"error-scan:\s*ok\b[\s:-]*(.*)", re.IGNORECASE)

# A message nested deeper than this is read as an unknown value.
MAX_DEPTH = 100
# A comment starting further right than this stands beside code.
MAX_INDENT = 500
MAX_RECEIVER = 1000
# Names kept for one caught error.
MAX_NAMES = 200
NAME = re.compile(r"[\w$]+")


def text_of(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


# An argument with a fixed value, such as an error code, says nothing about the item.
CONSTANT = re.compile(
    r"-?[\d._]+|\\?[A-Z][A-Z0-9_]+|(?i:true|false|null|none)|'[^']*'|\"[^\"]*\"", re.DOTALL
)


# How bad a call says the error is: by its own name, or by a constant handed to it.
NAMED_LEVELS = {
    "emergency": "emergency", "alert": "alert", "critical": "critical", "fatal": "critical", "error": "error",
    "exception": "error", "warning": "warning", "warn": "warning", "addError": "error", "addWarning": "warning",
    "setError": "error", "setErrorByName": "error", "form_set_error": "error", "logException": "error",
    "watchdog_exception": "error",
    "severe": "error", "e": "error", "w": "warning", "wtf": "critical",
}
GIVEN_LEVEL = re.compile(
    r"\b(?:E_USER_|WATCHDOG_|LOG_|TYPE_|(?:Rfc)?LogLevel::|logging\.|Level\.)(SEVERE|EMERGENCY|EMERG|ALERT|CRITICAL|CRIT|ERROR|ERR|WARNING)\b|"
    r"^['\"](error|warning)['\"]$"
)
QUIET_LEVEL = re.compile(
    r"\b(?:WATCHDOG_|LOG_|(?:Rfc)?LogLevel::|logging\.|Level\.)"
    r"(NOTICE|INFO|DEBUG|CONFIG|FINE|FINER|FINEST|TRACE)\b"
)
PLACEHOLDER = re.compile(r"[@%:][A-Za-z_]\w+|\{\{\s*\w+\s*\}\}")
BARE_NAME = re.compile(r"[a-z_$][\w$.]*")
SHORT_LEVELS = {"severe": "error", "emerg": "emergency", "crit": "critical", "err": "error"}


def level_of(name: str, arguments: Arguments) -> str | None:
    if name in NAMED_LEVELS:
        return NAMED_LEVELS[name]
    for node in (*arguments.positional, *arguments.named.values()):
        found = GIVEN_LEVEL.search(text_of(node)) if node.end_byte - node.start_byte < 100 else None
        if found:
            level = (found.group(1) or found.group(2)).lower()
            return SHORT_LEVELS.get(level, level)
    return None


def is_quiet(arguments: Arguments) -> bool:
    """True when a call is given a level below warning."""
    given = (*arguments.positional, *arguments.named.values())
    return any(n.end_byte - n.start_byte < 100 and QUIET_LEVEL.search(text_of(n)) for n in given)


def receiver_of(node: Node | None) -> str:
    """The text before a call's name. One this long is a generated chain and never a logger."""
    if node is not None and node.end_byte - node.start_byte > MAX_RECEIVER:
        return "(long)"
    return text_of(node)


def line_of(node: Node) -> int:
    return node.start_point[0] + 1


def mentions(source: str, names: set[str]) -> bool:
    return bool(names) and not names.isdisjoint(NAME.findall(source))


@dataclass
class Arguments:
    """The arguments of a call, split into positional and named."""

    positional: list[Node]
    named: dict[str, Node]
    source: str

    def after(self, position: int) -> str:
        return " ".join(text_of(n) for n in (*self.positional[position + 1 :], *self.named.values()))

    def pick(self, rule: CallRule) -> Node | None:
        if rule.keyword and rule.keyword in self.named:
            return self.named[rule.keyword]
        if rule.message is not None and rule.message < len(self.positional):
            return self.positional[rule.message]
        return None


@dataclass(frozen=True)
class Above:
    """The nodes around the one being read, nearest first.

    `Node.parent` searches down from the top of the file each time, which takes
    minutes in a long chain of calls.
    """

    node: Node
    above: Above | None
    # How many calls, assignments and catches this one is inside.
    nested: int = 0
    # The class around the node, so that nobody has to search for it again and again.
    owner: Node | None = None

    def nodes(self) -> Iterator[Node]:
        place: Above | None = self
        while place is not None:
            yield place.node
            place = place.above


class LanguagePack:
    name = ""
    extensions: tuple[str, ...] = ()
    rule_pack = ""
    function_types: frozenset[str] = frozenset()
    handler_type = ""
    class_types: frozenset[str] = frozenset()
    comment_types: frozenset[str] = frozenset({"comment"})
    nesting_types = frozenset({"arguments", "argument_list", "assignment", "assignment_expression"})

    def __init__(self) -> None:
        self._languages: dict[str, Language] = {}

    def grammar(self, extension: str = "") -> object:
        """The parser's language. Few packs have more than one and need the file's extension."""
        raise NotImplementedError

    def visit(self, node: Node, state: State) -> None:
        """Records what `node` reports, raises or hides."""
        raise NotImplementedError

    def is_handler(self, node: Node, above: Above | None) -> bool:
        return node.type == self.handler_type

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        """The argument that holds the message."""
        return arguments.pick(rule)

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        """The function that starts at `node`, or None when it has no name."""
        raise NotImplementedError

    def read_handler(self, node: Node) -> Handler:
        raise NotImplementedError

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        """Adds the text and values of an expression to `message`."""
        raise NotImplementedError

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        if extension not in self._languages:
            self._languages[extension] = Language(self.grammar(extension))
        tree = Parser(self._languages[extension]).parse(source)
        facts = FileFacts(partly_read=tree.root_node.has_error)
        # An explicit stack: generated code can nest deeper than Python's own limit.
        stack: list[tuple[Node, Above | None, Function | None, Handler | None]] = [(tree.root_node, None, None, None)]
        comments: list[tuple[Node, Handler | None]] = []
        while stack and not facts.full:
            node, above, function, handler = stack.pop()
            if node.type in self.comment_types:
                comments.append((node, handler))
                continue
            if node.type in self.function_types:
                function = self.read_function(node, above) or function
            if self.is_handler(node, above) and facts.has_room(node.end_byte - node.start_byte):
                parent, handler = handler, self.read_handler(node)
                handler.parent, handler.function = parent, function
                facts.handlers.append(handler)
            self.visit(node, State(self, facts, rules, function, handler, above))
            if node.child_count:
                nested = above.nested if above is not None else 0
                if node.type in self.nesting_types or node.type == self.handler_type:
                    nested += 1
                if nested > MAX_DEPTH:
                    # Only generated code goes this deep, and each level repeats the text of those inside it.
                    facts.partly_read = True
                    continue
                owner = node if node.type in self.class_types else above.owner if above is not None else None
                here = Above(node, above, nested, owner)
                stack.extend((child, here, function, handler) for child in reversed(node.children))
        self._read_comments(comments, source, facts)
        return facts

    def _read_comments(self, found: list[tuple[Node, Handler | None]], source: bytes, facts: FileFacts) -> None:
        """Notes what each comment giving a reason covers.

        Beside code it covers that line. On its own it covers the line below
        the comment. It covers a whole catch when the catch does nothing else
        or when it stands before the first statement in it.
        """
        below = -1
        last = 0
        for node, handler in reversed(found):
            start, end = line_of(node), node.end_point[0] + 1
            # Comments on lines that follow each other are read as one.
            if end + 1 != below:
                last = end
            below = start
            reason = ACCEPT.search(text_of(node))
            if not reason or not reason.group(1).removesuffix("*/").strip():
                continue
            column = node.start_point[1]
            before = source[node.start_byte - column : node.start_byte] if column < MAX_INDENT else b"code"
            alone = not before.strip()
            facts.accepted.add(last + 1 if alone else start)
            if handler is not None and (handler.empty or (alone and start < handler.first_statement)):
                handler.accepted = True

    def values_in(self, node: Node) -> list[str]:
        """The source of each value in an argument, taking lists apart."""
        raise NotImplementedError

    def telling_values(self, nodes: list[Node]) -> list[str]:
        return [v for node in nodes for v in self.values_in(node) if not CONSTANT.fullmatch(v)]


@dataclass
class State:
    """Where the walk is, with the helpers that record a fact found there."""

    pack: LanguagePack
    facts: FileFacts
    rules: Rules
    function: Function | None
    handler: Handler | None
    above: Above | None = None

    def around(self) -> Iterator[Node]:
        """The nodes around this one, nearest first."""
        return self.above.nodes() if self.above is not None else iter(())

    def error_names(self) -> set[str]:
        if self.handler is None:
            return set()
        if self.handler.parent is None:
            return self.handler.error_names
        return set().union(*(h.error_names for h in self.handler.chain()))

    def note_assignment(self, name: str, value: str) -> None:
        """A name set from the caught error stands for that error afterwards."""
        for handler in self._owners(value):
            if len(handler.error_names) < MAX_NAMES:
                handler.error_names.add(name)

    def _owners(self, source: str) -> list[Handler]:
        """The catches whose own error is named in `source`. An inner name hides the same outer one."""
        owners, hidden = [], set()
        for handler in self.handler.chain() if self.handler else ():
            if mentions(source, handler.error_names - hidden):
                owners.append(handler)
            hidden |= handler.error_names
        return owners

    def note_error_use(self, name: str = "") -> None:
        for handler in self._owners(name) if name else [self.handler] if self.handler else ():
            handler.uses_error = True

    def note_raise(self) -> None:
        # A raise in a nested catch says nothing about the outer error.
        if self.handler is not None:
            self.handler.raises = True

    def note_unchained(self, node: Node) -> None:
        if self.handler is not None and self.facts.has_room(node.end_byte - node.start_byte):
            self.handler.unchained.append((line_of(node), text_of(node)))

    def suppress(self, node: Node) -> None:
        if self.facts.has_room(node.end_byte - node.start_byte):
            self.facts.suppressions.append(Suppression(line_of(node), text_of(node), self.function))

    def report(
        self, node: Node, call: str, rule: CallRule, arguments: Arguments, has_cause: bool,
        message: Message | None = None,
    ) -> None:
        if rule.in_catch and self.handler is None:
            return
        picked = self.pack.pick(arguments, rule, self.rules) if message is None else None
        if picked is not None:
            message = Message()
            self.pack.fill_message(picked, message, self.rules)
            # Values handed over beside the message: logging arguments and
            # placeholder arrays.
            if rule.goes_to in (LOG, CONSOLE):
                extras = [n for n in arguments.positional if n.start_byte > picked.end_byte]
                message.values += self.pack.telling_values(extras)
        if rule.placeholders and message is not None:
            message.values += PLACEHOLDER.findall(message.literal)
        level = None if rule.goes_to == CALLER else level_of(re.split(r"->|::|\.", call)[-1], arguments)
        silent = level is None and (rule.needs_level or (rule.goes_to == LOG and is_quiet(arguments)))
        cause = has_cause or rule.has_cause or mentions(arguments.source, self.error_names())
        if rule.text_only and not (cause or (message and message.literal.strip())):
            return
        if not self.facts.has_room(node.end_byte - node.start_byte):
            return
        # `requireNonNull(user, "user")` names what is missing, which is all it is there to do.
        named = rule.name_is_enough and message is not None and bool(BARE_NAME.fullmatch(message.literal.strip()))
        unjudged = silent or named
        report = Report(
            line_of(node), text_of(node), call, rule.goes_to, message, cause,
            self.function, self.handler, rule.scored and not unjudged, rule.listed and not silent, level,
        )
        self.facts.reports.append(report)
        if self.handler is not None:
            self.handler.reports.append(report)
            for handler in self._owners(arguments.source):
                if handler is not self.handler:
                    handler.reports.append(report)


RAISED = CallRule(names=frozenset(), goes_to=CALLER, keyword="message")
RAISED_UNREAD = CallRule(names=frozenset(), goes_to=CALLER, message=None, scored=False)
CONSTRAINT = CallRule(names=frozenset(), goes_to=SCREEN, placeholders=True)
NOTED = CallRule(names=frozenset(), goes_to=LOG, scored=False, listed=False)
