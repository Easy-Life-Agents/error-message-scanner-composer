from __future__ import annotations

import builtins
import re
from collections.abc import Iterator

import tree_sitter_python
from tree_sitter import Node

from ..model import MAX_NAME, Function, Handler, Message
from ..rules import Rules
from .base import (
    MAX_DEPTH,
    PARENT_MESSAGE,
    RAISED,
    Above,
    Arguments,
    LanguagePack,
    State,
    line_of,
    mentions,
    receiver_of,
    text_of,
)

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
    class_types = frozenset({"class_definition"})
    function_types = frozenset({"function_definition"})
    scope_types = frozenset({"function_definition", "lambda"})
    string_types = frozenset({"string", "concatenated_string"})
    noted_types = frozenset(
        {
            "assignment", "augmented_assignment", "for_statement", "for_in_clause", "named_expression",
            "as_pattern_target", "global_statement", "nonlocal_statement", "import_statement",
            "import_from_statement", "class_definition", "case_pattern", "keyword_pattern", "splat_pattern",
        }
    )
    spread_types = frozenset({"list_splat", "dictionary_splat"})
    handler_type = "except_clause"

    def docstring(self, node: Node) -> Node | None:
        body = node.child_by_field_name("body")
        first = next((c for c in body.named_children if c.type != "comment"), None) if body is not None else None
        inside = first.named_children[0] if first is not None and first.type == "expression_statement" else first
        return inside if inside is not None and inside.type == "string" else None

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

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        names, positions, at = [], {}, 0
        for child in listed.named_children if listed is not None else ():
            if child.type in ("comment", "positional_separator"):
                continue
            named = child.child_by_field_name("name") or (child.named_children[0] if child.named_children else child)
            name = text_of(named)
            if child.type in ("keyword_separator", "list_splat_pattern"):
                at = None
            elif child.type != "dictionary_splat_pattern" and named.type == "identifier":
                if not names and name in ("self", "cls"):
                    # The caller does not give this one.
                    at = -1
                positions[name] = at
                at = at + 1 if at is not None else None
            names.append(name)
        return names, positions, None

    def inner_functions(self, node: Node) -> Iterator[str]:
        body = node.child_by_field_name("body")
        for child in body.named_children if body is not None and body.type == "block" else ():
            made = child.child_by_field_name("definition") if child.type == "decorated_definition" else child
            if made is not None and made.type == "function_definition":
                yield text_of(made.child_by_field_name("name"))

    def note(self, node: Node, state: State) -> None:
        if node.type == "class_definition":
            listed = node.child_by_field_name("superclasses")
            given = listed.named_children if listed is not None else ()
            parents = [text_of(c) for c in given if c.type not in ("keyword_argument", "comment")]
            state.class_found(text_of(node.child_by_field_name("name")), parents)
        elif node.type.startswith("import_"):
            self._note_import(node, state)
        elif node.type in ("global_statement", "nonlocal_statement"):
            scope = state.above.scope if state.above is not None else None
            for name in node.named_children if scope is not None else ():
                outside = "global" if node.type == "global_statement" else "outer"
                state.facts.names.outside[scope.id, text_of(name)[:MAX_NAME]] = outside
        elif node.type.endswith("_pattern"):
            self._note_captured(node, state)
        elif node.type == "as_pattern_target":
            self._note_targets(node, node, None, state)
        else:
            left = node.child_by_field_name("left") or node.child_by_field_name("name")
            right = node.child_by_field_name("right") or node.child_by_field_name("value")
            if left is not None and right is not None:
                value = right if node.type in ("assignment", "named_expression") else None
                # A loop gives its name a value before what is in it runs.
                self._note_targets(left if node.type == "for_statement" else node, left, value, state)

    @staticmethod
    def _note_captured(node: Node, state: State) -> None:
        """A name in a `case` is given a part of the value that fits."""
        last = node.named_children[-1] if node.named_children else None
        if last is not None and last.type == "as_pattern":
            last = last.named_children[-1]
        # `mod.NAME` has two parts and is compared with.
        name = text_of(last) if last is not None and last.type in ("identifier", "dotted_name") else ""
        if name.isidentifier() and name != "_":
            state.name_set(name, node, None)

    def _note_targets(self, node: Node, target: Node, value: Node | None, state: State) -> None:
        waiting = [(target, value)]
        while waiting:
            part, value = waiting.pop()
            if part.type == "identifier":
                state.name_set(text_of(part), node, value)
            elif part.type == "attribute":
                if text_of(part.child_by_field_name("object")) in ("self", "cls"):
                    state.member_set(text_of(part.child_by_field_name("attribute")), node, value)
            elif part.type != "subscript":
                waiting += [(child, None) for child in part.named_children]

    @staticmethod
    def _note_import(node: Node, state: State) -> None:
        module = "".join(text_of(node.child_by_field_name("module_name")).split())
        if any(child.type == "wildcard_import" for child in node.named_children):
            state.hands_on_all(module)
        for given in node.children_by_field_name("name"):
            alias = given.child_by_field_name("alias")
            original = text_of(given.child_by_field_name("name") if alias is not None else given)
            if module:
                state.imported(text_of(alias) if alias is not None else original, module, original)
            else:
                state.imported(text_of(alias) if alias is not None else original, original, "*")

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type == "parenthesized_expression":
            return [c for c in node.named_children if c.type != "comment"], []
        if node.type == "conditional_expression":
            given = [c for c in node.named_children if c.type != "comment"]
            return ([given[0], given[2]], []) if len(given) == 3 else None
        if node.type == "boolean_operator" and text_of(node.child_by_field_name("operator")) == "or":
            return [node.child_by_field_name("left"), node.child_by_field_name("right")], []
        if node.type == "binary_operator" and text_of(node.child_by_field_name("operator")) == "%":
            return [node.child_by_field_name("left")], self.telling_values([node.child_by_field_name("right")])
        if node.type != "call":
            return None
        function = node.child_by_field_name("function")
        receiver, name = self._split(function)
        arguments = self._arguments(node)
        if name == "format" and receiver:
            given = [*arguments.positional, *arguments.named.values()]
            return [function.child_by_field_name("object")], [text_of(a) for a in given]
        at = 0 if name == "str" and not receiver else rules.wrappers.get(name)
        return ([arguments.positional[at]], []) if at is not None and len(arguments.positional) > at else None

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type != "call":
            return None
        return *self._split(node.child_by_field_name("function")), len(self._arguments(node).positional)

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        if node.type != "attribute":
            return None
        owner, name = node.child_by_field_name("object"), text_of(node.child_by_field_name("attribute"))
        if name == "value" and owner.type == "attribute":
            # A member of an `Enum`.
            return self.reference(owner)
        return (text_of(owner), name) if owner.type == "identifier" else None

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
        state.note_call(node, name)
        arguments = self._arguments(node)
        if name == "exc_info" or (name == "format_exc" and receiver == "traceback"):
            state.note_error_use()
        if name == "suppress" and receiver in ("", "contextlib"):
            caught = {text_of(a).rsplit(".", 1)[-1] for a in arguments.positional}
            if BROAD & caught:
                state.suppress(node)
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is None:
            if name == "__init__" and receiver == "super()":
                self._visit_parent(node, arguments, state)
            state.follow_call(node, receiver, name, arguments)
            return
        exc_info = arguments.named.get("exc_info")
        has_cause = exc_info is not None and text_of(exc_info) not in ("False", "None")
        state.report(node, f"{receiver}.{name}" if receiver else name, rule, arguments, has_cause)

    def _visit_parent(self, node: Node, arguments: Arguments, state: State) -> None:
        """An error class hands its text to the class it extends."""
        owner = state.above.owner if state.above is not None else None
        parents = text_of(owner.child_by_field_name("superclasses")) if owner is not None else ""
        if not arguments.positional or not re.search(r"(Error|Exception)\b", parents):
            return
        message = Message()
        self.fill_message(arguments.positional[0], message, state.rules)
        if " " in message.literal.strip():
            state.writes_error(node)
            state.report(node, "super", PARENT_MESSAGE, arguments, False, message)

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
            kind = raised.child_by_field_name("function")
            name = self._split(kind)[1]
            arguments = self._arguments(raised)
        elif raised.type in ("identifier", "attribute") and text_of(raised)[:1].isupper():
            kind, name = raised, text_of(raised).rsplit(".", 1)[-1]
            arguments = Arguments([], {}, "")
        else:
            return
        # Python keeps the caught error on a new one unless told `from None`.
        chained = state.handler is not None and text_of(cause) != "None"
        rule = state.rules.find_exception(name) or RAISED
        state.report(node, f"raise {name}", rule, arguments, chained and rule is RAISED, made_by=text_of(kind))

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
