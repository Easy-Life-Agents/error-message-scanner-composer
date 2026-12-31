"""What every language pack shares: the walk over the tree and the bookkeeping."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace

from tree_sitter import Language, Node, Parser

from ..linked import INSIDE, MAX_STARS, Key
from ..model import (
    CALLER,
    CONSOLE,
    LOG,
    MAX_NAME,
    SCREEN,
    Call,
    FileFacts,
    Function,
    Handler,
    Message,
    Report,
    Suppression,
)
from ..rules import CallRule, Rules
from .follow import TWO_PLACES, Follower, Held, Names, class_name, text_of

ACCEPT = re.compile(r"error-scan:\s*ok\b[\s:-]*+(?!<your reason>)(.*)", re.IGNORECASE)

# A message nested deeper than this is read as an unknown value.
MAX_DEPTH = 100
# A comment starting further right than this stands beside code.
MAX_INDENT = 500
MAX_RECEIVER = 1000
# The name of a module that another one is asked for.
MAX_MODULE = 500
# How far around a report its tests are looked for, how many are kept, and how long one may be.
MAX_STEPS = 60
MAX_TESTS = 3
MAX_TEST = 300
ELSE = "else_clause"
ELSE_IF = frozenset({"else_if_clause", "elif_clause"})
# Names kept for one caught error.
MAX_NAMES = 200
NAME = re.compile(r"[\w$]+")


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


@dataclass(slots=True, eq=False)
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
    # The function around it, with a name or without, and whichever of the two is nearer.
    scope: Node | None = None
    home: Node | None = None

    def nodes(self) -> Iterator[Node]:
        place: Above | None = self
        while place is not None:
            yield place.node
            place = place.above


NOWHERE = Above(None, None)
JOINS = {"binary_expression", "binary_operator"}
# What stands before a name that belongs to the class the code is in.
OWN = {"self", "cls", "this", "$this", "static"}
OWNER = re.compile(r"\\?[A-Za-z_][\w\\]*")
# A class with what stands before it. Any other expression after `extends` is not known.
CLASS = re.compile(r"[\w$.\\]+")
EMPTY = {"''", '""', "``", "null", "None", "NULL", "undefined", "false", "False", "FALSE", "nil"}
MAX_EMPTY = 12
TEXT_KEYWORD = re.compile(r"(?i)^(msg|message|text|reason|detail|details|description|error)$")


class LanguagePack:
    name = ""
    extensions: tuple[str, ...] = ()
    rule_pack = ""
    function_types: frozenset[str] = frozenset()
    handler_type = ""
    class_types: frozenset[str] = frozenset()
    comment_types: frozenset[str] = frozenset({"comment"})
    # Functions without a name too: each has names of its own.
    scope_types: frozenset[str] = frozenset()
    # A body that is a class without a name of its own, unless it stands in one of `class_types`.
    nameless_types: frozenset[str] = frozenset()
    # True where a function inside another one can only be called in there.
    keeps_inside = True
    # The nodes that `note` reads.
    noted_types: frozenset[str] = frozenset()
    string_types: frozenset[str] = frozenset()
    # True where a method or a field is used without saying whose it is.
    bare_is_member = False
    # How a file names another one, see `Known`.
    finds_by = "path"
    spread_types: frozenset[str] = frozenset()
    joined_by = "."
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

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        """All names a function is given, where a caller puts those it can, and how many when that tells it apart."""
        return [], {}, None

    def note(self, node: Node, state: State) -> None:
        """Records the names that `node` gives a value to, the classes and what is imported."""

    def hides(self, node: Node, name: str) -> bool:
        """True when what is inside `node` cannot use a name from outside it."""
        return False

    def is_nothing(self, node: Node) -> bool:
        return node.end_byte - node.start_byte < MAX_EMPTY and text_of(node) in EMPTY

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        """The expressions this one can stand for, and the values it adds to their text."""
        return None

    def reference(self, node: Node) -> tuple[str, str] | None:
        """The name that `node` is, after what it belongs to: empty, a class, or `self` and its like."""
        return None

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        """The class or module that stands before a name. None when that is not known."""
        if not owner:
            return ""
        if owner in OWN:
            return class_name(above) or None
        return owner if OWNER.fullmatch(owner) else None

    def class_around(self, above: Above | None) -> str:
        """The class whose fields and methods can be used without saying whose they are."""
        return class_name(above)

    def inner_functions(self, node: Node) -> Iterator[str]:
        """The names of the functions written directly in the function `node`, which it can call before that line."""
        return iter(())

    mentions = staticmethod(mentions)
    placeholders = staticmethod(PLACEHOLDER.findall)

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
        facts = FileFacts(partly_read=tree.root_node.has_error, names=Names())
        facts.root = tree.root_node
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
            if node.type in self.scope_types:
                self._note_function(node, function if node.type in self.function_types else None, above, facts)
            if self.is_handler(node, above) and facts.has_room(node.end_byte - node.start_byte):
                parent, handler = handler, self.read_handler(node)
                handler.parent, handler.function = parent, function
                facts.handlers.append(handler)
            state = State(self, facts, rules, function, handler, above)
            if node.type in self.noted_types:
                self.note(node, state)
            self.visit(node, state)
            if rules.search is not None:
                self._look_for(node, state)
            if node.child_count:
                nested = above.nested if above is not None else 0
                if node.type in self.nesting_types or node.type == self.handler_type:
                    nested += 1
                if nested > MAX_DEPTH:
                    # Only generated code goes this deep, and each level repeats the text of those inside it.
                    facts.partly_read = True
                    continue
                outer = above or NOWHERE
                owner, scope, home = outer.owner, outer.scope, outer.home
                if node.type in self.class_types or (
                    node.type in self.nameless_types and outer.node is not None
                    and outer.node.type not in self.class_types
                ):
                    owner = home = node
                elif node.type in self.scope_types:
                    scope = home = node
                here = Above(node, above, nested, owner, scope, home)
                stack.extend((child, here, function, handler) for child in reversed(node.children))
        self._read_comments(comments, source, facts)
        Follower(self, facts, rules).run()
        return facts

    # Text between tags in the code itself.
    markup_types: frozenset[str] = frozenset()

    @property
    def text_types(self) -> frozenset[str]:
        return self.string_types

    def _look_for(self, node: Node, state: State) -> None:
        """Notes a text, or the function around a line, that somebody looks for."""
        facts, search, function = state.facts, state.rules.search, state.function
        name = function.name if function is not None else ""
        if node.type in self.function_types:
            first, last = line_of(node), node.end_point[0] + 1
            facts.around.update({line: name for line in search.lines(state.rules.path) if first <= line <= last})
        if not (search.texts or search.everything):
            return
        around = state.above.node if state.above is not None else None
        joined = self._joins(node)
        if not joined and node.type not in self.text_types and node.type not in self.markup_types:
            return
        # A part of a text that was read as a whole, or a text on a line of its own, which is a remark in Python.
        if around is not None and (around.type in self.text_types or self._joins(around)):
            return
        if around is not None and around.type == "expression_statement":
            return
        message = Message()
        message.with_signs = True
        self.fill_searched(node, message, state.rules)
        if message.literal.strip():
            facts.note_text(search, line_of(node), message.text, text_of(node), name)

    def fill_searched(self, node: Node, message: Message, rules: Rules) -> None:
        """Adds what a person can see of a text, which may be more than what is judged."""
        self.fill_message(node, message, rules)

    @staticmethod
    def _joins(node: Node) -> bool:
        """True for texts and values put together with a plus or a dot."""
        if node.type not in JOINS:
            return False
        return text_of(node.child_by_field_name("operator")) in ("+", ".")

    def _note_function(self, node: Node, function: Function | None, above: Above | None, facts: FileFacts) -> None:
        names, positions, arity = self.parameters(node)
        for name in names:
            facts.names.declare(node, name, parameter=True)
        for name in self.inner_functions(node) if self.keeps_inside else ():
            facts.names.declare(node, name)
            facts.names.local.setdefault((node.id, name), f"{INSIDE}{node.start_byte}")
        # A function without a name leaves the one around it in place.
        if function is None or not function.name or function.node_id is not None:
            return
        function.node_id, function.positions, function.arity = node.id, positions, arity
        owner = self.function_owner(node, above)
        facts.names.functions[node.id] = function, owner
        if owner and owner.startswith(INSIDE) and node.child_by_field_name("name") is not None:
            facts.names.declare(above.node, function.name)
            facts.names.local.setdefault((above.node.id, function.name), owner)
        if owner is not None and facts.links.has_room(owner, function.name):
            facts.links.functions[owner, function.name, arity] += 1

    def function_owner(self, node: Node, above: Above | None) -> str | None:
        """The class of a function, or empty for one that stands alone. None when neither names it.

        One inside another function has the place of that one, as only the code in there can mean it.
        """
        if above is None or above.home is None:
            return ""
        if above.home == above.owner:
            return class_name(above) or None
        return f"{INSIDE}{above.scope.start_byte}" if self.keeps_inside else ""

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


@dataclass(slots=True, eq=False)
class State:
    """Where the walk is, with the helpers that record a fact found there."""

    pack: LanguagePack
    facts: FileFacts
    rules: Rules
    function: Function | None
    handler: Handler | None
    above: Above | None = None

    def name_set(self, name: str, node: Node, value: Node | None, home: Node | None = None) -> None:
        """Notes a value given to a name that belongs to the function around it, or to `home`."""
        names, above = self.facts.names, self.above
        if home is None and above is not None and above.home is not None and above.home == above.owner:
            names.put_member(class_name(above), name, node, value, above)
            return
        inside = home or (above.scope if above is not None else None)
        names.declare(inside or self.facts.root, name)
        names.put(name, node, value, above)
        if value is not None and value.type in self.pack.scope_types:
            scope = above.scope if above is not None else None
            place = (inside or self.facts.root).id, name
            names.local[place] = f"{INSIDE}{scope.start_byte}" if scope is not None else ""
        if (inside is None or inside == self.facts.root) and not name.startswith("$"):
            names.put_member("", name, node, value, above)

    def member_set(self, name: str, node: Node, value: Node | None) -> None:
        """Notes a value given to a property of the class around it."""
        owner = class_name(self.above)
        if owner:
            self.facts.names.put_member(owner, name, node, value, self.above)

    def class_found(self, name: str, parents: list[str]) -> None:
        links = self.facts.links
        parents = [parent if len(parent) <= MAX_NAME and CLASS.fullmatch(parent) else "?" for parent in parents]
        if not 0 < len(name) <= MAX_NAME or not links.has_room(name, *parents):
            return
        links.classes[name] = None if name in links.classes else tuple(parents)

    def writes_error(self, node: Node) -> None:
        """Notes that the class around `node` writes the text of the error it is."""
        name = class_name(self.above)
        if name and self.facts.links.has_room(name):
            self.facts.links.errors.setdefault(name, line_of(node))

    def imported(self, name: str, module: str, original: str) -> None:
        links = self.facts.links
        # One with a name that no real module has comes from a place that is not known.
        module, original = (one if len(one) <= MAX_MODULE else "?" for one in (module, original))
        if len(name) <= MAX_NAME and links.has_room(name, module, original):
            links.imports[name] = module, original

    def hands_on_all(self, module: str) -> None:
        """Notes that this file gives everything of `module` to those that use it."""
        links = self.facts.links
        if 0 < len(module) <= MAX_MODULE and len(links.stars) < MAX_STARS and module not in links.stars:
            if links.has_room(module):
                links.stars.append(module)

    def note_call(self, node: Node, name: str) -> None:
        """Notes a call to a function that somebody asks about."""
        if name in self.rules.calls_to and self.facts.has_room(len(name)):
            self.facts.calls.append(Call(line_of(node), name, self.function.name if self.function else ""))

    def follow_call(self, node: Node, receiver: str, name: str, arguments: Arguments) -> None:
        """Reports a call to a function that hands its text on as a message."""
        known, links = self.rules.known, self.facts.links
        if not name or len(name) > MAX_NAME or not (arguments.positional or arguments.named):
            return
        if known is not None and not known.may_pass(name, self.rules.path):
            return
        arity = None
        if self.pack.bare_is_member:
            arity = len(arguments.positional)
            # One brought in by its own name says its class where it was brought in.
            module = links.imports.get(name, ("", ""))[0] if not receiver else ""
            owner = module or self.pack.owner_name(receiver, self.above) or self.pack.class_around(self.above)
            if receiver and self.pack.owner_name(receiver, self.above) is None:
                return
        else:
            owner = self.pack.owner_name(receiver, self.above) if receiver else self._function_home(name)
        if owner is None or (owner == receiver and owner and self._is_local(owner)):
            return
        if known is None:
            call = owner, name, arity
            if call not in links.calls and links.has_room(owner, name):
                links.calls.add(call)
            return
        found = known.function(self.rules.path, owner, name, arity)
        if found is None:
            return
        spread = next((i for i, n in enumerate(arguments.positional) if n.type in self.pack.spread_types), None)
        if spread is not None:
            # Nobody can say here which place the arguments after it take.
            arguments = replace(arguments, positional=arguments.positional[:spread])
        rule = found.rule()
        if arguments.pick(rule) is not None:
            call = f"{receiver}{self.pack.joined_by}{name}" if receiver else name
            reports, held = len(self.facts.reports), len(self.facts.held)
            self.report(node, call, rule, arguments, False, passes=True, leads_to=known.meant)
            if found.unsure:
                # It is listed, and nothing else follows from it.
                del self.facts.held[held:]
                for report in self.facts.reports[reports:]:
                    report.reason = TWO_PLACES
                    for handler in self.handler.chain() if self.handler is not None else ():
                        handler.reports = [one for one in handler.reports if one is not report]

    def _function_home(self, name: str) -> str | None:
        """Where the function called `name` here is written: empty for one of a file, None for a mere variable."""
        names = self.facts.names
        for node in self.around():
            if (node.id, name) in names.declared:
                return None if names.declared[node.id, name] else names.local.get((node.id, name))
        return ""

    def _is_local(self, name: str) -> bool:
        """True when a name is a variable or a parameter of a function or a block here."""
        declared, root = self.facts.names.declared, self.facts.root.id
        return any((node.id, name) in declared and node.id != root for node in self.around())

    def around(self) -> Iterator[Node]:
        """The nodes around this one, nearest first."""
        return self.above.nodes() if self.above is not None else iter(())

    def conditions(self) -> list[str]:
        """The tests that hold at this place, nearest first. The test before an `else` does not hold in it."""
        found: list[str] = []
        inner, in_else = -1, False
        for steps, node in enumerate(self.around()):
            if steps > MAX_STEPS or len(found) == MAX_TESTS or node.type in self.pack.function_types:
                break
            if node.type == ELSE:
                in_else = True
            else:
                test, other = node.child_by_field_name("condition"), node.child_by_field_name("alternative")
                if test is not None:
                    in_else = in_else or (other is not None and other.start_byte == inner)
                    if not in_else and test.start_byte != inner and test.end_byte - test.start_byte <= MAX_TEST:
                        found.append(text_of(test))
                    in_else = node.type in ELSE_IF
            inner = node.start_byte
        return found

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
        message: Message | None = None, passes: bool = False, made_by: str = "",
        leads_to: Key | None = None,
    ) -> None:
        if rule.in_catch and self.handler is None:
            return
        read_here = message is None
        beside: list[str] = []
        picked = self.pack.pick(arguments, rule, self.rules) if read_here else None
        if picked is not None:
            message = Message()
            self.pack.fill_message(picked, message, self.rules)
            # Values handed over beside the message: logging arguments and
            # placeholder arrays.
            if rule.goes_to in (LOG, CONSOLE):
                extras = [n for n in arguments.positional if n.start_byte > picked.end_byte]
                beside = self.pack.telling_values(extras)
                message.values += beside
        if rule.placeholders and message is not None:
            message.values += PLACEHOLDER.findall(message.literal)
        level = None if rule.goes_to == CALLER else level_of(re.split(r"->|::|\.", call)[-1], arguments)
        silent = level is None and (rule.needs_level or (rule.goes_to == LOG and is_quiet(arguments)))
        cause = has_cause or rule.has_cause or mentions(arguments.source, self.error_names())
        no_text = message is None or not message.literal.strip()
        raised = rule is RAISED
        # One word handed to an error is often the item it is about, and the class writes the text.
        one_word = raised and not no_text and " " not in message.literal.strip()
        may_be_held = read_here and no_text and rule.scored and not silent and (picked is not None or raised)
        dropped = rule.text_only and no_text and not cause
        if dropped and not may_be_held:
            return
        if not self.facts.has_room(node.end_byte - node.start_byte):
            return
        # `requireNonNull(user, "user")` names what is missing, which is all it is there to do.
        named = rule.name_is_enough and message is not None and bool(BARE_NAME.fullmatch(message.literal.strip()))
        unjudged = silent or named
        report = Report(
            line_of(node), text_of(node), call, rule.goes_to, message, cause,
            self.function, self.handler, rule.scored and not unjudged, rule.listed and not silent, level,
            self.conditions(),
            passes=passes, made_by=made_by[:MAX_NAME], leads_to=leads_to,
        )
        owners = []
        if self.handler is not None:
            owners = [self.handler, *(h for h in self._owners(arguments.source) if h is not self.handler)]
        if one_word:
            self.facts.held.append(Held(report, node, [], rule, self.above, beside, owners, False, raised))
        elif may_be_held:
            offered = [picked] if picked is not None else []
            if raised:
                named = [node for name, node in arguments.named.items() if TEXT_KEYWORD.search(name)]
                offered += [node for node in (*arguments.positional, *named) if node != picked]
            self.facts.held.append(
                Held(report, node, offered, rule, self.above, beside, owners, dropped, raised)
            )
        if dropped:
            return
        self.facts.reports.append(report)
        for handler in owners:
            handler.reports.append(report)


RAISED = CallRule(names=frozenset(), goes_to=CALLER, keyword="message")
RAISED_UNREAD = CallRule(names=frozenset(), goes_to=CALLER, message=None, scored=False)
CONSTRAINT = CallRule(names=frozenset(), goes_to=SCREEN, placeholders=True)
PARENT_MESSAGE = CallRule(names=frozenset(), goes_to=CALLER, text_only=True)
NOTED = CallRule(names=frozenset(), goes_to=LOG, scored=False, listed=False)
