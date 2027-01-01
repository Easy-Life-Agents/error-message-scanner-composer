"""Finds the text of a message that is held in a variable, a constant or a parameter.

Nothing is run. A name is followed to the texts written for it in the code,
and one that gets its value from anywhere else is left as not known.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from tree_sitter import Node

from ..linked import CALLED, INSIDE, MAX_LINKED_IN_FILE, Known, PassedOn, Step, Written
from ..model import MAX_NAME, FileFacts, Filled, Function, Handler, Message, Report
from ..rules import CallRule, Rules

if TYPE_CHECKING:
    from .base import Above, LanguagePack

GIVEN_BY_CALLER = "Its text is given by the code that calls this function."
WRITTEN_BY_CLASS = "Its text is written in the class of this error."
JUDGED_THERE = "Its text is judged where it is written."
TWO_PLACES = "Two files define this name, and the code does not say which one is meant."

# Names followed one after the other, and the texts kept for one message.
MAX_STEPS_DEEP = 6
MAX_TEXTS = 20
# The values kept for a text that other files can use.
MAX_VALUES = 5
MAX_TEXT = 2000
# The nodes looked at for one file. Real files need a small part of it.
MAX_LOOKS = 1_000_000
MAX_CANDIDATES = 5
# A code or the name of a translated text, such as `errors.save_failed`, and not the text.
KEY = re.compile(r"\w[\w.:/-]*\w")
KEY_SIGN = re.compile(r"[._:/-]")
CAPITALS = re.compile(r"[A-Z0-9_]+")
MESSAGE_NAME = re.compile(r"(?i)msg|message|text|reason|detail|description|error")
CODE_NAME = re.compile(r"(?i)(status|code|id|errno|type|kind|key|name|field|path|url|value)$")

BLOCKS = {
    "block", "statement_block", "compound_statement", "program", "module", "colon_block", "constructor_body",
    "switch_case", "switch_default", "switch_section", "switch_block_statement_group", "case_statement",
    "default_statement", "compilation_unit", "translation_unit", "statement_list", "source_file", "lambda_literal",
    "body_statement", "block_body", "then", "else",
}
PLAIN_BLOCKS = {"block", "statement_block", "compound_statement", "statement_list"}
# What stands between an assignment and its block when the assignment is always made.
PLAIN = {
    "expression_statement", "lexical_declaration", "variable_declaration", "local_variable_declaration",
    "export_statement", "with_statement", "synchronized_statement", "local_declaration_statement",
    "global_statement", "using_statement", "lock_statement", "assignment", "assignment_expression",
    "var_declaration", "const_declaration", "let_declaration", "var_spec_list",
}
TRIES = {"try_statement", "try_with_resources_statement", "try_expression", "begin"}
# What can have a `rescue` in Ruby.
CAN_RESCUE = {"begin", "body_statement"}
CATCHES = {"except_clause", "except_group_clause", "catch_clause", "catch_block"}
IFS = {"if_statement", "if_expression", "if", "unless", "elsif"}
# The first thing done in one of these is always done.
BEGUN = TRIES | {"do_statement"}
SWITCHES = {
    "switch_body", "switch_block", "expression_switch_statement", "type_switch_statement", "select_statement",
    "when_expression", "case", "match_block",
}
# A case that ends by itself, without a word for it.
CASES = {"switch_rule", "expression_case", "type_case", "default_case", "communication_case", "when_entry", "when",
         "else", "match_arm"}
# What stands before a name that belongs to the class the code is in.
# Among how many of its first parts the name of such a class is looked for.
FIRST_WORDS = 12
# The two halves of a class in Objective-C.
OBJECT_CLASSES = frozenset({"class_interface", "class_implementation"})
OWN = {"self", "cls", "this", "$this", "static"}
# What stands before a call whose answer comes later.
WAITED = {"await", "await_expression"}
LOOPS = {
    "for_statement", "while_statement", "do_statement", "for_in_statement", "enhanced_for_statement",
    "foreach_statement", "for_range_loop", "for_expression", "while_expression", "loop_expression",
    "while", "until", "for", "while_modifier", "until_modifier",
    "do_block",
}
LEAVES = {
    "return_statement", "raise_statement", "throw_statement", "throw_expression", "exit_statement", "return_expression",
    "return",
}
JUMPS = {"break_statement", "continue_statement", "break", "next", "break_expression", "continue_expression"}
ENDS_CASE = LEAVES | JUMPS
# Blocks inside each other that are looked into for the last statement.
MAX_BLOCKS = 20


@dataclass(slots=True)
class Set:
    """One place that gives a name its value. `value` is None when that is not an expression."""

    name: str
    node: Node
    value: Node | None
    above: Above | None
    # What the name belongs to, for a function's own copy of a variable from outside it.
    home: tuple[int, str] | None = None


@dataclass
class Names:
    """The names a file gives a value to."""

    # The node a name belongs to and the name, with whether it is a parameter.
    declared: dict[tuple[int, str], bool] = field(default_factory=dict)
    sets: list[Set] = field(default_factory=list)
    # Constants and properties, by class and name.
    members: dict[tuple[str, str], list[Set]] = field(default_factory=lambda: defaultdict(list))
    # Functions by their node, with their class. None for one that cannot be called by its name.
    functions: dict[int, tuple[Function, str | None]] = field(default_factory=dict)
    # Names that stand for a function, by the node they belong to, with where that function is written.
    local: dict[tuple[int, str], str] = field(default_factory=dict)
    # Names that a function uses from outside it: `global` for one of the whole file, or `outer`.
    outside: dict[tuple[int, str], str] = field(default_factory=dict)
    # Values given to a part of an object, such as `MESSAGES.failed = '...'`, by the name of the object.
    changed: list[tuple[str, Set]] = field(default_factory=list)
    # The functions that can change a variable they are given, with its place, and the variables given to any.
    changing: set[tuple[str, int]] = field(default_factory=set)
    given: list[tuple[str, int, Node, Above | None]] = field(default_factory=list)

    # What each function gives back, by its node: the value, the statement and what is around that.
    returned: dict[int, list[tuple[Node, Node, Above]]] = field(default_factory=lambda: defaultdict(list))

    def function_home(self, name: str, above: Above | None) -> str | None:
        """Where the function called `name` here is written: empty for one of a file, None for a mere variable."""
        for node in above.nodes() if above is not None else ():
            if (node.id, name) in self.declared:
                return None if self.declared[node.id, name] else self.local.get((node.id, name))
        return ""

    def is_local(self, name: str, above: Above | None, root: int) -> bool:
        """True when a name is a variable or a parameter of a function or a block here."""
        around = above.nodes() if above is not None else ()
        return any((node.id, name) in self.declared and node.id != root for node in around)

    def declare(self, home: Node, name: str, parameter: bool = False) -> None:
        if 0 < len(name) <= MAX_NAME and (home.id, name) not in self.outside:
            self.declared.setdefault((home.id, name), parameter)

    def put(self, name: str, node: Node, value: Node | None, above: Above | None) -> None:
        if 0 < len(name) <= MAX_NAME:
            self.sets.append(Set(name, node, value, above))

    def put_member(self, owner: str, name: str, node: Node, value: Node | None, above: Above | None) -> None:
        """A constant of the file, or a constant or property of a class."""
        if len(owner) <= MAX_NAME and 0 < len(name) <= MAX_NAME:
            self.members[owner, name].append(Set(name, node, value, above))

    def put_part(self, owner: str, name: str, node: Node, value: Node | None, above: Above | None) -> None:
        if len(owner) <= MAX_NAME and 0 < len(name) <= MAX_NAME:
            self.changed.append((owner, Set(name, node, value, above)))

    def put_copy(self, scope: Node, name: str, value: Node, above: Above | None) -> None:
        """A variable that a function is given a copy of when it is made. `above` is around the function."""
        if 0 < len(name) <= MAX_NAME:
            self.declare(scope, name)
            self.sets.append(Set(name, value, value, above, (scope.id, name)))


@dataclass
class Held:
    """A report whose text is not in the call itself."""

    report: Report
    node: Node
    # The arguments that may hold the text, the likeliest first.
    offered: list[Node]
    rule: CallRule
    above: Above | None
    # Values the call gives beside the text.
    beside: list[str]
    owners: list[Handler]
    # True for a call that is only a report when it has a text.
    dropped: bool
    # True for an error whose class this program knows nothing about.
    raised: bool


@dataclass
class Valued:
    """A report whose text is in the call, with values put into it."""

    report: Report
    node: Node
    # The text, and what is given beside it.
    given: list[Node]
    above: Above | None


@dataclass
class Found:
    texts: list[Written] = field(default_factory=list)
    # False when it can also hold something that is not known.
    whole: bool = True
    parameters: list[tuple[int, str]] = field(default_factory=list)
    # True when a name in it is defined in two files.
    unsure: bool = False

    def add(self, other: Found) -> None:
        self.texts += [text for text in other.texts if text not in self.texts][: MAX_TEXTS - len(self.texts)]
        self.whole = self.whole and other.whole
        self.unsure = self.unsure or other.unsure
        self.parameters += [p for p in other.parameters if p not in self.parameters]


def unknown() -> Found:
    return Found(whole=False)


def is_key(text: str) -> bool:
    """True for a code or the name of a translated text."""
    if CAPITALS.fullmatch(text):
        return True
    return bool(KEY.fullmatch(text)) and KEY_SIGN.search(text, 1, len(text) - 1) is not None


def text_of(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def class_name(above: Above | None) -> str:
    owner = above.owner if above is not None else None
    return text_of(name_node(owner)) if owner is not None else ""


def name_node(owner: Node) -> Node | None:
    """The name of a class. Objective-C writes it first and calls it nothing."""
    if owner.type in OBJECT_CLASSES:
        # It stands near the start. A list of all the methods would be made again for each of them.
        first = (owner.child(place) for place in range(min(owner.child_count, FIRST_WORDS)))
        return next((c for c in first if c is not None and c.type == "identifier"), None)
    if owner.type == "impl_item":
        # `impl<T> Shop<T>` in Rust.
        kind = owner.child_by_field_name("type")
        while kind is not None and kind.type in ("generic_type", "scoped_type_identifier"):
            kind = kind.child_by_field_name("type") or kind.child_by_field_name("name")
        return kind
    name = owner.child_by_field_name("name")
    # `class Shop::Order` in Ruby.
    return name.child_by_field_name("name") if name is not None and name.type == "scope_resolution" else name


class _LookedEnough(Exception):  # noqa: N818 - it ends the search and is no error
    """A file made to keep the search busy."""


class Follower:
    def __init__(self, pack: LanguagePack, facts: FileFacts, rules: Rules) -> None:
        self.pack, self.facts, self.rules = pack, facts, rules
        self.names: Names = facts.names
        self.links = facts.links
        self.looks = 0
        self.by_home: dict[tuple[int, str], list[Set]] = defaultdict(list)
        # What a function's own copies of variables from outside it hold at first.
        self.copied: dict[tuple[int, str], list[Set]] = defaultdict(list)
        self.known = rules.known
        self.endings: dict[int, str] = {}
        # The functions of this file by class, name and number of parameters.
        self.written: dict[tuple[str, str, int | None], list[int]] = defaultdict(list)
        for place, (function, owner) in self.names.functions.items():
            if owner is not None:
                for count in function.counts:
                    self.written[owner, function.name, count].append(place)
        # What each of them gives back, once that was asked. None while it is being looked for.
        self.given_back: dict[int, Found | None] = {}

    def look(self, count: int = 1) -> None:
        self.looks += count
        if self.looks > MAX_LOOKS:
            raise _LookedEnough

    def run(self) -> None:
        texts: dict[int, Found | None] = {}
        try:
            self._place_sets()
            if self.known is None:
                self._export()
                # What this file defines itself is known before the others are read.
                self.known = Known(self.pack.finds_by)
                self.known.add(self.rules.path, self.links)
                self._export_returned()
            for place, held in enumerate(self.facts.held):
                texts[place] = self._search(held)
        except _LookedEnough:
            # The messages not reached stay not judged, which the report says of each.
            texts.update((place, unknown()) for place in range(len(texts), len(self.facts.held)))
        places = {id(report): place for place, report in enumerate(self.facts.reports)}
        for place, held in enumerate(self.facts.held):
            if texts[place] is not None:
                self._settle(held, texts[place], places)
        try:
            for valued in self.facts.valued:
                self._fill(valued)
        except _LookedEnough:  # error-scan: ok the texts not reached are only not shown
            return

    def _place_sets(self) -> None:
        """Puts each value with the variable, the constant or the property that it is given to."""
        names, root = self.names, self.facts.root.id
        for function, place, node, above in names.given:
            if (function, place) in names.changing:
                names.sets.append(Set(text_of(node), node, None, above))
        noted = {(one.name, one.node.id) for (owner, _), sets in names.members.items() if not owner for one in sets}
        for one in names.sets:
            if one.home is not None:
                self.copied[one.home].append(one)
                continue
            home = self.home(one.name, one.above)
            if home is not None:
                self.by_home[home].append(one)
                if home[0] == root and ("", one.name) in names.members and (one.name, one.node.id) not in noted:
                    names.members["", one.name].append(one)
            elif self.pack.bare_is_member and (around := self.pack.class_around(one.above)):
                # A field, which is set without saying so.
                names.members[around, one.name].append(one)
        for owner, one in names.changed:
            home = self.home(owner, one.above)
            if owner in self.links.classes and (home is None or home[0] == root):
                names.members[owner, one.name].append(one)

    # What a name can hold.

    def home(self, name: str, above: Above | None) -> tuple[int, str] | None:
        """The function or block that a name belongs to where it is used."""
        for node in above.nodes() if above is not None else ():
            self.look()
            outside = self.names.outside.get((node.id, name))
            if outside == "global":
                whole = self.facts.root.id, name
                return whole if whole in self.names.declared else None
            if (node.id, name) in self.names.declared:
                return node.id, name
            if outside is None and self.pack.hides(node, name):
                return None
        return None

    def texts(self, node: Node, above: Above | None, use: Node, depth: int = 0) -> Found:
        # A long text takes longer to read.
        self.look(1 + (node.end_byte - node.start_byte) // 100)
        if depth > MAX_STEPS_DEEP:
            return unknown()
        if self.pack.is_nothing(node):
            return Found()
        message = Message()
        self.pack.fill_message(node, message, self.rules)
        literal = message.literal.strip()
        if literal:
            if is_key(literal):
                return unknown()
            line = node.start_point[0] + 1
            values = tuple(value[:MAX_NAME] for value in message.values[:MAX_TEXTS])
            return Found([Written(message.text[:MAX_TEXT], message.literal[:MAX_TEXT], values, line)])
        choices = self.pack.choices(node, self.rules)
        if choices is not None:
            found = Found()
            for choice in choices[0]:
                found.add(self.texts(choice, above, use, depth + 1))
            if choices[1]:
                found.texts = [replace(t, values=(*t.values, *choices[1])) for t in found.texts]
            return found
        if node.type in WAITED and node.named_child_count:
            return self.texts(node.named_children[0], above, use, depth + 1)
        reference = self.pack.reference(node)
        if reference is None:
            return self._call(node, above, depth)
        owner, name = reference
        if not owner:
            home = self.home(name, above)
            if home is not None:
                return self._variable(home, use, above, depth)
            if name.startswith("$"):
                # A variable of PHP belongs to its function, unlike a constant.
                return unknown()
            if self.pack.may_call(name):
                return self._call(node, above, depth)
            if self.pack.bare_is_member:
                found = self._member(self.pack.class_around(above), name)
                if found is not None:
                    return found
        of = self.pack.owner_name(owner, above) if owner else self.pack.bare_owner(above)
        if owner and of == owner and (home := self.home(owner, above)) is not None and home[0] != self.facts.root.id:
            # A variable or a parameter, whatever else has that name.
            return unknown()
        return self._elsewhere(of, name) if of is not None else unknown()

    def _elsewhere(self, owner: str, name: str) -> Found:
        """What a name can hold that is not a variable here. It is asked for again once the other files are known."""
        found = self._member(owner, name)
        if found is None:
            if len(name) <= MAX_NAME and self.links.has_room(owner, name):
                self.links.asked.add((owner, name))
            return Found(whole=False, unsure=self.known is not None and self.known.unsure)
        return found

    def _call(self, node: Node, above: Above | None, depth: int) -> Found:
        """The texts that the function called gives back."""
        called = self.pack.called(node)
        if called is None or not 0 < len(called[1]) <= MAX_NAME:
            return unknown()
        receiver, name, count = called
        meant = self.pack.meant(self.facts, above, receiver, name, count)
        if meant is None:
            return unknown()
        owner, arity = meant
        here = self.written.get((owner, name, arity), ())
        if len(here) == 1:
            return self._given_back(here[0], depth)
        return self._elsewhere(owner, name + CALLED) if not here and not owner.startswith(INSIDE) else unknown()

    def _given_back(self, function: int, depth: int = 0) -> Found:
        """The texts a function of this file gives back. What depends on what it was given is not known."""
        if function not in self.given_back:
            self.given_back[function] = None
            found = Found()
            for value, statement, above in self.names.returned.get(function, ())[: MAX_TEXTS + 1]:
                found.add(self.texts(value, above, statement, depth + 1))
            # One word is more often a name or a kind of thing than what somebody reads.
            texts = [text for text in found.texts if " " in text.literal.strip()]
            whole = found.whole and not found.parameters and len(texts) == len(found.texts)
            if any(name not in OWN for name in self.names.functions[function][0].parameters):
                texts = [
                    replace(text, needs_caller=bool(text.values or self.pack.placeholders(text.literal)))
                    if not text.needs_caller else text
                    for text in texts
                ]
            self.given_back[function] = Found(texts, whole)
        found = self.given_back[function]
        return Found(list(found.texts), found.whole) if found is not None else unknown()

    def _member(self, owner: str, name: str) -> Found | None:
        found = self.known.texts(self.rules.path, owner, name) if self.known is not None else None
        return Found(list(found[0]), found[1]) if found is not None else None

    def _variable(self, home: tuple[int, str], use: Node, above: Above | None, depth: int) -> Found:
        found = Found()
        reaching, start = self._reaching(self.by_home[home], use, above, home[0])
        if start and home in self.copied:
            reaching = self.copied[home] + reaching
        for one in reaching:
            if one.value is None:
                found.add(unknown())
            else:
                found.add(self.texts(one.value, one.above, one.node, depth + 1))
        if start and self.names.declared[home]:
            found.add(Found(parameters=[home]))
        return found

    def _reaching(self, sets: list[Set], use: Node, above: Above | None, home: int) -> tuple[list[Set], bool]:
        """The places that can have set a name when it is used, and whether its first value may still be there."""
        scope = above.scope if above is not None else None
        if any((one.above.scope if one.above else None) != scope for one in sets):
            # Set in one function and used in another: when each of them runs is not known.
            return sets[: MAX_TEXTS + 1], True
        if not sets:
            return [], True
        path: dict[int, Node] = {}
        child = use
        for node in above.nodes() if above is not None else ():
            self.look()
            path[node.id] = child
            child = node
            if node == scope:
                break
        always = -1
        may: list[tuple[Set, bool, int]] = []
        for one in sets:
            meets, side, between = self._meets(one, path)
            if meets is None:
                continue
            before = one.node.end_byte <= use.start_byte
            if before and meets.type in BLOCKS and self._is_plain(between, one):
                always = max(always, one.node.start_byte)
            other = path[meets.id]
            if before and meets.type in BLOCKS and side.type in IFS and self._settles(side, sets):
                always = max(always, side.start_byte)
            direct = before and not self._apart(meets, side, other, between)
            may.append((one, direct, self._loop_around(meets, above, scope, home)))
        reaching = [
            one for one, direct, loop in may
            if (direct and one.node.start_byte >= always) or (loop >= 0 and always < loop)
        ]
        return reaching, always < 0

    def _meets(self, one: Set, path: dict[int, Node]) -> tuple[Node | None, Node, list[Node]]:
        """The nearest node around both a place that sets a name and its use, and what stands between."""
        side, between = one.node, []
        for node in one.above.nodes() if one.above is not None else ():
            self.look()
            if node.id in path:
                return node, side, between
            between.append(node)
            side = node
        return None, side, between

    def _is_plain(self, between: list[Node], one: Set) -> bool:
        """True when nothing decides whether a name is set. `between` goes from the inside out."""
        begun = False
        for i, node in enumerate(between):
            if node.type in PLAIN_BLOCKS:
                around = between[i + 1].type if i + 1 < len(between) else ""
                begun = around in BEGUN and self._is_first(node, one)
                if not begun and around and around not in PLAIN and around not in PLAIN_BLOCKS:
                    return False
            elif node.type not in PLAIN and not (begun and node.type in BEGUN):
                return False
        return True

    def _is_first(self, block: Node, one: Set) -> bool:
        """True when a block begins with giving a name its text, before anything in it can fail."""
        if one.value is None or one.value.type not in self.pack.string_types:
            return False
        for place in range(block.named_child_count):
            self.look()
            child = block.named_child(place)
            if child.type not in self.pack.comment_types:
                return child.start_byte <= one.node.start_byte < child.end_byte
        return False

    def _apart(self, meets: Node, side: Node, other: Node, between: list[Node]) -> bool:
        """True when the code that sets the name never goes on to the code that uses it."""
        if meets.type in IFS and side != other:
            condition = meets.child_by_field_name("condition")
            if condition not in (side, other):
                return True
        if meets.type in SWITCHES and side != other and (side.type in CASES or self._ends(side, ENDS_CASE)):
            return True
        if meets.type in TRIES or self._rescues(meets):
            return False
        for i, node in enumerate(between):
            ending = self._ending(node)
            if ending in LEAVES:
                left = True
            elif ending in JUMPS:
                # Leaving a loop that does not hold the use goes on to it.
                left = not any(
                    n.type in LOOPS or (n.type in SWITCHES and ending == "break_statement") for n in between[i + 1 :]
                )
            else:
                continue
            if left and not self._is_caught(between[i:]):
                return True
        return False

    def _parts(self, node: Node) -> list[Node]:
        """What stands in a node. A block can hold very much, and each part of it counts."""
        self.look(node.named_child_count)
        return node.named_children

    def _rescues(self, node: Node) -> bool:
        return node.type in CAN_RESCUE and any(part.type == "rescue" for part in self._parts(node))

    def _is_caught(self, between: list[Node]) -> bool:
        """True inside a `try` with a catch: an error there goes on after it, whatever its last line does."""
        return any(map(self._rescues, between[1:])) or any(
            outer.type in TRIES and inner.type in PLAIN_BLOCKS and any(c.type in CATCHES for c in self._parts(outer))
            for inner, outer in zip(between, between[1:], strict=False)
        )

    def _ending(self, block: Node) -> str:
        """The kind of statement a block ends with when that leaves the code after it, or an empty text."""
        self.look()
        if block.id not in self.endings:
            self.endings[block.id] = self._find_ending(block)
        return self.endings[block.id]

    def _find_ending(self, block: Node) -> str:
        for _ in range(MAX_BLOCKS):
            self.look()
            if self.pack.raises(block):
                return "raise_statement"
            if block.type in ENDS_CASE:
                # `break outer` and `break 2` go further than the loop around them.
                return "" if block.type in JUMPS and block.named_child_count else block.type
            if block.type not in BLOCKS and block.type not in ("else_clause", "expression_statement"):
                return ""
            last = next((c for c in reversed(self._parts(block)) if c.type not in self.pack.comment_types), None)
            if last is None:
                return ""
            block = last
        return ""

    def _ends(self, block: Node, kinds: set[str]) -> bool:
        """True when a block, or a statement without one, leaves the code after it."""
        return self._ending(block) in kinds

    def _settles(self, choice: Node, sets: list[Set], depth: int = 0) -> bool:
        """True when each branch of an `if` with an `else` sets the name or leaves."""
        branches, ends_in_else, waiting = [], False, [choice]
        while waiting:
            node = waiting.pop()
            self.look()
            if node.type == "if_expression":
                # Kotlin gives its branches no names.
                test, other = self.pack.test_of(node)
                aside = (test, other)
                parts = [c for c in self._parts(node) if c not in aside and c.type not in self.pack.comment_types]
                branches += parts[:1]
                if other is not None and other.type == "else_clause":
                    other = next(iter(other.named_children[-1:]), other)
                if other is not None and other.type == "if_expression":
                    waiting.append(other)
                elif other is not None:
                    ends_in_else = True
                    branches.append(other)
                continue
            first = node.child_by_field_name("consequence") or node.child_by_field_name("body")
            if first is not None and node.type != "else_clause":
                branches.append(first)
            for other in node.children_by_field_name("alternative"):
                if other.type == "else_clause":
                    other = other.child_by_field_name("body") or next(iter(other.named_children[-1:]), other)
                    if other.type != "if_statement":
                        ends_in_else = True
                        branches.append(other)
                        continue
                if other.type in ("if_statement", "elif_clause", "else_if_clause", "elsif"):
                    waiting.append(other)
                else:
                    ends_in_else = True
                    branches.append(other)
        return ends_in_else and all(
            self._ends(branch, LEAVES)
            or any(self._sets_always(one, branch) for one in sets)
            or (
                depth < MAX_STEPS_DEEP and branch.type in PLAIN_BLOCKS
                and any(c.type in IFS and self._settles(c, sets, depth + 1) for c in self._parts(branch))
            )
            for branch in branches
        )

    def _sets_always(self, one: Set, branch: Node) -> bool:
        self.look()
        if not branch.start_byte <= one.node.start_byte < branch.end_byte:
            return False
        between = []
        for node in one.above.nodes() if one.above is not None else ():
            self.look()
            if node == branch:
                return branch.type in BLOCKS and self._is_plain(between, one) or not between
            between.append(node)
        return False

    def _loop_around(self, meets: Node, above: Above | None, scope: Node | None, home: int) -> int:
        """Where the outermost loop around a node starts, or -1: what is set late in it is there the next time.

        A name that belongs to `home` is a new one each time that is run.
        """
        start, inside = -1, False
        for node in above.nodes() if above is not None else ():
            self.look()
            inside = inside or node == meets
            if node.id == home:
                break
            if inside and node.type in LOOPS:
                start = node.start_byte
            if node == scope:
                break
        return start

    # What other files can use.

    def _export(self) -> None:
        texts = self.links.texts
        # A constant may be made of another one in this file, which is known once that one is read.
        for (owner, name), sets in self.names.members.items():
            if len(sets) > MAX_TEXTS or not self.links.has_room(owner, name):
                continue
            found = Found()
            for one in sets if owner else self._last_sets(sets):
                found.add(unknown() if one.value is None else self.texts(one.value, one.above, one.node))
            # A few values say as much as all of them: that there is one.
            kept = [replace(text, values=text.values[:MAX_VALUES]) for text in found.texts]
            size = sum(text.size for text in kept)
            if self.links.size + size > MAX_LINKED_IN_FILE:
                continue
            self.links.size += size
            judged = (owner, name) in self.facts.judged
            accepted = self.facts.accepted
            texts[owner, name] = (
                tuple(replace(t, judged=judged, accepted=t.line in accepted) for t in kept),
                found.whole and not found.parameters,
            )
        self.links.asked.clear()

    def _export_returned(self) -> None:
        """Keeps what each function gives back for the other files, when it is a text."""
        asked, by_name = set(self.links.asked), {}
        for (owner, name, _), places in self.written.items():
            if not owner.startswith(INSIDE):
                # One that can be called in more than one way stands here more than once.
                by_name.setdefault((owner, name + CALLED), {}).update(dict.fromkeys(places))
        for key, places in by_name.items():
            if not any(place in self.names.returned for place in places):
                continue
            if len(places) > 1:
                # Two of one name that differ in what they are given.
                if self.links.has_room(*key):
                    self.links.texts[key] = (), False
                continue
            found = self._given_back(next(iter(places)))
            kept = tuple(
                replace(t, values=t.values[:MAX_VALUES], accepted=t.line in self.facts.accepted) for t in found.texts
            )
            size = sum(text.size for text in kept)
            if not kept or self.links.size + size > MAX_LINKED_IN_FILE or not self.links.has_room(*key):
                continue
            self.links.size += size
            self.links.texts[key] = kept, found.whole
        self.links.asked.clear()
        self.links.asked |= asked

    def _last_sets(self, sets: list[Set]) -> list[Set]:
        """The values a constant of the file can have once the whole file has run."""
        root = {self.facts.root.id: self.facts.root}
        always = -1
        for one in sets:
            if one.above is not None and one.above.scope is None:
                meets, _, between = self._meets(one, root)
                if meets is not None and self._is_plain(between, one):
                    always = max(always, one.node.start_byte)
        return [
            one for one in sets
            if one.node.start_byte >= always or (one.above is not None and one.above.scope is not None)
        ]

    # What is found, put into the report.

    def _search(self, held: Held) -> Found | None:
        """The texts for a report. None when it is judged without them."""
        report = held.report
        if report.message is not None and report.message.literal.strip():
            self._note_class(report)
            return None
        names = set().union(*(h.error_names for h in report.handler.chain())) if report.handler else set()
        values = report.message.values if report.message is not None else []
        # It holds the text of the caught error, and maybe words as well.
        of_error = bool(values) and all(self.pack.mentions(value, names) for value in values)
        best = unknown()
        for place, node in enumerate(held.offered[:MAX_CANDIDATES]):
            found = self.texts(node, held.above, held.node)
            # What the caller put into it, maybe the whole cause, cannot be seen in the text that comes back.
            known = [text for text in found.texts if not text.needs_caller]
            found.texts, found.whole = known, found.whole and len(known) == len(found.texts)
            if node.type not in self.pack.string_types and not MESSAGE_NAME.search(text_of(node)[:MAX_NAME]) or place:
                # What an error is given can be a code or a name as well, and one word may be either.
                texts = [text for text in found.texts if " " in text.literal.strip()]
                found.whole = found.whole and len(texts) == len(found.texts)
                found.texts = texts
            parameters = [p for p in found.parameters if self._is_message(p[1], held)]
            found.whole = found.whole and len(parameters) == len(found.parameters)
            found.parameters = parameters
            if found.texts:
                return found
            if found.parameters and not best.parameters:
                found.unsure = found.unsure or best.unsure
                best = found
            best.unsure = best.unsure or found.unsure
        return None if of_error else best

    def _fill(self, valued: Valued) -> None:
        """Notes the texts that the values in a message can hold."""
        report = valued.report
        values, names = set(report.message.values[:MAX_TEXTS]), set()
        if report.handler is not None:
            names = set().union(*(h.error_names for h in report.handler.chain()))
        waiting = valued.given[:MAX_CANDIDATES][::-1]
        while waiting and values and len(report.filled) < MAX_TEXTS:
            node = waiting.pop()
            self.look()
            if node.end_byte - node.start_byte <= MAX_TEXT and node.type not in self.pack.string_types:
                value = text_of(node)
                if value in values and not self.pack.mentions(value, names):
                    values.discard(value)
                    self._note_filled(report, value, self.texts(node, valued.above, valued.node))
                    continue
            waiting += reversed(self._parts(node))

    def _note_filled(self, report: Report, value: str, found: Found) -> None:
        for text in found.texts[: MAX_TEXTS - len(report.filled)]:
            # One word says what kind of thing it is, and no more.
            if " " in text.literal.strip() and self.facts.has_room(len(text.text) + len(value)):
                report.filled.append(Filled(value[:MAX_NAME], text.text, text.literal, text.path, text.line))

    @staticmethod
    def _is_message(name: str, held: Held) -> bool:
        """An error is often given the item it is about, so there the name has to say that it is a text."""
        return bool(MESSAGE_NAME.search(name)) or not (held.raised or CODE_NAME.search(name))

    def _settle(self, held: Held, found: Found, places: dict[int, int]) -> None:
        report, facts = held.report, self.facts
        for home, name in found.parameters:
            self._note_passed(home, name, held)
        reports = []
        for text in found.texts:
            if not facts.has_room(len(report.source) + len(text.text)):
                break
            message = Message()
            message.text, message.literal, message.values = text.text, text.literal, [*text.values, *held.beside]
            if held.rule.placeholders:
                message.values += self.pack.placeholders(text.literal)
            here = not text.path and text.line == report.line
            reports.append(
                replace(
                    report, message=message, written=None if here else (text.path, text.line),
                    reason=JUDGED_THERE if text.judged else None, scored=report.scored and not text.judged,
                    accepted=text.accepted,
                )
            )
        if not reports and report.passes:
            # The function it calls is listed as one whose text is not known.
            report.listed = False
        if not reports or (not found.whole and not held.dropped and not report.passes):
            reports.append(report)
            if found.parameters:
                report.reason = GIVEN_BY_CALLER
            elif not found.texts:
                self._note_class(report)
                if report.reason is None and found.unsure:
                    report.reason = TWO_PLACES
        elif found.parameters and not held.dropped:
            reports.append(replace(report, reason=GIVEN_BY_CALLER))
        if held.dropped:
            if found.texts:
                facts.reports += reports
                for handler in held.owners:
                    handler.reports += reports
        else:
            # The report itself has its place among the others already.
            facts.reports[places[id(report)]] = reports[0]
            facts.reports += reports[1:]
        for extra in reports[1:]:
            extra.again = True

    def _note_class(self, report: Report) -> None:
        kind, _, name = report.call.rpartition(" ")
        if kind not in ("raise", "throw", "new") or self.known is None:
            return
        name = report.made_by or name
        place = self.known.error(self.rules.path, name)
        if place is not None:
            report.reason, report.written = WRITTEN_BY_CLASS, place
        elif self.rules.known is None and len(name) <= MAX_NAME and self.links.has_room(name):
            self.links.raised.add(name)

    def _note_passed(self, home: int, name: str, held: Held) -> None:
        function, owner = self.names.functions.get(home, (None, None))
        if function is None or owner is None or name not in function.positions or not held.report.listed:
            return
        if self.pack.is_quiet(function.name):
            return
        report = held.report
        step = Step(
            self.rules.path, report.line, function.name, " ".join(report.source[:MAX_TEXT].split())[:MAX_NAME],
            report.leads_to, "" if report.leads_to else report.goes_to,
        )
        for count in function.counts:
            steps = self.links.steps.setdefault((owner, function.name, count), [])
            if len(steps) < MAX_TEXTS and step not in steps:
                steps.append(step)
            self.links.passed_on.add(
                PassedOn(
                    owner, function.name, count, function.positions[name], name.lstrip("$"),
                    held.report.goes_to, held.rule.has_cause,
                )
            )
