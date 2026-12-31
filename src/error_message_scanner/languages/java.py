from __future__ import annotations

import re

import tree_sitter_java
from tree_sitter import Node

from ..model import MAX_NAME, Function, Handler, Message
from ..rules import Rules
from .base import CONSTRAINT, Above, Arguments, State, class_name, line_of, receiver_of, text_of
from .curly import TEXT_NAME, CurlyPack

BROAD = {"Exception", "Throwable"}
TECHNICAL = BROAD | {
    "Error", "RuntimeException", "NullPointerException", "ClassCastException", "IndexOutOfBoundsException",
    "NumberFormatException", "IOException", "FileNotFoundException", "UncheckedIOException", "SQLException",
    "DataAccessException", "PersistenceException", "JsonProcessingException", "ClassNotFoundException",
    "InterruptedException", "ExecutionException", "TimeoutException",
}
IDLE = {"continue_statement", ";"}
# Annotations keep the text shown when a value is refused.
ANNOTATION_KEYS = {"message", "reason"}


class JavaPack(CurlyPack):
    name = "Java"
    extensions = (".java",)
    rule_pack = "java"
    class_types = frozenset({"class_declaration", "enum_declaration", "interface_declaration", "record_declaration"})
    function_types = frozenset({"method_declaration", "constructor_declaration"})
    scope_types = function_types | {"lambda_expression"}
    noted_types = class_types | {
        "variable_declarator", "assignment_expression", "enhanced_for_statement", "catch_formal_parameter",
        "resource", "update_expression", "import_declaration", "package_declaration",
        "instanceof_expression", "type_pattern", "record_pattern_component",
    }
    nameless_types = frozenset({"class_body"})
    finds_by = "package"
    bare_is_member = True
    handler_type = "catch_clause"
    comment_types = frozenset({"line_comment", "block_comment"})
    call_type = "method_invocation"
    created_type = "object_creation_expression"
    string_types = frozenset({"string_literal"})

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_java.language()

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        listed = node.child_by_field_name("parameters")
        names = [c.child_by_field_name("name") for c in (listed.named_children if listed else ())]
        name = "" if node.type == "constructor_declaration" else text_of(node.child_by_field_name("name"))
        return Function(name, [text_of(n) for n in names if n is not None])

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        given = [c for c in (listed.named_children if listed else ()) if c.type not in self.comment_types]
        if listed is not None and listed.type == "identifier":
            given = [listed]
        names, positions = [], {}
        for place, child in enumerate(given):
            name = text_of(child.child_by_field_name("name") if child.type == "formal_parameter" else child)
            if child.type == "spread_parameter":
                name = text_of(child.named_children[-1].child_by_field_name("name"))
            else:
                positions[name] = place
            names.append(name)
        return names, positions, len(given)

    def class_around(self, above: Above | None) -> str:
        """The nearest class with a name: one made on the spot can use what is in it."""
        for node in above.nodes() if above is not None and not class_name(above) else ():
            if node.type in self.class_types:
                return text_of(node.child_by_field_name("name"))
        return class_name(above)

    def note(self, node: Node, state: State) -> None:
        kind, above = node.type, state.above
        name = text_of(node.child_by_field_name("name"))
        if kind in self.class_types:
            parent = node.child_by_field_name("superclass")
            parents = [text_of(parent.named_children[0]).split("<", 1)[0]] if parent is not None else []
            state.class_found(name, parents)
        elif kind == "package_declaration":
            state.facts.links.module = text_of(node.named_children[-1])[:MAX_NAME]
        elif kind == "import_declaration":
            module, _, last = text_of(node.named_children[0]).rpartition(".")
            state.imported(last, module, last)
        elif kind == "variable_declarator":
            value = node.child_by_field_name("value")
            field = above.node.type in ("field_declaration", "constant_declaration")
            if field and above.owner is not None and above.owner.type in self.nameless_types:
                self._note_local(name, node, value, above.owner, state)
            elif field:
                state.member_set(name, node, value if value is not None else node.child_by_field_name("name"))
            elif above.above is not None:
                self._note_local(name, node, value, above.above.node, state)
        elif kind in ("instanceof_expression", "type_pattern", "record_pattern_component"):
            named = node.child_by_field_name("name") if kind == "instanceof_expression" else node.named_children[-1]
            if named is not None and named.type == "identifier":
                state.name_set(text_of(named), node, None, home=above.scope or above.node)
        elif kind == "enhanced_for_statement":
            state.name_set(name, node, None, home=node)
        elif kind == "catch_formal_parameter":
            state.name_set(name, node, None, home=above.node)
        elif kind == "resource":
            state.name_set(name, node, None, home=above.above.node if above.above is not None else above.node)
        elif kind == "assignment_expression":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            replaced = text_of(node.child_by_field_name("operator")) == "="
            self.note_changed(node, left, right if replaced else None, state)

    def is_nothing(self, node: Node) -> bool:
        # The name of a field stands for a value it does not have yet.
        return super().is_nothing(node) or (
            node.type == "identifier" and node.parent is not None and node.parent.type == "variable_declarator"
            and node.parent.child_by_field_name("name") == node
        )

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type == "cast_expression":
            return [node.child_by_field_name("value")], []
        if self._is_formatted(node) and node.child_by_field_name("object") is not None:
            given = self.arguments(node.child_by_field_name("arguments"))
            return [node.child_by_field_name("object")], self.telling_values(given.positional)
        return super().choices(node, rules)

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        owner = node.child_by_field_name("object") if node.type == "field_access" else None
        if owner is None or owner.type not in ("identifier", "this"):
            return None
        return text_of(owner), text_of(node.child_by_field_name("field"))

    def read_handler(self, node: Node) -> Handler:
        body = node.child_by_field_name("body")
        caught = next((c for c in node.named_children if c.type == "catch_formal_parameter"), None)
        types = next((c for c in caught.named_children if c.type == "catch_type"), None) if caught else None
        short = {t.strip().rsplit(".", 1)[-1] for t in text_of(types).split("|")}
        name = caught.child_by_field_name("name") if caught else None
        statements = [c for c in body.named_children if c.type not in self.comment_types] if body else []
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            broad=bool(BROAD & short),
            technical=bool(TECHNICAL & short),
            empty=all(c.type in IDLE for c in statements),
            error_names={text_of(name)} if name is not None else set(),
            first_statement=self.first_line(statements),
            body_start=body.start_byte if body is not None else node.end_byte,
        )

    def visit(self, node: Node, state: State) -> None:
        if node.type == "explicit_constructor_invocation":
            if text_of(node.child_by_field_name("constructor")) == "super" and self._extends_error(state):
                self.report_parent_message(node, state)
        elif node.type == "annotation":
            self._visit_annotation(node, state)
        else:
            super().visit(node, state)

    @staticmethod
    def _extends_error(state: State) -> bool:
        owner = state.above.owner if state.above is not None else None
        parent = owner.child_by_field_name("superclass") if owner else None
        return parent is not None and bool(re.search(r"(Error|Exception)$", text_of(parent)))

    def _visit_annotation(self, node: Node, state: State) -> None:
        listed = node.child_by_field_name("arguments")
        for pair in listed.named_children if listed is not None else ():
            key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
            if text_of(key) not in ANNOTATION_KEYS or value is None or not self.holds_text(value, state.rules):
                continue
            message = Message()
            self.fill_message(value, message, state.rules)
            if not TEXT_NAME.fullmatch(message.literal.strip()):
                call = f"@{text_of(node.child_by_field_name('name'))} {text_of(key)}"
                state.report(pair, call, CONSTRAINT, Arguments([value], {}, text_of(value)), False)

    def visit_call(self, node: Node, state: State) -> None:
        shown = node.child_by_field_name("object")
        if text_of(node.child_by_field_name("name")) == "printStackTrace" and shown is not None:
            given = self.arguments(node.child_by_field_name("arguments")).positional
            if given and text_of(given[0]) not in ("System.err", "System.out"):
                # Written into a text that the code goes on to use.
                state.note_error_use()
                return
            # It prints the error and nothing about what the program was doing.
            rule = state.rules.find_call("", "printStackTrace", Arguments([], {}, ""))
            if rule is not None:
                state.report(node, "printStackTrace", rule, Arguments([shown], {}, text_of(shown)), False)
            return
        super().visit_call(node, state)

    def split(self, node: Node) -> tuple[str, str]:
        return receiver_of(node.child_by_field_name("object")), text_of(node.child_by_field_name("name"))

    def created_type_of(self, node: Node) -> str:
        return text_of(node.child_by_field_name("type")).split("<", 1)[0]

    def add_string(self, node: Node, message: Message) -> None:
        for child in node.named_children:
            message.add_literal(" " if child.type == "escape_sequence" else text_of(child))

    def values_in(self, node: Node) -> list[str]:
        return [text_of(node)]

    def _is_formatted(self, node: Node) -> bool:
        """`"No port %d".formatted(port)`, where the text stands before the call."""
        return node.type == self.call_type and text_of(node.child_by_field_name("name")) == "formatted"

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        return self._is_formatted(node) or super().holds_text(node, rules, depth)

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        text = node.child_by_field_name("object") if self._is_formatted(node) else None
        if text is None:
            super().fill_message(node, message, rules, depth)
            return
        super().fill_message(text, message, rules, depth + 1)
        given = self.arguments(node.child_by_field_name("arguments"))
        message.values += self.telling_values(given.positional)
