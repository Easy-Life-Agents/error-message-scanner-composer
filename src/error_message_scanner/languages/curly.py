"""What JavaScript, Java and C# share: errors are objects made with `new` and thrown."""

from __future__ import annotations

import re

from tree_sitter import Node

from ..model import CALLER, SCREEN, Message
from ..rules import CallRule, Rules
from .base import (
    MAX_DEPTH,
    PARENT_MESSAGE,
    RAISED,
    RAISED_UNREAD,
    Arguments,
    LanguagePack,
    State,
    line_of,
    mentions,
    text_of,
)

THROWS = {"throw_statement", "throw_expression"}
ERROR_TYPE = re.compile(r"(Error|Exception|Throwable|Failure)$")
# A catch that says a whole sentence has told somebody, whatever it was handed to.
SENTENCE = re.compile(r"[$@]*[\"'`]+\s*[A-Z][^\s]*\s+\S+\s+\S")
# The name of a translated text, such as `errors.save_failed`, and not the text.
TEXT_NAME = re.compile(r"[^\s._{]*[._{]\S*")
# Handing one of these to a call clears a message and tells nobody anything.
NOTHING = re.compile(r"-?[\d.]+|true|false|null|undefined|''|\"\"|``")


class CurlyPack(LanguagePack):
    call_type = ""
    created_type = ""
    identifier_types: frozenset[str] = frozenset({"identifier"})
    error_type = ERROR_TYPE
    # What may stand around an expression without changing it.
    wrapping_types: frozenset[str] = frozenset({"parenthesized_expression"})

    # How the name of a translated text looks where a call is given one.
    text_name = TEXT_NAME

    def unwrap(self, node: Node) -> Node:
        """What stands inside parentheses, or before `as Type`."""
        return next((c for c in node.named_children if c.type not in self.comment_types), node.named_children[0])

    def split(self, node: Node) -> tuple[str, str]:
        """The text before a call's name, and the name."""
        raise NotImplementedError

    def split_here(self, node: Node, state: State) -> tuple[str, str]:
        """The same where what is around the call tells more."""
        return self.split(node)

    def created_type_of(self, node: Node) -> str:
        """The class that `new` makes one of, with what stands before it."""
        raise NotImplementedError

    def is_created(self, node: Node) -> bool:
        return node.type == self.created_type

    def given(self, node: Node) -> Arguments:
        """What a call is given."""
        return self.arguments(node.child_by_field_name("arguments"))

    def source_of(self, node: Node) -> str:
        """The code in which the name of an error is looked for."""
        return text_of(node)

    def created_name(self, node: Node) -> str:
        return self.created_type_of(node).rsplit(".", 1)[-1]

    def add_string(self, node: Node, message: Message) -> None:
        raise NotImplementedError

    def visit(self, node: Node, state: State) -> None:
        if node.type == self.call_type:
            self.visit_call(node, state)
        elif node.type == "throw_statement":
            self.visit_throw(node, state)
        elif self.is_created(node):
            self._visit_created(node, state)
        elif node.type in ("variable_declarator", "assignment_expression", "augmented_assignment_expression"):
            left = node.child_by_field_name("name") or node.child_by_field_name("left")
            right = node.child_by_field_name("value") or node.child_by_field_name("right")
            if left is not None and right is not None:
                self.visit_assignment(node, left, right, state)
        elif state.handler is not None and node.start_byte >= state.handler.body_start:
            if node.type in self.identifier_types:
                if text_of(node) in state.error_names():
                    state.note_error_use(text_of(node))
            elif node.type in self.string_types and SENTENCE.match(text_of(node)[:200]):
                state.note_error_use()

    @staticmethod
    def _note_local(name: str, node: Node, value: Node | None, home: Node, state: State) -> None:
        """A name declared in a block. One declared without a value holds nothing yet."""
        state.facts.names.declare(home, name)
        if value is not None:
            state.name_set(name, node, value, home=home)

    def note_changed(self, node: Node, left: Node | None, value: Node | None, state: State) -> None:
        """A name or a property that is given another value after it was declared."""
        if left is None:
            return
        if left.type == "identifier":
            # Which one it is depends on where it was declared, which may be further down.
            state.facts.names.put(text_of(left), node, value, state.above)
        elif text_of(left.child_by_field_name("object")) == "this":
            name = left.child_by_field_name("property") or left.child_by_field_name("field")
            state.member_set(text_of(name), node, value)
        elif (owner := left.child_by_field_name("object")) is not None and owner.type == "identifier":
            name = left.child_by_field_name("property") or left.child_by_field_name("field")
            state.facts.names.put_part(text_of(owner), text_of(name), node, value, state.above)

    def visit_assignment(self, node: Node, left: Node, right: Node, state: State) -> None:
        if left.type == "identifier":
            state.note_assignment(text_of(left), text_of(right))

    def visit_call(self, node: Node, state: State) -> None:
        receiver, name = self.split_here(node, state)
        state.note_call(node, name)
        arguments = self.given(node)
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is not None:
            self.note_told(arguments, rule, state)
            state.report(node, f"{receiver}.{name}" if receiver else name, rule, arguments, False)
        else:
            state.follow_call(node, receiver, name, arguments)

    def note_told(self, arguments: Arguments, rule: CallRule, state: State) -> None:
        """A catch that shows a text kept elsewhere, such as `alert(messages.failed)`, is not silent."""
        if state.handler is None or not rule.text_only or rule.goes_to == CALLER:
            return
        picked = self.pick(arguments, rule, state.rules)
        if picked is None:
            told = bool(arguments.positional) or (rule.goes_to == SCREEN and rule.receiver is not None)
        else:
            told = not NOTHING.fullmatch(text_of(picked))
        if told:
            state.note_error_use()

    def visit_throw(self, node: Node, state: State) -> None:
        state.note_raise()
        thrown = next((c for c in node.named_children if c.type not in self.comment_types), None)
        while thrown is not None and thrown.type in self.wrapping_types and thrown.named_children:
            thrown = self.unwrap(thrown)
        if thrown is None:
            return
        told = thrown.type in self.string_types or thrown.type == "binary_expression"
        if not told and thrown.type not in (self.created_type, self.call_type, "ternary_expression"):
            return
        if not mentions(self.source_of(thrown), state.error_names()):
            state.note_unchained(node)
        if told:
            state.report(node, "throw", RAISED, Arguments([thrown], {}, text_of(thrown)), False)
        elif self.is_created(thrown):
            self._report_created(node, thrown, "throw", state)
        else:
            state.report(node, "throw", RAISED_UNREAD, Arguments([], {}, text_of(thrown)), False)

    def _visit_created(self, node: Node, state: State) -> None:
        """An error made here and thrown or handed on later."""
        parent = next((n for n in state.around() if n.type not in self.wrapping_types), None)
        if parent is None or parent.type in THROWS or not self.error_type.search(self.created_name(node)):
            return
        state.note_raise()
        # One kept in a variable may be given its cause on a later line.
        handed_on = parent.type in ("arguments", "argument_list", "argument", "value_argument")
        if handed_on and not mentions(self.source_of(node), state.error_names()):
            state.note_unchained(node)
        self._report_created(node, node, "new", state)

    def _report_created(self, node: Node, created: Node, verb: str, state: State) -> None:
        name = self.created_name(created)
        arguments = self.given(created)
        state.report(
            node, f"{verb} {name}", state.rules.find_exception(name) or RAISED, arguments, False,
            made_by=self.created_type_of(created),
        )

    def report_parent_message(self, node: Node, state: State) -> None:
        """An error class hands its text to the class it extends."""
        arguments = self.given(node)
        if any(self.holds_text(a, state.rules) for a in arguments.positional):
            state.writes_error(node)
            state.report(node, "super", PARENT_MESSAGE, arguments, False)

    def arguments(self, listed: Node | None) -> Arguments:
        children = listed.named_children if listed is not None else ()
        return Arguments([c for c in children if c.type not in self.comment_types], {}, text_of(listed))

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        if depth > MAX_DEPTH:
            return False
        if node.type in self.string_types:
            return True
        if node.type in self.wrapping_types and node.named_children:
            return self.holds_text(self.unwrap(node), rules, depth + 1)
        if node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == "+":
            sides = (node.child_by_field_name("right"), node.child_by_field_name("left"))
            return any(side is not None and self.holds_text(side, rules, depth + 1) for side in sides)
        return node.type == self.call_type and self.split(node)[1] in rules.wrappers

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        """The first argument from the rule's position on that holds text: a code or an error may stand first."""
        if rule.message is None or rule.exact:
            return arguments.pick(rule)
        offered = arguments.positional[rule.message :]
        return next((a for a in offered if self.holds_text(a, rules)), offered[0] if offered else None)

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type != self.call_type:
            return None
        given = self.given(node)
        return *self.split(node), len(given.positional) + len(given.named)

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type in self.wrapping_types and node.named_children:
            return [self.unwrap(node)], []
        if node.type == "ternary_expression":
            return [node.child_by_field_name("consequence"), node.child_by_field_name("alternative")], []
        if node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) in ("||", "??"):
            return [node.child_by_field_name("left"), node.child_by_field_name("right")], []
        at = rules.wrappers.get(self.split(node)[1]) if node.type == self.call_type else None
        given = self.given(node).positional if at is not None else []
        # One that holds text and was not read is the name of a translated text.
        if at is None or len(given) <= at or any(self.holds_text(a, rules) for a in given):
            return None
        return [given[at]], self.telling_values(given[at + 1 :])

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        def go(child: Node | None) -> None:
            if child is not None:
                self.fill_message(child, message, rules, depth + 1)

        if depth > MAX_DEPTH:
            message.add_value(text_of(node))
        elif node.type in self.string_types:
            self.add_string(node, message)
        elif node.type in self.wrapping_types and node.named_children:
            go(self.unwrap(node))
        elif node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == "+":
            go(node.child_by_field_name("left"))
            go(node.child_by_field_name("right"))
        elif node.type == self.call_type and self.split(node)[1] in rules.wrappers:
            self._add_wrapped(node, message, rules, depth)
        else:
            message.add_value(text_of(node))

    def _add_wrapped(self, node: Node, message: Message, rules: Rules, depth: int) -> None:
        given = self.given(node).positional
        at = rules.wrappers[self.split(node)[1]]
        at = next((i for i in range(at, len(given)) if self.holds_text(given[i], rules, depth + 1)), None)
        if at is None:
            message.add_value(text_of(node))
            return
        inner = Message()
        self.fill_message(given[at], inner, rules, depth + 1)
        if self.text_name.fullmatch(inner.literal.strip()):
            message.add_value(text_of(node))
            return
        message.text += inner.text
        message.literal += inner.literal
        message.values += inner.values + self.telling_values(given[at + 1 :])

    def first_line(self, statements: list[Node]) -> int:
        return line_of(statements[0]) if statements else 0
