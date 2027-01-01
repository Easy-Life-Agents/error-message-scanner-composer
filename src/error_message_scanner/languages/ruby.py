from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import replace

import tree_sitter_ruby
from tree_sitter import Node

from ..linked import OR_OUTSIDE
from ..model import LOG, MAX_NAME, SCREEN, FileFacts, Function, Handler, Message, Suppression
from ..rules import CallRule, Rules
from ..words import LEFT_IN_ENSURE, THREAD_KEPT_QUIET
from .base import (
    CONSTRAINT,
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
from .follow import MESSAGE_NAME, Names, class_name

BROAD = {"StandardError", "Exception"}
# Errors of the language and its own libraries, whose text is technical.
TECHNICAL = re.compile(
    r"(?:::)?(?:(?:Standard|Runtime|Argument|Type|Name|NoMethod|Index|Key|Range|IO|EOF|Encoding|Frozen|Regexp|Script|"
    r"Load|Syntax|System|Security|SystemStack|Fiber|Thread|LocalJump|FloatDomain|ZeroDivision|NotImplemented|NoMemory|"
    r"Socket|UncaughtThrow|ClosedQueue)Error|Exception|SignalException|"
    r"(?:Errno|IO|Net|OpenSSL|JSON|YAML|Psych|URI|Timeout|Zlib|CSV|Encoding|Gem|ActiveRecord|PG|Mysql2|SQLite3|Redis|"
    r"Faraday|HTTP|Date)::[\w:]+)"
)
# What these say is that the work is done already, or that somebody asked to stop.
NO_FAILURE = re.compile(
    r"(?:::)?(?:Interrupt|SystemExit|StopIteration|Errno::(?:EEXIST|ESRCH|ECHILD)|IO::(?:EAGAIN)?Wait(?:Read|Writ)able)"
)
CONSTANTS = {"constant", "scope_resolution"}
DOTTED = re.compile(r"[A-Z]\w*(?:\.[A-Z]\w*)*")
CONSTANT = re.compile(r"(?:::)?[A-Z]\w*(?:::[A-Z]\w*)*")
LOCAL = re.compile(r"[a-z_]\w*[?!]?")
VARIABLES = {"identifier", "instance_variable", "global_variable", "class_variable"}
MEMBERS = {"instance_variable", "class_variable"}
ERROR_CLASS = re.compile(r"(?:Error|Exception|Failure)$")
METHODS = frozenset({"method", "singleton_method"})
BLOCKS = {"block", "do_block"}
# What the value of a block of code comes from, by what is around it.
HOLDERS = {"body_statement", "then", "else", "begin", "block_body", "parenthesized_statements", "ensure"}
NOT_LAST = {"comment", "ensure", "rescue", "else", "heredoc_body", "exception_variable"}
CHOOSE = {"if", "unless", "elsif", "conditional"}
MAX_TAILS = 50
MAX_SAID = 300
# Questions about a text, where an error is the answer.
ASKS = re.compile(
    r"(?:Kernel\.)?(?:Integer|Float|Rational|Complex|BigDecimal)\(|"
    r"(?:Date|Time|DateTime|Time\.zone|IPAddr|URI)\.(?:parse|iso8601|strptime|xmlschema|rfc\d+|httpdate|"
    r"new)\b"
)
RAISES = {"raise", "fail"}
MAKES = {"new", "exception"}
# Calls that give back the text they are made on.
SAME_TEXT = frozenset(
    "freeze strip lstrip rstrip squish strip_heredoc chomp to_s to_str dup html_safe b encode force_encoding red "
    "yellow bold light_red colorize color concat prepend capitalize downcase upcase gsub sub tr squeeze undent "
    "unindent dedent".split()
)
LINES_JOINED = {"join"}
TRANSLATES = {"t", "translate", "l"}
# Calls and values that tell somebody, by their names.
TELLS = re.compile(
    r"(?i)error|(?<![a-z])errs?(?![a-z])|fail|fatal|warn|abort|panic|report|notif|crash|not_?found|forbidden|unauthori[sz]ed|bad_request|"
    r"invalid|render_[45]|alert|halt|deny|denied"
)
SAYS = re.compile(r"(?i):?\"?(?:\w*_)?(?:errors?|fail(?:ed|ure)?|invalid)\"?:?")
# A text that is given back in place of an answer.
SAID = re.compile(
    r"(?i)\b(?:errors?|fail(?:ed|ure)?|illegal|invalid|unable|cannot|can't|couldn't|(?:could|did|does|was|is) not|"
    r"not (?:found|available))\b"
)
STATUS = re.compile(
    r"[45]\d\d|[\"']?:?(?:bad_|not_|un|forbidden|conflict|gone|internal_|service_|too_many|payment_|method_not|request_"
    r"|precondition|length_|payload_|content_too|expectation|locked|failed_|gateway_)\w*[\"']?"
)
ANSWERS = {"render", "respond_with", "head"}
GOES_ON = {"redirect_to", "redirect_back", "redirect_back_or_to"}
# The parts of an answer that hold what it says. The first are only used for errors.
ERROR_PART = re.compile(r"(?i)errors?|error_?message|alert")
TEXT_PART = re.compile(r"(?i)errors?|error_?message|alert|message|msg|detail|details|reason|description|title|text")
# A backtrace after the message is not one more message.
TRACE = re.compile(r"\b(?:backtrace|full_message|set_backtrace|caller)\b")
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True)
SIGNS = re.compile(r"%\{\w+\}|%<\w+>")
LINE_START = re.compile(r"\n[ \t]+")
# How far around its first line the lines of a text are looked for.
MAX_AROUND = 12
MAX_BESIDE = 40
OWN_TEXT = {"message", "to_s", "detailed_message"}
MADE = "made"


def _name(node: Node | None) -> str:
    """The name of a constant with the modules before it, as the other files know it."""
    return "".join(text_of(node).split()).removeprefix("::").replace("::", ".")


def _key(node: Node | None) -> str:
    return text_of(node).strip(":\"'")


class RubyPack(LanguagePack):
    name = "Ruby"
    extensions = (".rb", ".rake", ".gemspec", ".ru", ".podspec", ".jbuilder", ".thor", ".rbw")
    rule_pack = "ruby"
    finds_by = "constant"
    class_types = frozenset({"class", "module"})
    function_types = METHODS
    scope_types = METHODS | {"lambda"}
    keeps_inside = False
    string_types = frozenset({"string", "chained_string", "heredoc_beginning"})
    noted_types = frozenset(
        {
            "class", "module", "assignment", "operator_assignment", "exception_variable", "for", "block_parameters",
            "call",
        }
    )
    spread_types = frozenset({"splat_argument"})
    nesting_types = frozenset({"argument_list", "assignment", "rescue_modifier"})
    handler_type = "rescue"
    placeholders = staticmethod(SIGNS.findall)

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_ruby.language()

    # Names.

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        listed = node.child_by_field_name("parameters")
        names = [text_of(self._name_of(c)) for c in listed.named_children] if listed is not None else []
        return Function(text_of(node.child_by_field_name("name")), [name for name in names if name])

    @staticmethod
    def _name_of(parameter: Node) -> Node | None:
        return parameter if parameter.type == "identifier" else parameter.child_by_field_name("name")

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        names, positions, at = [], {}, 0
        for child in listed.named_children if listed is not None else ():
            if child.type == "destructured_parameter":
                names += self._names_in(child)
            name = text_of(self._name_of(child))
            if child.type in ("splat_parameter", "forward_parameter"):
                at = None
            elif child.type == "keyword_parameter":
                positions[name] = None
            elif child.type in ("identifier", "optional_parameter", "destructured_parameter"):
                if name:
                    positions[name] = at
                at = at + 1 if at is not None else None
            if name:
                names.append(name)
        return names, positions, None

    @staticmethod
    def _names_in(node: Node) -> list[str]:
        """The names in the parameters of a block or on the left of an assignment, also those in brackets."""
        names, waiting = [], [node]
        while waiting and len(names) < MAX_NAME:
            part = waiting.pop()
            if part.type == "identifier":
                names.append(text_of(part))
            elif part.type in ("optional_parameter", "keyword_parameter", "splat_parameter", "hash_splat_parameter",
                               "block_parameter"):
                waiting += filter(None, [part.child_by_field_name("name")])
            elif part.type not in ("call", "element_reference"):
                waiting += part.named_children
        return names

    def note(self, node: Node, state: State) -> None:
        if not node.is_named:
            return
        if node.type in self.class_types:
            parent = node.child_by_field_name("superclass")
            given = parent.named_children[0] if parent is not None and parent.named_children else None
            self._note_class(node, node.child_by_field_name("name"), given, state)
        elif node.type == "call":
            self._note_mixed_in(node, state)
        elif node.type in ("block_parameters", "exception_variable", "for"):
            part = node.child_by_field_name("pattern") if node.type == "for" else node
            for name in self._names_in(part) if part is not None else ():
                self._set(name, node, None, state)
        else:
            self._note_assignment(node, state)

    def _note_class(self, node: Node, name: Node | None, parent: Node | None, state: State) -> None:
        """A class can be opened again, here or in another file, so each place holds a part of it."""
        known, links = state.facts.known, state.facts.links
        owner = state.above.owner if state.above is not None else None
        *before, last = _name(name).split(".")
        around = known.get(owner.id, "") if owner is not None and not text_of(name).startswith("::") else ""
        module = ".".join(part for part in (around, *before) if part)
        if node.type in self.class_types:
            known[node.id] = f"{module}.{last}"[-MAX_NAME:] if module else last
        above = _name(parent) if parent is not None and parent.type in CONSTANTS else "?" if parent is not None else ""
        if not last or max(len(last), len(module), len(above)) > MAX_NAME or not links.has_room(last, module, above):
            return
        if last in links.classes and links.modules[last] != module:
            # Two classes of one name, in two modules.
            links.classes[last] = None
            return
        links.modules[last] = module
        links.parts.add(last)
        parents = links.classes.get(last, ())
        if parents is not None:
            links.classes[last] = (*parents, *([above] if above and above not in parents else ()))

    def _note_mixed_in(self, node: Node, state: State) -> None:
        """`include Helpers` gives a class what is in that module."""
        above = state.above
        if node.child_by_field_name("receiver") is not None or above is None or above.home != above.owner:
            return
        if text_of(node.child_by_field_name("method")) not in ("include", "extend", "prepend"):
            return
        owner, links = class_name(above), state.facts.links
        for given in self._arguments(node).positional if links.classes.get(owner) is not None else ():
            name = _name(given)
            if given.type in CONSTANTS and len(name) <= MAX_NAME and links.has_room(name):
                links.classes[owner] = (*links.classes[owner], name)

    def _note_assignment(self, node: Node, state: State) -> None:
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if left is None or right is None:
            return
        value = right
        if node.type == "operator_assignment":
            # `text ||= '...'` can keep what is there. Any other adds something that is not known.
            value = node if text_of(node.child_by_field_name("operator")) == "||=" else None
        if left.type == "constant" and right.type == "call" and _name(right).startswith("Class.new("):
            given = self._arguments(right).positional
            self._note_class(node, left, given[0] if given else None, state)
        elif left.type in ("identifier", "constant"):
            self._set(text_of(left), node, value, state)
        elif left.type in MEMBERS:
            state.member_set(text_of(left), node, right if node.type == "assignment" or value else None)
        elif left.type == "left_assignment_list":
            for name in self._names_in(left):
                self._set(name, node, None, state)

    @staticmethod
    def _set(name: str, node: Node, value: Node | None, state: State) -> None:
        """Notes a value for a name, which in a lambda can be one from outside it."""
        home = None
        for around in state.around():
            if around.type in METHODS or around.type in ("class", "module"):
                break
            if (around.id, name) in state.facts.names.declared:
                home = around
                break
        state.name_set(name, node, value, home)

    def finish(self, facts: FileFacts) -> None:
        links = facts.links
        # The modules that all classes of this file are in: those are looked through for a name.
        inside: dict[str, list[str]] = defaultdict(list)
        for name, module in links.modules.items():
            inside[module].append(name)
        module, steps = "", 0
        while len(inside.get(module, ())) == 1 and steps < MAX_NAME:
            module, steps = f"{module}.{inside[module][0]}".lstrip("."), steps + 1
        links.module = module
        if not module:
            return
        alone = [name for owner, name, _ in links.functions if not owner]
        alone += [name for owner, name in facts.names.members if not owner]
        for name in alone:
            if name not in links.modules and links.has_room(name):
                links.modules[name] = ""

    def hides(self, node: Node, name: str) -> bool:
        """A method sees no variable from outside it, and a constant can be seen from everywhere."""
        return bool(LOCAL.fullmatch(name)) and (node.type in METHODS or node.type in self.class_types)

    def may_call(self, name: str) -> bool:
        return bool(LOCAL.fullmatch(name))

    def raises(self, node: Node) -> bool:
        if node.type == "identifier":
            return text_of(node) in RAISES
        return node.type == "call" and text_of(node.child_by_field_name("method")) in RAISES

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type in ("identifier", "constant"):
            return "", text_of(node)
        if node.type in MEMBERS:
            return "self", text_of(node)
        if node.type == "scope_resolution":
            owner = node.child_by_field_name("scope")
            name = text_of(node.child_by_field_name("name"))
            return (_name(owner), name) if owner is not None and owner.type in CONSTANTS else ("", name)
        return None

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        return owner if "." in owner and DOTTED.fullmatch(owner) else super().owner_name(owner, above)

    def bare_owner(self, above: Above | None) -> str:
        owner = class_name(above)
        return owner + OR_OUTSIDE if owner else ""

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type == "identifier":
            return "", text_of(node), 0
        if node.type != "call":
            return None
        return *self._split(node), len(self._arguments(node).positional)

    def meant(
        self, facts: FileFacts, above: Above | None, receiver: str, name: str, count: int
    ) -> tuple[str, int | None] | None:
        names: Names = facts.names
        if receiver in ("", "self"):
            if not receiver and names.function_home(name, above) is None:
                return None
            return self.bare_owner(above), None
        return (_name_of(receiver), None) if CONSTANT.fullmatch(receiver) else None

    def condition(self, node: Node, test: Node) -> str:
        if not node.type.startswith("unless"):
            return text_of(test)
        return f"!{text_of(test)}" if test.type in VARIABLES else f"!({text_of(test)})"

    def is_nothing(self, node: Node) -> bool:
        return node.type == "nil" or super().is_nothing(node)

    # What a piece of code gives back.

    def _last(self, node: Node) -> Node | None:
        for place in range(node.named_child_count - 1, -1, -1):
            child = node.named_child(place)
            if child.type not in NOT_LAST:
                return child
        return None

    def _tails(self, node: Node) -> list[Node]:
        """The expressions whose value `node` can have."""
        found, waiting = [], [node]
        while waiting and len(found) < MAX_TAILS:
            part = waiting.pop()
            if part.type in HOLDERS:
                waiting += filter(None, [self._last(part)])
                if part.type in ("begin", "body_statement"):
                    for child in part.named_children:
                        if child.type == "rescue":
                            waiting += filter(None, [child.child_by_field_name("body")])
                        elif child.type == "else":
                            waiting.append(child)
            elif part.type in CHOOSE:
                branches = part.child_by_field_name("consequence"), part.child_by_field_name("alternative")
                waiting += filter(None, branches)
            elif part.type == "case":
                for child in part.named_children:
                    waiting += filter(None, [child.child_by_field_name("body") if child.type == "when" else (
                        child if child.type == "else" else None)])
            elif part.type in ("if_modifier", "unless_modifier"):
                waiting += filter(None, [part.child_by_field_name("body")])
            elif part.type == "rescue_modifier":
                waiting += filter(None, [part.child_by_field_name("body"), part.child_by_field_name("handler")])
            elif part.type != "return":
                found.append(part)
        return found

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type == "argument_list":
            # What stands behind `return`.
            return (node.named_children, []) if node.named_child_count == 1 else None
        if node.type in HOLDERS or node.type in CHOOSE or node.type in ("case", "rescue_modifier"):
            return self._tails(node), []
        if node.type in ("binary", "operator_assignment"):
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            sign = text_of(node.child_by_field_name("operator"))
            if sign in ("||", "or", "||="):
                return [left, right], []
            return ([left], self.telling_values([right])) if sign == "%" else None
        if node.type != "call":
            return None
        receiver, name = self._split(node)
        arguments = self._arguments(node)
        if name in SAME_TEXT and receiver:
            return [node.child_by_field_name("receiver")], []
        at = rules.wrappers.get(name) if not receiver else None
        if at is None or len(arguments.positional) <= at:
            return None
        given = [*arguments.positional[at + 1 :], *arguments.named.values()]
        return [arguments.positional[at]], self.telling_values(given)

    # Errors that are caught.

    def is_handler(self, node: Node, above: Above | None) -> bool:
        if node.type in ("rescue", "rescue_modifier"):
            return node.is_named
        # `rescue_from Broken do |error|`, as in Rails.
        around = above.node if above is not None else None
        return node.type in BLOCKS and around is not None and around.type == "call" and (
            text_of(around.child_by_field_name("method")) == "rescue_from"
        )

    def read_handler(self, node: Node) -> Handler:
        if node.type == "rescue_modifier":
            body = node.child_by_field_name("body")
            asks = body is not None and ASKS.match(text_of(body)[:MAX_NAME]) is not None
            return Handler(line_of(node), text_of(node), None, broad=not asks, empty=False, technical=True)
        if node.type in BLOCKS:
            listed, body = node.child_by_field_name("parameters"), node.child_by_field_name("body")
            names = self._names_in(listed)[:1] if listed is not None else []
            call = self._arguments(node.parent)
            types = [_name(c) for c in call.positional]
            statements = [c for c in body.named_children if c.type != "comment"] if body is not None else []
        else:
            listed, body = node.child_by_field_name("exceptions"), node.child_by_field_name("body")
            types = ["".join(text_of(c).split()) for c in listed.named_children] if listed is not None else []
            variable = node.child_by_field_name("variable")
            names = [text_of(variable.named_children[0]).lstrip("@")] if variable is not None else []
            statements = [c for c in body.named_children if c.type != "comment"] if body is not None else []
        done = bool(types) and all(NO_FAILURE.fullmatch(one) for one in types)
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            broad=not types or any(re.split(r"::|\.", one)[-1] in BROAD for one in types),
            technical=not types or any(TECHNICAL.fullmatch(one.replace(".", "::")) for one in types),
            empty=not done and all(c.type == "next" for c in statements),
            # `$!` is the error as well.
            error_names={*names, "$"},
            first_statement=line_of(statements[0]) if statements else 0,
            caught=names[0] if names else "",
        )

    @staticmethod
    def _answers(node: Node, handler: Handler, function: Function | None) -> None:
        """In a method such as `valid?`, a `rescue` that gives back yes or no is the answer."""
        if function is None or not function.name.endswith("?"):
            return
        part = node.child_by_field_name("handler" if node.type == "rescue_modifier" else "body")
        inside = part.named_children if part is not None and part.type == "then" else [part]
        said = [c for c in inside if c is not None and c.type != "comment"]
        if len(said) == 1 and re.fullmatch(r"(?:return )?(?:true|false)", text_of(said[0])):
            handler.broad = handler.empty = False

    # What the code reports.

    def visit(self, node: Node, state: State) -> None:
        if not node.is_named:
            return
        kind, handler = node.type, state.handler
        if kind in METHODS:
            body = node.child_by_field_name("body")
            for last in self._tails(body) if body is not None else ():
                state.facts.known[last.id] = True
        elif kind in ("rescue", "rescue_modifier"):
            self._answers(node, handler, state.function)
        elif kind == "call":
            self._visit_call(node, state)
        elif kind in ("assignment", "operator_assignment"):
            self._visit_assignment(node, state)
        elif kind == "binary":
            self._visit_added(node, state)
        elif kind == "return":
            self._visit_return(node, state)
        elif kind in ("super", "optional_parameter"):
            self._visit_default(node, state)
        elif kind in VARIABLES:
            self._visit_name(node, state)
        elif handler is not None and kind in ("simple_symbol", "hash_key_symbol") and SAYS.fullmatch(text_of(node)):
            state.note_error_use()
        elif handler is not None and kind in self.string_types and SAID.search(text_of(node)[:MAX_SAID]):
            state.note_error_use()
        if state.facts.known.get(node.id) is True:
            self._note_given_back(node, state)

    def _note_given_back(self, node: Node, state: State) -> None:
        above = state.above
        if above is None or above.scope is None or above.scope.type not in METHODS:
            return
        state.facts.names.returned[above.scope.id].append((node, node, above))
        if state.function is not None and state.function.name in OWN_TEXT and self._in_error(above):
            self._report_own(node, node, state)

    def _in_error(self, above: Above | None) -> bool:
        owner = above.owner if above is not None else None
        if owner is None or owner.type != "class":
            return False
        parent = owner.child_by_field_name("superclass")
        return any(ERROR_CLASS.search(_name(one)) for one in (owner.child_by_field_name("name"), parent) if one)

    def _report_own(self, node: Node, text: Node, state: State) -> None:
        """A class of errors writes the text of the error it is."""
        message = Message()
        self.fill_message(text, message, state.rules)
        if " " in message.literal.strip():
            state.writes_error(node)
            state.report(node, "message", PARENT_MESSAGE, Arguments([text], {}, text_of(text)), False, message)

    def _visit_default(self, node: Node, state: State) -> None:
        """`def initialize(text = 'No such order')` is the text of an error that is raised without one."""
        value = node.child_by_field_name("value")
        if value is not None and state.function is not None and state.function.name == "initialize":
            if self._in_error(state.above):
                self._report_own(node, value, state)

    def _visit_name(self, node: Node, state: State) -> None:
        name, around = text_of(node), state.above.node if state.above is not None else None
        in_call = around is not None and around.type == "call"
        if name in RAISES and node.type == "identifier" and not in_call:
            # Raises the caught error again.
            state.note_raise()
        elif state.handler is not None:
            if name in ("$!", "$@", "$ERROR_INFO"):
                state.note_error_use()
            elif name.lstrip("@") in state.error_names():
                if around is None or around.type not in ("exception_variable", "block_parameters"):
                    state.note_error_use(name.lstrip("@"))
            elif not in_call and node.type == "identifier" and TELLS.search(name):
                # A call without anything given to it, such as `render_not_found`.
                if name not in state.facts.names.local and state.facts.names.function_home(name, state.above) == "":
                    state.note_error_use()

    def _visit_return(self, node: Node, state: State) -> None:
        """A `return` in `ensure` takes the place of an error."""
        for around in state.around():
            if around.type in METHODS or around.type in BLOCKS or around.type == "lambda":
                return
            if around.type == "ensure":
                self._hide(node, LEFT_IN_ENSURE, state)
                return

    @staticmethod
    def _hide(node: Node, words: tuple[str, str], state: State) -> None:
        if state.facts.has_room(node.end_byte - node.start_byte):
            state.facts.suppressions.append(Suppression(line_of(node), text_of(node), state.function, words))

    def _visit_assignment(self, node: Node, state: State) -> None:
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if left is None or right is None:
            return
        if left.type in VARIABLES:
            state.note_assignment(text_of(left).lstrip("@"), text_of(right))
            return
        if left.type == "call" and text_of(left.child_by_field_name("method")) == "report_on_exception":
            if text_of(right) == "false":
                self._hide(node, THREAD_KEPT_QUIET, state)
        elif left.type == "element_reference":
            owner = text_of(left.child_by_field_name("object"))
            key = _key(left.named_children[-1])
            if re.fullmatch(r"flash(?:\.now)?", owner) and re.search(r"(?i)alert|error|danger|warn", key):
                state.report(node, owner, SHOWN, Arguments([right], {}, text_of(right)), False)

    def _visit_added(self, node: Node, state: State) -> None:
        """`errors[:base] << 'text'` and `$stderr << 'text'`."""
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if left is None or right is None or text_of(node.child_by_field_name("operator")) != "<<":
            return
        owner = receiver_of(left)
        arguments = Arguments([right], {}, text_of(right))
        if re.search(r"(?:^|\.)errors\[:?\w+\]$|\.errors(?:\.full_messages)?$", owner):
            state.report(node, owner, SHOWN, arguments, False)
        else:
            rule = state.rules.find_call(owner, "<<", arguments)
            if rule is not None:
                state.report(node, owner, rule, arguments, False)

    def _visit_call(self, node: Node, state: State) -> None:
        receiver, name = self._split(node)
        state.note_call(node, name)
        arguments = self._arguments(node)
        if name in RAISES and receiver in ("", "Kernel"):
            self._visit_raise(node, arguments, state)
            return
        if name == "super":
            given = arguments.positional
            if given and self._in_error(state.above):
                self._report_own(node, given[0], state)
            return
        if name == "suppress" and not receiver:
            if BROAD & {_name(one) for one in arguments.positional}:
                state.suppress(node)
        if state.handler is not None and (
            TELLS.search(f"{receiver[-MAX_NAME:]}.{name}")
            or (name in ("exit", "exit!") and arguments.source.strip("() ") not in ("", "0", "true"))
            or (name in ANSWERS and STATUS.search(arguments.source) is not None)
        ):
            state.note_error_use()
        if name in MAKES and ERROR_CLASS.search(receiver) and state.facts.known.get(node.id) != MADE:
            last = re.split(r"::", receiver)[-1]
            if arguments.positional or arguments.named:
                rule = state.rules.find_exception(last) or RAISED
                state.report(node, f"new {last}", rule, arguments, False, made_by=_name_of(receiver))
            return
        if name.startswith("validate") and not receiver:
            self._visit_validation(node, arguments, state)
        elif name in ANSWERS or name in GOES_ON or name == "error!":
            self._visit_answer(node, name, arguments, state)
        elif name == "add" and re.search(r"(?:^|\.)errors$", receiver):
            self._visit_error_added(node, arguments, state)
        else:
            self._visit_known(node, receiver, name, arguments, state)

    def _visit_known(self, node: Node, receiver: str, name: str, arguments: Arguments, state: State) -> None:
        block = node.child_by_field_name("block")
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is None:
            state.follow_call(node, receiver, name, arguments)
            return
        if rule.goes_to == LOG:
            body = block.child_by_field_name("body") if block is not None else None
            last = self._last(body) if body is not None else None
            if last is not None:
                # `logger.error('billing') { 'text' }`: what is given before is the name of the program.
                arguments = replace(arguments, positional=[last], source=text_of(node))
            elif arguments.positional and arguments.named:
                arguments = replace(arguments, positional=[*arguments.positional, *arguments.named.values()])
        picked = arguments.pick(rule)
        if picked is not None and picked.type not in self.string_types and TRACE.search(text_of(picked)):
            rule = replace(rule, scored=False, listed=False, text_only=False)
        message = self._with_heading(node, rule, state.rules) if rule.goes_to == LOG and block is None else None
        state.report(node, self.joined(receiver, name), rule, arguments, False, message)

    def _with_heading(self, node: Node, rule: CallRule, rules: Rules) -> Message | None:
        """Both texts of `logger.error 'Theme:', 'the text'`, which are written on one line."""
        given = self._arguments(node).positional
        if not rule.scored or len(given) != 2 or given[0].type not in self.string_types:
            return None
        message = Message()
        self.fill_message(given[0], message, rules)
        message.add_literal(" ")
        self.fill_message(given[1], message, rules)
        return message if message.literal.strip() else None

    def _visit_error_added(self, node: Node, arguments: Arguments, state: State) -> None:
        """`errors.add(:email, 'is taken')`, which is shown with the name of the field before it."""
        given = arguments.named.get("message") or (arguments.positional[1] if len(arguments.positional) > 1 else None)
        if given is None or given.type == "simple_symbol":
            return
        field = arguments.positional[0] if arguments.positional else None
        about = [] if field is None or _key(field) == "base" else [field]
        rule = replace(SHOWN, message=0, names_item=True)
        state.report(node, "errors.add", rule, Arguments([given, *about], {}, arguments.source), False)

    def _visit_validation(self, node: Node, arguments: Arguments, state: State) -> None:
        """The message of a rule for a field, as in `validates :email, format: { with: MAIL, message: '...' }`."""
        about = arguments.positional[:1]
        for key, value in arguments.named.items():
            inside = self._pairs(value) if value.type == "hash" else {key: value}
            given = inside.get("message")
            if given is not None and given.type not in ("simple_symbol", "lambda"):
                rule = replace(CONSTRAINT, names_item=True, text_only=True)
                state.report(given, "validates", rule, Arguments([given, *about], {}, text_of(given)), False)

    def _visit_answer(self, node: Node, name: str, arguments: Arguments, state: State) -> None:
        """An answer to a browser with an error in it: by its status, or by the name of its part."""
        named = arguments.named
        status = named.get("status")
        failed = name == "error!" or (status is not None and STATUS.fullmatch(text_of(status)) is not None)
        parts = TEXT_PART if failed else ERROR_PART
        if name in GOES_ON:
            offered = [named[key] for key in ("alert",) if key in named]
            flash = named.get("flash")
            offered += [v for k, v in self._pairs(flash).items() if ERROR_PART.fullmatch(k)] if flash else []
        elif name == "error!":
            first = arguments.positional[0] if arguments.positional else None
            offered = [first] if first is not None and first.type != "hash" else self._texts_in(first, parts)
        else:
            offered = [named[key] for key in ("plain", "html", "body", "text") if failed and key in named]
            offered += self._texts_in(named.get("json"), parts)
        for given in offered:
            state.report(node, name, SHOWN, Arguments([given], {}, text_of(given)), False)

    def _texts_in(self, node: Node | None, parts: re.Pattern[str]) -> list[Node]:
        """The texts in an answer such as `{ error: 'No such page' }`."""
        found, waiting = [], [node] if node is not None else []
        while waiting and len(found) < MAX_TAILS:
            part = waiting.pop()
            if part.type == "call" and text_of(part.child_by_field_name("method")) in ("to_json", "as_json"):
                waiting += filter(None, [part.child_by_field_name("receiver")])
            elif part.type == "hash":
                for key, value in self._pairs(part).items():
                    if value.type == "hash":
                        waiting.append(value)
                    elif parts.fullmatch(key):
                        found += value.named_children if value.type == "array" else [value]
        return found

    def _visit_raise(self, node: Node, arguments: Arguments, state: State) -> None:
        state.note_raise()
        if not arguments.positional or arguments.positional[0].type == "simple_symbol":
            # `fail(:invalid)` is a method of somebody else.
            return
        first, *rest = arguments.positional
        named = dict(arguments.named)
        cause = named.pop("cause", None)
        if cause is not None and text_of(cause) == "nil" and state.handler is not None:
            if not mentions(arguments.source, state.error_names()):
                state.note_unchained(node)
        kind, given = "RuntimeError", Arguments([first], named, arguments.source)
        if first.type in CONSTANTS:
            kind, given = _name(first), Arguments(rest[:1], named, arguments.source)
        elif first.type == "call":
            owner = first.child_by_field_name("receiver")
            made = owner is not None and owner.type in CONSTANTS
            name = text_of(first.child_by_field_name("method"))
            if made and name in MAKES:
                state.facts.known[first.id] = MADE
                kind = _name(owner)
                inner = self._arguments(first)
                given = Arguments(rest[:1], {}, arguments.source) if rest else replace(inner, source=arguments.source)
            elif not self._is_text(first, name, state.rules):
                return
        elif first.type in VARIABLES and (rest or not self._may_be_text(first, state)):
            return
        last = kind.rpartition(".")[2]
        # Ruby keeps the caught error on a new one unless it is told not to.
        chained = state.handler is not None and not (cause is not None and text_of(cause) == "nil")
        rule = state.rules.find_exception(last) or RAISED
        state.report(node, f"raise {last}", rule, given, chained and rule is RAISED, made_by=kind)

    def _may_be_text(self, node: Node, state: State) -> bool:
        name = text_of(node).lstrip("@$")
        return bool(MESSAGE_NAME.search(name)) and not re.search(r"(?i)err|exception", name) and (
            name not in state.error_names()
        )

    def _is_text(self, node: Node, name: str, rules: Rules) -> bool:
        if name in TRANSLATES or name in rules.wrappers or name in LINES_JOINED:
            return True
        message = Message()
        self.fill_message(node, message, rules)
        return bool(message.literal.strip())

    # Calls and texts.

    def _split(self, node: Node) -> tuple[str, str]:
        owner = node.child_by_field_name("receiver")
        return receiver_of(owner) if owner is not None else "", text_of(node.child_by_field_name("method"))

    def _arguments(self, node: Node | None) -> Arguments:
        listed = node.child_by_field_name("arguments") if node is not None else None
        positional, named = [], {}
        for child in listed.named_children if listed is not None else ():
            value = child.child_by_field_name("value") if child.type == "pair" else None
            if child.type == "pair":
                # `f(name:)` gives the variable of that name.
                named[_key(child.child_by_field_name("key"))] = value or child
            elif child.type not in ("comment", "block_argument", "heredoc_body", "hash_splat_argument"):
                positional.append(child)
        return Arguments(positional, named, text_of(listed))

    @staticmethod
    def _pairs(node: Node) -> dict[str, Node]:
        pairs = [child for child in node.named_children if child.type == "pair"]
        return {_key(one.child_by_field_name("key")): one.child_by_field_name("value") or one for one in pairs}

    def values_in(self, node: Node) -> list[str]:
        if node.type == "array":
            return [text_of(c) for c in node.named_children]
        if node.type == "hash":
            return [text_of(value) for value in self._pairs(node).values()]
        return [text_of(node).lstrip(":")]

    def _lines_of(self, node: Node) -> Node | None:
        """The lines of a text that begins with `<<~TEXT`, which stand below the code it is in."""
        mark = re.sub(r"^<<[~-]?|[\"'`]", "", text_of(node))
        place: Node | None = node
        for _ in range(MAX_AROUND):
            beside = place.next_named_sibling if place is not None else None
            for _ in range(MAX_BESIDE):
                if beside is None:
                    break
                if beside.type == "heredoc_body" and beside.named_children:
                    if text_of(beside.named_children[-1]).strip() == mark:
                        return beside
                elif beside.start_point[0] > node.end_point[0] + 1 and beside.type != "heredoc_body":
                    break
                beside = beside.next_named_sibling
            place = place.parent if place is not None else None
        return None

    def _pieces(self, node: Node) -> Iterator[tuple[str, str]]:
        for child in node.named_children:
            if child.type in ("string_content", "heredoc_content"):
                yield "text", LINE_START.sub("\n", text_of(child)) if child.type[0] == "h" else text_of(child)
            elif child.type == "escape_sequence":
                escaped = text_of(child)
                yield "text", escaped[1:] if escaped[1:] in ("'", '"', "\\", "#") else " "
            elif child.type == "interpolation":
                yield "value", text_of(child)[2:-1].strip()

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        def go(child: Node | None) -> None:
            if child is not None:
                self.fill_message(child, message, rules, depth + 1)

        if depth > MAX_DEPTH:
            message.add_value(text_of(node))
        elif node.type in ("string", "heredoc_beginning"):
            held = self._lines_of(node) if node.type == "heredoc_beginning" else node
            for kind, text in self._pieces(held) if held is not None else ():
                message.add_literal(text) if kind == "text" else message.add_value(text)
        elif node.type == "chained_string" or (
            node.type == "parenthesized_statements" and node.named_child_count == 1
        ):
            for child in node.named_children:
                go(child)
        elif node.type == "binary":
            sign = text_of(node.child_by_field_name("operator"))
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if sign in ("+", "<<"):
                go(left)
                go(right)
            elif sign == "%" and right is not None:
                go(left)
                message.values += self.telling_values([right])
            else:
                message.add_value(text_of(node))
        elif node.type == "call":
            self._fill_from_call(node, message, rules, go)
        else:
            message.add_value(text_of(node))

    def _fill_from_call(self, node: Node, message: Message, rules: Rules, go) -> None:
        owner = node.child_by_field_name("receiver")
        name = text_of(node.child_by_field_name("method"))
        arguments = self._arguments(node)
        at = rules.wrappers.get(name) if owner is None else None
        if owner is not None and name in SAME_TEXT:
            go(owner)
        elif owner is not None and name in LINES_JOINED and owner.type == "array":
            for place, child in enumerate(c for c in owner.named_children if c.type != "comment"):
                if place:
                    message.add_literal(" ")
                go(child)
        elif at is not None and len(arguments.positional) > at:
            go(arguments.positional[at])
            message.values += self.telling_values([*arguments.positional[at + 1 :], *arguments.named.values()])
        else:
            message.add_value(text_of(node))


def _name_of(receiver: str) -> str:
    return receiver.removeprefix("::").replace("::", ".")
