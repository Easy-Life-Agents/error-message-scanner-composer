from __future__ import annotations

import re
from dataclasses import replace
from pathlib import PurePosixPath

import tree_sitter_go
from tree_sitter import Node

from ..linked import INSIDE
from ..model import CALLER, CONSOLE, SCREEN, FileFacts, Function, Handler, Message, Report, Suppression
from ..rules import CallRule, Rules
from ..words import ERROR_GIVEN_NO_NAME, ERROR_OF_CALL_NOT_READ, PANIC_STOPPED
from .base import NAME, RAISED, Above, Arguments, State, line_of, mentions, receiver_of, text_of
from .curly import CurlyPack
from .objective_c import ABOUT_ERROR

# What a variable with an error is called. `stderr` is the place errors are written to.
ERROR_NAME = re.compile(
    r"(?i:err(?:or)?)\d*|err(?:or)?[A-Z_]\w*|(?![Ss]td)\w*(?:[a-z0-9_]Err(?:or)?|[a-z_]err)\d*"
)
# An error that is kept under a name of its own, such as `ErrNotFound` and `io.EOF`.
KEPT_ERROR = re.compile(r"(?:\w+\.)?(?:[Ee]rr[A-Z]\w*|EOF)")
ERROR_TYPE = re.compile(r"(?:Error|Err)$")
# The parts of an error, or of an answer to a browser, that hold what it says.
TEXT_PART = re.compile(r"(?i)\"?(?:msg|message|reason|detail|details|description|err|error|errormessage|title)\"?")
# Calls that hand the error they are given to somebody.
TELLS = re.compile(r"(?i)err|fail|fatal|warn|abort|panic|report|notify|retry|skip")
LEAVES = {"return_statement", "continue_statement", "break_statement", "goto_statement"}
# Questions whose error is the answer: the file is not there.
ASKS = re.compile(r"(?:\.|^)(?:Stat|Lstat|LookPath|Access)$")
# Functions whose answer is yes or no.
YES_OR_NO = re.compile(
    r"(?:is|has|can|should|valid|exists?|try|supports?|looks|contains|matches)(?![a-z])|\w*(?:Exists?|Valid)$"
)
# `log.Print` is for any kind of line. What it says, or the test around it, tells whether it is about an error.
ANY_LINE = {"Print", "Printf", "Println", "Output"}
TO_ERRORS = re.compile(
    r"(?:^|\.)(?:Stderr|ErrOut|ErrOrStderr\(\)|ErrWriter|OutOrStderr\(\))$|"
    r"^(?:stderr|errOut|errW(?:riter)?)$"
)
TO_STREAM = {"Fprint", "Fprintf", "Fprintln", "WriteString"}
CONVERSION = re.compile(r"%%|%[-+# 0]*(?:\[\d+\])?[\d*]*(?:\.[\d*]+)?(?:\[\d+\])?[a-zA-Z]")
WORD = re.compile(r"[^\W\d_]{2,}")
CODE_OF_ERROR = re.compile(
    r"[45]\d\d|(?:\w+\.)?Status(?:Bad|Un|Payment|Forbidden|Not|Method|Proxy|Request|Conflict|Gone|Length|Precond|Expect|"
    r"Misdir|Locked|Failed|Too|Internal|Service|Gateway|HTTP|Variant|Insufficient|Loop|Network)\w*"
)
ANSWERS = {"JSON", "AbortWithStatusJSON", "IndentedJSON", "PureJSON", "SecureJSON", "String", "XML"}
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True)
TOLD_ERROR = CallRule(names=frozenset(), goes_to=CALLER, text_only=True)
MAKES_ERROR = {("errors", "New"), ("fmt", "Errorf"), ("xerrors", "New")}
STOPPED = CallRule(names=frozenset(), goes_to=CONSOLE, message=None)
# A program of a kind that prints its own errors before it gives them back.
PRINTS_ITSELF = re.compile(r"\bExecute(?:Context|C)?\(|\bParse\(|\bRun\(")
FAILED = re.compile(r"[1-9]\d{0,2}")

# Functions of Go itself that say in their last result why they failed, and whose first ones are of no use then.
GIVES_ERROR = {
    "strconv": {"Atoi", "ParseBool", "ParseFloat", "ParseInt", "ParseUint", "Unquote"},
    "os": {"Open", "OpenFile", "Create", "CreateTemp", "MkdirTemp", "ReadFile", "ReadDir", "Getwd", "UserHomeDir",
           "UserConfigDir", "UserCacheDir", "Hostname", "Executable", "Readlink", "Pipe"},
    "io": {"ReadAll", "Copy", "CopyN", "ReadFull"},
    "ioutil": {"ReadAll", "ReadFile", "ReadDir", "TempFile", "TempDir"},
    "json": {"Marshal", "MarshalIndent"}, "xml": {"Marshal", "MarshalIndent"}, "yaml": {"Marshal"},
    "http": {"Get", "Post", "PostForm", "NewRequest", "NewRequestWithContext"},
    "url": {"Parse", "ParseRequestURI", "QueryUnescape", "PathUnescape", "ParseQuery"},
    "time": {"Parse", "ParseInLocation", "ParseDuration", "LoadLocation"},
    "filepath": {"Abs", "Rel", "EvalSymlinks", "Glob"}, "net": {"Dial", "DialTimeout", "Listen", "LookupHost"},
    "sql": {"Open"}, "regexp": {"Compile"}, "template": {"ParseFiles", "ParseGlob"},
    "base64": set(), "hex": {"DecodeString"}, "rand": {"Read", "Int"}, "exec": {"LookPath"},
    "user": {"Current", "Lookup"}, "binary": {"ReadUvarint", "ReadVarint"},
}
# Those that do something and give back nothing else.
ONLY_AN_ERROR = {
    "os": {"WriteFile", "Rename", "Mkdir", "MkdirAll", "Chmod", "Chown", "Chdir", "Link", "Symlink", "Truncate"},
    "ioutil": {"WriteFile"}, "io": {"Copy", "CopyN", "ReadFull"},
    "json": {"Unmarshal"}, "xml": {"Unmarshal"}, "yaml": {"Unmarshal"}, "toml": {"Unmarshal"},
    "http": {"ListenAndServe", "ListenAndServeTLS", "Serve"}, "binary": {"Read", "Write"}, "flag": set(),
}
# An error that has a name ending in what it is, such as `cobra.ShellCompDirectiveError`.
NAMED_ERROR = re.compile(r"(?:\w+\.)?\w*(?:Error|Err)")
# Errors whose reason is in the text that was read, which the new message can name itself.
READS_TEXT = re.compile(r"\bstrconv\.\w+\(")
NOT_NIL = re.compile(r"[\w.]+\s*!=\s*nil\b")
# A text that says something, in quotes.
SAYS = re.compile(r"[\"`][^\"`\n]*[^\W\d_]{2,} [^\"`\n]*[^\W\d_]{2,}")
# The line that every program writing Go puts at the top of what it writes.
WRITTEN_BY_PROGRAM = re.compile(rb"// Code generated .* DO NOT EDIT\.\r?")
# The comments before the first code. Anywhere else, such as in a text, that line means nothing.
HEAD = re.compile(rb"\s*+(?:(//[^\n]*+)|/\*.*?\*/)", re.DOTALL)
MAX_HEAD = 20_000
NO_FAILURE = {"", "nil", "0", "true"}
# How much of the code after a test is looked through for its error.
MAX_AFTER = 4000
MAX_TEST = 500
MAX_PENDING = 20_000
MAX_TOLD = 20


def _is_written(source: bytes) -> bool:
    """True when a comment above all code says that a program wrote this."""
    place = 0
    while head := HEAD.match(source, place, MAX_HEAD):
        if head[1] and WRITTEN_BY_PROGRAM.fullmatch(head[1]) and source[: head.start(1)][-1:] in (b"", b"\n"):
            return True
        place = head.end()
    return False


class GoPack(CurlyPack):
    name = "Go"
    extensions = (".go",)
    rule_pack = "go"
    finds_by = "folder"
    class_types = frozenset()
    function_types = frozenset({"function_declaration", "method_declaration"})
    scope_types = function_types | {"func_literal"}
    noted_types = frozenset({
        "short_var_declaration", "assignment_statement", "var_spec", "const_spec", "range_clause", "type_spec",
        "import_spec", "receive_statement", "type_switch_statement",
    })
    assignment_types = frozenset({"short_var_declaration", "assignment_statement"})
    nesting_types = frozenset({"argument_list"})
    call_type = "call_expression"
    created_type = "composite_literal"
    error_type = ERROR_TYPE
    identifier_types = frozenset({"identifier", "field_identifier"})
    string_types = frozenset({"interpreted_string_literal", "raw_string_literal"})

    def __init__(self) -> None:
        super().__init__()
        # The test that the handler about to be read belongs to, and the code of the function around it.
        self._test: Node | None = None
        self._full = ""
        self._inside: Node | None = None
        self._above: Above | None = None
        self._is_test = self._is_written = False
        # Where the handlers begin whose error says that a text is no number.
        self._reads_text: set[int] = set()
        # How many results each function of this file has, when the last one is an error. None for two of one name.
        self._gives: dict[tuple[str, str], int | None] = {}
        # Calls whose error is not read, which are only known to give one once all functions are.
        self._unread: list[tuple[tuple[str, str], int, Node, Function | None]] = []

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_go.language()

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        self._gives, self._unread = {}, []
        self._reads_text = set()
        self._is_test = rules.path.endswith("_test.go")
        self._is_written = _is_written(source)
        folder = PurePosixPath(rules.path).parent.as_posix()
        self._folder = "" if folder == "." else folder
        return super().read(source, rules, extension)

    def finish(self, facts: FileFacts) -> None:
        facts.links.module = self._folder
        facts.by_program = self._is_written
        if self._is_written:
            # Nobody can change it here. What it says is listed, so that it can be found.
            facts.handlers, facts.suppressions, self._unread = [], [], []
        for called, results, node, function in self._unread:
            if self._gives.get(called) == results and facts.has_room(node.end_byte - node.start_byte):
                words = ERROR_GIVEN_NO_NAME if results > 1 else ERROR_OF_CALL_NOT_READ
                facts.suppressions.append(Suppression(line_of(node), text_of(node), function, words))
        self._gives, self._unread = {}, []

    # Functions, which can stand outside the type they belong to.

    @staticmethod
    def _method_of(node: Node) -> tuple[str, str]:
        """The type that a method belongs to, and the name it has for the one it is called on."""
        listed = node.child_by_field_name("receiver")
        given = listed.named_children[0] if listed is not None and listed.named_child_count else None
        if given is None:
            return "", ""
        kind = text_of(given.child_by_field_name("type")).lstrip("*( ").split("[", 1)[0]
        return kind.strip(") "), text_of(given.child_by_field_name("name"))

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        name = text_of(node.child_by_field_name("name"))
        results = self._results(node)
        if results and results[-1] == "error":
            key = self._method_of(node)[0], name
            self._gives[key] = None if key in self._gives else len(results)
        return Function(name, [one for one in self.parameters(node)[0] if one != "_"])

    @staticmethod
    def _results(node: Node) -> list[str]:
        """The types of what a function gives back."""
        listed = node.child_by_field_name("result")
        if listed is None or listed.type != "parameter_list":
            return [text_of(listed)] if listed is not None else []
        found = []
        for one in listed.named_children:
            if one.type == "parameter_declaration":
                found += [text_of(one.child_by_field_name("type"))] * max(1, len(one.children_by_field_name("name")))
        return found

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        names: list[str] = []
        places: dict[str, int | None] = {}
        place = 0
        for one in listed.named_children if listed is not None else ():
            if one.type not in ("parameter_declaration", "variadic_parameter_declaration"):
                continue
            given = one.children_by_field_name("name")
            for name in map(text_of, given):
                names.append(name)
                if name != "_":
                    places[name] = place
                place += 1
            place += not given
        return names, places, None

    def function_owner(self, node: Node, above: Above | None) -> str | None:
        return self._method_of(node)[0] or None if node.type == "method_declaration" else ""

    @staticmethod
    def _method_around(above: Above | None) -> Node | None:
        """The method that the code is in, also from a function without a name inside it."""
        while above is not None and above.scope is not None:
            if above.scope.type != "func_literal":
                return above.scope if above.scope.type == "method_declaration" else None
            while above is not None and above.node != above.scope:
                above = above.above
            above = above.above if above is not None else None
        return None

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        if not owner:
            return ""
        method = self._method_around(above)
        if method is not None:
            kind, name = self._method_of(method)
            if name == owner:
                return kind or None
        return super().owner_name(owner, above)

    # Names.

    @staticmethod
    def _listed(node: Node | None) -> list[Node]:
        if node is None:
            return []
        return node.named_children if node.type == "expression_list" else [node]

    def _sides(self, node: Node) -> tuple[list[Node], list[Node]]:
        return self._listed(node.child_by_field_name("left")), self._listed(node.child_by_field_name("right"))

    def _statements(self, block: Node | None) -> list[Node]:
        inside = block.named_children if block is not None else []
        listed = next((one for one in inside if one.type == "statement_list"), None)
        return [c for c in listed.named_children if c.type not in self.comment_types] if listed is not None else []

    @staticmethod
    def _block(above: Above | None) -> Node | None:
        """What a name that is made here belongs to: the block around it, or the test or the loop it stands in."""
        for node in above.nodes() if above is not None else ():
            if node.type in ("for_clause", "statement_list", "range_clause"):
                continue
            return node
        return None

    def note(self, node: Node, state: State) -> None:
        kind, above = node.type, state.above
        if kind == "type_spec":
            state.class_found(text_of(node.child_by_field_name("name")), [])
        elif kind == "import_spec":
            path = text_of(node.child_by_field_name("path")).strip('"`')
            given = text_of(node.child_by_field_name("name"))
            last = re.sub(r"/v\d+$", "", path).rsplit("/", 1)[-1]
            state.imported(given or re.sub(r"^go-|[.-]go$|\.v\d+$", "", last), path, "*")
        elif kind in ("var_spec", "const_spec"):
            values = self._listed(node.child_by_field_name("value"))
            names = node.children_by_field_name("name")
            for place, name in enumerate(names):
                value = values[place] if len(values) == len(names) else None
                if above is not None and above.scope is None:
                    state.name_set(text_of(name), node, self._words_of(value))
                else:
                    self._put_here(text_of(name), node, value, state, bool(values))
        elif kind in ("short_var_declaration", "assignment_statement", "range_clause", "receive_statement"):
            left, right = self._sides(node)
            makes = any(child.type == ":=" for child in node.children)
            replaced = makes or text_of(node.child_by_field_name("operator")) == "="
            for place, name in enumerate(left):
                known = kind in self.assignment_types and len(right) == len(left) and replaced
                value = right[place] if known else None
                if name.type == "selector_expression" and name.child_by_field_name("operand").type == "identifier":
                    self._note_part(name, node, value, state)
                elif name.type == "identifier" and text_of(name) != "_":
                    if makes:
                        self._put_here(text_of(name), node, value, state)
                    else:
                        state.facts.names.put(text_of(name), node, value, above)
        elif kind == "type_switch_statement" and (alias := node.child_by_field_name("alias")) is not None:
            for name in self._listed(alias):
                state.facts.names.declare(node, text_of(name))

    def _words_of(self, value: Node | None) -> Node | None:
        """The text in `errors.New("...")`, for an error that is kept under a name."""
        if value is None or value.type != self.call_type or self.split(value) not in MAKES_ERROR:
            return value
        given = self.arguments(value.child_by_field_name("arguments")).positional
        return given[0] if len(given) == 1 and given[0].type in self.string_types else value

    def _put_here(self, name: str, node: Node, value: Node | None, state: State, given: bool = True) -> None:
        names = state.facts.names
        home = self._block(state.above) or state.facts.root
        names.declare(home, name)
        if given:
            names.put(name, node, value, state.above)
        if value is not None and value.type == "func_literal" and state.above is not None:
            # Two functions inside one have one place. What stands for both is not known.
            names.local.setdefault((home.id, name), f"{INSIDE}{value.start_byte}")

    def _note_part(self, left: Node, node: Node, value: Node | None, state: State) -> None:
        owner, name = text_of(left.child_by_field_name("operand")), text_of(left.child_by_field_name("field"))
        state.facts.names.put_part(owner, name, node, value, state.above)

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        owner = node.child_by_field_name("operand") if node.type == "selector_expression" else None
        if owner is None or owner.type != "identifier":
            return None
        return text_of(owner), text_of(node.child_by_field_name("field"))

    # Errors that are looked at.

    @staticmethod
    def _tested(test: Node | None, sign: str) -> str:
        """The name of the error in `err != nil`, also where more is asked."""
        waiting, steps = [test] if test is not None and test.end_byte - test.start_byte <= MAX_TEST else [], 0
        while waiting and steps < 50:
            one, steps = waiting.pop(0), steps + 1
            if one.type == "parenthesized_expression":
                waiting += one.named_children
            elif one.type == "binary_expression":
                left, right = one.child_by_field_name("left"), one.child_by_field_name("right")
                by = text_of(one.child_by_field_name("operator"))
                if by == "&&" or (by == "||" and sign == "!="):
                    waiting += [left, right]
                elif by == sign and "nil" in (left.type, right.type):
                    other = left if right.type == "nil" else right
                    if other.type in ("identifier", "selector_expression"):
                        return text_of(other)
        return ""

    def _caught(self, test: Node, sign: str) -> str:
        """The name of the error that a test is about, and nothing for a test on any other value."""
        self._full = self._tested(test.child_by_field_name("condition"), sign)
        name = self._full.rpartition(".")[2]
        if not name or ERROR_NAME.fullmatch(name):
            return name
        # `if r := recover(); r != nil`
        begun = test.child_by_field_name("initializer")
        made = begun if begun is not None else self._before(test)
        stopped = made is not None and re.fullmatch(rf"{re.escape(name)}\s*:?=\s*recover\(\)", text_of(made))
        return name if stopped else ""

    def _before(self, node: Node) -> Node | None:
        before = node.prev_named_sibling
        while before is not None and before.type in self.comment_types:
            before = before.prev_named_sibling
        return before if before is not None and before.end_byte - before.start_byte <= MAX_TEST else None

    def is_handler(self, node: Node, above: Above | None) -> bool:
        """The block of `if err != nil { }`, the `else` of `if err == nil { }`, and `case err != nil:`."""
        if above is None:
            return False
        self._test, self._inside, self._above = above.node, above.scope, above
        self._full = ""
        if node.type == "expression_case":
            listed = self._listed(node.child_by_field_name("value"))
            names = (self._tested(one, "!=").rpartition(".")[2] for one in listed)
            self._name = next((name for name in names if ERROR_NAME.fullmatch(name)), "")
            self._test = node
            return bool(self._name)
        if node.type != "block" or above.node.type != "if_statement":
            return False
        sign = "!=" if above.node.child_by_field_name("consequence") == node else "=="
        self._name = self._caught(above.node, sign)
        if self._is_test and (sign == "==" or "." in self._full):
            # A test that wants an error, or that reads in its table whether one is to come.
            return False
        return bool(self._name)

    def read_handler(self, node: Node) -> Handler:
        inside = next((c for c in node.named_children if c.type == "statement_list"), None)
        statements = self._statements(node)
        handler = Handler(
            line=line_of(self._test), source=text_of(self._test), function=None, broad=True, technical=True,
            empty=not statements, error_names={self._name}, first_statement=self.first_line(statements),
            body_start=node.start_byte if node.type == "block" else node.children[0].end_byte + 1,
        )
        if node.type == "expression_case":
            handler.body_start = inside.start_byte if inside is not None else node.end_byte
        begun = self._test.child_by_field_name("initializer")
        made = begun if begun is not None else self._before(self._test)
        if made is not None and READS_TEXT.search(text_of(made)):
            self._reads_text.add(handler.body_start)
        handler.uses_error = (
            self._is_used_later(node, statements) or self._is_an_answer(statements)
            or self._gives_reason(statements) or self._is_kept() or self._stops_with(statements) != ""
        )
        return handler

    def _is_used_later(self, node: Node, statements: list[Node]) -> bool:
        """Whether the error is given back or looked at after the block that did something about it."""
        last, inside = statements[-1] if statements else None, self._inside
        if last is not None and last.type == "return_statement" and not last.named_child_count:
            # It gives back what the results of the function hold, by their names.
            return self._is_result()
        if last is not None and last.type in LEAVES and last.type != "break_statement":
            return False
        if inside is not None and inside.type == "func_literal" and self._is_result():
            # `defer` runs it, and the error is given back after that.
            return True
        end = inside.end_byte if inside is not None else node.end_byte
        after = self._source[node.end_byte : min(end, node.end_byte + MAX_AFTER)].decode("utf-8", "replace")
        found = re.search(rf"(?<![\w.]){re.escape(self._name)}\b(?!\s*(?:,[\s\w.,]{{0,100}})?:?=(?!=))", after)
        other = re.search(rf"(?<![\w.]){re.escape(self._name)}\b", after)
        return found is not None and found.start() == other.start()

    def _is_result(self) -> bool:
        """Whether the error is a result of the function, by its name. What `defer` runs belongs to that function."""
        above = self._above
        while above is not None and above.scope is not None:
            listed = above.scope.child_by_field_name("result")
            if listed is not None and mentions(text_of(listed), {self._name}):
                return True
            while above is not None and above.node != above.scope:
                above = above.above
            steps = 0
            while above is not None and steps < 3 and above.node.type != "defer_statement":
                above, steps = above.above, steps + 1
            if above is None or above.node.type != "defer_statement":
                return False
        return False

    def _is_kept(self) -> bool:
        """`if r.err != nil { return false }`, in a method of `r`: whoever has `r` can still ask for it."""
        owner, dot, _ = self._full.rpartition(".")
        method = self._method_around(self._above) if dot else None
        return method is not None and self._method_of(method)[1] == owner

    def _gives_reason(self, statements: list[Node]) -> bool:
        """Whether another error, or a text that says what is wrong, is given back or put in a list of problems."""
        last = statements[-1] if statements else None
        for one in map(text_of, statements[:MAX_TOLD]):
            if "append(" in one[:MAX_TEST] and SAYS.search(one[:MAX_AFTER]):
                return True
        if last is None or last.type != "return_statement" or not last.named_child_count:
            return False
        given = self._listed(last.named_children[0])
        said = text_of(given[-1])
        results = self._results(self._inside) if self._inside is not None else []
        if results and results[-1] == "error" and len(results) == len(given) and said != "nil":
            return True
        texts = [text_of(one)[:MAX_TEST] for one in given]
        return any(NAMED_ERROR.fullmatch(one) or ERROR_NAME.fullmatch(one) or SAYS.search(one) for one in texts)

    def _is_an_answer(self, statements: list[Node]) -> bool:
        """`if _, err := os.Stat(path); err != nil { return false }` asks whether something is there."""
        if not statements:
            return False
        begun = self._test.child_by_field_name("initializer")
        made = begun if begun is not None else self._before(self._test)
        right = self._listed(made.child_by_field_name("right")) if made is not None else []
        if right and right[0].type == self.call_type and ASKS.search(text_of(right[0].child_by_field_name("function"))):
            return True
        if len(statements) != 1 or statements[0].type not in LEAVES:
            return False
        said = text_of(statements[0])
        if self._inside is not None and self._inside.type == "func_literal" and self._results(self._inside) == ["bool"]:
            # A question handed to another function, which asks again or goes on.
            return re.search(r"\b(?:false|true)$", said) is not None
        name = text_of(self._inside.child_by_field_name("name")) if self._inside is not None else ""
        return bool(YES_OR_NO.match(name[:1].lower() + name[1:])) and re.search(r"\b(?:false|true)$", said) is not None

    def parse(self, parser, source: bytes):  # noqa: ANN001, ANN201 - as in the class above
        self._source = source
        return super().parse(parser, source)

    # What reports an error.

    def visit(self, node: Node, state: State) -> None:
        kind = node.type
        if kind == "expression_statement":
            self._visit_alone(node, state)
        elif kind in self.assignment_types:
            self._visit_unnamed(node, state)
            left, right = self._sides(node)
            if len(left) == len(right):
                for name, value in zip(left, right, strict=True):
                    self.visit_assignment(node, name, value, state)
        elif kind == "return_statement":
            self._visit_return(node, state)
        elif kind == "if_statement":
            self._visit_silent_stop(node, state)
        elif kind == self.created_type:
            self._visit_literal(node, state)
            return
        elif kind == "type_conversion_expression" and node.named_children[0].type == "generic_type":
            # `load[Order](id)` can be a call as well.
            state.note_call(node, text_of(node.named_children[0].child_by_field_name("type")).rpartition(".")[2])
        super().visit(node, state)

    def split(self, node: Node) -> tuple[str, str]:
        called = node.child_by_field_name("function")
        if called is None:
            return "", ""
        if called.type == "selector_expression":
            return receiver_of(called.child_by_field_name("operand")), text_of(called.child_by_field_name("field"))
        return ("", text_of(called)) if called.type == "identifier" else ("(long)", "")

    def visit_call(self, node: Node, state: State) -> None:
        receiver, name = self.split(node)
        state.note_call(node, name)
        arguments = self.arguments(node.child_by_field_name("arguments"))
        given = arguments.positional
        if name == "panic" and not receiver:
            self._visit_panic(node, arguments, state)
            return
        if name in ANSWERS and len(given) > 1 and CODE_OF_ERROR.fullmatch(text_of(given[0])):
            if given[1].type not in (self.created_type, "unary_expression"):
                self._report(node, f"{receiver}.{name}", SHOWN, Arguments(given[1:], {}, arguments.source), state)
            return
        if name in TO_STREAM and given:
            stream = text_of(given[0]) if name != "WriteString" else receiver
            if not TO_ERRORS.search(stream[-60:]):
                return
            arguments.positional = given[1:] if name != "WriteString" else given
            receiver = "stderr"
            if not self._is_about_error(arguments.source, state) and not self._stops_after(state):
                # Programs write how far they are to the same place.
                return
        elif name in ANY_LINE and not self._is_about_error(arguments.source, state):
            return
        elif name in ("print", "println") and not self._is_about_error(arguments.source, state):
            return
        if (receiver, name) == ("zap", "Error"):
            # It makes a part of a line for the log, and writes none.
            return
        # `log.Error()` only begins a line in zerolog. Its words come later.
        rule = state.rules.find_call(receiver, name, arguments) if arguments.positional or name != "Error" else None
        if rule is None:
            if state.handler is not None and TELLS.search(name):
                state.note_error_use()
            before = len(state.facts.reports)
            state.follow_call(node, receiver, name, arguments)
            self._add_values(state.facts.reports[before:], given)
            return
        if rule.goes_to == CALLER:
            state.note_raise()
            self._note_lost(node, arguments.source, state)
        elif rule.scored:
            self.note_told(arguments, rule, state)
        else:
            state.note_error_use()
        # `log.WithError(err).Error("...")`, where the error stands before the text.
        before = mentions(receiver, state.error_names()) or ".WithError(" in receiver or ".Err(" in receiver
        self._report(node, f"{receiver}.{name}" if receiver else name, rule, arguments, state, before)

    def _note_lost(self, node: Node, source: str, state: State) -> None:
        """Notes a new error that does not say what the first one was, unless the code knows which one it is."""
        names = state.error_names()
        if state.handler is None or mentions(source, names) or state.handler.body_start in self._reads_text:
            return
        # `if errors.Is(err, fs.ErrNotExist)` has settled it.
        if not any(mentions(NOT_NIL.sub("", test), names) for test in state.conditions()):
            state.note_unchained(node)

    def _report(
        self, node: Node, call: str, rule: CallRule, arguments: Arguments, state: State, has_cause: bool = False
    ) -> None:
        if arguments.positional and text_of(arguments.positional[0]) in ('""', "``") and rule.goes_to == CALLER:
            state.report(node, "new error", RAISED, Arguments([], {}, ""), has_cause)
            return
        if rule.names_item and rule.message:
            # What stands before the text, such as the code of the error, is not the item.
            arguments.positional, rule = arguments.positional[rule.message :], replace(rule, message=0)
        if rule.goes_to == CALLER and (state.above is None or state.above.scope is None):
            # An error that is kept under a name. The code that gives it back says what it is about.
            rule = replace(rule, scored=False)
        has_cause = has_cause or any(map(self._is_an_error, map(text_of, arguments.positional)))
        if self._is_written:
            rule = replace(rule, scored=False)
        before, held = len(state.facts.reports), len(state.facts.held)
        state.report(node, call, rule, arguments, has_cause)
        for report in state.facts.reports[before:]:
            message = report.message
            if message is not None and rule.goes_to != SCREEN:
                known = state.error_names()
                message.values = [one for one in message.values if mentions(one, known) or not self._is_an_error(one)]
            if message is not None and rule.goes_to != SCREEN and not WORD.search(CONVERSION.sub("", message.literal)):
                # `log.Fatal(err)`. In Go an error is given its words on its way up, so they are judged there.
                message.literal, message.values = "", []
        if rule.goes_to == CALLER:
            # `fmt.Errorf("%w: %d", ErrGone, id)`, whose text is known once that of `ErrGone` is.
            for one in state.facts.held[held:]:
                values = [v for v in self.telling_values(arguments.positional) if not v.startswith(('"', "`"))]
                one.beside = one.beside or [v for v in values if not self._is_an_error(v)]

    @staticmethod
    def _is_an_error(value: str) -> bool:
        """True for `err`, `zap.Error(err)` and `ErrNotFound`, which say why and not which item."""
        return len(value) <= MAX_TEST and (
            KEPT_ERROR.fullmatch(value) is not None or any(map(ERROR_NAME.fullmatch, NAME.findall(value)))
        )

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        picked = super().pick(arguments, rule, rules)
        if picked is None or picked.type not in self.string_types or WORD.search(CONVERSION.sub("", text_of(picked))):
            return picked
        # `"%s\n", text`
        behind = [one for one in arguments.positional if one.start_byte > picked.start_byte]
        told = next((one for one in behind if self.holds_text(one, rules)), None)
        told = told or next((one for one in behind if KEPT_ERROR.fullmatch(text_of(one))), None)
        return told or (behind[0] if len(behind) == 1 else picked)

    def _add_values(self, reports: list[Report], given: list[Node]) -> None:
        """What `s.fail("no order %d", id)` puts in the text, where `fail` hands both on."""
        at = next((place for place, one in enumerate(given) if one.type in self.string_types), None)
        for report in reports if at is not None else ():
            message = report.message
            if message is not None and not message.values and CONVERSION.sub("", message.literal) != message.literal:
                message.values += [one for one in self.telling_values(given[at + 1 :]) if not self._is_an_error(one)]

    def _stops_after(self, state: State) -> bool:
        """Whether the code gives up after the line it is in."""
        line, after = None, None
        for one in state.around():
            if one.type in self.scope_types or one.type == "statement_list":
                after = line.next_named_sibling if line is not None and one.type == "statement_list" else None
                break
            line = one
        for _ in range(4):
            if after is None:
                return False
            if after.type == "return_statement":
                given = self._listed(after.named_children[0]) if after.named_child_count else []
                return bool(given) and text_of(given[-1]) not in NO_FAILURE
            if self._stops_with([after]):
                return True
            after = after.next_named_sibling
        return False

    def _is_about_error(self, source: str, state: State) -> bool:
        return state.handler is not None or any(
            ABOUT_ERROR.search(one[:MAX_TEST]) for one in (source, *state.conditions())
        )

    def _visit_panic(self, node: Node, arguments: Arguments, state: State) -> None:
        state.note_raise()
        if "Errorf(" not in arguments.source and "errors.New(" not in arguments.source:
            self._note_lost(node, arguments.source, state)
        if arguments.positional and self.holds_text(arguments.positional[0], state.rules):
            self._report(node, "panic", RAISED, arguments, state)

    def _visit_return(self, node: Node, state: State) -> None:
        given = self._listed(node.named_children[0]) if node.named_child_count else []
        if not given:
            return
        last = given[-1]
        said = text_of(last)
        if state.handler is not None and KEPT_ERROR.fullmatch(said) and said not in state.error_names():
            # Whoever gets it can tell which error it is by its name.
            state.note_raise()
        scope = state.above.scope if state.above is not None else None
        if scope is None or scope.type != "method_declaration" or len(given) != 1:
            return
        if text_of(scope.child_by_field_name("name")) == "Error" and self._results(scope) == ["string"]:
            kind = self._method_of(scope)[0]
            if state.facts.links.has_room(kind):
                state.facts.links.errors.setdefault(kind, line_of(node))
            if self.holds_text(last, state.rules) and text_of(last) not in ('""', "``"):
                rule = CallRule(names=frozenset(), goes_to=CALLER, text_only=True, has_cause=True)
                self._report(node, kind, rule, Arguments([last], {}, text_of(last)), state)

    def _visit_literal(self, node: Node, state: State) -> None:
        """`&OrderError{Msg: "..."}`, and the text in the answer to a browser, `gin.H{"error": "..."}`."""
        kind = text_of(node.child_by_field_name("type"))[:200]
        is_error = ERROR_TYPE.search(kind) is not None and "[" not in kind
        answer = self._answer(state)
        if is_error:
            state.note_raise()
            source = text_of(node)
            if "Errorf(" not in source and "errors.New(" not in source:
                self._note_lost(node, source, state)
        elif not answer:
            return
        for pair in node.child_by_field_name("body").named_children:
            if pair.type != "keyed_element":
                continue
            key, value = pair.child_by_field_name("key"), pair.child_by_field_name("value")
            value = value.named_children[0] if value is not None and value.named_child_count else None
            if value is None or not TEXT_PART.fullmatch(text_of(key)):
                continue
            if answer or self.holds_text(value, state.rules):
                rule, name = (TOLD_ERROR, kind) if is_error and not answer else (SHOWN, answer)
                self._report(node, name, rule, Arguments([value], {}, text_of(node)), state)
                return

    def _answer(self, state: State) -> str:
        """The call that a value is given to, when that answers a browser with the code of an error."""
        for steps, one in enumerate(state.around()):
            if steps > 3 or one.type not in ("argument_list", "unary_expression", self.call_type):
                return ""
            if one.type == self.call_type:
                receiver, name = self.split(one)
                given = self.arguments(one.child_by_field_name("arguments")).positional
                told = name in ANSWERS and given and CODE_OF_ERROR.fullmatch(text_of(given[0]))
                return f"{receiver}.{name}" if told else ""
        return ""

    def _stops_with(self, statements: list[Node]) -> str:
        """The code in `os.Exit(1)`, when that is all a block does."""
        call = statements[0].named_children[0] if len(statements) == 1 and statements[0].named_child_count else None
        if call is None or call.type != self.call_type or self.split(call) != ("os", "Exit"):
            return ""
        code = text_of(call.child_by_field_name("arguments")).strip("() ")
        return code if FAILED.fullmatch(code) else ""

    def _visit_silent_stop(self, node: Node, state: State) -> None:
        """`if !ready { os.Exit(1) }`, where nothing says why."""
        body = node.child_by_field_name("consequence")
        statements = self._statements(body)
        code = self._stops_with(statements)
        if not code:
            return
        begun = node.child_by_field_name("initializer")
        made = begun if begun is not None else self._before(node)
        name = self._caught(node, "!=")
        # Only where the test is on an error, or on what the user typed. Any other call may have said what is wrong.
        typed = "os.Args" in text_of(node.child_by_field_name("condition"))
        if not (name or typed) or (name and made is not None and PRINTS_ITSELF.search(text_of(made))):
            return
        state.report(statements[0].named_children[0], "exit " + code, STOPPED, Arguments([], {}, ""), False)

    # Errors that nobody reads.

    def _suppress(self, node: Node, words: tuple[str, str], state: State) -> None:
        if state.facts.has_room(node.end_byte - node.start_byte):
            state.facts.suppressions.append(Suppression(line_of(node), text_of(node), state.function, words))

    def _called_here(self, node: Node, state: State) -> tuple[str, str] | None:
        """A function of this file, by its type and name."""
        receiver, name = self.split(node)
        if not receiver:
            return "", name
        method = self._method_around(state.above)
        kind, own = self._method_of(method) if method is not None else ("", "")
        return (kind, name) if own == receiver else None

    def _visit_alone(self, node: Node, state: State) -> None:
        """A call whose error nobody reads. `_ = save()` says that this is meant."""
        call = node.named_children[0] if node.named_children else None
        if call is None or call.type != self.call_type:
            return
        receiver, name = self.split(call)
        if not receiver and name == "recover":
            self._suppress(call, PANIC_STOPPED, state)
        elif name in ONLY_AN_ERROR.get(receiver, ()):
            if name == "Copy" and "Discard" in text_of(call.child_by_field_name("arguments"))[:MAX_TEST]:
                return
            self._suppress(call, ERROR_OF_CALL_NOT_READ, state)
        elif (known := self._called_here(call, state)) is not None:
            self._leave(known, 1, call, state)

    def _visit_unnamed(self, node: Node, state: State) -> None:
        """`data, _ := os.ReadFile(path)`, where the data is used and its error is not."""
        left, right = self._sides(node)
        if len(right) != 1 or right[0].type != self.call_type:
            return
        names = [text_of(one) for one in left]
        receiver, name = self.split(right[0])
        if self._is_test and name != "recover":
            # A test that uses an empty value fails on its own.
            return
        if set(names) == {"_"}:
            if name == "recover" and not receiver:
                self._suppress(node, PANIC_STOPPED, state)
            return
        if len(names) < 2 or names[-1] != "_":
            return
        if name in GIVES_ERROR.get(receiver, ()):
            self._suppress(node, ERROR_GIVEN_NO_NAME, state)
        elif (known := self._called_here(right[0], state)) is not None:
            self._leave(known, len(names), node, state)

    def _leave(self, called: tuple[str, str], results: int, node: Node, state: State) -> None:
        """Keeps a call until it is known whether its function gives an error."""
        if len(self._unread) < MAX_PENDING:
            self._unread.append((called, results, node, state.function))
        else:
            state.facts.partly_read = True

    # What a text says.

    def add_string(self, node: Node, message: Message) -> None:
        for child in node.named_children:
            if child.type == "escape_sequence":
                message.add_literal('"' if text_of(child) == '\\"' else " ")
            else:
                message.add_literal(text_of(child))

    def values_in(self, node: Node) -> list[str]:
        return [text_of(node)]

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        if node.type == "expression_list":
            return (node.named_children, []) if node.named_child_count == 1 else None
        return super().choices(node, rules)

    def created_type_of(self, node: Node) -> str:
        return text_of(node.child_by_field_name("type"))
