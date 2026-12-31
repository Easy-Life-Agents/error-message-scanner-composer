"""Shell scripts. They have no catch: an error is a command's exit code, which is easy to pass over."""

from __future__ import annotations

import re

import tree_sitter_bash
from tree_sitter import Node

from ..model import CONSOLE, Function, Message, Suppression
from ..rules import CallRule, Rules
from ..words import NOT_CHECKED_COMMAND
from .base import MAX_DEPTH, Above, Arguments, LanguagePack, State, line_of, text_of

SPEAKS = {"echo", "printf", "print", "cat"}
TESTS = {"[", "test", "[["}
STOPS = {"exit", "return"}
BRANCHES = {"else_clause", "elif_clause"}
# A test of what an earlier command gave, or of how many failed. That one has said what went wrong.
TESTS_RESULT = re.compile(
    r"\$\?|\$\{?(?!E?UID\b)[A-Za-z_]\w*\}?[\"']?\s*(?:-ne|-gt|-eq|-ge|-lt|!=|==?)\s*[\"']?[01]\b"
)
MAX_TEST = 1000
SAID = CallRule(names=frozenset(), goes_to=CONSOLE)
STOPPED = CallRule(names=frozenset(), goes_to=CONSOLE, message=None)
# Text sent to the error output that says something failed. Progress is often sent there too.
SAYS_ERROR = re.compile(
    r"\b(error|fail(ed|ure|s)?|fatal|could ?n['\u2019]?t|could not|cannot|can['\u2019]t|unable|invalid|missing|"
    r"not (found|set|installed|supported|allowed)|no such|denied|unknown|wrong|abort(ed|ing)?|required|must)\b",
    re.IGNORECASE,
)
# How a command is used, or how many tests passed and failed.
NOT_AN_ERROR = re.compile(r"\W*usage\b|.{0,40}\bpassed\b.{0,40}\bfailed\b", re.IGNORECASE)
# The script's own name and the colours say nothing about what failed.
DECORATION = re.compile(
    r"^\$\{?(0\b|BASH_SOURCE|LINENO|FUNCNAME|\w*(red|green|yellow|blue|bold|colou?r|reset|normal|prog(ram|name)?)\b|nc\}?$|"
    r"me\}?$|script(_?name)?\}?$)|^\$\(\s*(basename|tput|date)\b",
    re.IGNORECASE,
)
ESCAPES = re.compile(r"\\(?:033|e|x1[bB]|0?33)\[[\d;]*m|\\[nrt]|\\c$")
FORMATS = re.compile(r"%[-+ #0]*+\*?\d*(?:\.\d+)?[sdiufxXqbc]")
HIDDEN = re.compile(r"(?:2|&)>>?\s*/dev/null$|^>&\s*/dev/null$")
# Asking whether something is there, or tidying up what may be gone. Hiding the error is how they are used.
QUIET_USE = {
    "command", "type", "which", "hash", "tput", "stty", "kill", "pkill", "killall", "wait", "rmdir", "unalias",
    "unset", "true", ":", "exec", "read", "umount", "clear", "reset", "disown", "deactivate",
}
# A script's own function for errors, such as `_err` or `nvm_err`.
OWN_REPORTER = re.compile(r"_(err|error|die|fatal|abort)$")
VALUES = {"simple_expansion", "expansion", "command_substitution", "arithmetic_expansion", "process_substitution"}
BLOCKS = {
    "program", "compound_statement", "do_group", "subshell", "if_statement", "else_clause", "elif_clause", "case_item",
}
# Text put together from more lines than this is a page of help.
MAX_LINES = 12


class ShellPack(LanguagePack):
    name = "Shell"
    extensions = (".sh", ".bash", ".ksh", ".bats")
    rule_pack = "shell"
    function_types = frozenset({"function_definition"})
    nesting_types = frozenset({"command_substitution", "subshell", "compound_statement", "string"})

    text_types = frozenset({"string", "raw_string", "ansi_c_string", "heredoc_body"})

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_bash.language()

    def read_function(self, node: Node, above: Above | None) -> Function:
        return Function(text_of(node.child_by_field_name("name")), [])

    def visit(self, node: Node, state: State) -> None:
        if node.type in BLOCKS:
            self._visit_block(node, state)
        elif node.type == "command":
            state.note_call(node, self._name(node))
            self._visit_command(node, state)

    # What a script says

    def _visit_block(self, node: Node, state: State) -> None:
        """Lines printed one after another are one message, and an exit after them makes it an error."""
        conditions: list[Node] = []
        body: list[Node] = []
        background: set[int] = set()
        in_condition = node.type in ("if_statement", "elif_clause")
        for child in node.children:
            if child.type == "then":
                in_condition = False
            elif child.type == "&" and body:
                # What runs in the background has no result to check yet.
                background.add(len(body) - 1)
            elif child.is_named and child.type not in self.comment_types:
                (conditions if in_condition else body).append(child)
        if conditions and all(self._only_tests(c) for c in conditions):
            self._visit_silent_stop([c for c in body if c.type not in BRANCHES], state)
            if body and body[-1].type == "else_clause" and not any(c.type == "elif_clause" for c in body):
                self._visit_silent_stop([c for c in body[-1].named_children if c.type not in self.comment_types], state)
        spoken: list[Node] = []
        for place, child in enumerate(body):
            if self._speaks(child, state.rules):
                spoken.append(child)
                continue
            self._finish(spoken, self._stops(child), state)
            spoken = []
            following = body[place + 1] if place + 1 < len(body) and body[place + 1].type not in BRANCHES else None
            if child.type == "list":
                self._visit_list(child, state)
            elif place in background or not self._redirects(child):
                continue
            elif not self._is_result(node, following, state):
                self._visit_hidden(child, child, state)
        self._finish(spoken, False, state)

    def _visit_list(self, node: Node, state: State) -> None:
        """Commands joined by `&&` or `||`. The parser puts the last one apart and all before it together."""
        first, last = node.named_children[0], node.named_children[-1]
        if self._only_tests(first):
            inside = [c for c in last.named_children if c.type not in self.comment_types]
            self._visit_silent_stop(inside if last.type == "compound_statement" else [last], state)
        # `|| true` says that a failure does not matter, and so nothing checks it.
        elif self._name(self._command(last)) in ("true", ":") and any(c.type == "||" for c in node.children):
            self._visit_hidden(first, node, state)

    def _visit_silent_stop(self, body: list[Node], state: State) -> None:
        """An exit decided by a test, where nothing here or in the test could have said why."""
        stop = next((c for c in body if self._stops(c) and self._name(self._command(c)) == "exit"), None)
        if stop is not None and all(c == stop or c.type == "variable_assignment" for c in body):
            code = text_of(self._command(stop).children_by_field_name("argument")[0])[:20]
            if "$" in code:
                # It passes on what another command gave.
                return
            state.report(stop, "exit " + code, STOPPED, Arguments([], {}, ""), False)

    def _finish(self, spoken: list[Node], stops: bool, state: State) -> None:
        if not spoken or len(spoken) > MAX_LINES:
            return
        message = Message()
        for line in spoken:
            self._fill_line(line, message)
            message.add_literal(" ")
        message.text = " ".join(message.text.split())
        message.literal = " ".join(message.literal.split())
        reported = any(self._is_reporter(self._command(line), state.rules) for line in spoken)
        to_errors = any(self._to_errors(line) for line in spoken)
        # Lines before the last may be a report the script always prints, so an exit alone needs words of failure too.
        if not message.literal or NOT_AN_ERROR.match(message.literal):
            return
        says_error = SAYS_ERROR.search(message.literal) and (stops or to_errors)
        if not (reported or says_error or (stops and to_errors)):
            return
        first, last = spoken[0], spoken[-1]
        source = "\n".join(text_of(line) for line in spoken) if first != last else text_of(first)
        self._report(first, source, self._name(self._command(first)), message, state)

    def _report(self, node: Node, source: str, call: str, message: Message, state: State) -> None:
        cause = any(re.search(r"\$\?|\$\{?\w*(err|error|status|output|rc|ret|code)\b", v, re.I) for v in message.values)
        before = len(state.facts.reports)
        state.report(node, call, SAID, Arguments([], {}, source), cause, message)
        for report in state.facts.reports[before:]:
            report.source = source

    def _speaks(self, node: Node, rules: Rules) -> bool:
        command = self._command(node)
        if command is None:
            return False
        if self._name(command) not in SPEAKS:
            return self._is_reporter(command, rules)
        if self._name(command) == "cat":
            return node.type != "command" and any(c.type == "heredoc_redirect" for c in node.named_children)
        # Printed into a file or another command, it is not said to anybody.
        return self._to_errors(node) or not self._redirects(node)

    @staticmethod
    def _command(node: Node | None) -> Node | None:
        if node is not None and node.type == "redirected_statement":
            node = node.child_by_field_name("body")
        return node if node is not None and node.type == "command" else None

    @staticmethod
    def _name(command: Node | None) -> str:
        return text_of(command.child_by_field_name("name")) if command is not None else ""

    @staticmethod
    def _redirects(node: Node) -> list[str]:
        """Where a command's output goes. `>&2 echo text` keeps it in the command, `echo text >&2` around it."""
        held = list(node.named_children) if node.type in ("redirected_statement", "command") else []
        body = node.child_by_field_name("body") if node.type == "redirected_statement" else None
        if body is not None and body.type == "command":
            held = [*body.named_children, *held]
        found = []
        for child in held:
            inside = child.named_children if child.type == "heredoc_redirect" else (child,)
            found += [" ".join(text_of(c)[:MAX_TEST].split()) for c in inside if c.type == "file_redirect"]
        return found

    def _to_errors(self, node: Node) -> bool:
        return any(re.fullmatch(r"1?>>?\s*(&\s*2|/dev/stderr|/dev/fd/2)", to) for to in self._redirects(node))

    def _stops(self, node: Node) -> bool:
        """True for `exit 1`, and not for `exit` or `exit 0`."""
        command = self._command(node)
        if self._name(command) not in STOPS:
            return False
        given = command.children_by_field_name("argument")
        return bool(given) and text_of(given[0]) != "0"

    def _visit_command(self, node: Node, state: State) -> None:
        """An error function called in a list, such as `cp a b || die "..."`. A block has read its own lines."""
        around = state.above
        if around is not None and around.node.type == "redirected_statement":
            around = around.above
        if around is not None and around.node.type not in BLOCKS and self._is_reporter(node, state.rules):
            self._finish([node], False, state)

    def _is_reporter(self, command: Node, rules: Rules) -> bool:
        name = self._name(command)
        if OWN_REPORTER.search(name):
            # `clear_error file` reports nothing.
            return any(" " in text_of(a)[:200] for a in command.children_by_field_name("argument"))
        return rules.find_call("", name, Arguments([], {}, "")) is not None

    def _only_tests(self, node: Node, depth: int = 0) -> bool:
        """A test such as `[ -z "$1" ]` prints nothing. Any other command may have said what went wrong."""
        if depth > MAX_DEPTH:
            return False
        if node.type in ("list", "negated_command"):
            return all(self._only_tests(c, depth + 1) for c in node.named_children)
        is_test = node.type == "test_command" or self._name(self._command(node)) in TESTS
        return is_test and not TESTS_RESULT.search(text_of(node)[:MAX_TEST])

    # What a script hides

    def _visit_hidden(self, node: Node, shown: Node, state: State) -> None:
        """A command whose error text is thrown away, and whose exit code nothing looks at."""
        command = self._command(node)
        name = self._name(command).rsplit("/", 1)[-1]
        if name in ("sudo", "builtin", "command") and command is not None:
            given = command.children_by_field_name("argument")
            # `command -v` asks whether something is there.
            name = text_of(given[0]) if given and not text_of(given[0]).startswith("-") else name
        if command is None or name in QUIET_USE or name in SPEAKS or name in TESTS or not self._hides_errors(node):
            return
        if not state.facts.has_room(shown.end_byte - shown.start_byte):
            return
        state.facts.suppressions.append(
            Suppression(
                line_of(node), text_of(shown), state.function, NOT_CHECKED_COMMAND
            )
        )

    def _hides_errors(self, node: Node) -> bool:
        redirects = self._redirects(node)
        if any(HIDDEN.search(r) for r in redirects):
            return True
        thrown = next((i for i, r in enumerate(redirects) if re.fullmatch(r"1?>>?\s*/dev/null", r)), None)
        return thrown is not None and any(re.fullmatch(r"2>\s*&\s*1", r) for r in redirects[thrown + 1 :])

    def _is_result(self, block: Node, following: Node | None, state: State) -> bool:
        """True when the next line reads the exit code, or the command is the last and gives its own to the caller."""
        if following is not None:
            command = self._command(following)
            passed_on = self._name(command) in STOPS and not command.children_by_field_name("argument")
            return passed_on or "$?" in text_of(following)[:500]
        # From the inside out: the last line of a branch gives the result of the whole `if`.
        around = state.above
        for _ in range(MAX_DEPTH):
            if block.type == "subshell":
                return True
            if around is None or block.type == "do_group":
                return False
            outer, around = around.node, around.above
            if outer.type not in BLOCKS and outer.type not in ("case_statement", "redirected_statement"):
                # A function, a condition, a `$( )` or a list, each of which uses the result.
                return True
            if block.type == "compound_statement" and outer.type in ("if_statement", "elif_clause"):
                return True
            alternative = block.type in BRANCHES or block.type == "case_item"
            if not alternative and outer.type != "redirected_statement":
                if self._last_line(outer, state) != block.id:
                    return False
            block = outer
        return True

    def _last_line(self, block: Node, state: State) -> int | None:
        """The id of the last line of a block. Each line of it asks for this, so it is looked up once."""
        if block.id not in state.facts.known:
            state.facts.known[block.id] = next(
                (c.id for c in reversed(block.children)
                 if c.is_named and c.type not in self.comment_types and c.type not in BRANCHES), None,
            )
        return state.facts.known[block.id]

    # What a message holds

    def _fill_line(self, node: Node, message: Message) -> None:
        for redirect in node.named_children if node.type == "redirected_statement" else ():
            for body in (c for c in redirect.named_children if c.type == "heredoc_body"):
                self._fill_quoted(body, message, 0, 0)
        command = self._command(node)
        name = self._name(command)
        if name == "cat":
            return
        for argument in command.children_by_field_name("argument"):
            # An option, or the exit code given to an error function.
            if not re.fullmatch(r"-[a-zA-Z]+|--|-?\d+", text_of(argument)[:10]):
                self.fill_message(argument, message, None)
                message.add_literal(" ")

    def fill_message(self, node: Node, message: Message, rules: Rules | None, depth: int = 0) -> None:
        if node.type == "heredoc_body":
            self._fill_quoted(node, message, 0, 0)
        elif node.type == "string":
            self._fill_quoted(node, message, 1, 1)
        elif node.type == "raw_string":
            self._add_text(text_of(node)[1:-1], message)
        elif node.type == "ansi_c_string":
            self._add_text(text_of(node)[2:-1], message)
        elif node.type == "concatenation" and depth < MAX_DEPTH:
            for child in node.named_children:
                self.fill_message(child, message, rules, depth + 1)
        elif node.type in VALUES:
            self._add_value(node, message)
        else:
            self._add_text(text_of(node), message)

    def _fill_quoted(self, node: Node, message: Message, opening: int, closing: int) -> None:
        """Text with values in it. The parser names only some of the text, so it is taken from between the values."""
        source, start = node.text, node.start_byte
        place = opening
        for child in node.named_children:
            if child.type in VALUES:
                self._add_text(source[place : child.start_byte - start].decode("utf-8", "replace"), message)
                self._add_value(child, message)
                place = child.end_byte - start
        self._add_text(source[place : len(source) - closing].decode("utf-8", "replace"), message)

    @staticmethod
    def _add_text(text: str, message: Message) -> None:
        text = ESCAPES.sub(" ", text)
        message.add_literal(text if message.with_signs else FORMATS.sub(" ", text))

    @staticmethod
    def _add_value(node: Node, message: Message) -> None:
        text = text_of(node).strip()
        if not DECORATION.search(text):
            message.add_value(text)

    def values_in(self, node: Node) -> list[str]:
        return [text_of(node)]
