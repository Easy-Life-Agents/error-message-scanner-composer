from __future__ import annotations

import re

import tree_sitter_php
from tree_sitter import Node

from ..model import SCREEN, Function, Handler, Message
from ..rules import CallRule, Rules
from .base import (
    CONSTRAINT,
    MAX_DEPTH,
    NOTED,
    RAISED,
    RAISED_UNREAD,
    Above,
    Arguments,
    LanguagePack,
    State,
    line_of,
    mentions,
    receiver_of,
    text_of,
)

BROAD = {"Exception", "Throwable"}
TECHNICAL = BROAD | {
    "Error", "ErrorException", "TypeError", "ArgumentCountError", "JsonException", "PDOException",
    "mysqli_sql_exception",
    "DatabaseException", "DatabaseExceptionWrapper", "EntityStorageException", "RequestException", "GuzzleException",
    "ConnectException", "ClientException",
}
PRINTED = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True)
CALLS = {
    "member_call_expression": "object",
    "nullsafe_member_call_expression": "object",
    "scoped_call_expression": "scope",
    "function_call_expression": None,
}


class PhpPack(LanguagePack):
    name = "PHP"
    extensions = (".php", ".phtml", ".inc", ".module", ".install", ".theme", ".profile", ".engine")
    rule_pack = "php"
    class_types = frozenset({"class_declaration"})
    function_types = frozenset({"function_definition", "method_declaration"})
    handler_type = "catch_clause"

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_php.language_php()

    def read_function(self, node: Node, above: Above | None) -> Function:
        listed = node.child_by_field_name("parameters")
        parameters = [
            text_of(child.child_by_field_name("name"))
            for child in (listed.named_children if listed else ())
            if child.child_by_field_name("name") is not None
        ]
        return Function(text_of(node.child_by_field_name("name")), parameters)

    def read_handler(self, node: Node) -> Handler:
        body = node.child_by_field_name("body")
        name = node.child_by_field_name("name")
        types = text_of(node.child_by_field_name("type")).split("|")
        short = {t.strip().rsplit("\\", 1)[-1] for t in types}
        statements = [c for c in body.named_children if c.type != "comment"] if body else []
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            broad=bool(BROAD & short),
            technical=bool(TECHNICAL & short),
            empty=body is None
            or all(c.type in ("comment", "continue_statement", "empty_statement") for c in body.named_children),
            error_names={text_of(name)} if name is not None else set(),
            first_statement=line_of(statements[0]) if statements else 0,
        )

    def visit(self, node: Node, state: State) -> None:
        if node.type in CALLS:
            self._visit_call(node, state)
        elif node.type in ("throw_expression", "throw_statement"):
            self._visit_throw(node, state)
        elif node.type == "exit_statement":
            shown = [c for c in node.named_children if c.type != "comment"]
            arguments = Arguments(shown, {}, text_of(node))
            rule = state.rules.find_call("", "exit", arguments)
            if shown and rule is not None:
                state.report(node, "exit", rule, arguments, False)
        elif node.type in ("echo_statement", "print_intrinsic") and state.handler is not None:
            shown = [c for c in node.named_children if c.type != "comment"]
            message = Message()
            for child in shown:
                self.fill_message(child, message, state.rules)
            state.report(node, "echo", PRINTED, Arguments(shown, {}, text_of(node)), False, message)
        elif node.type == "error_suppression_expression":
            if not self._is_notice(node.named_children[-1]):
                state.suppress(node)
        elif node.type in ("property_element", "property_promotion_parameter"):
            self._visit_constraint(node, state)
        elif node.type == "assignment_expression":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "variable_name":
                state.note_assignment(text_of(left), text_of(right))
        elif node.type == "variable_name" and state.handler is not None:
            in_catch = state.above is not None and state.above.node.type == self.handler_type
            if not in_catch and text_of(node) in state.error_names():
                state.note_error_use(text_of(node))

    def _visit_call(self, node: Node, state: State) -> None:
        receiver, name = self._split(node)
        arguments = self._arguments(node.child_by_field_name("arguments"))
        rule = state.rules.find_call(receiver, name, arguments)
        if self._is_notice(node):
            state.report(node, name, NOTED, arguments, False)
            return
        if rule is not None:
            state.report(node, f"{receiver}->{name}" if receiver else name, rule, arguments, False)

    @staticmethod
    def _is_notice(node: Node) -> bool:
        """True for a notice that code will change, which PHP sends the same way as an error."""
        if node.type != "function_call_expression":
            return False
        if text_of(node.child_by_field_name("function")).lstrip("\\") not in ("trigger_error", "user_error"):
            return False
        given = text_of(node.child_by_field_name("arguments"))
        # `@trigger_error('...')` with no level is the usual way to say something is deprecated.
        hidden = node.parent is not None and node.parent.type == "error_suppression_expression"
        return bool(re.search(r"\bE_USER_(DEPRECATED|NOTICE)\b", given)) or (
            hidden and not re.search(r"\bE_USER_(ERROR|WARNING)\b", given)
        )

    def _visit_constraint(self, node: Node, state: State) -> None:
        """A validation constraint keeps its messages as properties of its class."""
        name, value = node.child_by_field_name("name"), node.child_by_field_name("default_value")
        if value is None or not text_of(name).lower().endswith("message"):
            return
        owner = state.above.owner if state.above is not None else None
        base = next((c for c in owner.named_children if c.type == "base_clause"), None) if owner else None
        if base is not None and text_of(base).endswith("Constraint"):
            call = f"{text_of(owner.child_by_field_name('name'))}::{text_of(name)}"
            state.report(node, call, CONSTRAINT, Arguments([value], {}, text_of(value)), False)

    def _visit_throw(self, node: Node, state: State) -> None:
        state.note_raise()
        thrown = next((c for c in node.named_children if c.type != "comment"), None)
        if thrown is None or thrown.type == "variable_name":
            return
        if state.handler is not None and not mentions(text_of(thrown), state.error_names()):
            state.note_unchained(node)
        if thrown.type != "object_creation_expression":
            # Made by another call, so which argument is the message is not known here.
            state.report(node, "throw", RAISED_UNREAD, Arguments([], {}, text_of(thrown)), False)
            return
        name, arguments = self._created(thrown)
        rule = state.rules.find_exception(name) or RAISED
        state.report(node, f"throw {name}", rule, arguments, False)

    def _created(self, node: Node) -> tuple[str, Arguments]:
        name = next((text_of(c) for c in node.named_children if c.type in ("name", "qualified_name")), "")
        listed = next((c for c in node.named_children if c.type == "arguments"), None)
        return name.rsplit("\\", 1)[-1], self._arguments(listed)

    @staticmethod
    def _split(node: Node) -> tuple[str, str]:
        owner = CALLS[node.type]
        if owner is None:
            return "", text_of(node.child_by_field_name("function")).lstrip("\\")
        return receiver_of(node.child_by_field_name(owner)), text_of(node.child_by_field_name("name"))

    @staticmethod
    def _arguments(listed: Node | None) -> Arguments:
        positional, named = [], {}
        for child in listed.named_children if listed is not None else ():
            if child.type != "argument" or not child.named_children:
                continue
            value = child.named_children[-1]
            name = child.child_by_field_name("name")
            if name is not None:
                named[text_of(name)] = value
            else:
                positional.append(value)
        return Arguments(positional, named, text_of(listed))

    def values_in(self, node: Node) -> list[str]:
        if node.type == "array_creation_expression":
            return [text_of(c.named_children[-1]) for c in node.named_children if c.named_children]
        return [text_of(node)]

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        def go(child: Node | None) -> None:
            if child is not None:
                self.fill_message(child, message, rules, depth + 1)

        if depth > MAX_DEPTH:
            message.add_value(text_of(node))
        elif node.type in ("string", "encapsed_string", "heredoc", "heredoc_body", "nowdoc", "nowdoc_body"):
            for child in node.named_children:
                if child.type in ("string_content", "nowdoc_string"):
                    message.add_literal(text_of(child))
                elif child.type in ("heredoc_body", "nowdoc_body"):
                    go(child)
                elif child.type == "escape_sequence":
                    message.add_literal(" ")
                elif child.type not in ("heredoc_start", "heredoc_end"):
                    message.add_value(text_of(child))
        elif node.type == "parenthesized_expression":
            for child in node.named_children:
                go(child)
        elif node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == ".":
            go(node.child_by_field_name("left"))
            go(node.child_by_field_name("right"))
        elif node.type in CALLS or node.type == "object_creation_expression":
            if node.type in CALLS:
                name = self._split(node)[1]
                arguments = self._arguments(node.child_by_field_name("arguments"))
            else:
                name, arguments = self._created(node)
            at = rules.wrappers.get(name)
            if at is not None and len(arguments.positional) > at:
                go(arguments.positional[at])
                message.values += self.telling_values(arguments.positional[at + 1 :])
            else:
                message.add_value(text_of(node))
        else:
            message.add_value(text_of(node))
