from __future__ import annotations

import re
from itertools import chain, islice

import tree_sitter_php
from tree_sitter import Node, Parser, Tree

from ..model import MAX_NAME, SCREEN, FileFacts, Function, Handler, Message
from ..rules import CallRule, Rules
from .base import (
    CONSTRAINT,
    MAX_DEPTH,
    NOTED,
    PARENT_MESSAGE,
    RAISED,
    RAISED_UNREAD,
    Above,
    Arguments,
    LanguagePack,
    State,
    class_name,
    line_of,
    mentions,
    parse_without,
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

# Good PHP that the parser does not know: a constant named STATIC, and a null character in a text. It reads the code
# without the letters found here, which leaves a name such as `SC`.
MAX_CUTS = 5_000
NOT_KNOWN = re.compile(rb"(?<=const s)tati(?=c\s*=)", re.IGNORECASE)
NULLS = re.compile(rb"\0++")
# What stands between the parts of a page.
CODE = re.compile(r"<\?.*?(?:\?>|\Z)", re.DOTALL)


class PhpPack(LanguagePack):
    name = "PHP"
    extensions = (".php", ".phtml", ".inc", ".module", ".install", ".theme", ".profile", ".engine")
    rule_pack = "php"
    class_types = frozenset(
        {"class_declaration", "trait_declaration", "enum_declaration", "interface_declaration", "anonymous_class"}
    )
    function_types = frozenset({"function_definition", "method_declaration"})
    scope_types = function_types | {"anonymous_function", "arrow_function"}
    string_types = frozenset({"string", "encapsed_string", "heredoc", "nowdoc"})
    noted_types = class_types | function_types | {
        "assignment_expression", "augmented_assignment_expression", "reference_assignment_expression",
        "foreach_statement", "catch_clause", "global_declaration", "static_variable_declaration", "const_element",
        "property_element", "property_promotion_parameter", "enum_case", "namespace_use_declaration",
        "namespace_definition", "anonymous_function_use_clause",
    }
    finds_by = "namespace"
    # A function inside another one is there for all code once that one has run.
    keeps_inside = False
    spread_types = frozenset({"variadic_unpacking"})
    joined_by = "->"
    handler_type = "catch_clause"

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_php.language_php()

    def parse(self, parser: Parser, source: bytes) -> Tree:
        # Each null character left in makes the parser slower than one passed over, so these have no limit.
        found = chain(NULLS.finditer(source), islice(NOT_KNOWN.finditer(source), MAX_CUTS))
        return parse_without(parser, source, sorted(one.span() for one in found))

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        facts = super().read(source, rules, extension)
        if rules.search is not None and (rules.search.texts or rules.search.everything):
            page = CODE.sub(lambda code: "\n" * code[0].count("\n") or "{}", source.decode("utf-8", "replace"))
            facts.note_page(rules.search, page)
        return facts

    def read_function(self, node: Node, above: Above | None) -> Function:
        listed = node.child_by_field_name("parameters")
        parameters = [
            text_of(child.child_by_field_name("name"))
            for child in (listed.named_children if listed else ())
            if child.child_by_field_name("name") is not None
        ]
        return Function(text_of(node.child_by_field_name("name")), parameters)

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        names, positions = [], {}
        for child in listed.named_children if listed is not None else ():
            name = text_of(child.child_by_field_name("name"))
            if name:
                if child.type != "variadic_parameter":
                    positions[name] = len(names)
                names.append(name)
        return names, positions, None

    def hides(self, node: Node, name: str) -> bool:
        return node.type in self.function_types or node.type == "anonymous_function"

    def note(self, node: Node, state: State) -> None:
        kind = node.type
        if kind in self.class_types:
            base = next((c for c in node.named_children if c.type == "base_clause"), None)
            parents = [text_of(c) for c in (base.named_children if base is not None else ())]
            state.class_found(text_of(node.child_by_field_name("name")), parents)
        elif kind in self.function_types:
            listed = node.child_by_field_name("parameters")
            for place, child in enumerate(listed.named_children if listed is not None else ()):
                if child.child_by_field_name("reference_modifier") is not None:
                    name = text_of(node.child_by_field_name("name"))[:MAX_NAME]
                    state.facts.names.changing.add((name, place))
        elif kind == "anonymous_function_use_clause":
            self._note_brought_in(node, state)
        elif kind == "namespace_definition":
            state.facts.links.module = text_of(node.child_by_field_name("name"))[:MAX_NAME]
        elif kind == "namespace_use_declaration":
            self._note_import(node, state)
        elif kind in ("const_element", "enum_case"):
            given = [c for c in node.named_children if c.type != "comment"]
            if len(given) > 1:
                state.name_set(text_of(given[0]), node, given[-1])
        elif kind in ("property_element", "property_promotion_parameter"):
            state.member_set(text_of(node.child_by_field_name("name")).lstrip("$"), node, self._default(node))
        elif kind == "foreach_statement":
            for child in node.named_children[1:]:
                if child != node.child_by_field_name("body"):
                    self._note_targets(child, child, None, state)
        elif kind == "catch_clause":
            name = node.child_by_field_name("name")
            if name is not None:
                state.name_set(text_of(name), name, None)
        elif kind == "global_declaration":
            self._note_targets(node, node, None, state)
        elif kind == "static_variable_declaration":
            state.name_set(text_of(node.child_by_field_name("name")), node, None)
        else:
            left = node.child_by_field_name("left")
            value = node.child_by_field_name("right") if kind == "assignment_expression" else None
            if left is not None:
                self._note_targets(node, left, value, state)

    @staticmethod
    def _note_brought_in(node: Node, state: State) -> None:
        """`use ($copy, &$same)`: the variables from outside that a function without a name can use."""
        scope, names = state.above.node, state.facts.names
        for child in node.named_children:
            if child.type == "variable_name":
                names.put_copy(scope, text_of(child), child, state.above.above)
            elif child.type == "by_ref":
                names.outside[scope.id, text_of(child).lstrip("& ")[:MAX_NAME]] = "outer"

    @staticmethod
    def _default(node: Node) -> Node | None:
        """The value of a property. One declared without one is empty until the code gives it a value."""
        value = node.child_by_field_name("default_value")
        return value if value is not None or node.type != "property_element" else node.child_by_field_name("name")

    def is_nothing(self, node: Node) -> bool:
        # The name of a property stands for a value it does not have yet, see `_default`.
        return super().is_nothing(node) or (
            node.type == "variable_name" and node.parent is not None and node.parent.type == "property_element"
        )

    def _note_targets(self, node: Node, target: Node, value: Node | None, state: State) -> None:
        waiting = [(target, value)]
        while waiting:
            part, value = waiting.pop()
            if part.type == "variable_name":
                state.name_set(text_of(part), node, value)
            elif part.type == "member_access_expression":
                if text_of(part.child_by_field_name("object")) == "$this":
                    state.member_set(text_of(part.child_by_field_name("name")), node, value)
            elif part.type == "scoped_property_access_expression":
                if text_of(part.child_by_field_name("scope")) in ("self", "static"):
                    state.member_set(text_of(part.child_by_field_name("name")).lstrip("$"), node, value)
            elif part.type != "subscript_expression":
                waiting += [(child, None) for child in part.named_children]

    @staticmethod
    def _note_import(node: Node, state: State) -> None:
        prefix = next((text_of(c) for c in node.named_children if c.type == "namespace_name"), "")
        group = next((c for c in node.named_children if c.type == "namespace_use_group"), node)
        for clause in group.named_children:
            if clause.type != "namespace_use_clause":
                continue
            alias = clause.child_by_field_name("alias")
            given = next((c for c in clause.named_children if c != alias), None)
            full = "\\".join(part for part in (prefix, text_of(given)) if part).lstrip("\\")
            module, _, name = full.rpartition("\\")
            state.imported(text_of(alias) if alias is not None else name, module, name)

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type == "parenthesized_expression":
            return [c for c in node.named_children if c.type != "comment"], []
        if node.type == "cast_expression":
            return [node.child_by_field_name("value")], []
        if node.type == "conditional_expression":
            first = node.child_by_field_name("body") or node.child_by_field_name("condition")
            return [first, node.child_by_field_name("alternative")], []
        if node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == "??":
            return [node.child_by_field_name("left"), node.child_by_field_name("right")], []
        if node.type in CALLS:
            name, arguments = self._split(node)[1], self._arguments(node.child_by_field_name("arguments"))
        elif node.type == "object_creation_expression":
            name, arguments = self._created(node)
        else:
            return None
        at = rules.wrappers.get(name)
        if at is None or len(arguments.positional) <= at:
            return None
        return [arguments.positional[at]], self.telling_values(arguments.positional[at + 1 :])

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type not in CALLS:
            return None
        return *self._split(node), len(self._arguments(node.child_by_field_name("arguments")).positional)

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type in ("variable_name", "name", "qualified_name"):
            return "", text_of(node)
        if node.type == "class_constant_access_expression" and len(node.named_children) == 2:
            return text_of(node.named_children[0]), text_of(node.named_children[1])
        if node.type == "scoped_property_access_expression":
            return text_of(node.child_by_field_name("scope")), text_of(node.child_by_field_name("name")).lstrip("$")
        if node.type != "member_access_expression":
            return None
        owner, name = node.child_by_field_name("object"), text_of(node.child_by_field_name("name"))
        if name == "value" and owner.type == "class_constant_access_expression":
            return self.reference(owner)
        return (text_of(owner), name) if owner.type == "variable_name" else None

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        if owner == "$constraint":
            # Drupal and Symfony name the class that checks a constraint after it.
            return class_name(above).removesuffix("Validator") or None
        return super().owner_name(owner if owner != "self" else "$this", above)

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
        state.note_call(node, name)
        arguments = self._arguments(node.child_by_field_name("arguments"))
        for place, given in enumerate(arguments.positional):
            if given.type == "variable_name":
                state.facts.names.given.append((name, place, given, state.above))
        rule = state.rules.find_call(receiver, name, arguments)
        if self._is_notice(node):
            state.report(node, name, NOTED, arguments, False)
            return
        if rule is not None:
            state.report(node, f"{receiver}->{name}" if receiver else name, rule, arguments, False)
            return
        if name == "__construct" and receiver == "parent":
            self._visit_parent(node, arguments, state)
        state.follow_call(node, receiver, name, arguments)

    def _visit_parent(self, node: Node, arguments: Arguments, state: State) -> None:
        """An error class hands its text to the class it extends."""
        if not arguments.positional or not self._extends(state, ("Exception", "Error")):
            return
        message = Message()
        self.fill_message(arguments.positional[0], message, state.rules)
        if " " in message.literal.strip():
            state.writes_error(node)
            state.report(node, "parent::__construct", PARENT_MESSAGE, arguments, False, message)

    @staticmethod
    def _extends(state: State, endings: tuple[str, ...]) -> bool:
        """True when the class around this extends one whose name ends so."""
        owner = state.above.owner if state.above is not None else None
        base = next((c for c in owner.named_children if c.type == "base_clause"), None) if owner else None
        return base is not None and text_of(base).endswith(endings)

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
        if self._extends(state, ("Exception", "Error")) and text_of(name) == "$message":
            state.writes_error(node)
        if self._extends(state, ("Constraint",)):
            owner = class_name(state.above)
            state.facts.judged.add((owner, text_of(name).lstrip("$")))
            call = f"{owner}::{text_of(name)}"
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
        kind = next((text_of(c) for c in thrown.named_children if c.type == "qualified_name"), name)
        state.report(node, f"throw {name}", rule, arguments, False, made_by=kind)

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
            start = end = node.start_byte
            source = node.text if message.with_signs else b""
            for child in node.named_children:
                if b"\n" in source[end - start : child.start_byte - start]:
                    # The parser leaves out where a line ends.
                    message.add_literal("\n")
                end = child.end_byte
                if child.type in ("string_content", "nowdoc_string"):
                    message.add_literal(text_of(child))
                elif child.type in ("heredoc_body", "nowdoc_body"):
                    go(child)
                elif child.type == "escape_sequence":
                    # A quote or a backslash is itself, and any other stands for a space or a code.
                    escaped = text_of(child)
                    message.add_literal(escaped[1] if escaped[1:] in ("'", '"', "\\", "$") else " ")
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
