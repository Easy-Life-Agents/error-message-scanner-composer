from __future__ import annotations

import re
from collections.abc import Iterator

import tree_sitter_kotlin
from tree_sitter import Node

from ..linked import OR_OUTSIDE
from ..model import CALLER, MAX_NAME, SCREEN, FileFacts, Function, Handler, Message, Suppression
from ..rules import CallRule, Rules
from ..words import NOBODY_ASKS, REASON_LEFT_OUT
from .base import (
    CONSTRAINT,
    MAX_DEPTH,
    PARENT_MESSAGE,
    RAISED,
    TEXT_KEYWORD,
    Above,
    Arguments,
    State,
    line_of,
    mentions,
    receiver_of,
    text_of,
)
from .curly import TEXT_NAME, CurlyPack
from .java import BROAD, TECHNICAL

CALL = "call_expression"
LAMBDA = "lambda_literal"
TRAILING = "annotated_lambda"
GIVEN = "value_arguments"
NAVIGATION = "navigation_expression"
NAMED = "variable_declaration"
ERROR_CLASS = re.compile(r"(?:Error|Exception|Throwable|Failure)$")
CANCELLED = {"CancellationException"}
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\s*\.\s*[A-Za-z_]\w*)*")
# A value that stands in a text by its name alone.
SIMPLE = re.compile(r"\$(?:([^\W\d]\w*)|`([^`\n]+)`)")
# Calls on a text that give the same text.
SAME_TEXT = {"trimIndent", "trimMargin", "trim", "toString", "intern", "orEmpty"}
# What the state of a page or a result is often called.
STATES = {"Error", "Failure"}
# Calls on an error that give the same one.
ADDS_TO = {"apply", "also", "initCause"}
# Annotations whose message is for a programmer who uses the code, and not about an error.
FOR_PROGRAMMERS = {"Deprecated", "RequiresOptIn", "Ignore", "Disabled", "FlakyTest"}
ANNOTATION_KEYS = {"message", "reason"}
# A name that says an error is what the code wants, as a test does.
WANTED = re.compile(r"expected")
# Functions that are given the error of what went before them, or of anything that fails. `recover` is not among
# them, as what it is given tries something else.
GIVES_ERROR = {"onFailure", "catch"}
GIVES_ERROR_AFTER = "getOrElse"
RUNS = re.compile(r"\b(?:runCatching|runSuspendCatching|runCatchingCancellable)\b")
ON_ITS_OWN = {"CoroutineExceptionHandler"}
# What can be done with a `Result` without asking why it failed, and what keeps or asks for the reason.
ONLY_GOOD = {"onSuccess", "map", "mapCatching", "also", "let", "getOrNull", "getOrDefault"}
WITHOUT_REASON = {"getOrNull", "getOrDefault"}
# Calls and values that tell somebody, by their names.
TELLS = re.compile(r"(?i)err|fail|fatal|warn|report|crash|record|notif|retry|toast|snack|alert|dialog|abort")
SAYS = re.compile(r"(?i)err|fail|problem")
# A function that says by its name that it gives nothing when it does not work.
OR_NULL = re.compile(r".*Or(?:Null|Default|Empty|Else|False|Zero)$|(?:is|has|can|try|supports?)[A-Z]")
CODE_OF_ERROR = re.compile(
    r"(?:HttpStatusCode|HttpStatus)\.(?:Bad|BAD|Unauth|UNAUTH|Payment|PAYMENT|Forbid|FORBID|Not|NOT|Method|METHOD|"
    r"Conflict|CONFLICT|Gone|GONE|Internal|INTERNAL|Unproc|UNPROC|Service|SERVICE|TooMany|TOO_MANY|Gateway|GATEWAY|"
    r"Precondition|PRECONDITION|Payload|PAYLOAD|Unsupported|UNSUPPORTED)\w*|(?:HttpStatusCode\()?[45]\d\d\)?"
)
ANSWERS = {"respond", "respondText", "respondHtml"}
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True)
LEAVES = {"throw_expression", "return_expression"}
# One more argument than are written for `vararg`, and how many numbers of them are kept.
MORE_ARGUMENTS = 4
MAX_COUNTS = 12
MAX_CHAIN = 30
MAX_SHOWN = 300


def last_of(node: Node | None, comments: frozenset[str]) -> Node | None:
    """The last thing in a block, which is its value."""
    for place in range(node.named_child_count - 1, -1, -1) if node is not None else ():
        child = node.named_child(place)
        if child.type not in comments:
            return child
    return None


class KotlinPack(CurlyPack):
    name = "Kotlin"
    extensions = (".kt", ".kts")
    rule_pack = "kotlin"
    finds_by = "package"
    bare_is_member = True
    class_types = frozenset({"class_declaration", "object_declaration"})
    function_types = frozenset({"function_declaration", "secondary_constructor"})
    scope_types = function_types | {LAMBDA, "anonymous_function", "getter", "setter", "anonymous_initializer"}
    nameless_types = frozenset({"object_literal"})
    noted_types = class_types | {
        "package_header", "import", "property_declaration", "class_parameter", "assignment", "for_statement",
        "catch_block", "when_subject",
    }
    short_types = frozenset({"function_body"})
    nesting_types = frozenset({GIVEN, "assignment"})
    handler_type = "catch_block"
    comment_types = frozenset({"line_comment", "block_comment"})
    call_type = CALL
    error_type = ERROR_CLASS
    string_types = frozenset({"string_literal", "multiline_string_literal"})

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_kotlin.language()

    def parse(self, parser, source: bytes):  # noqa: ANN001, ANN201 - as in the class above
        self._source, self._thrown, self._reported = source, None, None
        return super().parse(parser, source)

    # Parts of the code, which the parser mostly gives no names.

    def _first(self, node: Node | None, *types: str) -> Node | None:
        return next((c for c in node.named_children if c.type in types), None) if node is not None else None

    def _after(self, node: Node, sign: str) -> Node | None:
        """What stands behind a sign, such as the value of a property."""
        after = False
        for child in node.children:
            if after and child.is_named and child.type not in self.comment_types:
                return child
            after = after or child.type == sign
        return None

    def test_of(self, node: Node) -> tuple[Node | None, Node | None]:
        if node.type == "if_expression":
            return node.child_by_field_name("condition"), self._after(node, "else")
        if node.type == "when_entry" and node.parent is not None and self._first(node.parent, "when_subject"):
            # It is compared with something that stands further up.
            return None, None
        return super().test_of(node)

    @staticmethod
    def _kind(node: Node | None) -> str:
        """The name of a type, without what it is made of."""
        return re.sub(r"\s", "", text_of(node)).split("<", 1)[0].rstrip("?")

    def source_of(self, node: Node) -> str:
        # The `$` in `"interface$e"` is no part of a name.
        return text_of(node).replace("$", " ")

    # Calls. A function written behind a call is one more thing it is given.

    @staticmethod
    def _parts(node: Node) -> tuple[Node | None, Node | None, Node | None]:
        """What is called, the list of what it is given, and the function behind that."""
        called, last = node.child(0), node.child(node.child_count - 1)
        behind = last if last is not None and last.type == TRAILING else None
        listed = last if last is not None and last.type == GIVEN else None
        if behind is not None and called is not None and called.type == CALL:
            inner = called.child(called.child_count - 1)
            if inner is not None and inner.type == GIVEN:
                called, listed = called.child(0), inner
        elif behind is not None:
            listed = next((c for c in node.children if c.type == GIVEN), None)
        return called, listed, behind

    def _is_half(self, node: Node, above: Above | None) -> bool:
        """True for `log.error(e)` in `log.error(e) { "text" }`, which is read as one call."""
        around = above.node if above is not None else None
        return (
            around is not None and around.type == CALL and around.child(0) == node
            and self._parts(around)[0] != node
        )

    def split(self, node: Node) -> tuple[str, str]:
        called = self._parts(node)[0]
        if called is None:
            return "", ""
        if called.type == NAVIGATION:
            name = last_of(called, self.comment_types)
            return receiver_of(called.child(0)).rstrip("!"), text_of(name)
        return ("", text_of(called)) if called.type == "identifier" else ("(long)", "")

    def given(self, node: Node) -> Arguments:
        listed, behind = self._parts(node)[1:] if node.type == CALL else (self._first(node, GIVEN), None)
        arguments = self.arguments(listed)
        written = self._first(behind, LAMBDA)
        if written is not None:
            arguments.positional.append(written)
            arguments.source += " " + self.source_of(written)
        return arguments

    def arguments(self, listed: Node | None) -> Arguments:
        positional, named = [], {}
        for child in listed.named_children if listed is not None else ():
            value = last_of(child, self.comment_types) if child.type == "value_argument" else None
            if value is None:
                continue
            if any(part.type == "=" for part in child.children):
                named[text_of(child.named_children[0])] = value
            else:
                positional.append(value)
        return Arguments(positional, named, self.source_of(listed))

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        if rule.exact or rule.message is None:
            return arguments.pick(rule)
        if rule.keyword and rule.keyword in arguments.named:
            return arguments.named[rule.keyword]
        if arguments.positional and arguments.positional[-1].type == LAMBDA:
            # `log.error(e) { text }`
            return arguments.positional[-1]
        picked = super().pick(arguments, rule, rules)
        if picked is not None and self.holds_text(picked, rules):
            return picked
        named = (value for name, value in arguments.named.items() if TEXT_KEYWORD.match(name))
        return next(named, picked)

    def is_created(self, node: Node) -> bool:
        if node.type != CALL or node == self._reported:
            return False
        name = self.split(node)[1]
        # `throw InvalidState(...)` makes an error, whatever its class is called.
        return name[:1].isupper() and (node == self._thrown or ERROR_CLASS.search(name) is not None)

    def created_type_of(self, node: Node) -> str:
        receiver, name = self.split(node)
        return f"{receiver}.{name}" if receiver else name

    # Functions, classes and names.

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        return Function(text_of(node.child_by_field_name("name")), self.parameters(node)[0])

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        if node.type == LAMBDA:
            listed = self._first(node, "lambda_parameters")
            if listed is None:
                return ["it"], {"it": 0}, 1
            names = []
            for child in listed.named_children:
                parts = child.named_children if child.type == "multi_variable_declaration" else [child]
                names += [text_of(part.named_children[0]) for part in parts if part.type == NAMED]
            return names, {name: place for place, name in enumerate(names) if name != "_"}, len(names)
        listed = self._first(node, "function_value_parameters")
        names, positions = [], {}
        for child in listed.named_children if listed is not None else ():
            if child.type == "parameter":
                name = text_of(child.named_children[0])
                positions[name] = len(names)
                names.append(name)
        return names, positions, len(names)

    def counts(self, node: Node, arity: int | None) -> tuple[int | None, ...]:
        """A parameter with a value of its own can be left out, and `vararg` takes any number."""
        listed = self._first(node, "function_value_parameters")
        if listed is None or not arity:
            return (arity,)
        with_value = sum(1 for child in listed.children if child.type == "=")
        any_number = any(c.type == "parameter_modifiers" and "vararg" in text_of(c) for c in listed.named_children)
        most = arity + MORE_ARGUMENTS if any_number else arity
        return tuple(range(arity - with_value, most + 1))[:MAX_COUNTS]

    def inner_functions(self, node: Node) -> Iterator[str]:
        for child in (self._first(self._first(node, "function_body"), "block") or node).named_children:
            if child.type == "function_declaration":
                yield text_of(child.child_by_field_name("name"))

    def class_around(self, above: Above | None) -> str:
        """The nearest class with a name: an object made on the spot can use what is in it."""
        owner = above.owner if above is not None else None
        if owner is None or owner.type in self.class_types:
            return text_of(owner.child_by_field_name("name")) if owner is not None else ""
        for node in above.nodes():
            if node.type in self.class_types:
                return text_of(node.child_by_field_name("name"))
        return ""

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        if owner.startswith("this"):
            return self.class_around(above) or None if owner == "this" else owner.removeprefix("this@") or None
        return owner if not owner or DOTTED.fullmatch(owner) else None

    def bare_owner(self, above: Above | None) -> str:
        around = self.class_around(above)
        return around + OR_OUTSIDE if around else ""

    def meant(
        self, facts: FileFacts, above: Above | None, receiver: str, name: str, count: int
    ) -> tuple[str, int | None] | None:
        names = facts.names
        if receiver:
            owner = self.owner_name(receiver, above)
            if owner is None or (owner == receiver and names.is_local(owner, above, facts.root.id)):
                return None
            return owner, count
        home = names.function_home(name, above)
        if home is None or home:
            return (home, count) if home else None
        if name in facts.links.imports:
            # `import shop.Texts.failed` brings in one of an object, and `import shop.failed` one that stands alone.
            module = facts.links.imports[name][0]
            return module if module.rpartition(".")[2][:1].isupper() else "", count
        around = self.class_around(above)
        if around and (around, name, count) in facts.links.functions:
            return around, count
        if ("", name, count) in facts.links.functions:
            return "", count
        return self.bare_owner(above), count

    def _returned(self, node: Node, above: Above) -> Node | None:
        """The function that `return` leaves, which is not the one without a name that it stands in."""
        scope = above.scope
        if node.type != "return_expression" or node.child_by_field_name("label") is not None:
            return scope
        place: Above | None = above
        while place is not None and place.node.type == LAMBDA or place is not None and place.node != place.scope:
            if place.node.type in ("function_declaration", "anonymous_function", "getter"):
                return place.node
            place = place.above
        return scope

    def _note_returned(self, node: Node, above: Above | None, facts: FileFacts) -> None:
        if above is None or not node.is_named or node.type in self.comment_types:
            return
        if node.type == "return_expression":
            value = next((c for c in node.named_children if c.type not in ("label", *self.comment_types)), None)
            if value is not None and value == node.child_by_field_name("label"):
                value = last_of(node, self.comment_types) if node.named_child_count > 1 else None
        else:
            value = node if node.type != "block" else None
        scope = self._returned(node, above)
        if scope is not None and value is not None:
            facts.names.returned[scope.id].append((value, node, above))

    def note(self, node: Node, state: State) -> None:
        kind, above = node.type, state.above
        if not node.is_named:
            # The word `import` has the same type as the line it begins.
            return
        if kind in self.class_types:
            kept = self._extended(node)
            state.class_found(text_of(node.child_by_field_name("name")), [kept] if kept else [])
        elif kind == "package_header":
            state.facts.links.module = re.sub(r"\s", "", text_of(node.named_children[-1]))[:MAX_NAME]
        elif kind == "import":
            self._note_import(node, state)
        elif kind == "property_declaration":
            self._note_property(node, state)
        elif kind == "class_parameter":
            name = self._first(node, "identifier")
            owner = state.above.owner
            if name is not None and owner is not None:
                state.name_set(text_of(name), node, None, home=owner)
        elif kind in ("for_statement", "when_subject"):
            home = node if kind == "for_statement" else above.node
            declared = self._first(node, NAMED, "multi_variable_declaration")
            value = last_of(node, self.comment_types) if kind == "when_subject" else None
            for name in self._declared(declared):
                self._note_local(name, node, value, home, state)
                if value is None:
                    state.facts.names.put(name, node, None, above)
        elif kind == "catch_block":
            state.name_set(text_of(self._first(node, "identifier")), node, None, home=node)
        elif kind == "assignment":
            right = node.child_by_field_name("right")
            replaced = text_of(node.child_by_field_name("operator")) == "="
            self.note_changed(node, node.child_by_field_name("left"), right if replaced else None, state)

    def _note_import(self, node: Node, state: State) -> None:
        path = re.sub(r"[\s`]", "", text_of(self._first(node, "qualified_identifier")))
        if any(child.type == "*" for child in node.children):
            state.hands_on_all(path)
            return
        module, _, last = path.rpartition(".")
        named = node.named_children[-1]
        state.imported(text_of(named) if named.type == "identifier" else last, module, last)

    @staticmethod
    def _declared(node: Node | None) -> list[str]:
        """The names in `val a` or `val (a, b)`."""
        if node is None:
            return []
        parts = node.named_children if node.type == "multi_variable_declaration" else [node]
        found = (next((c for c in part.named_children if c.type == "identifier"), None) for part in parts)
        return [name for name in map(text_of, found) if name and name != "_"]

    def _note_property(self, node: Node, state: State) -> None:
        above, left = state.above, self._first(node, NAMED, "multi_variable_declaration")
        value = self._property_value(node)
        if left is None or above is None:
            return
        in_class = above.home is not None and above.home == above.owner
        if left.type != NAMED:
            value = None
        elif value is None and in_class and self._first(node, "property_delegate", "getter") is None:
            # A field that is given its value later. Its name stands for none.
            value = self._first(left, "identifier")
        for name in self._declared(left):
            if in_class or above.scope is None:
                state.name_set(name, node, value)
            else:
                self._note_local(name, node, value, above.node, state)
                if value is None:
                    state.facts.names.put(name, node, None, above)

    def _property_value(self, node: Node) -> Node | None:
        value = self._after(node, "=")
        if value is None and (getter := self._first(node, "getter")) is not None:
            # `override val message get() = "..."`
            written = last_of(self._first(getter, "function_body"), self.comment_types)
            if written is not None and written.type == "block":
                written = last_of(written, self.comment_types)
                only = written is not None and written.type == "return_expression"
                written = last_of(written, self.comment_types) if only and written.named_child_count == 1 else None
            value = written
        return value

    def note_changed(self, node: Node, left: Node | None, value: Node | None, state: State) -> None:
        if left is None:
            return
        if left.type == "identifier":
            state.facts.names.put(text_of(left), node, value, state.above)
        elif left.type == NAVIGATION:
            owner, name = left.child(0), text_of(last_of(left, self.comment_types))
            if owner.type == "this_expression":
                state.member_set(name, node, value)
            elif owner.type == "identifier":
                state.facts.names.put_part(text_of(owner), name, node, value, state.above)

    def is_nothing(self, node: Node) -> bool:
        return super().is_nothing(node) or (
            node.type == "identifier" and node.parent is not None and node.parent.type == NAMED
        )

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        owner = node.child(0) if node.type == NAVIGATION else None
        if owner is None or not DOTTED.fullmatch(receiver_of(owner)):
            return None
        return text_of(owner), text_of(last_of(node, self.comment_types))

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type != CALL:
            return None
        given = self.given(node)
        return *self.split(node), len(given.positional) + len(given.named)

    def _branches(self, node: Node) -> list[Node | None] | None:
        """What an expression with more than one end can stand for."""
        if node.type == "if_expression":
            test, other = self.test_of(node)
            first = next(
                (c for c in node.named_children if c not in (test, other) and c.type not in self.comment_types), None,
            )
            return [first, other]
        if node.type == "when_expression":
            return [last_of(one, self.comment_types) for one in node.named_children if one.type == "when_entry"]
        if node.type == "try_expression":
            caught = [self._first(one, "block") for one in node.named_children if one.type == "catch_block"]
            return [self._first(node, "block"), *caught]
        if node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == "?:":
            return [node.child_by_field_name("left"), node.child_by_field_name("right")]
        return [node] if node.type in ("block", LAMBDA) else None

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        found = self._branches(node)
        if found is not None:
            ends = [last_of(one, self.comment_types) if one and one.type in ("block", LAMBDA) else one for one in found]
            return [one for one in ends if one is not None and one.type not in LEAVES], []
        if node.type == "as_expression":
            return [node.child_by_field_name("left")], []
        if node.type == "unary_expression" and text_of(node.child_by_field_name("operator")) == "!!":
            return [node.child_by_field_name("argument")], []
        before = self._before(node)
        if before is not None and before.type not in self.string_types:
            return [before], self._put_in(node)
        return super().choices(node, rules) if node.type == CALL or node.type in self.wrapping_types else None

    # Errors that are caught.

    def is_handler(self, node: Node, above: Above | None) -> bool:
        """A `catch`, and a function that is given an error, as in `runCatching { }.onFailure { }`."""
        if node.type != LAMBDA:
            return node.type == self.handler_type
        around = above.above if above is not None else None
        self._begun = None
        if around is None:
            return False
        if above.node.type == TRAILING and around.node.type == CALL:
            receiver, name = self.split(around.node)
            called = self._parts(around.node)[0]
            if name in ON_ITS_OWN and not receiver:
                self._begun = called
            elif name in GIVES_ERROR and receiver:
                self._begun = last_of(called, self.comment_types)
            elif name == GIVES_ERROR_AFTER and self._runs(called):
                self._begun = last_of(called, self.comment_types)
        elif above.node.type == "value_argument" and around.above is not None:
            call = around.above.node
            if call.type == CALL and self.split(call)[1] == "fold":
                named = text_of(above.node.child(0)) == "onFailure"
                # `runCatching { }.fold({ it }, { null })`
                second = around.node.named_child_count == 2 and around.node.named_child(1) == above.node
                if named or (second and self._runs(self._parts(call)[0])):
                    self._begun = above.node
        return self._begun is not None

    @staticmethod
    def _runs(called: Node | None) -> bool:
        """Whether a chain of calls begins with one that keeps an error."""
        for _ in range(MAX_CHAIN):
            if called is None or called.type not in (CALL, NAVIGATION):
                return called is not None and RUNS.fullmatch(text_of(called)[:MAX_NAME]) is not None
            if called.type == NAVIGATION and RUNS.fullmatch(text_of(called.child(called.child_count - 1))[:MAX_NAME]):
                return True
            called = called.child(0)
        return False

    def read_handler(self, node: Node) -> Handler:
        if node.type == LAMBDA:
            return self._read_lambda(node)
        body, named = self._first(node, "block"), self._first(node, "identifier")
        kind = self._kind(next((c for c in node.named_children if c.type.endswith("type")), None)).rpartition(".")[2]
        statements = [c for c in body.named_children if c.type not in self.comment_types] if body is not None else []
        name = text_of(named)
        return Handler(
            line=line_of(node), source=text_of(node), function=None, broad=kind in BROAD, technical=kind in TECHNICAL,
            empty=not statements, error_names={name} if name != "_" else set(),
            caught=name if name != "_" else "", first_statement=self.first_line(statements),
            body_start=body.start_byte if body is not None else node.end_byte,
            accepted=not statements and (kind in CANCELLED or WANTED.match(name) is not None),
        )

    def _read_lambda(self, node: Node) -> Handler:
        names = self.parameters(node)[0]
        name = names[-1] if names and names[-1] != "_" else ""
        listed = self._first(node, "lambda_parameters")
        statements = [c for c in node.named_children if c != listed and c.type not in self.comment_types]
        source = self._source[self._begun.start_byte : node.end_byte].decode("utf-8", "replace")
        return Handler(
            line=line_of(self._begun), source=source, function=None, broad=True, technical=True, empty=not statements,
            error_names={name} if name else set(), caught=name,
            first_statement=self.first_line(statements),
            body_start=listed.end_byte if listed is not None else node.start_byte,
        )

    # What reports an error.

    def visit(self, node: Node, state: State) -> None:
        kind = node.type
        if kind == CALL:
            if self.is_created(node):
                if self._is_state(node, state):
                    state.note_error_use()
                else:
                    self._visit_created(node, state)
            elif not self._is_half(node, state.above):
                super().visit(node, state)
        elif kind == "throw_expression":
            self._visit_thrown(node, state)
        elif kind == "constructor_invocation":
            self._visit_constructor(node, state)
        elif kind == "constructor_delegation_call":
            if self._extends_error(state) and text_of(node).startswith("super"):
                self.report_parent_message(node, state)
        elif kind == "property_declaration":
            self._visit_property(node, state)
        elif kind == "assignment":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and right is not None:
                self.visit_assignment(node, left, right, state)
            if state.handler is not None and SAYS.search(text_of(node)[:MAX_SHOWN]):
                # `state.value = State.Error` is what a page shows afterwards.
                state.note_error_use()
        elif kind == "return_expression":
            self._visit_return(node, state)
        else:
            super().visit(node, state)
            in_handler = state.handler is not None and kind in self.string_types
            if in_handler and mentions(self.source_of(node), state.error_names()):
                state.note_error_use()

    def _is_state(self, node: Node, state: State) -> bool:
        """`emit(State.Error(e))` tells a page that something failed, and is no error that is raised."""
        receiver, name = self.split(node)
        if node == self._thrown or not (receiver or name in STATES):
            return False
        given = self.given(node)
        return not any(self.holds_text(one, state.rules) for one in (*given.positional, *given.named.values()))

    def _visit_thrown(self, node: Node, state: State) -> None:
        self._thrown = self._first(node, CALL)
        called = self._parts(self._thrown)[0] if self._thrown is not None else None
        if called is None or called.type != NAVIGATION or self.split(self._thrown)[1] not in ADDS_TO:
            self.visit_throw(node, state)
            return
        made = called.child(0)
        if made.type == CALL and self.split(made)[1][:1].isupper():
            # `throw ConnectException("...").apply { initCause(e) }` is reported where the error is made.
            state.note_raise()
            kept = mentions(self.source_of(node), state.error_names())
            if not kept:
                state.note_unchained(node)
            name = self.created_name(made)
            rule = state.rules.find_exception(name) or RAISED
            state.report(node, f"throw {name}", rule, self.given(made), kept, made_by=self.created_type_of(made))
            self._reported = made
        else:
            self.visit_throw(node, state)

    def visit_assignment(self, node: Node, left: Node, right: Node, state: State) -> None:
        if left.type == "identifier":
            state.note_assignment(text_of(left), self.source_of(right))

    def _visit_property(self, node: Node, state: State) -> None:
        names, value = self._declared(self._first(node, NAMED)), self._property_value(node)
        if not names or value is None:
            return
        if state.handler is not None:
            state.note_assignment(names[0], self.source_of(value))
        in_class = state.above is not None and state.above.home is not None and state.above.home == state.above.owner
        if in_class and names[0] == "message" and self._extends_error(state) and self.holds_text(value, state.rules):
            # `override val message = "..."`
            state.writes_error(node)
            state.report(node, "message", PARENT_MESSAGE, Arguments([value], {}, text_of(value)), False)

    def _visit_return(self, node: Node, state: State) -> None:
        handler = state.handler
        named = state.function is not None and OR_NULL.match(state.function.name)
        if handler is not None and named and node.named_child_count and text_of(node).endswith(("null", "false")):
            # `readOrNull` says by its name that it does not say why.
            handler.accepted = True

    def _extended(self, node: Node) -> str:
        """The class that another one extends, or an empty text."""
        listed = self._first(node, "delegation_specifiers")
        for one in listed.named_children if listed is not None else ():
            made = self._first(one, "constructor_invocation")
            if made is not None:
                return self._kind(made.named_children[0])
        # One that has more than one constructor names the class without what that is given.
        first = self._first(self._first(listed, "delegation_specifier"), "user_type")
        several = self._first(self._first(node, "class_body"), "secondary_constructor")
        return self._kind(first) if several is not None else ""

    def _extends_error(self, state: State) -> bool:
        owner = state.above.owner if state.above is not None else None
        return owner is not None and bool(ERROR_CLASS.search(self._extended(owner)))

    def _visit_constructor(self, node: Node, state: State) -> None:
        around = state.above.node if state.above is not None else None
        if around is None:
            return
        name = self._kind(node.named_children[0]).rpartition(".")[2]
        if around.type == "delegation_specifier":
            in_object = state.above.above is not None and state.above.above.above is not None
            in_object = in_object and state.above.above.above.node.type == "object_literal"
            if ERROR_CLASS.search(name) and not in_object:
                self.report_parent_message(node, state)
        elif around.type == "annotation" and name not in FOR_PROGRAMMERS:
            given = self.given(node).named
            for key in ANNOTATION_KEYS & set(given):
                self._report_annotation(given[key], f"@{name} {key}", state)

    def _report_annotation(self, value: Node, call: str, state: State) -> None:
        if not self.holds_text(value, state.rules):
            return
        message = Message()
        self.fill_message(value, message, state.rules)
        if not TEXT_NAME.fullmatch(message.literal.strip()):
            state.report(value, call, CONSTRAINT, Arguments([value], {}, text_of(value)), False)

    def visit_call(self, node: Node, state: State) -> None:
        receiver, name = self.split(node)
        if RUNS.fullmatch(name):
            self._visit_result(node, state)
            return
        arguments = self.given(node)
        if name == "printStackTrace" and (receiver or arguments.positional):
            self._visit_stack(node, receiver, arguments, state)
            return
        if name in ANSWERS:
            self._visit_answer(node, f"{receiver}.{name}".lstrip("."), arguments, state)
            return
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is not None and rule.goes_to == CALLER and rule.no_receiver and name in ("error", "TODO", "fail"):
            state.note_raise()
            if not mentions(arguments.source, state.error_names()):
                state.note_unchained(node)
        elif rule is None and state.handler is not None and TELLS.search(name):
            state.note_error_use()
        super().visit_call(node, state)

    def _visit_stack(self, node: Node, receiver: str, arguments: Arguments, state: State) -> None:
        if arguments.positional and receiver_of(arguments.positional[0]) not in ("System.err", "System.out"):
            # Written into a text that the code goes on to use.
            state.note_error_use()
            return
        # It prints the error and nothing about what the program was doing.
        rule = state.rules.find_call("", "printStackTrace", Arguments([], {}, ""))
        if rule is not None:
            # In `with(e) { printStackTrace(System.err) }` nothing stands before it.
            shown = [self._parts(node)[0].child(0)] if receiver else []
            state.report(node, "printStackTrace", rule, Arguments(shown, {}, receiver), False)

    def _visit_answer(self, node: Node, call: str, arguments: Arguments, state: State) -> None:
        """`call.respond(HttpStatusCode.NotFound, "...")`"""
        given = (*arguments.positional, *arguments.named.values())
        if not any(CODE_OF_ERROR.fullmatch(text_of(one)[:MAX_NAME]) for one in given):
            return
        others = [one for one in arguments.positional if not CODE_OF_ERROR.fullmatch(text_of(one)[:MAX_NAME])]
        shown = Arguments(others, arguments.named, arguments.source)
        self.note_told(shown, SHOWN, state)
        state.report(node, call, SHOWN, shown, False)

    def _visit_result(self, node: Node, state: State) -> None:
        """What is done with `runCatching { }`, which keeps the error until somebody asks for it."""
        names, now, above = [], node, state.above
        while above is not None and len(names) < MAX_CHAIN:
            if above.node.type == NAVIGATION and above.node.child(0) == now:
                names.append(text_of(above.node.child(above.node.child_count - 1)))
            elif above.node.type != CALL or above.node.child(0) != now:
                break
            now, above = above.node, above.above
        if above is None or any(name not in ONLY_GOOD for name in names):
            return
        if self._is_statement(now, above):
            words = NOBODY_ASKS
        elif WITHOUT_REASON & set(names) and not self._goes_on(now, above, state):
            words = REASON_LEFT_OUT
        else:
            return
        if state.facts.has_room(now.end_byte - now.start_byte):
            state.facts.suppressions.append(Suppression(line_of(node), text_of(now), state.function, words))

    def _is_statement(self, node: Node, above: Above) -> bool:
        """True for a line whose value nobody takes. The last one in a block can be what that gives back."""
        if above.node.type not in ("block", LAMBDA, "source_file"):
            return False
        if above.node.type == "source_file" or last_of(above.node, self.comment_types) != node:
            return True
        around = above.above.node.type if above.above is not None else ""
        return above.node.type == "block" and around in ("function_body", "for_statement", "while_statement")

    @staticmethod
    def _goes_on(node: Node, above: Above, state: State) -> bool:
        """True where the code raises an error of its own, or says by a name that it gives no reason."""
        if state.function is not None and OR_NULL.match(state.function.name):
            return True
        around = above.node
        if around.type != "binary_expression" or around.child_by_field_name("left") != node:
            return False
        other = around.child_by_field_name("right")
        return other.type == "throw_expression" or TELLS.search(text_of(other)[:MAX_SHOWN]) is not None

    # What a text says.

    def add_string(self, node: Node, message: Message) -> None:
        written: list[str] = []

        def put() -> None:
            text, last = "".join(written), 0
            written.clear()
            for found in SIMPLE.finditer(text):
                message.add_literal(text[last : found.start()])
                message.add_value(found[1] or found[2])
                last = found.end()
            message.add_literal(text[last:])

        for child in node.named_children:
            if child.type == "string_content":
                written.append(text_of(child))
                continue
            put()
            if child.type == "interpolation":
                inside = text_of(last_of(child, self.comment_types))
                if inside == "'$'":
                    message.add_literal("$")
                elif inside:
                    message.add_value(inside)
            else:
                sign = text_of(child)
                message.add_literal(sign[1] if sign in ('\\"', "\\$", "\\'") else " ")
        put()

    def values_in(self, node: Node) -> list[str]:
        return [] if node.type == LAMBDA else [text_of(node)]

    def _before(self, node: Node) -> Node | None:
        """What stands before the call in `"Order %d failed".format(id)` and `text.trimIndent()`."""
        called = self._parts(node)[0] if node.type == CALL else None
        if called is None or called.type != NAVIGATION:
            return None
        name, text = text_of(last_of(called, self.comment_types)), called.child(0)
        if name == "format" and text_of(text) in ("String", "MessageFormat", "java.lang.String"):
            return None
        return text if name in SAME_TEXT or name == "format" else None

    def _put_in(self, node: Node) -> list[str]:
        return self.telling_values(self.given(node).positional) if self.split(node)[1] == "format" else []

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        if depth > MAX_DEPTH:
            return False
        if node.type == LAMBDA:
            last = last_of(node, self.comment_types)
            return last is not None and self.holds_text(last, rules, depth + 1)
        before = self._before(node)
        if before is not None:
            return self.holds_text(before, rules, depth + 1)
        return super().holds_text(node, rules, depth)

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        inner = last_of(node, self.comment_types) if node.type == LAMBDA else self._before(node)
        if depth > MAX_DEPTH or inner is None or not self.holds_text(inner, rules, depth + 1):
            super().fill_message(node, message, rules, depth)
            return
        self.fill_message(inner, message, rules, depth + 1)
        message.values += self._put_in(node) if node.type == CALL else []
