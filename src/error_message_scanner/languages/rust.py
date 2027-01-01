from __future__ import annotations

import re
from dataclasses import replace
from pathlib import PurePosixPath

import tree_sitter_rust
from tree_sitter import Node, Parser, Tree

from ..model import CALLER, CONSOLE, MAX_NAME, SCREEN, FileFacts, Function, Handler, Message, Suppression
from ..rules import CallRule, Rules
from ..words import ERROR_LEFT_OUT, ERROR_REPLACED, ERROR_THROWN_AWAY
from .base import MAX_DEPTH, RAISED, Above, Arguments, State, line_of, mentions, parse_without, receiver_of, text_of
from .curly import CurlyPack
from .follow import class_name
from .objective_c import ABOUT_ERROR

ERROR_TYPE = re.compile(r"(?:Error|Err|ErrorKind|Failure|Fault)$")
ERROR_CLASS = re.compile(rb"\bError\s+for\s+(\w+)")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
LOCAL = re.compile(r"_*[a-z]\w*")
# The parts of an error that hold what it says.
TEXT_PART = re.compile(r"(?i)(?:\w+_)?(?:msg|message|reason|details?|description|error|err|title|context)")
# Something in a catch that hands the error on, or says by its name that there was one.
TELLS = re.compile(
    r"(?i)err(?!no\b)|fail|fatal|warn|abort|panic|report|notify|retry|invalid|unavail|bad_?request|not_?found|"
    r"unauthori|forbidden|reject|poison|corrupt|broken|missing|exit\("
)
# Questions whose error is the answer: the text is no number, the variable is not set, nobody listens any more.
ASKS = re.compile(
    r"(?:parse(?:_(?:u?int\w*|num\w*|float|bool|(?:un)?signed|[iuf]\d+|duration|date\w*|hex|url))?|to_str|from_str|from_str_radix|from_utf8\w*|from_hex|try_into|try_from|var|var_os|metadata|symlink_metadata|"
    r"strip_prefix|try_\w+|binary_search\w*|duration_since|elapsed|compare_exchange\w*|fetch_update|recv\w*|"
    r"canonicalize|read_link|downcast\w*|into_string|into_inner|current_exe|poll_\w+)"
)
# The same, where it is asked of something: a channel, a cell that is filled once.
ASKS_ONE = {"send", "set", "select", "changed", "closed"}
# Reading a format says in which line and column it went wrong, which is worth keeping.
READS_FORMAT = re.compile(r"(?:serde_\w+|toml(?:_edit)?|ron|json5?|yaml|csv)\.")
YES_OR_NO = re.compile(
    r"(?:is|has|can|should|valid|exists?|try|supports?|looks|contains|matches)(?![a-z])|\w*_(?:exists?|valid|ok)$"
)
# Functions of Rust itself that say in their result why they failed, by what stands before them.
GIVES_ERROR = {
    "fs": {"read", "read_to_string", "read_dir", "write", "copy", "rename", "create_dir", "create_dir_all",
           "set_permissions", "hard_link", "symlink"},
    "File": {"open", "create", "create_new"}, "env": {"current_dir", "set_current_dir"},
    "serde_json": {"to_string", "to_string_pretty", "to_vec", "to_writer", "to_writer_pretty", "to_value",
                   "from_str", "from_slice", "from_reader", "from_value"},
    "toml": {"to_string", "to_string_pretty", "from_str"}, "serde_yaml": {"to_string", "from_str", "from_reader"},
    "TcpListener": {"bind"}, "TcpStream": {"connect"}, "UdpSocket": {"bind"}, "io": {"copy", "read_to_string"},
}
METHODS_WITH_ERROR = {"write_all", "sync_all", "sync_data", "read_to_end", "read_to_string", "read_exact", "set_len"}
RESULT = re.compile(r"(?:\w+::)*\w*Result\b")
# A value that takes the place of an error, and what makes nothing of it.
REPLACES = {"unwrap_or_default", "unwrap_or"}
# Functions that are given another one to run with the error, by the place of that one.
ON_ERROR = {"map_err", "or_else", "unwrap_or_else", "inspect_err", "map_or_else"}
# Calls around a text or an error that do not change what it says.
SAME = {
    "into", "to_string", "to_owned", "as_str", "as_ref", "clone", "into_boxed_str", "trim", "trim_end", "into_owned",
    "to_lowercase", "red", "bold", "yellow", "into_response", "await", "expect", "unwrap",
}
# Macros whose text can hold `{}` and `{name}`, after the values that stand before it.
PLAIN_MACROS = {"concat!", "compile_error!"}
# Signs in a text that stand for a value: `{}`, `{0}`, `{name}`, `{:?}`, and two braces for one.
SIGN = re.compile(r"\{\{|\}\}|\{([^{}:]{0,80})(:[^{}]{0,80}(?:\{[^{}]{0,80}\}[^{}]{0,80})*)?\}")
WORD = re.compile(r"[^\W\d_]{2,}")
FAILED = re.compile(r"[1-9]\d{0,2}")
BAD_CODE = re.compile(
    r"(?:\w+::)*(?:BAD_\w+|UN\w+|FORBIDDEN|NOT_\w+|METHOD_\w+|REQUEST_\w+|CONFLICT|GONE|PAYLOAD_\w+|TOO_\w+|"
    r"INTERNAL_\w+|SERVICE_\w+|GATEWAY_\w+|LOCKED|EXPECTATION_FAILED)"
)
BAD_ANSWER = re.compile(
    r"\b(?:HttpResponse|Response)::(?:Bad|Un|Forbidden|Not(?!Modified)|Conflict|Gone|Payload|Too|Internal|Service|"
    r"Gateway)\w*\(\)"
)
SHOWN = CallRule(names=frozenset(), goes_to=SCREEN, text_only=True)
TOLD_ERROR = CallRule(names=frozenset(), goes_to=CALLER, text_only=True)
OWN_WORDS = CallRule(names=frozenset(), goes_to=CALLER, text_only=True, has_cause=True)
STOPPED = CallRule(names=frozenset(), goes_to=CONSOLE, message=None)
# `expect` prints the error behind its text, so only a text that says nothing at all is worth a word.
EXPECTED = CallRule(names=frozenset(), goes_to=CONSOLE, text_only=True, has_cause=True, exact=True)
SAYS_NOTHING = re.compile(r"(?i)\W*(?:(?:an?|the|it|this|some|should|must|not|to|be|unexpected|unknown|internal|"
                          r"errors?|fail(?:ed|ure|s)?|oops|bug|wrong|went|something|work|works|ok|never|happen)\W*)*")

TEST = re.compile(r"#!?\[(?:\w+::)*(?:test|rstest|test_case|proptest|quickcheck|bench|wasm_bindgen_test)[\](]")
CONDITION = re.compile(r"#!?\[cfg\(")
# What does not matter in an attribute: its texts and the space in it.
TEXT_OR_SPACE = re.compile(r'"(?:[^"\\]|\\.)*+"|\s++')
ABOUT_TEXT = re.compile(r"#\[\s*(?:error|snafu|msg|diagnostic)\s*\(")
NAMES = {"identifier", "scoped_identifier", "field_expression"}
# What the macros read here are called. Others are left alone, as what stands in them need not be Rust.
READ_MACROS = re.compile(
    rb"(?:error|warn|critical|fatal|crit|bail)(?:_once|_span)?|"
    rb"info|debug|trace|notice|log|event|e?print(?:ln)?|write(?:ln)?|format|format_args|concat|format_err|anyhow|eyre|"
    rb"miette|whatever|ensure(?:_whatever)?|panic|(?:debug_)?assert(?:_eq|_ne)?|unreachable|todo|unimplemented|"
    rb"compile_error|dbg|tr|indoc|formatdoc"
)
# What a project calls its own, which is read when it is given a text first.
OWN_MACROS = re.compile(
    rb"(?:\w+_)?(?:error|warn|warning|critical|fatal|crit|err|bail|fail)(?:_once|_msg|_message|_log)?"
)
OWN_NAME = re.compile(r"(?:^|_)(?:err|warn|fatal|bail|fail)")
TEXT_FIRST = re.compile(rb"\s*r?#*\"")
LOGS = re.compile(rb"(?:\w+_)?(?:error|warn|warning|critical|crit|info|debug|trace|event|error_span)(?:_once)?")
# Macros that hold plain code, or arms with a block of code in each.
HOLDS_CODE = {b"stream", b"try_stream"}
HOLDS_ARMS = {b"select", b"select_biased"}
# All of Rust that matters for finding the end of a macro.
TOKEN = re.compile(
    rb"//[^\n]*|(?P<note>/\*)|(?P<raw>\b[bc]?r#{0,255}\")|(?P<text>\")|'(?:[^'\\\n]|\\[^\n][^'\n]{0,10})'|"
    rb"(?P<macro>\b[A-Za-z_]\w*+)![ \t]*(?P<opens>[(\[{])|(?P<open>[(\[{])|(?P<close>[)\]}])|"
    rb"(?P<arrow>=>)|"
    rb"(?P<sign>(?:(?<=[(,=])\s*|(?<=\n)[ \t]*)[%?](?=[\w(&*]))|"
    rb"(?P<about>\b(?:target|parent|name)\s*:(?!:))|(?P<end>;)",
    re.DOTALL,
)
# `; "text")` after values, and not `; "key" => value`.
TEXT_BEHIND = re.compile(rb"\s*+r?#*\"(?:[^\"\\]|\\.)*+\"#*+\s*+(?!=>)", re.DOTALL)
NOTE_SIGN = re.compile(rb"/\*|\*/")
TEXT_END = re.compile(rb"(?:[^\"\\]|\\.)*+\"", re.DOTALL)
# The most signs that are passed over in one file. Each one makes the parser a little slower.
MAX_CUTS = 20_000
MAX_TAILS = 50
MAX_BODY = 2000
MAX_PENDING = 20_000
MAX_SUBJECT = 2000


def _path(node: Node | None) -> str:
    """`crate::errors::Texts` with dots, as the other files know it, and without types between angle brackets."""
    if node is None or node.end_byte - node.start_byte > MAX_NAME:
        return ""
    return re.sub(r"::<.*>|<.*>|\s", "", text_of(node), flags=re.DOTALL).replace("::", ".").strip(".")


def _note_end(source: bytes, at: int) -> int:
    """Where a comment ends that is open at `at`, past those inside it, and 0 when it never does."""
    depth = 1
    for sign in NOTE_SIGN.finditer(source, at):
        depth += 1 if sign[0] == b"/*" else -1
        if not depth:
            return sign.end()
    return 0


def _is_for_tests(attribute: str) -> bool:
    """True for `#[tokio::test]` and for a condition that only a test meets, as in `#[cfg(all(test, unix))]`."""
    said = TEXT_OR_SPACE.sub("", attribute)
    if TEST.match(said):
        return True
    if not CONDITION.match(said):
        return False
    inside: list[str] = []
    for part in re.finditer(r"(\w++)(\()?|\)", said):
        if part[2]:
            inside.append(part[1])
        elif not part[1]:
            del inside[-1:]
        elif part[1] == "test" and set(inside) <= {"cfg", "all"}:
            return True
    return False


class RustPack(CurlyPack):
    name = "Rust"
    extensions = (".rs",)
    rule_pack = "rust"
    finds_by = "path"
    comment_types = frozenset({"line_comment", "block_comment"})
    class_types = frozenset({"impl_item", "trait_item"})
    function_types = frozenset({"function_item"})
    scope_types = function_types | {"closure_expression"}
    keeps_inside = False
    joined_by = "::"
    noted_types = frozenset({
        "let_declaration", "const_item", "static_item", "assignment_expression", "compound_assignment_expr",
        "match_arm", "for_expression", "let_condition", "use_declaration", "struct_item", "enum_item", "impl_item",
        "trait_item", "mod_item",
    })
    nesting_types = frozenset({"arguments", "assignment_expression"})
    call_type = "call_expression"
    created_type = "struct_expression"
    error_type = ERROR_TYPE
    identifier_types = frozenset({"identifier", "shorthand_field_identifier"})
    string_types = frozenset({"string_literal", "raw_string_literal"})

    def __init__(self) -> None:
        super().__init__()
        self._source = b""
        self._folder, self._is_root = "", False
        # Attributes that hold the text of the error that stands below them.
        self._said: list[tuple[Node, Above]] = []
        # Up to where the code is a test, and whether the next item is one.
        # How far the tests go that were met last, and what an attribute of the next one stands in.
        self._cut_off = False
        self._test_until = 0
        self._test_next: int | None = None
        # Types that are errors, whatever they are called.
        self._errors: set[str] = set()
        # The values given beside each text with signs in it, by the node of the text.
        self._beside: dict[int, list[Node]] = {}
        # The functions of this file that give back a `Result`, and the calls that leave its error unread.
        self._gives: set[tuple[str, str]] = set()
        self._unread: list[tuple[tuple[str, str], Node, tuple[str, str], Function | None]] = []
        # A place where each name is given to something. Inside a text a name has no node of its own.
        self._named: dict[str, Node] = {}
        # Where the handlers begin of which it is settled whether they lose their error.
        self._settled: set[int] = set()
        # A `match` whose other arms hold what went well.
        self._on_result: dict[int, bool] = {}

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_rust.language()

    # Macros, whose inside the parser leaves as it is.

    def parse(self, parser: Parser, source: bytes) -> Tree:
        """Reads `bail!("...")` as the call it looks like, by passing over the sign. The code itself stays as it is."""
        self._source = source
        return parse_without(parser, source, self._cuts(source))

    def _cuts(self, source: bytes) -> list[tuple[int, int]]:
        """What the parser has to pass over, in order."""
        cuts: list[tuple[int, int]] = []
        # Each bracket that is open: what kind of macro it belongs to, and where the head of its next arm begins.
        open_: list[list] = []
        next_ = 0
        self._cut_off = False
        while len(cuts) < MAX_CUTS and (found := TOKEN.search(source, next_)) is not None:
            kind, at, next_ = found.lastgroup, found.start(), found.end()
            if kind in ("note", "raw", "text"):
                if kind == "text":
                    end = TEXT_END.match(source, next_)
                    next_ = end.end() if end is not None else 0
                elif kind == "note":
                    next_ = _note_end(source, next_)
                else:
                    close = b'"' + b"#" * found[0].count(b"#")
                    next_ = source.find(close, next_) + len(close)
                    next_ = 0 if next_ < found.end() else next_
                if not next_:
                    # It is never closed, so nothing behind it is code. The parser would look for the end of each one.
                    if kind == "raw":
                        cuts.append((found.end(), len(source)))
                    self._cut_off = True
                    break
                continue
            around = open_[-1] if open_ else None
            if kind == "opens":
                name, inside = found["macro"], ""
                sign = found.end("macro")
                if name == b"vec" and found["opens"] == b"[":
                    # What is left is an array.
                    cuts.append((found.start(), sign + 1))
                elif found["opens"] == b"(" and (
                    READ_MACROS.fullmatch(name)
                    or (OWN_MACROS.fullmatch(name) and TEXT_FIRST.match(source, found.end()))
                ):
                    cuts.append((sign, sign + 1))
                    inside = "log" if LOGS.fullmatch(name) else "call"
                elif found["opens"] == b"{" and name in HOLDS_CODE | HOLDS_ARMS:
                    before = re.search(rb"(?:\w+::)*\w+$", source[max(0, sign - MAX_NAME) : sign])
                    cuts.append((sign - len(before[0]), found.end() - 1))
                    inside = "arms" if name in HOLDS_ARMS else ""
                elif around is not None and around[0] == "arms" and around[1] is None:
                    inside = "head"
                open_.append([inside, found.end() if inside in ("arms", "log") else None])
            elif kind == "open":
                if around is not None and around[0] == "arms" and around[1] is None and found["open"] != b"{":
                    # What follows an arrow and is no block. It is passed over with the next head.
                    around[1] = at
                open_.append(["", None])
            elif kind == "close" and open_:
                inside, head = open_.pop()
                if inside in ("arms", "rest") and head is not None and head < at:
                    cuts.append((head, at))
                if open_ and open_[-1][0] == "arms" and open_[-1][1] is None and found["close"] == b"}":
                    open_[-1][1] = found.end()
            elif kind == "arrow" and around is not None and around[0] == "arms" and around[1] is not None:
                after = re.compile(rb"\s*").match(source, found.end()).end()
                if source[after : after + 1] == b"{":
                    cuts.append((around[1], found.end()))
                    around[1] = None
            elif kind == "sign" and around is not None and around[0] == "log":
                cuts.append((found.end() - 1, found.end()))
            elif kind == "end" and around is not None and around[0] == "log":
                if not TEXT_BEHIND.match(source, next_):
                    # `error!(log, "text"; "id" => id)`, of which the end is found when it is closed.
                    around[:] = ["rest", found.start()]
                else:
                    # `error!(id = 5; "text")`
                    cuts.append((around[1], found.end()))
            elif kind == "about" and around is not None and around[0] == "log":
                end = re.compile(rb"\s*(?:\"[^\"\n]*\"|[&\w:.]+)\s*,").match(source, found.end())
                if end:
                    cuts.append((at, end.end()))
        self._cut_off = self._cut_off or len(cuts) >= MAX_CUTS
        # An arm that is passed over can hold signs that are as well.
        return sorted(set(cuts))

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        path = PurePosixPath(rules.path)
        folders = set(path.parts[:-1])
        self._test_until = len(source) + 1 if folders & {"tests", "benches"} or path.stem == "tests" else 0
        self._test_next, self._said, self._settled = None, [], set()
        self._folder = path.parent
        self._is_root = path.stem in ("mod", "lib", "main")
        self._stem = path.stem
        self._errors = {name.decode() for name in ERROR_CLASS.findall(source)}
        self._beside, self._gives, self._unread, self._on_result, self._named = {}, set(), [], {}, {}
        return super().read(source, rules, extension)

    def finish(self, facts: FileFacts) -> None:
        # The macros behind that place were not read as the calls they are.
        facts.partly_read = facts.partly_read or self._cut_off
        for called, node, words, function in self._unread:
            if called in self._gives and facts.has_room(node.end_byte - node.start_byte):
                facts.suppressions.append(Suppression(line_of(node), text_of(node), function, words))
        self._unread = []

    def _in_test(self, node: Node) -> bool:
        return node.start_byte < self._test_until

    # Functions and names.

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        name = text_of(node.child_by_field_name("name"))
        given = node.child_by_field_name("return_type")
        if given is not None and RESULT.match(text_of(given)[:MAX_NAME]):
            self._gives.add((class_name(above), name))
        return Function(name, [one for one in self.parameters(node)[0] if one != "self"])

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        listed = node.child_by_field_name("parameters")
        names: list[str] = []
        places: dict[str, int | None] = {}
        place = 0
        for one in listed.named_children if listed is not None else ():
            if one.type in ("self_parameter", "attribute_item", *self.comment_types):
                continue
            pattern = one.child_by_field_name("pattern") if one.type == "parameter" else one
            given = self._bound(pattern)
            names += given
            if len(given) == 1:
                places[given[0]] = place
            place += 1
        return names, places, None

    def _bound(self, pattern: Node | None) -> list[str]:
        """The names that a pattern gives to what it finds, such as `id` in `Some(Order { id, .. })`."""
        found, waiting = [], [pattern] if pattern is not None else []
        for _ in range(MAX_TAILS):
            if not waiting:
                break
            node = waiting.pop()
            if node.type in ("identifier", "shorthand_field_identifier"):
                name = text_of(node)
                if LOCAL.fullmatch(name):
                    found.append(name)
                    self._named[name] = node
                continue
            kind = node.child_by_field_name("type") or node.child_by_field_name("condition")
            waiting += [one for one in node.named_children if one != kind and one.type != "scoped_identifier"]
        return found

    def _block(self, above: Above | None) -> Node | None:
        """What a name that is made here belongs to."""
        for node in above.nodes() if above is not None else ():
            if node.type in ("block", "if_expression", "while_expression", "match_arm", *self.scope_types):
                return node
        return None

    def note(self, node: Node, state: State) -> None:
        kind, facts = node.type, state.facts
        if kind in ("struct_item", "enum_item", "impl_item", "trait_item"):
            name = _path(node.child_by_field_name("type" if kind == "impl_item" else "name")).rpartition(".")[2]
            if name and name not in facts.links.classes:
                state.class_found(name, [])
        elif kind == "use_declaration":
            self._note_use(node, state)
        elif kind == "mod_item":
            name = text_of(node.child_by_field_name("name"))
            if node.child_by_field_name("body") is None and not self._in_test(node):
                state.imported(name, self._module("self"), name)
        elif kind in ("const_item", "static_item"):
            state.name_set(text_of(node.child_by_field_name("name")), node, node.child_by_field_name("value"))
        elif kind in ("let_declaration", "let_condition"):
            pattern, value = node.child_by_field_name("pattern"), node.child_by_field_name("value")
            home = self._block(state.above) or facts.root
            plain = pattern is not None and pattern.type == "identifier"
            for name in self._bound(pattern):
                facts.names.declare(home, name)
                if value is not None or not plain:
                    facts.names.put(name, node, value if plain else None, state.above)
        elif kind in ("match_arm", "for_expression"):
            for name in self._bound(node.child_by_field_name("pattern")):
                facts.names.declare(node, name, parameter=False)
        else:
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            right = right if kind == "assignment_expression" else None
            if left is not None and left.type == "identifier":
                facts.names.put(text_of(left), node, right, state.above)
            elif left is not None and left.type == "field_expression":
                owner, name = left.child_by_field_name("value"), text_of(left.child_by_field_name("field"))
                if text_of(owner) == "self":
                    state.member_set(name, node, right)

    def _module(self, path: str) -> str:
        """`crate::errors` as the way to that file from this one. Empty for one of another library."""
        first, _, rest = path.partition(".")
        depth = 0
        if first == "crate":
            parts = self._folder.parts
            at = max((place for place, part in enumerate(parts) if part == "src"), default=None)
            if at is None:
                return rest
            depth = len(parts) - at - 1
        elif first == "super":
            depth = int(self._is_root)
            while rest == "super" or rest.startswith("super."):
                rest, depth = rest[6:], depth + 1
        elif first == "self":
            rest = rest if self._is_root else f"{self._stem}.{rest}".strip(".")
        else:
            return path
        return "." * (depth + 1) + rest

    def _note_use(self, node: Node, state: State) -> None:
        handed_on = any(one.type == "visibility_modifier" for one in node.named_children)
        waiting = [("", node.child_by_field_name("argument"))]
        for _ in range(MAX_NAME):
            if not waiting:
                break
            before, one = waiting.pop()
            if one is None:
                continue
            if one.type == "use_list":
                waiting += [(before, part) for part in one.named_children]
            elif one.type == "scoped_use_list":
                path = f"{before}.{_path(one.child_by_field_name('path'))}".strip(".")
                waiting.append((path, one.child_by_field_name("list")))
            elif one.type == "use_wildcard":
                if handed_on and one.named_child_count:
                    state.hands_on_all(self._module(f"{before}.{_path(one.named_children[0])}".strip(".")))
            else:
                alias = one.child_by_field_name("alias") if one.type == "use_as_clause" else None
                path = f"{before}.{_path(one.child_by_field_name('path') if alias is not None else one)}"
                head, _, last = path.strip(".").removesuffix(".self").rpartition(".")
                if last:
                    state.imported(text_of(alias) if alias is not None else last, self._module(head or "self"), last)

    def hides(self, node: Node, name: str) -> bool:
        """A function sees the constants outside it, and none of the variables."""
        return node.type in self.function_types and LOCAL.fullmatch(name) is not None

    def joined(self, receiver: str, name: str) -> str:
        return f"self.{name}" if receiver == "self" else super().joined(receiver, name)

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        if owner in ("self", "Self"):
            return class_name(above) or None
        return owner if not owner or DOTTED.fullmatch(owner) else None

    def _of_path(self, node: Node, state_links) -> tuple[str, str]:  # noqa: ANN001 - links of the file
        owner, _, name = _path(node).rpartition(".")
        first = owner.partition(".")[0]
        if first in ("crate", "super", "self") and "." in owner or owner in ("crate", "super"):
            for path in (owner, owner.rpartition(".")[0]):
                if path and path not in state_links.imports and state_links.has_room(path, path):
                    state_links.imports[path] = self._module(path), "*"
        return owner, name

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        if node.type == "scoped_identifier":
            owner, name = self._of_path(node, self._links)
            return (owner, name) if name else None
        if node.type == "field_expression" and text_of(node.child_by_field_name("value")) == "self":
            return "self", text_of(node.child_by_field_name("field"))
        return None

    def meant(
        self, facts: FileFacts, above: Above | None, receiver: str, name: str, count: int
    ) -> tuple[str, int | None] | None:
        receiver = re.sub(r"\s|::<.*>", "", receiver.replace("::", "."))
        return super().meant(facts, above, receiver, name, count) if not name.endswith("!") else None

    def called(self, node: Node) -> tuple[str, str, int] | None:
        node = self._bare(node)
        if node.type != self.call_type:
            return None
        function = node.child_by_field_name("function")
        if function is not None and function.type == "scoped_identifier":
            self._of_path(function, self._links)
        return *self.split(node), len(self.given(node).positional)

    # Calls.

    def split(self, node: Node) -> tuple[str, str]:
        called = node.child_by_field_name("function")
        if called is None:
            return "", ""
        given = node.child_by_field_name("arguments")
        sign = "!" if self._source[called.end_byte : called.end_byte + 1] == b"!" and given is not None else ""
        if called.type == "generic_function":
            called = called.child_by_field_name("function")
        if called.type == "field_expression":
            return receiver_of(called.child_by_field_name("value")), text_of(called.child_by_field_name("field"))
        if called.type == "scoped_identifier":
            return receiver_of(called.child_by_field_name("path")), text_of(called.child_by_field_name("name")) + sign
        return ("", text_of(called) + sign) if called.type == "identifier" else ("(long)", "")

    def _call_name(self, node: Node) -> str:
        """`String::from` and `format!`, as the rules name what gives back its text."""
        receiver, name = self.split(node)
        return f"{receiver.rpartition('::')[2]}::{name}" if receiver and not name.endswith("!") else name

    def given(self, node: Node) -> Arguments:
        """What a call is given. A text with signs in it remembers the values that stand behind it."""
        arguments = self.arguments(node.child_by_field_name("arguments"))
        name = self.split(node)[1]
        if name.endswith("!") and name not in PLAIN_MACROS:
            texts = (at for at, one in enumerate(arguments.positional[:MAX_TAILS]) if one.type in self.string_types)
            at = next(texts, None)
            if at is not None:
                self._beside[arguments.positional[at].id] = arguments.positional[at + 1 :]
        return arguments

    def _bare(self, node: Node) -> Node:
        """`"text"` in `&("text".to_string())`, and the call in `save(order).await?`."""
        for _ in range(MAX_DEPTH):
            if node.type in ("parenthesized_expression", "reference_expression", "try_expression", "await_expression"):
                inner = next((c for c in reversed(node.named_children) if c.type not in self.comment_types), None)
            elif node.type == self.call_type:
                called = node.child_by_field_name("function")
                inner = None
                if called is not None and called.type == "field_expression":
                    if text_of(called.child_by_field_name("field")) in SAME:
                        inner = called.child_by_field_name("value")
            else:
                inner = None
            if inner is None:
                return node
            node = inner
        return node

    # What a text says.

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        node = self._bare(node)
        if depth > MAX_DEPTH:
            return False
        if node.type in self.string_types:
            return True
        if node.type == "binary_expression":
            left = node.child_by_field_name("left")
            return text_of(node.child_by_field_name("operator")) == "+" and self.holds_text(left, rules, depth + 1)
        if node.type == "closure_expression":
            tails = self._tails(node.child_by_field_name("body"))
            return len(tails) == 1 and self.holds_text(tails[0], rules, depth + 1)
        if node.type != self.call_type or self._call_name(node) not in rules.wrappers:
            return False
        given = self.given(node).positional
        return bool(given) and self.holds_text(given[0], rules, depth + 1)

    def add_string(self, node: Node, message: Message) -> None:
        raw = node.type == "raw_string_literal"
        beside = self._beside.get(node.id)
        joined = False
        for child in node.named_children:
            # A backslash at the end of a line goes on with the first word of the next one.
            before, joined = joined, child.type == "escape_sequence" and text_of(child)[1:2] in ("\n", "\r")
            if joined and not raw:
                continue
            if child.type == "escape_sequence" and not raw:
                message.add_literal('"' if text_of(child) == '\\"' else " ")
            elif beside is None:
                message.add_literal(text_of(child).lstrip() if before else text_of(child))
            else:
                text = text_of(child).lstrip() if before else text_of(child)
                beside = self._add_signs(text, beside, message)

    def _add_signs(self, text: str, beside: list[Node], message: Message) -> list[Node]:
        """Puts the values into a text. Gives back those that are left for the rest of it."""
        named, plain = {}, []
        for one in beside:
            if one.type == "assignment_expression":
                named[text_of(one.child_by_field_name("left"))] = one.child_by_field_name("right")
            else:
                plain.append(one)
        at, used = 0, 0
        for sign in SIGN.finditer(text):
            message.add_literal(text[at : sign.start()])
            at = sign.end()
            if sign[0] in ("{{", "}}"):
                message.add_literal(sign[0][0])
                continue
            name = sign[1].strip()
            if not name:
                value = text_of(plain[used]) if used < len(plain) else sign[0]
                used += 1
            elif name.isdigit():
                value = text_of(plain[int(name)]) if len(name) < 4 and int(name) < len(plain) else name
            else:
                value = text_of(named[name]) if name in named else name
            message.add_value(value.strip("{}") if value.startswith("{") else value)
        message.add_literal(text[at:])
        return plain[used:] + [one for one in beside if one.type == "assignment_expression"]

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        node = self._bare(node)
        if node.type == "closure_expression" and depth <= MAX_DEPTH:
            tails = self._tails(node.child_by_field_name("body"))
            if len(tails) == 1:
                self.fill_message(tails[0], message, rules, depth + 1)
                return
        if node.type == self.call_type and self._call_name(node) in rules.wrappers and depth <= MAX_DEPTH:
            given = self.given(node).positional
            if given and self.holds_text(given[0], rules):
                for one in given if self.split(node)[1] == "concat!" else given[:1]:
                    self.fill_message(one, message, rules, depth + 1)
                return
        super().fill_message(node, message, rules, depth)

    def fill_searched(self, node: Node, message: Message, rules: Rules) -> None:
        if node.type in self.string_types and node.id not in self._beside:
            # It may stand in a macro that is not read here, or in what an error is given.
            self._beside[node.id] = []
            super().fill_searched(node, message, rules)
            del self._beside[node.id]
        else:
            super().fill_searched(node, message, rules)

    def values_in(self, node: Node) -> list[str]:
        if node.type == "assignment_expression":
            return self.values_in(node.child_by_field_name("right"))
        return [text_of(node)] if node.type not in self.string_types else []

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        bare = self._bare(node)
        if bare != node:
            return [bare], []
        if node.type == "closure_expression":
            return self._tails(node.child_by_field_name("body")), []
        if node.type in ("if_expression", "match_expression"):
            return self._tails(node), []
        if node.type == "block":
            return (self._tails(node), []) if node.named_child_count == 1 else None
        if node.type == self.call_type and self._call_name(node) in rules.wrappers:
            given = self.given(node).positional
            if len(given) == 1 and not self.holds_text(given[0], rules):
                return given, []
            # `format!("{}: {}", TEXT, id)`
            texts = [one for one in given[1:] if one.type == "identifier" and text_of(one).isupper()]
            return ([texts[0]], self.telling_values([n for n in given[1:] if n != texts[0]])) if texts else None
        return None

    def _tails(self, node: Node | None) -> list[Node]:
        """The expressions whose value `node` can have."""
        found, waiting = [], [node] if node is not None else []
        while waiting and len(found) < MAX_TAILS:
            part = waiting.pop()
            if part.type == "expression_statement":
                closed = part.child_count and part.child(part.child_count - 1).type == ";"
                inside = part.named_children[0] if part.named_child_count else None
                if inside is not None and (not closed or inside.type == "return_expression"):
                    waiting.append(inside)
            elif part.type in ("block", "unsafe_block", "else_clause", "return_expression", "async_block"):
                last = next((c for c in reversed(part.named_children) if c.type not in self.comment_types), None)
                if last is not None and last.type != "let_declaration":
                    waiting.append(last)
            elif part.type == "if_expression":
                branches = part.child_by_field_name("alternative"), part.child_by_field_name("consequence")
                waiting += filter(None, branches)
            elif part.type == "match_expression":
                body = part.child_by_field_name("body")
                arms = [one.child_by_field_name("value") for one in body.named_children if one.type == "match_arm"]
                waiting += filter(None, reversed(arms[:MAX_TAILS]))
            else:
                found.append(part)
        return found

    def raises(self, node: Node) -> bool:
        return node.type == self.call_type and self.split(node)[1] in ("bail!", "panic!", "unreachable!", "exit")

    # Errors that are caught.

    def _errors_in(self, pattern: Node | None) -> tuple[bool, set[str], bool]:
        """Whether a pattern is that of an error, the names it gives it, and whether it takes every error."""
        if pattern is None or pattern.end_byte - pattern.start_byte > MAX_SUBJECT:
            return False, set(), False
        waiting, names, found, broad = [pattern], set(), False, False
        for _ in range(MAX_TAILS):
            if not waiting:
                break
            one = waiting.pop()
            if one.type == "tuple_struct_pattern" and _path(one.child_by_field_name("type")) in ("Err", "Result.Err"):
                inside = [c for c in one.children if c.is_named or c.type == "_"][1:]
                found = True
                names |= {name for part in inside for name in self._bound(part)}
                broad = broad or all(
                    part.type in ("_", "identifier", "ref_pattern", "mut_pattern", "remaining_field_pattern") and
                    (part.type != "identifier" or LOCAL.fullmatch(text_of(part)) is not None) for part in inside
                )
            elif one.type in ("match_pattern", "or_pattern", "tuple_struct_pattern", "tuple_pattern",
                              "reference_pattern", "captured_pattern"):
                kind = one.child_by_field_name("type")
                guard = one.child_by_field_name("condition")
                waiting += [c for c in one.named_children if c not in (kind, guard)]
        return found, names, broad

    @staticmethod
    def _is_ok(pattern: Node | None) -> bool:
        return pattern is not None and re.match(r"Ok\s*\(", text_of(pattern)[:20]) is not None

    def _let(self, condition: Node | None) -> Node | None:
        """The `let Err(e) = save()` in the test of an `if`, also where more is asked."""
        if condition is not None and condition.type == "let_chain":
            return next((one for one in condition.named_children if one.type == "let_condition"), None)
        return condition if condition is not None and condition.type == "let_condition" else None

    def _goes_well(self, block: Node) -> bool:
        """Whether a `match` has an arm for `Ok(...)` and none for `Err(...)`, so that `_` stands for the error."""
        if block.id not in self._on_result:
            heads = [text_of(one.child_by_field_name("pattern"))[:20] for one in block.named_children[:MAX_TAILS]
                     if one.type == "match_arm"]
            self._on_result[block.id] = any(h.startswith("Ok(") for h in heads) and not any(
                h.startswith("Err(") for h in heads)
        return self._on_result[block.id]

    def is_handler(self, node: Node, above: Above | None) -> bool:
        if above is None or node.start_byte < self._test_until or not node.is_named:
            return False
        self._names, self._broad, self._subject, self._kind = set(), True, None, ""
        self._about, self._inside = above.node, above
        outer, kind = above.node, node.type
        if kind == "match_arm":
            self._about = node
            pattern = node.child_by_field_name("pattern")
            found, self._names, self._broad = self._errors_in(pattern)
            if not found:
                if pattern is None or text_of(pattern) != "_" or not self._goes_well(outer):
                    return False
                self._broad = True
            around = above.above.node if above.above is not None else None
            self._subject = around.child_by_field_name("value") if around is not None else None
            return True
        if kind == "block" and outer.type in ("if_expression", "let_declaration"):
            if outer.type == "let_declaration":
                self._subject = outer.child_by_field_name("value")
                return node == outer.child_by_field_name("alternative") and self._is_ok(
                    outer.child_by_field_name("pattern"))
            let = self._let(outer.child_by_field_name("condition"))
            if let is None or node != outer.child_by_field_name("consequence"):
                return False
            found, self._names, self._broad = self._errors_in(let.child_by_field_name("pattern"))
            self._subject = let.child_by_field_name("value")
            return found
        if kind == "else_clause" and outer.type == "if_expression":
            condition = outer.child_by_field_name("condition")
            if condition is None or condition.type != "let_condition":
                return False
            self._subject = condition.child_by_field_name("value")
            return self._is_ok(condition.child_by_field_name("pattern"))
        if kind == "closure_expression" and outer.type == "arguments" and above.above is not None:
            call = above.above.node
            self._kind = self.split(call)[1] if call.type == self.call_type else ""
            listed = node.child_by_field_name("parameters")
            given = [c for c in listed.children if c.is_named or c.type == "_"] if listed is not None else []
            if self._kind not in ON_ERROR or len(given) != 1 or node != outer.named_children[0]:
                return False
            self._about = call
            self._names = set(self._bound(given[0]))
            self._subject = call.child_by_field_name("function").child_by_field_name("value")
            return self._subject is not None
        return False

    def _asks(self, subject: Node | None) -> bool:
        """True when the error is the answer to a question, as in `text.parse::<u32>()`."""
        subject = self._last_call(subject)
        if subject is None:
            return False
        receiver, name = self.split(subject)
        if name in ASKS_ONE:
            return subject.child_by_field_name("function").type == "field_expression"
        return ASKS.fullmatch(name) is not None and not READS_FORMAT.match(f"{receiver}.")

    def _told_before(self, subject: Node | None) -> bool:
        """`save().inspect_err(|e| error!("{e}"))`, which has told of the error before it is thrown away."""
        for _ in range(MAX_DEPTH):
            if subject is None or subject.type != self.call_type:
                return False
            called = subject.child_by_field_name("function")
            if called is None or called.type != "field_expression":
                return False
            if text_of(called.child_by_field_name("field")) == "inspect_err":
                return True
            subject = called.child_by_field_name("value")
        return False

    def _last_call(self, node: Node | None) -> Node | None:
        """The call that can fail in `File::open(path).map(read).await`, without what only looks at its result."""
        for _ in range(MAX_DEPTH):
            while node is not None and node.type in ("parenthesized_expression", "await_expression"):
                node = node.named_children[0] if node.named_child_count else None
            if node is None or node.type == "try_expression":
                # `load()?` has handed its error on.
                return None
            if node.type != self.call_type:
                return None
            called = node.child_by_field_name("function")
            kept = called is not None and called.type == "field_expression" and text_of(
                called.child_by_field_name("field")) in ("map", "as_ref", "as_mut", "map_err", "and_then", "as_deref",
                                                         "inspect", "inspect_err", "context", "with_context", "ok")
            if not kept:
                return node
            node = called.child_by_field_name("value")
        return None

    def read_handler(self, node: Node) -> Handler:
        body = node.child_by_field_name("value" if node.type == "match_arm" else "body") or node
        if node.type == "else_clause":
            body = node.named_children[-1] if node.named_child_count else node
        statements = [body]
        if body.type == "block":
            statements = [c for c in body.named_children if c.type not in self.comment_types]
        asked = self._asks(self._subject)
        handler = Handler(
            line=line_of(self._about), source=text_of(self._about), function=None, broad=self._broad, technical=True,
            empty=not statements or text_of(body) == "()", error_names=self._names,
            first_statement=self.first_line(statements), body_start=body.start_byte,
        )
        told = self._told_before(self._subject)
        handler.uses_error = (
            asked or told or self._is_an_answer(statements) or TELLS.search(text_of(body)[:MAX_BODY]) is not None
            # `Err(StoreError::Missing(_)) => {}` leaves one error that it knows, and no other.
            or not self._broad and not self._names
        )
        if self._kind == "or_else" and len(statements) == 1:
            # `.or_else(|_| read_old(path))` tries something else, which brings an error of its own.
            last = self._bare(statements[0])
            tried = self.split(last)[1] if last.type == self.call_type else "Ok"
            handler.uses_error = handler.uses_error or tried not in ("Ok", "Some")
        if node.type == "match_arm":
            guard = node.child_by_field_name("pattern").child_by_field_name("condition")
            # `Err(e) if e.kind() == NotFound => {}` has looked at it.
            handler.uses_error = handler.uses_error or (guard is not None and mentions(text_of(guard), self._names))
        if self._kind == "map_err" and text_of(body) != "()":
            # What it gives back is the new error.
            handler.raises = True
            tails = self._tails(body)
            if not asked and not told and len(tails) == 1 and not mentions(text_of(body), self._names) and not any(
                self.split(one)[1].endswith("!") for one in tails if one.type == self.call_type
            ):
                handler.unchained.append((line_of(self._about), text_of(self._about)[:MAX_BODY]))
                told = True
        if asked or told:
            self._settled.add(body.start_byte)
        return handler

    def _is_an_answer(self, statements: list[Node]) -> bool:
        """`Err(_) => false` in a function that is called `is_valid`."""
        scope = self._inside.scope if self._inside is not None else None
        if len(statements) != 1 or scope is None or scope.type != "function_item":
            return False
        said = re.search(r"\b(?:false|true);?$", text_of(statements[0])[:MAX_NAME])
        if said is None:
            return False
        return bool(YES_OR_NO.match(text_of(scope.child_by_field_name("name"))))

    # What reports an error.

    def visit(self, node: Node, state: State) -> None:
        kind = node.type
        self._links = state.facts.links
        if not node.is_named:
            return
        if kind in ("attribute_item", "inner_attribute_item"):
            if _is_for_tests(text_of(node)[:MAX_NAME]) and state.above is not None:
                if kind == "inner_attribute_item":
                    # `#![cfg(test)]` is about all that it stands in.
                    self._test_until = max(self._test_until, state.above.node.end_byte)
                else:
                    self._test_next = state.above.node.id
            elif not self._in_test(node) and ABOUT_TEXT.match(text_of(node)[:MAX_NAME]):
                self._said.append((node, state.above))
            return
        if self._test_next is not None and state.above is not None and state.above.node.id == self._test_next and (
            kind not in self.comment_types
        ):
            # The attribute of a `match` arm stands inside that arm.
            about = state.above.node if state.above.node.type == "match_arm" else node
            self._test_next, self._test_until = None, max(self._test_until, about.end_byte)
        if self._said and state.above is not None and self._said[-1][1].node == state.above.node and (
            kind not in self.comment_types
        ):
            if kind in ("enum_variant", "struct_item", "enum_item"):
                for attribute, _ in self._said[-MAX_TAILS:]:
                    self._visit_attribute(attribute, node, state)
            self._said = []
        if self._in_test(node):
            return
        if kind == "function_item":
            for last in self._tails(node.child_by_field_name("body")):
                state.facts.known[last.id] = True
        elif kind in ("let_declaration", "let_condition"):
            self._note_taken(node.child_by_field_name("pattern"), node.child_by_field_name("value"), state)
            if kind == "let_declaration":
                self._visit_let(node, state)
        elif kind == "match_arm" and state.handler is not None and state.above.above is not None:
            value = state.above.above.node.child_by_field_name("value")
            self._note_taken(node.child_by_field_name("pattern"), value, state)
        elif kind == "expression_statement":
            self._visit_alone(node, state)
        elif kind == "if_expression":
            self._visit_if(node, state)
        elif kind == "tuple_expression":
            self._visit_answer(node, state)
        elif kind == self.created_type:
            self._visit_literal(node, state)
        elif kind == "assignment_expression":
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            self.visit_assignment(node, left, right, state)
        elif state.handler is not None and kind in self.string_types and node.start_byte >= state.handler.body_start:
            # `format!("{e}")`
            for sign in SIGN.finditer(text_of(node)[:MAX_BODY]):
                if sign[1] in state.error_names():
                    state.note_error_use(sign[1])
        if state.facts.known.get(node.id) is True and state.above is not None and state.above.scope is not None:
            if state.above.scope.type == "function_item" and not text_of(node)[:4] == "Err(":
                state.facts.names.returned[state.above.scope.id].append((node, node, state.above))
        if kind != self.created_type:
            super().visit(node, state)
        elif state.handler is not None and mentions(text_of(node), state.error_names()):
            state.note_error_use()

    def _note_taken(self, pattern: Node | None, value: Node | None, state: State) -> None:
        """`if let Some(text) = e.downcast_ref()`: what is taken out of an error stands for it afterwards."""
        if state.handler is None or value is None or value.end_byte - value.start_byte > MAX_SUBJECT:
            return
        said = text_of(value)
        if mentions(said, state.error_names()):
            for name in self._bound(pattern):
                state.note_assignment(name, said)

    def visit_call(self, node: Node, state: State) -> None:
        receiver, name = self.split(node)
        if receiver.startswith(("crate::", "super", "self::")):
            self._of_path(node.child_by_field_name("function"), state.facts.links)
        state.note_call(node, name.removesuffix("!"))
        arguments = self.given(node)
        given = arguments.positional
        call = re.sub(r"\s+", "", text_of(node.child_by_field_name("function")))[:MAX_NAME]
        call = call + "!" if name.endswith("!") else call if len(call) < 60 else name
        if name in ("Err", "ok_or", "ok_or_else") and len(given) == 1:
            self._visit_error(node, call, given[0], state, name == "Err")
            return
        if name == "map_err" and len(given) == 1 and given[0].type == "closure_expression":
            self._visit_error(node, "map_err", given[0], state, False)
            return
        if name == "expect" and len(given) == 1 and receiver:
            self._visit_expect(node, given, state)
            return
        if name == "panic!":
            state.note_raise()
            self._note_lost(node, arguments.source, state)
            if not given:
                state.report(node, "raise panic!", RAISED, Arguments([], {}, ""), False)
            else:
                self._report(node, call, TOLD_ERROR, arguments, state)
            return
        if name == "exit" and receiver.endswith("process") or name == "exit" and not receiver:
            self._visit_exit(node, given, state)
            return
        if name in ("write!", "writeln!", "write_str", "pad"):
            self._visit_write(node, name, receiver, arguments, state)
            return
        if name in ("body", "json", "content_type", "message") and BAD_ANSWER.match(receiver) and given:
            self._report(node, name, SHOWN, arguments, state)
            return
        about = self._type_before(receiver)
        if about and given and name[:4] != "from":
            self._visit_made(node, call, given, state)
            return
        if name in ("eprintln!", "eprint!") and not (
            self._is_about_error(arguments.source, state) or self._stops_after(state)
        ):
            return
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is None and name.endswith("!") and OWN_NAME.search(name):
            rule = replace(SHOWN, goes_to=CONSOLE)
        if rule is None:
            if name in REPLACES and receiver:
                value = node.child_by_field_name("function").child_by_field_name("value")
                self._leave(node, value, ERROR_REPLACED, state)
            state.follow_call(node, receiver, name, arguments)
            return
        if rule.goes_to == CALLER:
            state.note_raise()
            if not rule.has_cause:
                self._note_lost(node, arguments.source, state)
        elif rule.scored:
            self.note_told(arguments, rule, state)
        else:
            state.note_error_use()
        if (one := given[0] if given else None) is not None and name == "bail!" and self._is_made(one):
            return
        self._report(node, call, rule, arguments, state)

    def _note_lost(self, node: Node, source: str, state: State) -> None:
        handler = state.handler
        if handler is None or not handler.broad or handler.body_start in self._settled:
            return
        if not mentions(source, state.error_names()):
            state.note_unchained(node)

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        picked = super().pick(arguments, rule, rules)
        beside = self._beside.get(picked.id) if picked is not None else None
        if beside is None or WORD.search(SIGN.sub("", text_of(picked))):
            return picked
        signs = [sign[1] for sign in SIGN.finditer(text_of(picked)) if sign[1]]
        if len(signs) == 1 and signs[0] in self._named:
            # `error!("{text}")`
            return self._named[signs[0]]
        # `error!("{}", TEXT)`
        return beside[0] if len(beside) == 1 and beside[0].type != "assignment_expression" else picked

    def _report(
        self, node: Node, call: str, rule: CallRule, arguments: Arguments, state: State, has_cause: bool = False
    ) -> None:
        before = len(state.facts.reports)
        state.report(node, call, rule, arguments, has_cause)
        picked = self.pick(arguments, rule, state.rules)
        fields = [one for one in arguments.positional if picked is not None and one.end_byte <= picked.start_byte]
        fields = fields if "!" in call and not rule.message else []
        for report in state.facts.reports[before:]:
            message = report.message
            if message is None:
                continue
            message.values += self.telling_values(fields)
            if rule.goes_to != SCREEN and not WORD.search(message.literal):
                # `error!("{e}")`. An error is given its words on its way up, so they are judged there.
                message.literal, message.values = "", []

    def _type_before(self, receiver: str) -> str:
        """`OrderError` in `errors::OrderError::Gone`, when what stands before a name is an error."""
        for part in receiver.split("::")[-2:]:
            if ERROR_TYPE.search(part) or part in self._errors:
                return part
        return ""

    def _is_made(self, node: Node) -> bool:
        """True for an error that is made by its own name, such as `OrderError::Gone(id)`."""
        if node.type == self.call_type:
            return bool(self._type_before(self.split(node)[0]))
        if node.type == "scoped_identifier":
            return bool(self._type_before(text_of(node.child_by_field_name("path"))))
        kind = text_of(node.child_by_field_name("name")) if node.type == self.created_type else ""
        return bool(kind and self._type_before(kind))

    def _visit_error(self, node: Node, call: str, given: Node, state: State, raised: bool) -> None:
        """`Err("no such order".into())`, and the same in `ok_or_else` and `map_err`."""
        if raised:
            state.note_raise()
        bodies = self._tails(given.child_by_field_name("body")) if given.type == "closure_expression" else [given]
        for one in bodies:
            bare = self._bare(one)
            if text_of(bare) == "None":
                continue
            if bare.type in NAMES and mentions(text_of(bare), state.error_names()):
                # `Err(e) => return Err(e)`
                state.note_error_use()
                continue
            if bare.type in NAMES or self.holds_text(bare, state.rules):
                if raised:
                    self._note_lost(node, text_of(node), state)
                if not self._is_made(bare):
                    self._report(node, call, TOLD_ERROR, Arguments([bare], {}, text_of(node)), state,
                                 call == "map_err" and self._names_error(given))
            elif raised and self._is_made(bare):
                self._note_lost(node, text_of(node), state)
            if self._is_made(bare) and not (bare.type != "scoped_identifier" and self._has_words(bare, state.rules)):
                self._note_kind(node, bare, state)

    def _names_error(self, closure: Node) -> bool:
        names = set(self._bound(closure.child_by_field_name("parameters")))
        return mentions(text_of(closure.child_by_field_name("body")), names)

    def _has_words(self, node: Node, rules: Rules) -> bool:
        """Whether an error is given a text where it is made."""
        if node.type == self.call_type:
            return any(self.holds_text(one, rules) for one in self.given(node).positional)
        return any(self._part_text(one, rules) is not None for one in self._fields(node))

    def _note_kind(self, node: Node, made: Node, state: State) -> None:
        """An error that says what it is by its name, and whose text is written beside that name."""
        path = made
        if made.type == self.call_type:
            path = made.child_by_field_name("function")
        elif made.type == self.created_type:
            path = made.child_by_field_name("name")
        name = _path(path)
        if name.rpartition(".")[2][:1].isupper():
            self._of_path(path, state.facts.links)
            state.report(node, f"new {name.replace('.', '::')}", RAISED, Arguments([], {}, text_of(node)), False,
                         made_by=name)

    def _visit_made(self, node: Node, call: str, given: list[Node], state: State) -> None:
        """`io::Error::new(kind, "no such order")`"""
        source = text_of(node)
        state.note_raise()
        self._note_lost(node, source, state)
        told = next((one for one in given if self.holds_text(one, state.rules)), None)
        if told is not None:
            message = Message()
            self.fill_message(told, message, state.rules)
            if " " in message.literal.strip():
                beside = [one for one in given if one != told and not self._is_made(one)]
                rule = replace(TOLD_ERROR, names_item=True)
                self._report(node, call, rule, Arguments([told, *beside], {}, source), state)

    def _fields(self, node: Node) -> list[Node]:
        body = node.child_by_field_name("body")
        return [one for one in body.named_children if one.type == "field_initializer"] if body is not None else []

    def _part_text(self, field: Node, rules: Rules) -> Node | None:
        value = field.child_by_field_name("value")
        name = text_of(field.child_by_field_name("field") or field.child_by_field_name("name"))
        return value if value is not None and TEXT_PART.fullmatch(name) and self.holds_text(value, rules) else None

    def _visit_literal(self, node: Node, state: State) -> None:
        """`OrderError { message: "no such order".into() }`"""
        if not self._is_made(node):
            return
        state.note_raise()
        self._note_lost(node, text_of(node), state)
        for field in self._fields(node):
            value = self._part_text(field, state.rules)
            if value is not None:
                name = text_of(node.child_by_field_name("name"))[:MAX_NAME]
                self._report(node, name, TOLD_ERROR, Arguments([value], {}, text_of(node)), state)
                return

    def _visit_expect(self, node: Node, given: list[Node], state: State) -> None:
        message = Message()
        if self.holds_text(given[0], state.rules):
            self.fill_message(given[0], message, state.rules)
        scored = not message.values and SAYS_NOTHING.fullmatch(message.literal) is not None
        state.note_raise()
        rule = replace(EXPECTED, scored=scored)
        self._report(node, "expect", rule, Arguments(given, {}, text_of(given[0])), state)

    def _visit_exit(self, node: Node, given: list[Node], state: State) -> None:
        """`if let Err(_) = run() { exit(1) }`, where nothing says why."""
        handler = state.handler
        if handler is None:
            return
        code = text_of(given[0]) if given else ""
        body = handler.body_start
        first = self._source[body : node.start_byte].strip(b"{ \n\t\r")
        alone = re.fullmatch(rb"(?:std\s*::\s*)?(?:process\s*::\s*)?", first) is not None
        if alone and FAILED.fullmatch(code) and not handler.error_names:
            state.report(node, "exit " + code, STOPPED, Arguments([], {}, ""), False)
        state.note_error_use()

    def _visit_write(self, node: Node, name: str, receiver: str, arguments: Arguments, state: State) -> None:
        """The words of an error, in `impl Display for OrderError`, and what goes to the error output."""
        given = arguments.positional
        owner = state.above.owner if state.above is not None else None
        kind = class_name(state.above)
        trait = _path(owner.child_by_field_name("trait")).rpartition(".")[2] if owner is not None else ""
        if trait == "Display" and (ERROR_TYPE.search(kind) or kind in self._errors):
            words = given[1:] if name.endswith("!") else given
            if words:
                state.writes_error(node)
                self._report(node, kind, OWN_WORDS, Arguments(words, {}, arguments.source), state)
            return
        if name.endswith("!") and len(given) > 1 and re.search(r"(?i)stderr|\berr\b", text_of(given[0])[:MAX_NAME]):
            if self._is_about_error(arguments.source, state) or self._stops_after(state):
                rule = replace(SHOWN, goes_to=CONSOLE)
                self._report(node, name, rule, Arguments(given[1:], {}, arguments.source), state)

    def _visit_attribute(self, node: Node, item: Node, state: State) -> None:
        """`#[error("no such order {0}")]`, which is the text of the error below it."""
        waiting, text, rest = [node], None, ""
        for _ in range(MAX_TAILS):
            if not waiting or text is not None:
                break
            one = waiting.pop()
            if one.type in self.string_types:
                text = one
            waiting += reversed(one.named_children)
        if text is None:
            return
        rest = self._source[text.end_byte : node.end_byte].decode("utf-8", "replace")
        self._beside[text.id] = []
        name = text_of(item.child_by_field_name("name"))
        links = state.facts.links
        if item.type == "enum_variant" and links.has_room(name):
            links.classes[name] = None if name in links.classes else ()
        if links.has_room(name):
            links.errors.setdefault(name, line_of(node))
        about = text_of(item)[:MAX_BODY]
        has_cause = re.search(r"#\[(?:from|source)\]|\bsource\s*:", about) is not None
        self._report(node, f"error({name})", TOLD_ERROR, Arguments([text], {}, rest), state, has_cause)

    def _visit_answer(self, node: Node, state: State) -> None:
        """`(StatusCode::NOT_FOUND, "no such order")`"""
        parts = [one for one in node.named_children if one.type not in self.comment_types]
        if len(parts) > 1 and BAD_CODE.fullmatch(text_of(parts[0])[:MAX_NAME]):
            told = parts[-1]
            if told.type == self.call_type and self.split(told)[1] in ("Json", "Html"):
                given = self.given(told).positional
                told = given[0] if given else told
            if told.type in NAMES or self.holds_text(told, state.rules):
                self._report(node, text_of(parts[0]), SHOWN, Arguments([told], {}, text_of(node)), state)

    def _is_about_error(self, source: str, state: State) -> bool:
        return state.handler is not None or any(
            ABOUT_ERROR.search(one[:MAX_SUBJECT]) for one in (source, *state.conditions())
        )

    def _stops_after(self, state: State) -> bool:
        """Whether the code gives up after the line it is in."""
        line = None
        for one in state.around():
            if one.type == "block" or one.type in self.scope_types:
                break
            line = one
        after = line.next_named_sibling if line is not None else None
        for _ in range(3):
            if after is None:
                return False
            if re.match(r"(?:return\s+)?(?:(?:std::)?process::exit\(\s*[1-9]|Err\(|ExitCode::FAILURE|bail!)",
                        text_of(after)[:MAX_NAME]):
                return True
            after = after.next_named_sibling
        return False

    # Errors that nobody reads.

    def _leave(self, node: Node, call: Node | None, words: tuple[str, str], state: State) -> None:
        """Notes a call whose error is thrown away, when it is known to give one."""
        told, call = self._told_before(call), self._last_call(call)
        if told or call is None:
            return
        receiver, name = self.split(call)
        last = receiver.rpartition("::")[2]
        called = call.child_by_field_name("function")
        on_value = called is not None and called.type == "field_expression"
        known = name in GIVES_ERROR.get(last, ()) if not on_value else name in METHODS_WITH_ERROR
        if known and not re.search(r"std(?:out|err)|sink\(", receiver):
            if state.facts.has_room(node.end_byte - node.start_byte):
                state.facts.suppressions.append(Suppression(line_of(node), text_of(node), state.function, words))
            return
        owner = class_name(state.above) if receiver in ("self", "Self") else "" if not receiver else None
        if owner is None or ASKS.fullmatch(name):
            return
        if len(self._unread) < MAX_PENDING:
            self._unread.append(((owner, name), node, words, state.function))
        else:
            state.facts.partly_read = True

    def _visit_let(self, node: Node, state: State) -> None:
        """`let _ = save(order);`"""
        pattern = node.child_by_field_name("pattern")
        parts = [one for one in node.children if one.type == "_"]
        if pattern is None and not parts or (pattern is not None and text_of(pattern) != "_"):
            return
        self._leave(node, node.child_by_field_name("value"), ERROR_THROWN_AWAY, state)

    def _visit_alone(self, node: Node, state: State) -> None:
        """`save(order).ok();`"""
        call = node.named_children[0] if node.named_children else None
        if call is not None and call.type == self.call_type and self.split(call)[1] == "ok":
            if text_of(node).endswith(";"):
                self._leave(node, call, ERROR_THROWN_AWAY, state)

    def _visit_if(self, node: Node, state: State) -> None:
        """`if let Ok(text) = fs::read_to_string(path) { }`, where nothing is done when that fails."""
        condition = node.child_by_field_name("condition")
        if node.child_by_field_name("alternative") is None and condition is not None and (
            condition.type == "let_condition" and self._is_ok(condition.child_by_field_name("pattern"))
        ):
            self._leave(condition, condition.child_by_field_name("value"), ERROR_LEFT_OUT, state)
