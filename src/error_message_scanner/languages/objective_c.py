from __future__ import annotations

import re
from dataclasses import replace

import tree_sitter_objc
from tree_sitter import Node

from ..model import CALLER, SCREEN, FileFacts, Function, Handler, Message, Suppression
from ..rules import CallRule, Rules
from ..words import ERROR_NOT_ASKED, ERROR_NOT_GIVEN, ERROR_NOT_LOOKED_AT, ERROR_NOT_READ, RESULT_NOT_READ
from .base import MAX_DEPTH, RAISED, Above, Arguments, State, line_of, mentions, text_of
from .c import CPack
from .cpp import CONVERSION, LONG, MORE_ARGUMENTS, UNKNOWN_HOME, WORD
from .follow import OBJECT_CLASSES, class_name
from .macros import IN_OBJECTIVE_C

MESSAGE = "message_expression"
BLOCK = "block_literal"
NOTHING = {"nil", "NULL", "Nil", "@{}"}

# Ways to make a text, with the place of the format or the text it begins with.
MAKES_TEXT = {
    "stringWithFormat:": 0, "initWithFormat:": 0, "localizedStringWithFormat:": 0, "stringWithString:": 0,
    "initWithString:": 0, "stringWithUTF8String:": 0, "localizedStringForKey:value:table:": 0,
}
ADDS_TEXT = {"stringByAppendingString:", "stringByAppendingFormat:"}
SAME_TEXT = {"copy", "mutableCopy", "autorelease", "retain", "UTF8String", "description"}
# What an error says, by the names under which it keeps that, and the error that came before it.
TOLD_UNDER = (
    "NSLocalizedDescriptionKey", "NSLocalizedFailureErrorKey", "NSLocalizedFailureReasonErrorKey",
    "NSDebugDescriptionErrorKey", "NSLocalizedRecoverySuggestionErrorKey",
)
BEFORE_IT = "NSUnderlyingErrorKey"

MAKES_ERROR = {"errorWithDomain:code:userInfo:": 2, "initWithDomain:code:userInfo:": 2}
MAKES_EXCEPTION = {"exceptionWithName:reason:userInfo:": 1, "initWithName:reason:userInfo:": 1, "raise:format:": 1}
# Boxes that ask a question as well, with the places of the title and the text.
ALERTS = {
    "alertWithMessageText:defaultButton:alternateButton:otherButton:informativeTextWithFormat:": (0, 4),
    "alertControllerWithTitle:message:preferredStyle:": (0, 1),
    "initWithTitle:message:delegate:cancelButtonTitle:otherButtonTitles:": (0, 1),
}
# Boxes with a second button ask what to do, unless their title speaks of an error.
SECOND_BUTTON = {"alertWithMessageText:defaultButton:alternateButton:otherButton:informativeTextWithFormat:": 2}
PANELS = {"NSRunAlertPanel", "NSRunCriticalAlertPanel"}
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN)
MADE = CallRule(names=frozenset(), goes_to=CALLER, exact=True)
# Calls for any kind of line, where the words or the test around it say whether it is about an error.
ANY_LINE = {"NSLog", "SPLog", "CLSLog", "CLS_LOG", "SD_LOG"} | PANELS
ABOUT_ERROR = re.compile(
    r"(?i)(?<![a-z])(?<!without )(?<!without an )(?<!\bno )"
    r"(?:error|fail|exception|invalid|warning|missing|unable|cannot|denied|corrupt)|"
    r"(?:can|could|did|does)(?:n't| not)\b|(?<!if )not found|[a-z](?:Error|Failed|Failure|Exception)\b"
)
# An error that somebody caused by stopping the work.
CANCELLED = re.compile(r"(?i)cancel")
# What somebody gets to read of an error, which the system wrote for people.
ITS_WORDS = re.compile(
    r"(?i)errno\b|%m\b|\blocalized(?:Description|FailureReason)\b|\b\w*(?:error|exception)\b(?=[,\s)\]]*$)"
)

# Calls of the system that put the reason of a failure where they are told to, by the start of their name.
ASKS_WHERE = re.compile(
    r"(?:write|create|move|copy|link|replace|trash|contents|subpaths|attributesOf|setAttributes|destinationOf|"
    r"(?:init|data|string|array|dictionary)With(?:Contents|JSON|PropertyList)|JSONObject|dataWithJSON|propertyList|"
    r"regularExpression|initWithPattern|execute|countForFetch|sendSynchronous|(?:get|set)ResourceValue|setCategory|"
    r"setActive|setPreferred|archivedData|unarchived|addPersistentStore|resourceValues|checkResource|bookmarkData|"
    r"initForReading|initForWriting|fileHandleFor|open|start|load)\w*:"
)
# The same for those whose last word does not name the error.
LAST_IS_ERROR = {"save:", "performFetch:", "launchAndReturnError:", "startAndReturnError:", "loadAndReturnError:"}
# Calls that only give back whether they worked.
ONLY_A_RESULT = re.compile(r"writeTo(?:File|URL):atomically:|archiveRootObject:toFile:")
# One that only tidies up, or asks for something that need not be there.
TIDIES = re.compile(r"(?:remove|trash|attributesOf|unmount)")
ERROR_LABEL = re.compile(r"error|\w*Error")
# The part of a call that is run, or asked for, when the work fails.
WHEN_IT_FAILS = re.compile(r"(?i)(?:on)?(?:fail|failure|error)(?:block|handler|callback)?")
MAX_LABELS = 30


class ObjectiveCPack(CPack):
    name = "Objective-C"
    extensions = (".m",)
    class_types = frozenset({"struct_specifier"}) | OBJECT_CLASSES
    function_types = frozenset({"function_definition", "method_definition"})
    scope_types = function_types | {BLOCK}
    noted_types = CPack.noted_types | OBJECT_CLASSES | {"for_statement"}
    macros = IN_OBJECTIVE_C
    says_why = ITS_WORDS

    def __init__(self) -> None:
        super().__init__()
        # Variables for an error, by their function: the calls that are given them, and those that somebody reads. One
        # read in a block, which can come from around it, is kept by its name alone.
        self._errors: dict[tuple[int, str], list[tuple[Node, Function | None]]] = {}
        self._read_errors: set[tuple[int, str] | str] = set()
        # The same names, and those of errors that a method or a block is given.
        self._for_errors: set[str] = set()
        # Methods of this file that put an error where they are told to.
        self._asks_where: set[str] = set()
        self._about_error = False

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_objc.language()

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        self._errors, self._read_errors, self._asks_where, self._for_errors = {}, set(), set(), set()
        facts = super().read(source, rules, extension)
        for place, calls in self._errors.items():
            for node, function in calls if self._read_errors.isdisjoint((place, place[1])) else ():
                if facts.has_room(node.end_byte - node.start_byte):
                    facts.suppressions.append(Suppression(line_of(node), text_of(node), function, ERROR_NOT_READ))
        self._errors, self._read_errors, self._asks_where, self._for_errors = {}, set(), set(), set()
        return facts

    # Calls, which are written `[receiver first:a second:b]`.

    def _labels(self, node: Node) -> list[tuple[str, Node | None]]:
        """Each word of the name of a call, with what is given after it. More of them can follow the last one."""
        found: list[tuple[str, Node | None]] = []
        label = None
        for place, child in enumerate(node.children):
            kind = node.field_name_for_child(place)
            if kind == "method":
                if label is not None:
                    found.append((label, None))
                label = text_of(child)
            elif kind != "receiver" and child.is_named and child.type not in self.comment_types:
                found.append((label or "", child))
                label = None
        return [*found, (label, None)] if label is not None else found

    def _selector(self, node: Node) -> str:
        """The name of a call or a method, such as `writeToFile:atomically:`."""
        parts, is_call = [], node.type == MESSAGE
        for place, child in enumerate(node.children):
            if child.type == "compound_statement" or len(parts) > MAX_LABELS * 2:
                break
            if is_call:
                if node.field_name_for_child(place) == "method":
                    parts.append(text_of(child))
                elif child.type == ":":
                    parts.append(":")
            elif child.type == "identifier":
                parts.append(text_of(child))
            elif child.type == "method_parameter":
                parts.append(":")
        return "".join(parts)

    def split(self, node: Node) -> tuple[str, str]:
        if node.type != MESSAGE:
            return super().split(node)
        on = node.child_by_field_name("receiver")
        return (text_of(on) if on.end_byte - on.start_byte <= LONG else "(long)"), self._selector(node)

    def _on_object(self, node: Node) -> bool:
        if node.type != MESSAGE:
            return super()._on_object(node)
        on = node.child_by_field_name("receiver")
        return on.type != "identifier" or not (text_of(on) == "self" or text_of(on)[:1].isupper())

    def _given_to(self, node: Node) -> Arguments:
        return Arguments([given for _, given in self._labels(node) if given is not None], {}, text_of(node))

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type != MESSAGE:
            return super().called(node)
        return None if self._on_object(node) else (*self.split(node), len(self._given_to(node).positional))

    # Methods, blocks and classes.

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        if node.type != "method_definition":
            return super().read_function(node, None)
        return Function(self._selector(node), self.parameters(node)[0])

    def _taken(self, node: Node) -> list[tuple[str, str]]:
        """The name and the type of each parameter of a method or a block."""
        if node.type == BLOCK:
            listed = next((c for c in node.named_children if c.type == "parameter_list"), None)
            return [
                (text_of(self._declared(one.child_by_field_name("declarator"))), text_of(one))
                for one in self._given(listed)
            ]
        taken = []
        for one in node.named_children:
            if one.type == "method_parameter":
                named = [c for c in one.named_children if c.type == "identifier"]
                kind = next((c for c in one.named_children if c.type == "method_type"), None)
                taken.append((text_of(named[-1]) if named else "", text_of(kind)))
        return taken

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        if node.type == "function_definition":
            return super().parameters(node)
        taken = self._taken(node)
        places = {name: place for place, (name, _) in enumerate(taken) if name}
        return list(places), places, len(taken)

    def counts(self, node: Node, arity: int | None) -> tuple[int | None, ...]:
        if node.type == "function_definition":
            return super().counts(node, arity)
        more = any(child.type == "..." for child in node.children)
        return tuple(range(arity, arity + (MORE_ARGUMENTS if more else 0) + 1))

    def class_around(self, above: Above | None) -> str:
        return class_name(above) if above is not None and above.owner is not None else ""

    def function_owner(self, node: Node, above: Above | None) -> str | None:
        if node.type == "method_definition":
            return self.class_around(above) or None
        if above is not None and above.scope is not None:
            return None
        # A function of C stands by itself, even between the methods of a class.
        name = self._full_name(node)
        self._note_home(name, UNKNOWN_HOME if self._is_kept_here(node) else "")
        return ""

    def bare_owner(self, above: Above | None) -> str:
        return ""

    def note(self, node: Node, state: State) -> None:
        if node.type in OBJECT_CLASSES:
            name, parent = class_name(Above(node, None, 0, node, None, node)), node.child_by_field_name("superclass")
            self._note_class(name, [text_of(parent)] if parent is not None else [], "", False)
        elif node.type == "for_statement":
            # `for (Order *order in orders)`
            words = [c.type for c in node.children]
            if "in" in words[:8]:
                named = self._declared(node.children[words.index("in") - 1])
                self._note_name(named, node, None, node, state)
        else:
            super().note(node, state)

    def _note_declared(self, node: Node, state: State) -> None:
        above = state.above
        if above is None or above.scope is not None or above.owner is None or above.owner.type not in OBJECT_CLASSES:
            super()._note_declared(node, state)
            if above is not None and above.scope is not None and text_of(node.child_by_field_name("type")) == "NSError":
                for given in node.children_by_field_name("declarator"):
                    name = text_of(self._declared(given))
                    self._errors.setdefault((above.scope.id, name), [])
                    self._for_errors.add(name)
            return
        # A constant that stands between the methods of a class belongs to the file.
        for given in node.children_by_field_name("declarator"):
            value = given.child_by_field_name("value") if given.type == "init_declarator" else None
            name = text_of(self._declared(given))
            if value is not None and name:
                self._note_home(name, UNKNOWN_HOME if self._is_kept_here(node) else "")
                state.name_set(name, given, value, home=state.facts.root)

    def note_changed(self, node: Node, left: Node | None, value: Node | None, state: State) -> None:
        owner = left.child_by_field_name("argument") if left is not None and left.type == "field_expression" else None
        if owner is not None and text_of(owner) == "self":
            self.member(text_of(left.child_by_field_name("field")), node, value, state)
        else:
            super().note_changed(node, left, value, state)

    # Errors that are caught.

    def _error_taken(self, node: Node) -> str:
        """The name of the `NSError *` that a block is given."""
        taken = self._taken(node)
        return next((name for name, kind in taken if re.match(r"\s*NSError\b", kind) and "**" not in kind), "")

    def is_handler(self, node: Node, above: Above | None) -> bool:
        """A `@catch`, or a block that is run when the work fails, as in `failure:^(NSError *error) { }`."""
        if node.type != BLOCK:
            return super().is_handler(node, above)
        if above is None or above.node.type != MESSAGE or not self._error_taken(node):
            return False
        label = next((label for label, given in self._labels(above.node) if given == node), "")
        return WHEN_IT_FAILS.fullmatch(label) is not None

    def read_handler(self, node: Node) -> Handler:
        body = next((c for c in reversed(node.named_children) if c.type == "compound_statement"), None)
        if node.type == BLOCK:
            kind, name = "NSError", self._error_taken(node)
        else:
            caught = next((c for c in node.named_children if c.type == "type_name"), None)
            inside = caught.named_children if caught is not None else []
            kind = text_of(inside[0]) if inside else "..."
            # `NSException *e`, and `id e`.
            name = text_of(self._declared(inside[-1])) if len(inside) > 1 else ""
        statements = [c for c in body.named_children if c.type not in self.comment_types] if body is not None else []
        empty = all(self._is_idle(c) for c in statements)
        return Handler(
            line=line_of(node), source=text_of(node), function=None, broad=kind in ("NSException", "id", "..."),
            technical=kind != "NSError", empty=empty, error_names={name} if name else set(),
            first_statement=self.first_line(statements),
            body_start=body.start_byte if body is not None else node.end_byte,
        )

    # What reports an error.

    def visit(self, node: Node, state: State) -> None:
        kind = node.type
        if kind in (BLOCK, "method_definition") and (name := self._error_taken(node)):
            self._for_errors.add(name)
        if kind == MESSAGE:
            self._visit_message(node, state)
        elif kind == BLOCK:
            self._visit_block(node, state)
        elif kind == "method_definition":
            if any("**" in "".join(taken.split()) for _, taken in self._taken(node) if "NSError" in taken):
                self._asks_where.add(self._selector(node))
        else:
            if kind == "identifier" and self._errors:
                self._visit_variable(node, state)
            super().visit(node, state)

    def _is_about_error(self, source: str, state: State) -> bool:
        around = (source, *state.conditions())
        return state.handler is not None or any(ABOUT_ERROR.search(one[: LONG * 5]) for one in around)

    def visit_call(self, node: Node, state: State) -> None:
        given = node.child_by_field_name("arguments")
        self._about_error = self.split(node)[1] in ANY_LINE and self._is_about_error(text_of(given), state)
        super().visit_call(node, state)

    def _told_by(self, receiver: str, name: str, arguments: Arguments) -> str:
        if name in PANELS:
            # The names of its three buttons stand between the text and the values in it.
            arguments.positional = arguments.positional[:2] + arguments.positional[5:]
        if name in ANY_LINE:
            return "error" if self._about_error else ""
        if name == "os_log_with_type" and len(arguments.positional) > 1:
            level = text_of(arguments.positional[1])
            arguments.positional = arguments.positional[2:]
            return level
        return super()._told_by(receiver, name, arguments)

    def _visit_message(self, node: Node, state: State) -> None:
        receiver, name = self.split(node)
        state.note_call(node, name)
        arguments = self._given_to(node)
        given = arguments.positional
        self._visit_unasked(node, name, state)
        if name in MAKES_EXCEPTION and len(given) > 1:
            state.note_raise()
            if state.handler is not None and not mentions(text_of(node), state.error_names()):
                state.note_unchained(node)
            self._report_made(node, "NSException", given[1], given[2:] if name == "raise:format:" else [], state)
        elif name in MAKES_ERROR and len(given) == 3:
            if not CANCELLED.search(text_of(given[1])[:LONG]):
                self._report_made(node, "NSError", given[2], [], state)
        elif name in ALERTS and len(given) > max(ALERTS[name]):
            self._visit_alert(node, [given[place] for place in ALERTS[name]], given, state)
        elif (rule := state.rules.find_call(receiver, name, arguments)) is not None:
            state.report(node, name, rule, arguments, self._tells_why(arguments))
        elif not self._on_object(node):
            state.follow_call(node, receiver, name, arguments)

    def _tells_why(self, arguments: Arguments) -> bool:
        return any(
            self.says_why.search(text_of(one)[:LONG]) or (one.type == "identifier" and text_of(one) in self._for_errors)
            for one in arguments.positional
        )

    def _report_made(self, node: Node, kind: str, text: Node, more: list[Node], state: State) -> None:
        """An error or an exception that is made here. Without a text it says only what it is called."""
        if text_of(text) in NOTHING:
            state.report(node, f"new {kind}", RAISED, Arguments([], {}, text_of(node)), False)
            return
        rule = replace(MADE, names_item=True) if more else MADE
        state.report(node, f"new {kind}", rule, Arguments([text, *more], {}, text_of(node)), False)

    def _asks(self, node: Node, title: Node, given: list[Node]) -> bool:
        """Whether a box asks something, such as "Delete this order?", and tells of no error."""
        said = text_of(title)[:LONG]
        if ABOUT_ERROR.search(said):
            return False
        place = SECOND_BUTTON.get(self._selector(node))
        return "?" in said or (place is not None and text_of(given[place]) not in NOTHING)

    def _visit_alert(self, node: Node, texts: list[Node], given: list[Node], state: State) -> None:
        source = " ".join(text_of(one)[:LONG] for one in texts)
        if not self._is_about_error(source, state) or self._asks(node, texts[0], given):
            return
        message = Message()
        for text in texts:
            if text_of(text) not in NOTHING:
                message.add_literal(" ")
                self.fill_message(text, message, state.rules)
        message.values += self.telling_values([one for one in given if one.start_byte > texts[-1].end_byte])
        state.report(
            node, self._selector(node).partition(":")[0], SHOWN, Arguments(texts, {}, source),
            bool(self.says_why.search(source)), message=message,
        )

    # Errors that nobody asks for, or looks at.

    def _suppress(self, node: Node, words: tuple[str, str], state: State) -> None:
        if state.facts.has_room(node.end_byte - node.start_byte):
            state.facts.suppressions.append(Suppression(line_of(node), text_of(node), state.function, words))

    def _visit_unasked(self, node: Node, name: str, state: State) -> None:
        around = state.above.node if state.above is not None else None
        if ONLY_A_RESULT.fullmatch(name) and around is not None and around.type == "expression_statement":
            self._suppress(node, RESULT_NOT_READ, state)
            return
        labels = self._labels(node)
        label, last = labels[-1] if labels else ("", None)
        if last is None or text_of(last) not in NOTHING:
            # The part for a failure can stand before others.
            labels = [one for one, given in labels if given is not None and text_of(given) in NOTHING]
            failing = any(WHEN_IT_FAILS.fullmatch(one) and one != "error" for one in labels)
        else:
            failing = WHEN_IT_FAILS.fullmatch(label) is not None and not ERROR_LABEL.fullmatch(label)
        if failing:
            self._suppress(node, ERROR_NOT_GIVEN, state)
            return
        if last is None or text_of(last) not in NOTHING or TIDIES.match(name):
            return
        if not (ERROR_LABEL.fullmatch(label) or name in LAST_IS_ERROR):
            return
        # An `error:nil` can also say that there was none, as in `[self finishWith:data error:nil]`.
        if text_of(last) != "NULL" and not ASKS_WHERE.match(name) and name not in self._asks_where | LAST_IS_ERROR:
            return
        if around is not None and around.type == "cast_expression" and text_of(around).startswith("(void)"):
            return
        self._suppress(node, ERROR_NOT_ASKED, state)

    def _visit_block(self, node: Node, state: State) -> None:
        """A block that is given an error and never looks at it."""
        name, above = self._error_taken(node), state.above
        if not name or (state.handler is not None and state.handler.body_start >= node.start_byte):
            return
        if above is None or above.node.type not in (MESSAGE, "argument_list"):
            return
        listed = next(c for c in node.named_children if c.type == "parameter_list")
        body = node.named_children[-1]
        if "unused" not in text_of(listed) and body.named_child_count and not mentions(text_of(body), {name}):
            self._suppress(node, ERROR_NOT_LOOKED_AT, state)

    def _visit_variable(self, node: Node, state: State) -> None:
        """Notes whether somebody looks at an error, or only a call is given the place for it."""
        above, name = state.above, text_of(node)
        if above is None or name not in self._for_errors:
            return
        around = above.node
        place = above.scope.id if above.scope is not None else 0, name
        if around.type == "pointer_expression" and text_of(around)[:1] == "&" and above.above is not None:
            call = above.above.node
            if call.type == MESSAGE and place in self._errors:
                self._errors[place].append((call, state.function))
                return
        if around.type in ("init_declarator", "pointer_declarator", "declaration") and (
            around.child_by_field_name("value") != node
        ):
            return
        if around.type == "assignment_expression" and around.child_by_field_name("left") == node:
            return
        if place in self._errors:
            self._read_errors.add(place)
        elif above.scope is not None and above.scope.type == BLOCK:
            self._read_errors.add(name)

    def visit_throw(self, node: Node, state: State) -> None:
        """`@throw e;` raises the same error again. One that is made there is read as the call that makes it."""
        state.note_raise()
        thrown = next((c for c in node.named_children if c.type not in self.comment_types), None)
        if thrown is not None and thrown.type in self.string_types:
            state.report(node, "throw", RAISED, Arguments([thrown], {}, text_of(thrown)), False)

    # What a text says.

    def _parts(self, node: Node) -> tuple[list[Node], list[Node]] | None:
        """The texts that a longer one or the details of an error are made of, and the values put into them."""
        if node.type == "dictionary_literal":
            pairs = [c.named_children for c in node.named_children if c.type == "dictionary_pair"]
            return self._under([(text_of(one[0]), one[-1]) for one in pairs if len(one) > 1])
        if node.type != MESSAGE:
            return None
        name, given = self._selector(node), self._given_to(node).positional
        if name in SAME_TEXT:
            return [node.child_by_field_name("receiver")], []
        if name in MAKES_TEXT and given:
            if len(given) > 1 and given[0].type in self.string_types and not WORD.search(
                CONVERSION.sub("", text_of(given[0])[1:])
            ):
                # `@"%@: %@"` says nothing by itself. What is put into it does.
                return given[1:], []
            return [given[0]], given[1:]
        if name in ADDS_TEXT and given:
            return [node.child_by_field_name("receiver"), given[0]], given[1:]
        if name == "dictionaryWithObject:forKey:" and len(given) == 2:
            return self._under([(text_of(given[1]), given[0])])
        if name in ("dictionaryWithObjectsAndKeys:", "initWithObjectsAndKeys:"):
            return self._under([(text_of(key), value) for value, key in zip(given[::2], given[1::2], strict=False)])
        return None

    @staticmethod
    def _under(pairs: list[tuple[str, Node]]) -> tuple[list[Node], list[Node]] | None:
        kept = dict(pairs)
        texts = [kept[name] for name in TOLD_UNDER if name in kept]
        return (texts, [kept[BEFORE_IT]] if BEFORE_IT in kept else []) if texts else None

    def telling_values(self, nodes: list[Node]) -> list[str]:
        """A fixed text beside another one is a remark for translators, or a word put into it."""
        return super().telling_values([node for node in nodes if node.type not in self.string_types])

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        parts = self._parts(node) if depth <= MAX_DEPTH else None
        if parts is None:
            return super().holds_text(node, rules, depth)
        return any(self.holds_text(part, rules, depth + 1) for part in parts[0])

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        parts = self._parts(node)
        if parts is None:
            return super().choices(node, rules) if node.type != MESSAGE else None
        return (parts[0][:1], self.telling_values(parts[1])) if node.type != MESSAGE or len(parts[0]) == 1 else None

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        parts = self._parts(node) if depth <= MAX_DEPTH and self.holds_text(node, rules, depth) else None
        if parts is None:
            super().fill_message(node, message, rules, depth)
            return
        for place, part in enumerate(parts[0]):
            if place and node.type == "dictionary_literal":
                message.add_literal(" ")
            self.fill_message(part, message, rules, depth + 1)
        message.values += self.telling_values(parts[1])
