from __future__ import annotations

import re
from collections.abc import Iterator
from itertools import islice

import tree_sitter_c_sharp
from tree_sitter import Node

from ..model import MAX_NAME, FileFacts, Function, Handler, Message
from ..rules import CallRule, Rules
from .base import (
    CONSTRAINT,
    PARENT_MESSAGE,
    PLACEHOLDER,
    RAISED,
    TEXT_KEYWORD,
    Above,
    Arguments,
    State,
    line_of,
    receiver_of,
    text_of,
)
from .curly import TEXT_NAME, CurlyPack

BROAD = {"Exception", "SystemException"}
TECHNICAL = BROAD | {
    "AggregateException", "ApplicationException", "COMException", "CryptographicException", "DbException",
    "DbUpdateException", "DirectoryNotFoundException", "FileNotFoundException", "FormatException",
    "HttpRequestException", "IOException", "IndexOutOfRangeException", "InvalidCastException",
    "InvalidOperationException", "JsonException", "KeyNotFoundException", "NullReferenceException",
    "ObjectDisposedException", "OutOfMemoryException", "SecurityException", "SocketException", "SqlException",
    "TimeoutException", "UnauthorizedAccessException", "WebException", "Win32Exception", "XmlException",
}
# Work that somebody asked to stop has not failed.
CANCELLED = {"OperationCanceledException", "TaskCanceledException"}
IDLE = {"continue_statement", "empty_statement"}
WRITTEN = {"string_literal_content", "string_content", "raw_string_content"}
INTERPOLATED = "interpolated_string_expression"
# What a log puts in itself, as in `"Order {Id} failed"`, and what string.Format does, as in `"Order {0} failed"`.
TEMPLATE = re.compile(r"\{[@$]?(\w+)(?:,[^{}]*)?(?::[^{}]*)?\}")
# Names in such a place that hold the error, and not what it is about.
OF_ERROR = re.compile(r"\d+|(?i:.*(error|exception|message|reason)|ex|e|err|msg)")
# An interface. The class that another one extends stands before those.
INTERFACE = re.compile(r"I[A-Z]")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
ERROR_CLASS = re.compile(r"Exception$")
TRY = re.compile(r"Try[A-Z]")
# Translated texts are looked up as in `_localizer["Save failed"]`.
LOCALIZER = re.compile(r"(?i:localizer)$|^_?[LST]$")
CALLED_NAMES = {"identifier", "generic_name"}
BINDING = "member_binding_expression"
SHORT_BODY = "arrow_expression_clause"
MORE_ARGUMENTS = 4
MAX_COUNTS = 12
MAX_CONDITIONS = 20
# How many nodes around a namespace are looked at for the ones it stands in.
MAX_OUTER = 50


class CSharpPack(CurlyPack):
    name = "C#"
    extensions = (".cs",)
    rule_pack = "csharp"
    comment_types = frozenset({"comment", "documentation_comment"})
    class_types = frozenset({
        "class_declaration", "struct_declaration", "record_declaration", "interface_declaration", "enum_declaration",
    })
    function_types = frozenset({
        "method_declaration", "constructor_declaration", "local_function_statement", "property_declaration",
    })
    scope_types = frozenset({
        "method_declaration", "constructor_declaration", "local_function_statement", "accessor_declaration",
        "lambda_expression", "anonymous_method_expression", "operator_declaration", "conversion_operator_declaration",
        "destructor_declaration",
    })
    noted_types = class_types | {
        "namespace_declaration", "file_scoped_namespace_declaration", "using_directive", "variable_declarator",
        "property_declaration", "assignment_expression", "foreach_statement", "catch_declaration", "argument",
        "declaration_pattern", "var_pattern", "recursive_pattern", "declaration_expression",
    }
    finds_by = "using"
    bare_is_member = True
    handler_type = "catch_clause"
    call_type = "invocation_expression"
    created_type = "object_creation_expression"
    error_type = ERROR_CLASS
    wrapping_types = frozenset({"parenthesized_expression", "postfix_unary_expression"})
    string_types = frozenset({"string_literal", "verbatim_string_literal", "raw_string_literal", INTERPOLATED})
    short_types = frozenset({"lambda_expression", SHORT_BODY})

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_c_sharp.language()

    # Functions, classes and names.

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        name = "" if node.type == "constructor_declaration" else text_of(node.child_by_field_name("name"))
        return Function(name, self.parameters(node)[0])

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        if listed is None:
            return [], {}, 0
        if listed.type == "implicit_parameter":
            return [text_of(listed)], {text_of(listed): 0}, 1
        names, positions = [], {}
        for place, child in enumerate(listed.children):
            if child.type in ("parameter", "implicit_parameter"):
                name = text_of(child.child_by_field_name("name") or child)
                positions[name] = len(names)
            elif listed.field_name_for_child(place) == "name":
                # `params string[] names` stands in the list without a node of its own.
                name = text_of(child)
            else:
                continue
            names.append(name)
        return names, positions, len(names)

    def counts(self, node: Node, arity: int | None) -> tuple[int | None, ...]:
        """A parameter with a value of its own can be left out, and `params` takes any number."""
        listed = node.child_by_field_name("parameters")
        if listed is None or not arity:
            return (arity,)
        given = [child for child in listed.named_children if child.type == "parameter"]
        needed = sum(1 for child in given if not any(part.type == "=" for part in child.children))
        most = arity + MORE_ARGUMENTS if len(given) < arity else arity
        return tuple(range(needed, most + 1))[:MAX_COUNTS]

    def inner_functions(self, node: Node) -> Iterator[str]:
        body = node.child_by_field_name("body")
        for child in body.named_children if body is not None and body.type == "block" else ():
            if child.type == "local_function_statement":
                yield text_of(child.child_by_field_name("name"))

    def meant(
        self, facts: FileFacts, above: Above | None, receiver: str, name: str, count: int
    ) -> tuple[str, int | None] | None:
        if not receiver:
            home = facts.names.function_home(name, above)
            if home is None:
                return None
            if home:
                return home, count
        return super().meant(facts, above, receiver, name, count)

    def bare_owner(self, above: Above | None) -> str:
        """No constant stands outside a class there, so it is one of a parent or of another part of this class."""
        return self.class_around(above)

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        return owner if "." in owner and DOTTED.fullmatch(owner) else super().owner_name(owner, above)

    @staticmethod
    def _extended(node: Node) -> str:
        """The class that another one extends, or an empty text."""
        listed = next((c for c in node.named_children if c.type == "base_list"), None)
        first = listed.named_children[0] if listed is not None and listed.named_children else None
        name = text_of(first).split("<", 1)[0]
        last = name.rpartition(".")[2]
        return "" if INTERFACE.match(last) and not ERROR_CLASS.search(last) else name

    def note(self, node: Node, state: State) -> None:
        kind, above = node.type, state.above
        name = text_of(node.child_by_field_name("name"))
        if kind in self.class_types:
            parent = self._extended(node)
            state.class_found(name, [parent] if parent else [])
            if name in state.facts.links.classes and any(text_of(c) == "partial" for c in node.children):
                state.facts.links.parts.add(name)
        elif kind.endswith("namespace_declaration"):
            self._note_namespace(name, node, state)
        elif kind == "using_directive":
            self._note_using(name, node, state)
        elif kind == "property_declaration":
            value = node.child_by_field_name("value")
            short = value is not None and value.type == SHORT_BODY
            state.member_set(name, node, value.named_children[0] if short and value.named_children else value)
        elif kind == "variable_declarator":
            self._note_variable(name, node, state)
        elif kind == "foreach_statement":
            left = node.child_by_field_name("left")
            if left is not None and left.type == "identifier":
                state.name_set(text_of(left), node, None, home=node)
        elif kind == "catch_declaration":
            if name:
                state.name_set(name, node, None, home=above.node)
        elif kind == "assignment_expression":
            right = node.child_by_field_name("right")
            replaced = text_of(node.child_by_field_name("operator")) == "="
            self.note_changed(node, node.child_by_field_name("left"), right if replaced else None, state)
        elif kind == "argument":
            # `Read(out text)` gives the variable a value that is not known here.
            given = node.named_children[-1] if node.named_children else None
            if given is not None and given.type == "identifier" and node.children[0].type in ("out", "ref"):
                state.facts.names.put(text_of(given), node, None, above)
        else:
            inside = next((c for c in node.named_children if c.type == "parenthesized_variable_designation"), node)
            for named in inside.children_by_field_name("name"):
                state.name_set(text_of(named), node, None, home=above.scope or above.node)

    def _note_namespace(self, name: str, node: Node, state: State) -> None:
        around = islice(state.around(), MAX_OUTER)
        outer = [text_of(n.child_by_field_name("name")) for n in around if n.type == node.type]
        module = ".".join((*reversed(outer), name))[:MAX_NAME]
        links = state.facts.links
        if outer and links.module == ".".join(reversed(outer)):
            links.module = module
        else:
            # A file with two of them does not say which one a class is in.
            links.module = module if links.module in ("", module) else "?"

    @staticmethod
    def _note_using(name: str, node: Node, state: State) -> None:
        brought = text_of(node.named_children[-1]) if node.named_children else ""
        if name:
            module, _, last = brought.rpartition(".")
            state.imported(name, module, last)
        elif not any(child.type == "static" for child in node.children):
            state.hands_on_all(brought)

    def _note_variable(self, name: str, node: Node, state: State) -> None:
        value, outer = self._value_of(node), state.above.above
        if outer is None:
            return
        if outer.node.type == "field_declaration":
            state.member_set(name, node, value if value is not None else node.child_by_field_name("name"))
            return
        home = outer
        if outer.node.type == "local_declaration_statement" and outer.above is not None:
            home = outer.above
            if home.node.type == "global_statement" and home.above is not None:
                home = home.above
        self._note_local(name, node, value, home.node, state)

    @staticmethod
    def _value_of(node: Node) -> Node | None:
        """What a variable is given where it is declared."""
        after = False
        for child in node.children:
            if after and child.is_named and child.type != "comment":
                return child
            after = after or child.type == "="
        return None

    def note_changed(self, node: Node, left: Node | None, value: Node | None, state: State) -> None:
        if left is None:
            return
        if left.type == "tuple_expression":
            for part in left.named_children:
                if part.named_children and part.named_children[-1].type == "identifier":
                    state.facts.names.put(text_of(part.named_children[-1]), node, None, state.above)
        elif left.type == "identifier":
            state.facts.names.put(text_of(left), node, value, state.above)
        elif left.type == "member_access_expression":
            owner, name = left.child_by_field_name("expression"), text_of(left.child_by_field_name("name"))
            if owner.type == "this":
                state.member_set(name, node, value)
            elif owner.type == "identifier":
                state.facts.names.put_part(text_of(owner), name, node, value, state.above)

    def is_nothing(self, node: Node) -> bool:
        return super().is_nothing(node) or text_of(node)[:20] in ("string.Empty", "String.Empty", "default") or (
            # The name of a field stands for a value it does not have yet.
            node.type == "identifier" and node.parent is not None and node.parent.type == "variable_declarator"
            and node.parent.child_by_field_name("name") == node
        )

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        owner = node.child_by_field_name("expression") if node.type == "member_access_expression" else None
        if owner is None or not DOTTED.fullmatch(receiver_of(owner)):
            return None
        return text_of(owner), text_of(node.child_by_field_name("name"))

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type == "cast_expression":
            return [node.child_by_field_name("value")], []
        if node.type == "conditional_expression":
            found = [node.child_by_field_name("consequence"), node.child_by_field_name("alternative")]
        elif node.type == "switch_expression":
            found = [arm.named_children[-1] for arm in node.named_children if arm.type == "switch_expression_arm"]
        elif node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == "??":
            found = [node.child_by_field_name("left"), node.child_by_field_name("right")]
        elif (text := self._before_format(node)) is not None:
            return [text], self.telling_values(self.arguments(node.child_by_field_name("arguments")).positional)
        else:
            return super().choices(node, rules)
        # One that raises an error gives no value.
        return [one for one in found if one.type != "throw_expression"], []

    # Errors that are caught.

    def read_handler(self, node: Node) -> Handler:
        body = node.child_by_field_name("body")
        parts = {child.type: child for child in node.named_children}
        caught = parts.get("catch_declaration")
        kind = text_of(caught.child_by_field_name("type")).rpartition(".")[2] if caught is not None else "Exception"
        name = caught.child_by_field_name("name") if caught is not None else None
        statements = [c for c in body.named_children if c.type not in self.comment_types] if body else []
        empty = all(c.type in IDLE for c in statements)
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            # One with a condition is only for the errors that fit it.
            broad=kind in BROAD and "catch_filter_clause" not in parts,
            technical=kind in TECHNICAL,
            empty=empty,
            error_names={text_of(name)} if name is not None else set(),
            first_statement=self.first_line(statements),
            body_start=body.start_byte if body is not None else node.end_byte,
            accepted=empty and kind in CANCELLED,
        )

    # What reports an error.

    def visit(self, node: Node, state: State) -> None:
        kind = node.type
        if kind in ("throw_statement", "throw_expression"):
            thrown = node.named_children[0] if node.named_children else None
            if thrown is not None and thrown.type == "identifier" and state.handler is not None:
                if text_of(thrown) == state.handler.caught:
                    # The error goes on, and where it began is lost.
                    state.note_unchained(node)
            if not self._visit_made(node, thrown, state):
                self.visit_throw(node, state)
        elif kind == "constructor_initializer" and node.children[1].type == "base" and self._extends_error(state):
            self._report_parent(node, next((c for c in node.named_children if c.type == "argument_list"), None), state)
        elif kind == "argument_list" and state.above.node.type == "base_list" and self._extends_error(state):
            # `class NotSaved(int id) : Exception($"Order {id} was not saved")`
            self._report_parent(node, node, state)
        elif kind == "return_statement":
            tried = state.function is not None and TRY.match(state.function.name)
            if tried and state.handler is not None and text_of(node)[:20] == "return false;":
                # `TryRead` says by what it returns that it did not work, as all code of .NET expects.
                state.handler.accepted = True
            super().visit(node, state)
        elif kind == "attribute_argument":
            self._visit_attribute(node, state)
        elif kind == "variable_declarator":
            right = self._value_of(node)
            if right is not None:
                self.visit_assignment(node, node.child_by_field_name("name"), right, state)
        else:
            super().visit(node, state)

    def _visit_made(self, node: Node, thrown: Node | None, state: State) -> bool:
        """An error made by a method of its class, as in `throw ReadException.Create(reader, "No more data.")`."""
        if thrown is None or thrown.type != self.call_type:
            return False
        made_by, name = self.split(thrown)
        arguments = self.arguments(thrown.child_by_field_name("arguments"))
        if not ERROR_CLASS.search(made_by) or not any(self.holds_text(a, state.rules) for a in arguments.positional):
            return False
        state.note_raise()
        if not self.mentions(text_of(thrown), state.error_names()):
            state.note_unchained(node)
        state.report(node, f"throw {made_by}.{name}", RAISED, arguments, False, made_by=made_by)
        return True

    def _extends_error(self, state: State) -> bool:
        owner = state.above.owner if state.above is not None else None
        return owner is not None and bool(ERROR_CLASS.search(self._extended(owner)))

    def _report_parent(self, node: Node, listed: Node | None, state: State) -> None:
        arguments = self.arguments(listed)
        given = (*arguments.positional, *arguments.named.values())
        if any(self.holds_text(a, state.rules) for a in given):
            state.writes_error(node)
            state.report(node, "base", PARENT_MESSAGE, arguments, False)

    def _visit_attribute(self, node: Node, state: State) -> None:
        """Attributes keep the text shown when a value is refused, as in `[Required(ErrorMessage = "...")]`."""
        value = node.named_children[-1]
        if text_of(node.child_by_field_name("name")) != "ErrorMessage" or not self.holds_text(value, state.rules):
            return
        message = Message()
        self.fill_message(value, message, state.rules)
        if TEXT_NAME.fullmatch(message.literal.strip()):
            return
        around = next((n for n in state.around() if n.type == "attribute"), None)
        call = f"[{text_of(around.child_by_field_name('name')) if around is not None else ''}] ErrorMessage"
        if "{0}" in message.text:
            # The name of the field is put there.
            message.add_value("0")
            message.text = message.text.removesuffix("{0}")
        state.report(node, call, CONSTRAINT, Arguments([value], {}, text_of(value)), False, message=message)

    def split(self, node: Node) -> tuple[str, str]:
        function = node.child_by_field_name("function")
        if function is None:
            return "", ""
        name = function if function.type in CALLED_NAMES else function.child_by_field_name("name")
        if name is not None and name.type == "generic_name":
            name = name.named_children[0]
        if function.type == BINDING:
            return "?", text_of(name)
        return receiver_of(function.child_by_field_name("expression")).rstrip("!"), text_of(name)

    def split_here(self, node: Node, state: State) -> tuple[str, str]:
        """For `_logger?.LogError(...)`, what stands before the question mark is around the call."""
        receiver, name = self.split(node)
        if receiver != "?":
            return receiver, name
        for step, around in enumerate(state.around()):
            if step == MAX_CONDITIONS:
                break
            if around.type == "conditional_access_expression":
                condition = around.child_by_field_name("condition")
                if condition is not None and not condition.start_byte <= node.start_byte < condition.end_byte:
                    return receiver_of(condition).rstrip("!"), name
        return receiver, name

    def created_type_of(self, node: Node) -> str:
        return text_of(node.child_by_field_name("type")).split("<", 1)[0]

    def arguments(self, listed: Node | None) -> Arguments:
        positional, named = [], {}
        for child in listed.named_children if listed is not None else ():
            value = child.named_children[-1] if child.type == "argument" and child.named_children else None
            if value is None:
                continue
            name = child.child_by_field_name("name")
            if name is not None and name != value:
                named[text_of(name)] = value
            else:
                positional.append(value)
        return Arguments(positional, named, text_of(listed))

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        if rule.exact or rule.message is None:
            return arguments.pick(rule)
        if rule.keyword and rule.keyword in arguments.named:
            return arguments.named[rule.keyword]
        picked = super().pick(arguments, rule, rules)
        if picked is not None and self.holds_text(picked, rules):
            return picked
        named = (value for name, value in arguments.named.items() if TEXT_KEYWORD.match(name))
        return next(named, picked)

    # What a text says.

    @staticmethod
    def placeholders(text: str) -> list[str]:
        return PLACEHOLDER.findall(text)

    def add_string(self, node: Node, message: Message) -> None:
        for child in node.named_children:
            if child.type == "interpolation":
                value = next((c for c in child.named_children if not c.type.startswith("interpolation_")), None)
                if value is not None and self._named(value):
                    message.add_literal(self._named(value))
                elif value is not None:
                    message.add_value(text_of(value))
            elif child.type == "escape_sequence":
                # A quote inside a text that begins with `@` is written twice.
                message.add_literal('"' if text_of(child) in ('""', '\\"') else " ")
            elif child.type not in WRITTEN:
                continue
            elif node.type == INTERPOLATED:
                message.add_literal(text_of(child))
            else:
                self._add_template(text_of(child), message)

    @staticmethod
    def _add_template(text: str, message: Message) -> None:
        last = 0
        for found in TEMPLATE.finditer(text):
            message.add_literal(text[last : found.start()])
            last = found.end()
            if OF_ERROR.fullmatch(found[1]):
                message.text += "{" + found[1] + "}"
                message.literal += " "
            else:
                message.add_value(found[1])
        message.add_literal(text[last:])

    def _named(self, node: Node) -> str:
        """The name that `nameof(Order.Id)` puts in a text, or an empty one."""
        if node.type != self.call_type or text_of(node.child_by_field_name("function")) != "nameof":
            return ""
        given = self.arguments(node.child_by_field_name("arguments")).positional
        return text_of(given[0]).rpartition(".")[2] if given else ""

    def _looked_up(self, node: Node) -> Node | None:
        """The text in `_localizer["Save failed"]`."""
        if node.type != "element_access_expression":
            return None
        if not LOCALIZER.search(receiver_of(node.child_by_field_name("expression"))):
            return None
        given = self.arguments(node.child_by_field_name("subscript")).positional
        return given[0] if given and given[0].type in self.string_types else None

    def _before_format(self, node: Node) -> Node | None:
        """What stands before the call in `"Order {0} failed".FormatWith(id)`."""
        function = node.child_by_field_name("function") if node.type == self.call_type else None
        text = function.child_by_field_name("expression") if function is not None else None
        if text is None or text.type == "predefined_type" or text_of(text) == "String":
            return None
        return text if text_of(function.child_by_field_name("name")).startswith("Format") else None

    def _formatted(self, node: Node) -> Node | None:
        """The same when it is a text."""
        text = self._before_format(node)
        return text if text is not None and text.type in self.string_types else None

    def values_in(self, node: Node) -> list[str]:
        return [] if text_of(node).startswith(("CultureInfo.", "StringComparison.")) else [text_of(node)]

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        return bool(self._looked_up(node) or self._formatted(node)) or super().holds_text(node, rules, depth)

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        looked_up, formatted = self._looked_up(node), self._formatted(node)
        if formatted is not None:
            self.add_string(formatted, message)
            message.values += self.telling_values(self.arguments(node.child_by_field_name("arguments")).positional)
            return
        if looked_up is None:
            if name := self._named(node):
                message.add_literal(name)
            else:
                super().fill_message(node, message, rules, depth)
            return
        inner = Message()
        self.add_string(looked_up, inner)
        if TEXT_NAME.fullmatch(inner.literal.strip()):
            message.add_value(text_of(node))
            return
        message.text += inner.text
        message.literal += inner.literal
        given = self.arguments(node.child_by_field_name("subscript")).positional
        message.values += inner.values + self.telling_values(given[1:])
