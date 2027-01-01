from __future__ import annotations

import html
import re
from collections.abc import Iterator
from itertools import islice

import tree_sitter_javascript
from tree_sitter import Node, Parser, Tree

from ..model import SCREEN, Function, Handler, Message
from ..rules import CallRule, Rules
from .base import Above, Arguments, State, line_of, parse_without, receiver_of, text_of
from .curly import CurlyPack

IDLE = {"continue_statement", "empty_statement"}
FUNCTIONS = {"arrow_function", "function_expression"}
# Page text set while an error is handled is a message to a person.
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True, in_catch=True)
SHOWN_PROPERTIES = {"textContent", "innerText", "innerHTML"}
MAX_ARGUMENTS = 10
MAX_CUTS = 5_000
EXPORTS = {"exports", "module.exports"}
HOLDERS = {"variable_declarator", "pair", "assignment_expression", "field_definition", "public_field_definition"}
# A variable called `using`, which the parser takes for the new word of that name. It reads `ug`.
CALLED_USING = re.compile(rb"(?<![\w$.])u(sin)g(?=\s*=(?![=>]))")
MESSAGE_KEYS = {"error", "message", "detail", "msg"}


class JavaScriptPack(CurlyPack):
    name = "JavaScript"
    extensions = (".js", ".mjs", ".cjs", ".jsx")
    rule_pack = "javascript"
    class_types = frozenset({"class_declaration", "abstract_class_declaration", "class"})
    function_types = frozenset(
        {"function_declaration", "generator_function_declaration", "method_definition", *FUNCTIONS}
    )
    scope_types = function_types
    noted_types = class_types | {
        "variable_declarator", "assignment_expression", "augmented_assignment_expression", "for_in_statement",
        "catch_clause", "update_expression", "import_statement", "enum_declaration", "public_field_definition",
        "field_definition", "export_statement",
    }
    finds_by = "module"
    spread_types = frozenset({"spread_element"})
    handler_type = "catch_clause"
    call_type = "call_expression"
    created_type = "new_expression"
    string_types = frozenset({"string", "template_string"})
    markup_types = frozenset({"jsx_element", "jsx_fragment"})
    identifier_types = frozenset({"identifier", "shorthand_property_identifier"})

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_javascript.language()

    def parse(self, parser: Parser, source: bytes) -> Tree:
        return parse_without(parser, source, [one.span(1) for one in islice(CALLED_USING.finditer(source), MAX_CUTS)])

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

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = self._parameters(node)
        single = listed is not None and listed.type == "identifier"
        given = [listed] if single else listed.named_children if listed is not None else []
        positions: dict[str, int | None] = {}
        for place, child in enumerate(c for c in given if c.type not in self.comment_types):
            named = child.child_by_field_name("pattern") or child.child_by_field_name("left") or child
            if named.type == "identifier":
                positions[text_of(named)] = place
        return self._names(listed), positions, None

    def function_owner(self, node: Node, above: Above | None) -> str | None:
        around = above.node.type if above is not None else ""
        if around == "assignment_expression":
            left = above.node.child_by_field_name("left")
            if text_of(left.child_by_field_name("object")) in EXPORTS:
                return ""
            if left.type != "identifier":
                return None
        # A method of an object is called through a name that this program does not follow.
        return None if around in ("object", "pair") else super().function_owner(node, above)

    def inner_functions(self, node: Node) -> Iterator[str]:
        body = node.child_by_field_name("body")
        for child in body.named_children if body is not None and body.type == "statement_block" else ():
            if child.type in ("function_declaration", "generator_function_declaration"):
                yield text_of(child.child_by_field_name("name"))

    def note(self, node: Node, state: State) -> None:
        kind, above = node.type, state.above
        if kind in self.class_types:
            heritage = next((c for c in node.named_children if c.type == "class_heritage"), None)
            parent = heritage.named_children[0] if heritage is not None and heritage.named_children else None
            if parent is not None and parent.type == "extends_clause":
                parent = parent.child_by_field_name("value")
            if node.child_by_field_name("name") is not None:
                state.class_found(
                    text_of(node.child_by_field_name("name")), [text_of(parent)] if parent is not None else []
                )
        elif kind == "import_statement":
            self._note_import(node, state)
        elif kind == "export_statement":
            self._note_export(node, state)
        elif kind == "enum_declaration":
            self._note_object(node, node.child_by_field_name("body"), state)
        elif kind == "variable_declarator":
            self._note_declared(node, state)
        elif kind in ("public_field_definition", "field_definition"):
            name = node.child_by_field_name("name") or node.child_by_field_name("property")
            value = node.child_by_field_name("value")
            state.member_set(text_of(name), node, value if value is not None else name)
        elif kind == "for_in_statement":
            for name in self._names(node.child_by_field_name("left")):
                state.name_set(name, node, None, home=node)
        elif kind == "catch_clause":
            for name in self._names(node.child_by_field_name("parameter")):
                state.name_set(name, node, None, home=node)
        else:
            left = node.child_by_field_name("left") or node.child_by_field_name("argument")
            value = node.child_by_field_name("right") if kind == "assignment_expression" else None
            if left is not None and left.type in ("object_pattern", "array_pattern"):
                for name in self._names(left):
                    state.facts.names.put(name, node, None, above)
            elif left is not None and text_of(left.child_by_field_name("object")) in EXPORTS:
                state.facts.names.put_member("", text_of(left.child_by_field_name("property")), node, value, above)
            else:
                self.note_changed(node, left, value, state)

    def _note_declared(self, node: Node, state: State) -> None:
        above, left = state.above, node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        around = above.above if above is not None else None
        while around is not None and around.node.type == "export_statement":
            around = around.above
        inside = above.scope if above is not None else None
        home = around.node if above.node.type == "lexical_declaration" and around is not None else inside
        home = home or state.facts.root
        module = self._required(value)
        if left.type != "identifier":
            for name in self._names(left):
                if module:
                    state.imported(name, module, name)
                else:
                    state.name_set(name, node, None, home=home)
            return
        name = text_of(left)
        if module:
            state.imported(name, module, "*")
            return
        self._note_local(name, node, value, home, state)
        if value is not None and inside is None:
            inner = value
            while inner.type in self.wrapping_types and inner.named_children:
                inner = self.unwrap(inner)
            if inner.type == self.call_type and text_of(inner.child_by_field_name("function")) == "Object.freeze":
                given = self.arguments(inner.child_by_field_name("arguments")).positional
                inner = given[0] if given else inner
            if inner.type == "object":
                self._note_object(node, inner, state)

    def _required(self, value: Node | None) -> str:
        """The module in `require('./errors')`."""
        if value is None or value.type != self.call_type or self.split(value) != ("", "require"):
            return ""
        given = self.arguments(value.child_by_field_name("arguments")).positional
        return text_of(given[0]).strip("'\"`") if len(given) == 1 and given[0].type in self.string_types else ""

    @staticmethod
    def _note_object(node: Node, body: Node | None, state: State) -> None:
        """The texts of a constant such as `const MESSAGES = {failed: '...'}` or of an `enum`."""
        name = text_of(node.child_by_field_name("name"))
        state.class_found(name, [])
        for child in body.named_children if body is not None else ():
            if child.type in ("pair", "enum_assignment"):
                key = child.child_by_field_name("key") or child.child_by_field_name("name")
                value = child.child_by_field_name("value")
                state.facts.names.put_member(name, text_of(key).strip("'\""), child, value, state.above)

    @staticmethod
    def _note_export(node: Node, state: State) -> None:
        """What a file hands on from another one: `export {fail} from './errors'`."""
        module = text_of(node.child_by_field_name("source")).strip("'\"")
        if not module:
            return
        clause = next((c for c in node.named_children if c.type in ("export_clause", "namespace_export")), None)
        if clause is None:
            state.hands_on_all(module)
        elif clause.type == "namespace_export":
            state.imported(text_of(clause.named_children[0]), module, "*")
        else:
            for one in clause.named_children:
                if one.type == "export_specifier":
                    name = text_of(one.child_by_field_name("name"))
                    alias = one.child_by_field_name("alias")
                    state.imported(text_of(alias) if alias is not None else name, module, name)

    @staticmethod
    def _note_import(node: Node, state: State) -> None:
        module = text_of(node.child_by_field_name("source")).strip("'\"")
        clause = next((c for c in node.named_children if c.type == "import_clause"), None)
        for given in clause.named_children if clause is not None else ():
            if given.type == "identifier":
                state.imported(text_of(given), module, "default")
            elif given.type == "namespace_import":
                state.imported(text_of(given.named_children[0]), module, "*")
            for one in given.named_children if given.type == "named_imports" else ():
                if one.type == "import_specifier":
                    name = text_of(one.child_by_field_name("name"))
                    alias = one.child_by_field_name("alias")
                    state.imported(text_of(alias) if alias is not None else name, module, name)

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        inner = self._message_in(node)
        return ([inner], []) if inner is not None else super().choices(node, rules)

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        owner = node.child_by_field_name("object") if node.type == "member_expression" else None
        if owner is None or owner.type not in ("identifier", "this"):
            return None
        return text_of(owner), text_of(node.child_by_field_name("property"))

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
            # `catch ({ code })` takes the error apart and has no name for it.
            caught="" if text_of(caught).startswith(("{", "[")) else None,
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

    def created_type_of(self, node: Node) -> str:
        return text_of(node.child_by_field_name("constructor"))

    def add_string(self, node: Node, message: Message) -> None:
        for child in node.named_children:
            if child.type == "string_fragment":
                message.add_literal(text_of(child))
            elif child.type == "escape_sequence":
                message.add_literal(" ")
            elif child.type == "template_substitution":
                message.add_value(text_of(child)[2:-1].strip())

    def fill_searched(self, node: Node, message: Message, rules: Rules) -> None:
        if node.type not in self.markup_types:
            super().fill_searched(node, message, rules)
            return
        for child in node.named_children:
            if child.type in ("jsx_text", "html_character_reference"):
                message.add_literal(html.unescape(text_of(child)))
            elif child.type not in ("jsx_opening_element", "jsx_closing_element"):
                # The tags inside it are read on their own.
                message.add_value("")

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
