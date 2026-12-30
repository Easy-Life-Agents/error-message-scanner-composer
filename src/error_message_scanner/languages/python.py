from __future__ import annotations

import builtins
import re

import tree_sitter_python
from tree_sitter import Node

from ..model import Function, Handler, Message
from ..rules import Rules
from .base import MAX_DEPTH, RAISED, Above, Arguments, LanguagePack, State, line_of, mentions, receiver_of, text_of

BROAD = {"Exception", "BaseException"}
# ValueError is left out: programs raise it with a message of their own.
TECHNICAL = {n for n, v in vars(builtins).items() if isinstance(v, type) and issubclass(v, BaseException)} - {
    "ValueError"
}
IDLE = {"pass_statement", "continue_statement", "comment"}


class PythonPack(LanguagePack):
    name = "Python"
    extensions = (".py", ".pyw", ".pyi")
    rule_pack = "python"
    function_types = frozenset({"function_definition"})
    handler_type = "except_clause"

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_python.language()

    def read_function(self, node: Node, above: Above | None) -> Function:
        parameters = []
        listed = node.child_by_field_name("parameters")
        for child in listed.named_children if listed else ():
            found = re.match(r"\w+", text_of(child))
            if found and child.type != "comment":
                parameters.append(found.group())
        return Function(text_of(node.child_by_field_name("name")), parameters)

    def read_handler(self, node: Node) -> Handler:
        body = next((c for c in node.children if c.type == "block"), None)
        caught = [c for c in node.named_children if c.type not in ("block", "comment")]
        names: set[str] = set()
        types = ""
        if caught:
            # `except A, B:` lists its types without parentheses from Python 3.14 on.
            types = " ".join(text_of(c) for c in caught)
            if caught[0].type == "as_pattern":
                types = text_of(caught[0].named_children[0])
                names = {text_of(c) for c in caught[0].children if c.type == "as_pattern_target"}
        short = {t.rsplit(".", 1)[-1] for t in re.findall(r"[\w.]+", types)}
        statements = [c for c in body.named_children if c.type != "comment"] if body else []
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            broad=not caught or bool(BROAD & short),
            technical=not caught or bool(TECHNICAL & short),
            empty=body is None or all(self._idle(c) for c in body.named_children),
            error_names=names,
            first_statement=line_of(statements[0]) if statements else 0,
        )

    @staticmethod
    def _idle(node: Node) -> bool:
        return node.type in IDLE or text_of(node) == "..."

    def visit(self, node: Node, state: State) -> None:
        if node.type == "call":
            self._visit_call(node, state)
        elif node.type == "raise_statement":
            self._visit_raise(node, state)
        elif node.type == "assignment":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                state.note_assignment(text_of(left), text_of(right))
        elif node.type == "identifier" and state.handler is not None:
            in_target = state.above is not None and state.above.node.type == "as_pattern_target"
            if not in_target and text_of(node) in state.error_names():
                state.note_error_use(text_of(node))

    def _visit_call(self, node: Node, state: State) -> None:
        receiver, name = self._split(node.child_by_field_name("function"))
        arguments = self._arguments(node)
        if name == "exc_info" or (name == "format_exc" and receiver == "traceback"):
            state.note_error_use()
        if name == "suppress" and receiver in ("", "contextlib"):
            caught = {text_of(a).rsplit(".", 1)[-1] for a in arguments.positional}
            if BROAD & caught:
                state.suppress(node)
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is None:
            return
        exc_info = arguments.named.get("exc_info")
        has_cause = exc_info is not None and text_of(exc_info) not in ("False", "None")
        state.report(node, f"{receiver}.{name}" if receiver else name, rule, arguments, has_cause)

    def _visit_raise(self, node: Node, state: State) -> None:
        state.note_raise()
        cause = node.child_by_field_name("cause")
        raised = next((c for c in node.named_children if c != cause and c.type != "comment"), None)
        if raised is None:
            return
        if cause is not None and text_of(cause) == "None" and state.handler is not None:
            if not mentions(text_of(raised), state.error_names()):
                state.note_unchained(node)
        if raised.type == "call":
            name = self._split(raised.child_by_field_name("function"))[1]
            arguments = self._arguments(raised)
        elif raised.type in ("identifier", "attribute") and text_of(raised)[:1].isupper():
            name = text_of(raised).rsplit(".", 1)[-1]
            arguments = Arguments([], {}, "")
        else:
            return
        # Python keeps the caught error on a new one unless told `from None`.
        chained = state.handler is not None and text_of(cause) != "None"
        rule = state.rules.find_exception(name) or RAISED
        state.report(node, f"raise {name}", rule, arguments, chained and rule is RAISED)

    @staticmethod
    def _split(function: Node | None) -> tuple[str, str]:
        if function is not None and function.type == "attribute":
            return receiver_of(function.child_by_field_name("object")), text_of(
                function.child_by_field_name("attribute")
            )
        return "", text_of(function)

    @staticmethod
    def _arguments(node: Node) -> Arguments:
        listed = node.child_by_field_name("arguments")
        positional, named = [], {}
        for child in listed.named_children if listed is not None else ():
            if child.type == "keyword_argument":
                named[text_of(child.child_by_field_name("name"))] = child.child_by_field_name("value")
            elif child.type != "comment":
                positional.append(child)
        return Arguments(positional, named, text_of(listed))

    def values_in(self, node: Node) -> list[str]:
        if node.type in ("tuple", "list"):
            return [text_of(c) for c in node.named_children]
        if node.type == "dictionary":
            return [text_of(c.child_by_field_name("value")) for c in node.named_children if c.type == "pair"]
        return [text_of(node)]

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        def go(child: Node | None) -> None:
            if child is not None:
                self.fill_message(child, message, rules, depth + 1)

        if depth > MAX_DEPTH:
            message.add_value(text_of(node))
        elif node.type == "string":
            for child in node.children:
                if child.type == "string_content":
                    message.add_literal(text_of(child))
                elif child.type == "interpolation":
                    message.add_value(text_of(child.child_by_field_name("expression")))
        elif node.type in ("concatenated_string", "parenthesized_expression"):
            for child in node.named_children:
                if child.type != "comment":
                    go(child)
        elif node.type == "binary_operator":
            operator = text_of(node.child_by_field_name("operator"))
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if operator == "+":
                go(left)
                go(right)
            elif operator == "%" and right is not None:
                go(left)
                message.values += self.telling_values([right])
            else:
                message.add_value(text_of(node))
        elif node.type == "call":
            function = node.child_by_field_name("function")
            receiver, name = self._split(function)
            arguments = self._arguments(node)
            if name == "format" and receiver:
                go(function.child_by_field_name("object"))
                message.values += [text_of(a) for a in arguments.positional]
                message.values += [text_of(a) for a in arguments.named.values()]
            elif len(arguments.positional) > rules.wrappers.get(name, len(arguments.positional)):
                go(arguments.positional[rules.wrappers[name]])
            else:
                message.add_value(text_of(node))
        else:
            message.add_value(text_of(node))
