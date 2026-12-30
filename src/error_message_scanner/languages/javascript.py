from __future__ import annotations

import re

import tree_sitter_javascript
from tree_sitter import Node

from ..model import SCREEN, Function, Handler, Message
from ..rules import CallRule, Rules
from .base import Above, Arguments, State, line_of, receiver_of, text_of
from .curly import CurlyPack

IDLE = {"continue_statement", "empty_statement"}
FUNCTIONS = {"arrow_function", "function_expression"}
# Page text set while an error is handled is a message to a person.
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True, in_catch=True)
SHOWN_PROPERTIES = {"textContent", "innerText", "innerHTML"}
MAX_ARGUMENTS = 10
HOLDERS = {"variable_declarator", "pair", "assignment_expression", "field_definition", "public_field_definition"}
MESSAGE_KEYS = {"error", "message", "detail", "msg"}


class JavaScriptPack(CurlyPack):
    name = "JavaScript"
    extensions = (".js", ".mjs", ".cjs", ".jsx")
    rule_pack = "javascript"
    class_types = frozenset({"class_declaration", "abstract_class_declaration", "class"})
    function_types = frozenset(
        {"function_declaration", "generator_function_declaration", "method_definition", *FUNCTIONS}
    )
    handler_type = "catch_clause"
    call_type = "call_expression"
    created_type = "new_expression"
    string_types = frozenset({"string", "template_string"})
    identifier_types = frozenset({"identifier", "shorthand_property_identifier"})

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_javascript.language()

    def is_handler(self, node: Node, above: Above | None) -> bool:
        """A `catch` block, or a function handed to `catch`, to `then` as its second one, or to `catchError`."""
        if node.type == self.handler_type:
            return True
        if node.type not in FUNCTIONS or above is None or above.node.type != "arguments" or above.above is None:
            return False
        call = above.above.node
        name = self.split(call)[1] if call.type == self.call_type else ""
        position = {"catch": 0, "catchError": 0, "then": 1}.get(name)
        if position is None:
            return False
        # Only the first few: a call may be given a great many.
        first = [above.node.named_child(i) for i in range(min(above.node.named_child_count, MAX_ARGUMENTS))]
        given = [c for c in first if c is not None and c.type not in self.comment_types]
        return len(given) > position and given[position] == node

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        name = node.child_by_field_name("name")
        if name is None and above is not None:
            holder = above.node
            for field in ("name", "key", "left", "property"):
                if holder.type in HOLDERS:
                    name = name or holder.child_by_field_name(field)
        if name is None:
            return None
        return Function(text_of(name).rsplit(".", 1)[-1], self._names(self._parameters(node)))

    @staticmethod
    def _parameters(node: Node) -> Node | None:
        return node.child_by_field_name("parameters") or node.child_by_field_name("parameter")

    @staticmethod
    def _names(node: Node | None) -> list[str]:
        """The names a parameter or a pattern such as `{message}` brings in."""
        names, waiting = [], [node] if node is not None else []
        while waiting:
            part = waiting.pop()
            if part.type in ("identifier", "shorthand_property_identifier_pattern"):
                names.append(text_of(part))
            elif part.type in ("assignment_pattern", "object_assignment_pattern"):
                waiting.append(part.named_children[0])
            elif part.type in ("required_parameter", "optional_parameter"):
                # Its type names nothing the function can use.
                waiting.append(part.child_by_field_name("pattern") or part.named_children[0])
            elif part.type == "pair_pattern":
                waiting.append(part.named_children[-1])
            else:
                waiting.extend(reversed(part.named_children))
        return names

    def read_handler(self, node: Node) -> Handler:
        body = node.child_by_field_name("body")
        caught = node.child_by_field_name("parameter")
        if caught is None:
            listed = self.arguments(node.child_by_field_name("parameters")).positional
            caught = listed[0] if listed else None
        block = body is not None and body.type == "statement_block"
        inside = body.named_children if block else [body] if body is not None else []
        statements = [c for c in inside if c.type not in self.comment_types]
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            # JavaScript has no catch for one kind of error.
            broad=True,
            empty=block and all(c.type in IDLE for c in statements),
            error_names=set(self._names(caught)),
            first_statement=self.first_line(statements),
            body_start=body.start_byte if body is not None else node.end_byte,
        )

    def visit_call(self, node: Node, state: State) -> None:
        function = node.child_by_field_name("function")
        if function is not None and function.type == "super":
            if self._extends_error(state):
                self.report_parent_message(node, state)
            return
        super().visit_call(node, state)

    @staticmethod
    def _extends_error(state: State) -> bool:
        owner = state.above.owner if state.above is not None else None
        heritage = next((c for c in owner.named_children if c.type == "class_heritage"), None) if owner else None
        parent = heritage.named_children[0] if heritage is not None and heritage.named_children else None
        if parent is not None and parent.type == "extends_clause":
            parent = parent.child_by_field_name("value")
        return parent is not None and bool(re.search(r"(Error|Exception)$", text_of(parent)))

    def visit_assignment(self, node: Node, left: Node, right: Node, state: State) -> None:
        super().visit_assignment(node, left, right, state)
        if left.type in ("object_pattern", "array_pattern"):
            for name in self._names(left):
                state.note_assignment(name, text_of(right))
        if left.type == "member_expression":
            name = text_of(left.child_by_field_name("property"))
            if name in SHOWN_PROPERTIES:
                shown = Arguments([right], {}, text_of(right))
                self.note_told(shown, SHOWN, state)
                state.report(node, name, SHOWN, shown, False)

    def split(self, node: Node) -> tuple[str, str]:
        function = node.child_by_field_name("function")
        if function is not None and function.type == "member_expression":
            name = text_of(function.child_by_field_name("property"))
            return receiver_of(function.child_by_field_name("object")), name
        return "", text_of(function) if function is not None and function.type == "identifier" else ""

    def created_name(self, node: Node) -> str:
        return text_of(node.child_by_field_name("constructor")).rsplit(".", 1)[-1]

    def add_string(self, node: Node, message: Message) -> None:
        for child in node.named_children:
            if child.type == "string_fragment":
                message.add_literal(text_of(child))
            elif child.type == "escape_sequence":
                message.add_literal(" ")
            elif child.type == "template_substitution":
                message.add_value(text_of(child)[2:-1].strip())

    def values_in(self, node: Node) -> list[str]:
        if node.type == "object":
            values = []
            for child in node.named_children:
                value = child.child_by_field_name("value") if child.type == "pair" else child
                values.append(text_of(value))
            return values
        if node.type == "array":
            return [text_of(c) for c in node.named_children]
        return [text_of(node)]

    @staticmethod
    def _message_in(node: Node) -> Node | None:
        """The text in an answer such as `{error: 'No such page'}`."""
        for child in node.named_children if node.type == "object" else ():
            if child.type == "pair" and text_of(child.child_by_field_name("key")).strip("'\"") in MESSAGE_KEYS:
                return child.child_by_field_name("value")
        return None

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        inner = self._message_in(node)
        return super().holds_text(inner if inner is not None else node, rules, depth)

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        inner = self._message_in(node)
        super().fill_message(inner if inner is not None else node, message, rules, depth)
