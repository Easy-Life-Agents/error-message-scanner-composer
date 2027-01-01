from __future__ import annotations

import re
from bisect import bisect_left
from dataclasses import dataclass, field, replace
from itertools import islice

import tree_sitter_cpp
from tree_sitter import Node, Parser, Tree

from ..linked import OR_OUTSIDE, Key, PassedOn, Step
from ..model import CONSOLE, MAX_NAME, FileFacts, Function, Handler, Message, Report, Suppression
from ..rules import CallRule, Rules
from ..words import CODE_NOT_READ
from .base import MAX_DEPTH, OWN, PARENT_MESSAGE, RAISED, Above, Arguments, State, line_of, mentions, text_of
from .curly import CurlyPack
from .follow import Valued
from .macros import without_macros

BROAD = {"exception", "..."}
TECHNICAL = BROAD | {
    "runtime_error", "logic_error", "system_error", "filesystem_error", "bad_alloc", "bad_cast", "bad_optional_access",
    "bad_variant_access", "bad_function_call", "bad_any_cast", "bad_weak_ptr", "out_of_range", "invalid_argument",
    "length_error", "domain_error", "range_error", "overflow_error", "underflow_error", "regex_error", "future_error",
    "parse_error", "type_error", "failure", "bad_lexical_cast", "json_exception",
}
# Work that somebody asked to stop has not failed.
CANCELLED = {"thread_interrupted", "operation_cancelled", "OperationCanceledException"}
ERROR_CLASS = re.compile(
    r"(?:Error|Exception|Failure|_error|_exception)$|^(?:exception|bad_\w+|out_of_range|invalid_argument|failure)$"
)
# Calls and macros that raise the error they are given.
THROWER = re.compile(
    r"(?!\w*(?:CHECK|REQUIRE|EXPECT|ASSERT|NO_THROW|NOTHROW))(?:[A-Z]+_)*THROW(?:_EXCEPTION|_IF)?"
    r"|throw_with_nested|throw_exception"
)
NESTED = "throw_with_nested"
# After one of these somebody else has the error, or the program ends where a debugger can see it.
TAKES_ERROR = {"current_exception", "abort", "terminate"}
# A function made for errors, such as `PrintExceptionContinue(nullptr)`, which finds the one that was caught by itself.
FOR_ERRORS = re.compile(
    r"(?i)(?:print|log|handle|report|show|translate|on|process|notify|record|store|set)\w*(?:exception|error|failure)\w*"
    r"|\w*unreachable"
)
# A value that says that something failed, such as `Status::Failure`.
SAYS_FAILED = re.compile(r"(?:\w+(?:::|_))+(?i:fail|failed|failure|error)")
# A text that is nothing but the place for another one.
ONLY_A_PLACE = re.compile(r"\s*(?:%s|%@|\{\})\s*")
# A place for a value in a format, a word, and a name for a message.
CONVERSION = re.compile(r"%[-+ #0]*(?:\d+|\*)?(?:\.(?:\d+|\*)?)?(?:hh?|ll?|[zjtLq])?[a-zA-Z%@]")
WORD = re.compile(r"[^\W\d_]{2}")
IS_MESSAGE = re.compile(r"(?i)^\w*(?:msg|message|text|reason|fmt|desc)\w*$")
IS_VALUE = re.compile(r"(?i)^\w*(?:data|buf|buffer|line|name|path|file|dir|argv?|key|value|url|host)(?:\[[^\]]*\])?$")
# The number or the text of an error of the system.
SYSTEM_ERROR = re.compile(r"(?i)errno\b|GetLastError|%m\b")
NOTICE = re.compile(r"ereport\s*\(\s*(?:DEBUG\d?|LOG|INFO|NOTICE)\b")
# What is there to say that a value is not used.
UNUSED = re.compile(r"(?i)(?:\w*_)?(?:unused|unreferenced|ignore)(?:_\w+)?")

STREAM = "<<"
# What changes how a stream writes, and is no part of the text.
MANIPULATOR = re.compile(
    r"(?:endl|ends|flush|hex|dec|oct|fixed|scientific|defaultfloat|(?:no)?boolalpha|(?:no)?showbase|left|right|"
    r"(?:no)?quote|(?:no)?space|set(?:w|fill|precision|base|iosflags))(?:\(.*\))?", re.DOTALL,
)
# What each kind of stream says about how bad it is.
STREAM_LEVELS = (
    (re.compile(r"\b(?:FATAL|DFATAL|QFATAL|fatal)\b|^q(?:C?Critical|C?Fatal)\(|CHECK\w*\("), "critical"),
    (re.compile(r"\b(?:ERROR|error|err)\b|LOG_ERROR"), "error"),
    (re.compile(r"\b(?:WARNING|WARN|warning|warn)\b|^qC?Warning\("), "warning"),
)
TEXT_STREAM = re.compile(r"(?:^|::)w?o?stringstream$|^QTextStream$")
TEXT_CLASS = re.compile(r"(?:^|::)w?string$|^(?:QString|CString\w?|wxString)$")
# Calls that write to the stream they are given.
TO_STREAM = {"fprintf", "vfprintf", "fputs", "fputws", "fwprintf", "print", "println", "fwrite", "write"}
GIVEN_STREAM = re.compile(r"(?:std::)?(?:stderr|stdout)|STD(?:ERR|OUT)_FILENO")
# Calls that are given a level, which says whether they are about an error.
TO_LEVEL = {"printk", "elog", "serverLog", "av_log", "g_log", "RedisModule_Log"}
LEVEL_GIVEN = re.compile(r"(?:\w+_)?[A-Z]+[1-5]?\b|\"\w+\"")
# Calls that write a text in the variable they are given first.
WRITES_TEXT = {
    "snprintf", "sprintf", "xsnprintf", "asprintf", "xasprintf", "vasprintf", "strcpy", "strncpy", "strlcpy", "strscpy",
    "swprintf", "sprintf_s", "strcpy_s", "msnprintf", "curl_msnprintf",
}
# Calls that only read one.
READS_TEXT = re.compile(r"(?:str|wcs|mem)n?(?:case)?(?:len|cmp|chr|rchr|str)|sizeof|f?puts|f?printf|free")
# Calls on a text that give it back.
SAME_TEXT = {
    "c_str", "str", "data", "toStdString", "toStdWString", "toUtf8", "toLocal8Bit", "toLatin1", "constData",
    "GetString", "arg", "ToStdString", "mb_str", "utf8_string",
}
# Calls that put all they are given into one text.
JOINING = {"StrCat", "concat"}
# The sign for how a number is written, as in `"%" PRIu64 " bytes"`.
NUMBER_SIGN = re.compile(r"(?:PRI|SCN)\w+|KERN_[A-Z]+")
STRINGS = re.compile(r'(?:u8|[uUL])?"((?:[^"\\]|\\.)*)"')
ESCAPE = re.compile(r"\\.")
ONLY_STRINGS = re.compile(r'(?:\s*(?:u8|[uUL]|@)?"(?:[^"\\]|\\.)*")+\s*(?://.*|/\*.*\*/\s*)?')
# The same inside a call that looks for its translation, with a remark for translators behind it.
TRANSLATED = re.compile(
    r'\s*(?:_|N_|gettext|tr|TEXT|_T|NSLocalizedString(?:FromTable(?:InBundle)?)?)\s*'
    r'\(((?:\s*(?:u8|[uUL]|@)?"(?:[^"\\]|\\.)*")++)\s*(?:,.*)?\)\s*',
    re.DOTALL,
)
NOTHING = {"{}", "()", "nullptr", 'L""', "std::string()", "std::string{}", "string()", "QString()", "QString{}"}

ERROR_CODE = re.compile(r"(?:^|::)error_code$")
# What can fail and says so only in the error code it is given.
TOLD_BY_CODE = {
    "remove", "remove_all", "rename", "copy", "copy_file", "copy_symlink", "create_directory", "create_directories",
    "create_symlink", "create_hard_link", "resize_file", "permissions", "current_path", "last_write_time",
    "close", "cancel", "shutdown", "bind", "open", "listen", "connect", "set_option", "non_blocking", "assign",
    "handshake", "write", "flush",
}

NAMES = {"identifier", "field_identifier"}
VALUES = {"identifier", "qualified_identifier"}
# The files that others bring in. What is `static` or a macro in any other file is known there alone.
HEADERS = (".h", ".hpp", ".hh", ".hxx", ".h++", ".ipp", ".tpp", ".inl", ".cppm", ".ixx")
UNKNOWN_HOME = "?"
DECLARED = NAMES | {"qualified_identifier", "structured_binding_declarator"}
TEMPLATE_PART = re.compile(r"<[^<>]*>")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
LONG = 400
IDLE = {"continue_statement", ";"}
LISTS = {"initializer_list", "argument_list"}
MORE_ARGUMENTS = 4
# How long a macro may be that is looked into, and how many calls are looked at in it.
MAX_MACRO = 4000
MAX_CALLS = 100
# What a function is called that says what a program does, and not what failed.
QUIET = re.compile(r"(?i)debug|dbg|trace|verbose|info|notice")
MAX_COUNTS = 12
# How many nodes around a place are looked at for what it stands in.
MAX_OUTER = 200
MAX_DECLARATORS = 20


def plain_name(node: Node | None) -> str:
    """A name with what stands before it, without the types given to a template."""
    if node is None or node.end_byte - node.start_byte > LONG:
        return ""
    text = "".join(text_of(node).split())
    while "<" in text and (shorter := TEMPLATE_PART.sub("", text)) != text:
        text = shorter
    return text.removeprefix("::")


def last_word(name: str) -> str:
    return name.rpartition("::")[2]


def dotted(name: str) -> str:
    return name.replace("::", ".")


@dataclass
class Code:
    """A variable for error codes, with the calls whose code nobody has looked at so far."""

    calls: list[tuple[Node, Function | None]] = field(default_factory=list)
    is_read: bool = False


@dataclass
class Reading:
    """What is known about the file being read."""

    source: bytes = b""
    # False when code was left out to read the rest.
    whole: bool = True
    is_header: bool = False
    # Where a macro was taken out.
    taken_out: list[int] = field(default_factory=list)
    # The namespace of each name that other files can use, and those around each node that was asked about.
    homes: dict[str, str] = field(default_factory=dict)
    spaces: dict[int, str] = field(default_factory=dict)
    # Each class with those it extends, and whether its body is here or only one of its methods.
    classes: list[tuple[str, list[str], bool]] = field(default_factory=list)
    # Variables that hold a text, those that collect one, and the collected ones written to before.
    changeable: set[str] = field(default_factory=set)
    streams: set[str] = field(default_factory=set)
    begun: set[tuple[int, str]] = field(default_factory=set)
    codes: dict[tuple[int, str], Code] = field(default_factory=dict)
    code_names: set[str] = field(default_factory=set)
    # The last message written to a stream: its block, the stream, where it ends and the report.
    last: tuple[int, str, int, Report] | None = None


class CppPack(CurlyPack):
    name = "C++"
    extensions = (".cpp", ".cc", ".cxx", ".c++", ".hpp", ".hh", ".hxx", ".h++", ".ipp", ".tpp", ".inl", ".cppm", ".ixx")
    rule_pack = "cpp"
    class_types = frozenset({"class_specifier", "struct_specifier"})
    function_types = frozenset({"function_definition"})
    scope_types = frozenset({"function_definition", "lambda_expression"})
    noted_types = class_types | {
        "namespace_definition", "using_declaration", "namespace_alias_definition", "declaration", "field_declaration",
        "assignment_expression", "for_range_loop", "parameter_declaration", "preproc_def", "preproc_function_def",
    }
    finds_by = "include"
    # Macros to take out beside those of every such language, and what says why something failed.
    macros = ()
    says_why = SYSTEM_ERROR
    joined_by = "::"
    bare_is_member = True
    handler_type = "catch_clause"
    call_type = "call_expression"
    error_type = ERROR_CLASS
    string_types = frozenset({
        "string_literal", "raw_string_literal", "concatenated_string", "user_defined_literal", "preproc_arg",
    })
    short_types = frozenset()

    def __init__(self) -> None:
        super().__init__()
        self.now = Reading()

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_cpp.language()

    def parse(self, parser: Parser, source: bytes) -> Tree:
        """The tree of the code without the macros its parser cannot read, whose nodes hold the code as it was."""
        plain, tree, whole = without_macros(source, parser.parse, self.macros)
        self.now = Reading(source, whole, self.now.is_header)
        if plain == source:
            return tree
        place = 0
        for before, after in zip(source.split(b"\n"), plain.split(b"\n"), strict=True):
            if before != after:
                self.now.taken_out.append(place + next(i for i, sign in enumerate(before) if sign != after[i]))
            place += len(before) + 1
        # A tree reads its text from what it was made of.
        kept = bytearray(plain)
        tree = parser.parse(kept)
        kept[:] = source
        return tree

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        self.now = Reading(is_header=extension in HEADERS)
        facts = super().read(source, rules, extension)
        facts.partly_read = facts.partly_read or not self.now.whole
        for code in self.now.codes.values():
            for node, function in code.calls if not code.is_read else ():
                if facts.has_room(node.end_byte - node.start_byte):
                    facts.suppressions.append(Suppression(line_of(node), text_of(node), function, CODE_NOT_READ))
        self.now = Reading()
        return facts

    # Functions, classes and names.

    @staticmethod
    def _declared(node: Node | None) -> Node | None:
        """The name that a declaration gives something, inside the signs for pointers, references and lists."""
        for _ in range(MAX_DECLARATORS):
            if node is None or node.type in DECLARED:
                return node
            inner = node.child_by_field_name("declarator")
            node = inner or (node.named_children[-1] if node.named_children else None)
        return None

    @staticmethod
    def _heading(node: Node) -> Node | None:
        """The name of a function with its parameters."""
        found = node.child_by_field_name("declarator")
        for _ in range(MAX_DECLARATORS):
            if found is None or found.type in ("function_declarator", "abstract_function_declarator"):
                return found
            inner = found.child_by_field_name("declarator")
            found = inner or next((c for c in found.named_children if c.type.endswith("declarator")), None)
        return None

    def _full_name(self, node: Node) -> str:
        heading = self._heading(node)
        return plain_name(heading.child_by_field_name("declarator")) if heading is not None else ""

    def read_function(self, node: Node, above: Above | None) -> Function | None:
        before, _, name = self._full_name(node).rpartition("::")
        if not name:
            return None
        owner = last_word(before) or self.class_around(above)
        return Function("" if name.lstrip("~") == owner else name, self.parameters(node)[0])

    def parameters(self, node: Node) -> tuple[list[str], dict[str, int | None], int | None]:
        heading = self._heading(node)
        listed = heading.child_by_field_name("parameters") if heading is not None else None
        given = self._given(listed)
        names, positions = [], {}
        for place, one in enumerate(given):
            name = text_of(self._declared(one.child_by_field_name("declarator")))
            if name:
                names.append(name)
                positions[name] = place
        return names, positions, len(given)

    @staticmethod
    def _given(listed: Node | None) -> list[Node]:
        given = [c for c in listed.named_children if c.type.endswith("parameter_declaration")] if listed else []
        return [] if len(given) == 1 and text_of(given[0]) == "void" else given

    def counts(self, node: Node, arity: int | None) -> tuple[int | None, ...]:
        """A parameter with a value of its own can be left out, and `...` takes any number."""
        heading = self._heading(node)
        listed = heading.child_by_field_name("parameters") if heading is not None else None
        given = self._given(listed)
        needed = sum(1 for one in given if one.type == "parameter_declaration")
        more = listed is not None and any(c.type in ("...", "variadic_parameter") for c in listed.children)
        more = more or any(one.type == "variadic_parameter_declaration" for one in given)
        return tuple(range(needed, len(given) + (MORE_ARGUMENTS if more else 0) + 1))[:MAX_COUNTS]

    def class_around(self, above: Above | None) -> str:
        """The class that a method belongs to, which may be written outside of it as `Order::save`."""
        if above is None:
            return ""
        if above.owner is not None:
            return last_word(plain_name(above.owner.child_by_field_name("name")))
        if above.scope is None:
            return ""
        for node in islice(above.nodes(), MAX_OUTER):
            if node.type == "function_definition":
                return last_word(self._full_name(node).rpartition("::")[0])
        return ""

    def function_owner(self, node: Node, above: Above | None) -> str | None:
        if above is not None and above.home is not None:
            return self.class_around(above) or None if above.home == above.owner else None
        before, _, name = self._full_name(node).rpartition("::")
        space = self._space(above)
        if before:
            outer, _, owner = before.rpartition("::")
            self._note_class(owner, [], ".".join(p for p in (space, dotted(outer)) if p), False)
            return owner
        self._note_home(name, UNKNOWN_HOME if self._is_kept_here(node) else space)
        return ""

    def _is_kept_here(self, node: Node) -> bool:
        return not self.now.is_header and any(text_of(c) == "static" for c in node.named_children[:5])

    def owner_name(self, owner: str, above: Above | None) -> str | None:
        if owner in OWN:
            return self.class_around(above) or None
        owner = dotted(owner)
        return owner if not owner or DOTTED.fullmatch(owner) else None

    def bare_owner(self, above: Above | None) -> str:
        """What a name without anything before it belongs to: the class around it, or nothing."""
        around = self.class_around(above)
        return around + OR_OUTSIDE if around else ""

    def meant(
        self, facts: FileFacts, above: Above | None, receiver: str, name: str, count: int
    ) -> tuple[str, int | None] | None:
        if receiver:
            owner = self.owner_name(receiver, above)
            return (owner, count) if owner is not None else None
        if facts.names.function_home(name, above) != "":
            return None
        if name in facts.links.imports:
            return facts.links.imports[name][0], count
        around = self.class_around(above)
        if around and (around, name, count) in facts.links.functions:
            return around, count
        return self.bare_owner(above), count

    def joined(self, receiver: str, name: str) -> str:
        return f"{receiver}->{name}" if receiver == "this" else super().joined(receiver, name)

    def is_quiet(self, name: str) -> bool:
        return QUIET.search(name) is not None

    # The namespaces, as a file can have many of them.

    def _space(self, above: Above | None) -> str:
        """The namespace around a place. One without a name, or with `inline`, can be left out by those that use it."""
        names, passed = [], []
        found = ""
        for node in islice(above.nodes(), MAX_OUTER) if above is not None else ():
            if node.type != "namespace_definition":
                continue
            if node.id in self.now.spaces:
                found = self.now.spaces[node.id]
                break
            named = node.child_by_field_name("name")
            inline = any(child.type == "inline" for child in node.children[:2])
            names.append(dotted(plain_name(named)) if named is not None and not inline else "")
            passed.append(node.id)
        for name, node_id in zip(reversed(names), reversed(passed), strict=True):
            found = ".".join(part for part in (found, name) if part)[:MAX_NAME]
            self.now.spaces[node_id] = found
        return found

    def _note_home(self, name: str, space: str) -> None:
        """Notes the namespace of a name. One that stands in two of them is not followed from other files."""
        if name:
            self.now.homes[name] = space if self.now.homes.get(name, space) == space else UNKNOWN_HOME

    def _note_class(self, name: str, parents: list[str], space: str, whole: bool) -> None:
        self._note_home(name, space)
        self.now.classes.append((name, parents, whole))

    def finish(self, facts: FileFacts) -> None:
        links = facts.links
        for name, parents, whole in self.now.classes:
            if not 0 < len(name) <= MAX_NAME or not links.has_room(name, *parents):
                continue
            links.parts.add(name)
            if whole and name in links.whole:
                # Two classes of one name, such as one for each system.
                links.classes[name] = None
            elif whole or name not in links.classes:
                links.classes[name] = tuple(parents)
            if whole:
                links.whole.add(name)
        for name, space in self.now.homes.items():
            if space != links.module and links.has_room(name, space):
                links.modules[name] = space

    def note(self, node: Node, state: State) -> None:
        kind, above = node.type, state.above
        if kind in self.class_types:
            name = last_word(plain_name(node.child_by_field_name("name")))
            if name and node.child_by_field_name("body") is not None:
                parent = self._extended(node)
                self._note_class(name, [dotted(parent)] if parent else [], self._space(above), True)
        elif kind == "namespace_definition":
            space = self._space(Above(node, above))
            if space:
                links = state.facts.links
                links.module = links.module or space
                state.hands_on_all(space)
        elif kind == "using_declaration":
            brought = dotted(plain_name(node.named_children[-1])) if node.named_children else ""
            if any(child.type == "namespace" for child in node.children):
                state.hands_on_all(brought)
            elif brought:
                module, _, last = brought.rpartition(".")
                state.imported(last, module, last)
        elif kind == "namespace_alias_definition":
            module, _, last = dotted(plain_name(node.named_children[-1])).rpartition(".")
            state.imported(text_of(node.child_by_field_name("name")), module, last)
        elif kind in ("declaration", "field_declaration"):
            self._note_declared(node, state)
        elif kind == "for_range_loop":
            self._note_name(self._declared(node.child_by_field_name("declarator")), node, None, node, state)
        elif kind == "parameter_declaration":
            around = above.above.node if above is not None and above.above is not None else None
            if around is not None and around.type == self.handler_type:
                self._note_name(self._declared(node.child_by_field_name("declarator")), node, None, around, state)
        elif kind == "preproc_def":
            name, value = text_of(node.child_by_field_name("name")), node.child_by_field_name("value")
            given = text_of(value)[:LONG * 10]
            if value is not None and (ONLY_STRINGS.fullmatch(given) or TRANSLATED.fullmatch(given)):
                # It holds from here on, whatever function or class it is written in.
                self._note_home(name, "" if self.now.is_header else UNKNOWN_HOME)
                state.facts.names.put_member("", name, node, value, above)
        elif kind == "preproc_function_def":
            self._note_macro(node, state)
        else:
            value = node.child_by_field_name("right")
            replaced = text_of(node.child_by_field_name("operator")) == "="
            self.note_changed(node, node.child_by_field_name("left"), value if replaced else None, state)

    @staticmethod
    def _extended(node: Node) -> str:
        """The first class that another one extends, or an empty text."""
        listed = next((c for c in node.named_children if c.type == "base_class_clause"), None)
        kinds = ("type_identifier", "qualified_identifier", "template_type")
        return plain_name(next((c for c in listed.named_children if c.type in kinds), None)) if listed else ""

    @staticmethod
    def _name_or_nothing(node: Node) -> str:
        return text_of(node) if node.type in NAMES else ""

    def _note_name(self, named: Node | None, node: Node, value: Node | None, home: Node, state: State) -> None:
        if named is None:
            return
        for one in named.named_children if named.type == "structured_binding_declarator" else (named,):
            if name := self._name_or_nothing(one):
                state.name_set(name, node, value, home=home)

    def _note_declared(self, node: Node, state: State) -> None:
        """Variables, constants and fields, with what they hold at first."""
        above = state.above
        in_function = above is not None and above.scope is not None and above.home != above.owner
        kind = plain_name(node.child_by_field_name("type"))
        fixed = any(text_of(c) in ("const", "constexpr") for c in node.named_children[:5])
        home = None
        if in_function:
            # What is declared inside `#if` goes on to be known after it.
            around = islice(above.nodes(), MAX_OUTER)
            home = next((n for n in around if not n.type.startswith("preproc_")), above.scope)
        for given in islice(node.children_by_field_name("declarator"), MAX_OUTER):
            value = given.child_by_field_name("value") if given.type == "init_declarator" else None
            value = value or node.child_by_field_name("default_value")
            named = self._declared(given)
            name = self._name_or_nothing(named) if named is not None else ""
            if not in_function:
                if given.type.endswith("function_declarator") or not name or value is None:
                    continue
                if above is not None and above.owner is not None:
                    self.member(name, given, value, state)
                else:
                    self._note_home(name, UNKNOWN_HOME if self._is_kept_here(node) else self._space(above))
                    state.name_set(name, given, value)
                continue
            if (TEXT_CLASS.search(kind) and not fixed) or self._is_array(given):
                self.now.changeable.add(name)
            if TEXT_STREAM.search(kind):
                self.now.streams.add(name)
            elif ERROR_CODE.search(kind) and not given.type.startswith(("reference", "pointer")):
                self.now.codes.setdefault((above.scope.id, name), Code())
                self.now.code_names.add(name)
            if value is None:
                state.facts.names.declare(home, name)
            else:
                self._note_name(named, given, value, home, state)

    @staticmethod
    def _is_array(given: Node) -> bool:
        """True for `char text[100]`, in which any call it is given to can write."""
        inner = given.child_by_field_name("declarator") if given.type == "init_declarator" else given
        return inner is not None and inner.type == "array_declarator"

    def _note_macro(self, node: Node, state: State) -> None:
        """A macro that hands one of its parameters on as a message, such as `#define DIE(...) fatal(__VA_ARGS__)`."""
        name, value = text_of(node.child_by_field_name("name")), node.child_by_field_name("value")
        listed = node.child_by_field_name("parameters")
        if value is None or listed is None or value.end_byte - value.start_byte > MAX_MACRO or self.is_quiet(name):
            return
        names = [text_of(c) for c in listed.named_children if c.type == "identifier"]
        places = {one: place for place, one in enumerate(names)}
        more = any(c.type == "..." for c in listed.children)
        if more:
            places["__VA_ARGS__"] = len(names)
        arities = range(len(names), len(names) + (MORE_ARGUMENTS if more else 0) + 1)
        links = state.facts.links
        found: list[tuple[int, CallRule, Step]] = []
        calls = self._calls_in(text_of(value))
        if not calls:
            return
        for call in calls:
            receiver, called = self.split(call)
            arguments = self.arguments(call.child_by_field_name("arguments"))
            receiver = self._told_by(receiver, called, arguments)
            rule, leads_to = state.rules.find_call(receiver, called, arguments), None
            if rule is None and called != name and not self._on_object(call):
                rule, leads_to = self._passes(called, receiver, arguments, state)
            if rule is None or not rule.listed or rule.in_catch:
                continue
            picked = self.pick(arguments, rule, state.rules)
            inside = picked.named_children if picked is not None and picked.type == "concatenated_string" else [picked]
            place = next((places[text_of(one)] for one in inside if one is not None and text_of(one) in places), None)
            if place is not None:
                source = " ".join(text_of(call).split())[:MAX_NAME]
                step = Step(state.rules.path, line_of(node), name, source, leads_to, "" if leads_to else rule.goes_to)
                found.append((place, rule, step))
        # It is known here even when what it calls is not, as that can be found in another file.
        self._note_home(name, "" if self.now.is_header else UNKNOWN_HOME)
        arities = [count for count in arities if links.has_room(name)]
        for count in arities:
            links.functions["", name, count] += 1
        # One that reports in two ways is not followed.
        if len({(place, rule.goes_to) for place, rule, _ in found}) != 1:
            return
        place, rule, step = found[0]
        for count in arities:
            links.steps.setdefault(("", name, count), []).append(step)
            links.passed_on.add(PassedOn("", name, count, place, "", rule.goes_to, rule.has_cause))

    def _calls_in(self, body: str) -> list[Node]:
        """The calls in the body of a macro, which its parser only knows as a text."""
        plain = body.replace("\\\n", " ").replace("\\\r\n", " ").replace("##", " ")
        tree = Parser(self._languages[next(iter(self._languages))]).parse(f"void f() {{ {plain} ; }}".encode())
        found, stack = [], [tree.root_node]
        while stack and len(found) < MAX_CALLS:
            node = stack.pop()
            if node.type == self.call_type:
                found.append(node)
            stack.extend(reversed(node.named_children))
        return found

    def _passes(
        self, name: str, receiver: str, arguments: Arguments, state: State
    ) -> tuple[CallRule | None, Key | None]:
        """What another function does with the text that a macro hands it."""
        known, links = state.rules.known, state.facts.links
        meant = self.meant(state.facts, state.above, receiver, name, len(arguments.positional))
        if meant is None or not name or len(name) > MAX_NAME:
            return None, None
        if known is None:
            if (*meant[:1], name, meant[1]) not in links.calls and links.has_room(meant[0], name):
                links.calls.add((meant[0], name, meant[1]))
            return None, None
        # `__VA_ARGS__` stands for one argument or more.
        for count in range(meant[1], meant[1] + 2):
            found = known.function(state.rules.path, meant[0], name, count)
            if found is not None and not found.unsure:
                return found.rule(), known.meant
        return None, None

    def member(self, name: str, node: Node, value: Node | None, state: State) -> None:
        owner = self.class_around(state.above)
        if owner:
            state.facts.names.put_member(owner, name, node, value, state.above)

    def note_changed(self, node: Node, left: Node | None, value: Node | None, state: State) -> None:
        if left is None:
            return
        if left.type == "identifier":
            state.facts.names.put(text_of(left), node, value, state.above)
        elif left.type == "field_expression":
            owner, name = left.child_by_field_name("argument"), text_of(left.child_by_field_name("field"))
            if owner.type == "this":
                self.member(name, node, value, state)
            elif owner.type == "identifier":
                state.facts.names.put_part(text_of(owner), name, node, value, state.above)

    def is_nothing(self, node: Node) -> bool:
        return super().is_nothing(node) or (node.end_byte - node.start_byte < 20 and text_of(node) in NOTHING)

    def reference(self, node: Node) -> tuple[str, str] | None:
        if node.type == "identifier":
            return "", text_of(node)
        if node.type == "qualified_identifier":
            before, _, name = plain_name(node).rpartition("::")
            return (before, name) if name else None
        owner = node.child_by_field_name("argument") if node.type == "field_expression" else None
        if owner is None or owner.type not in ("this", "identifier"):
            return None
        return text_of(owner), text_of(node.child_by_field_name("field"))

    def called(self, node: Node) -> tuple[str, str, int] | None:
        if node.type != self.call_type or self._on_object(node):
            return None
        return super().called(node)

    def choices(self, node: Node, rules: Rules) -> tuple[list[Node], list[str]] | None:
        kind = node.type
        if kind == "conditional_expression":
            found = (node.child_by_field_name("consequence"), node.child_by_field_name("alternative"))
            # One that raises an error gives no value.
            return [one for one in found if one is not None and one.type != "throw_statement"], []
        if kind in LISTS:
            return ([node.named_children[0]], []) if node.named_child_count == 1 else None
        if kind == "cast_expression":
            return [node.child_by_field_name("value")], []
        if kind == "compound_literal_expression":
            made = last_word(plain_name(node.child_by_field_name("type")))
            return ([node.child_by_field_name("value")], []) if made in rules.wrappers else None
        if (text := self._same_text(node)) is not None:
            return [text], self._put_in(node)
        return super().choices(node, rules) if kind != "binary_expression" else None

    # Errors that are caught.

    def read_handler(self, node: Node) -> Handler:
        body, listed = node.child_by_field_name("body"), node.child_by_field_name("parameters")
        caught = next(iter(self._given(listed)), None)
        kind = last_word(plain_name(caught.child_by_field_name("type"))) if caught is not None else "..."
        named = self._declared(caught.child_by_field_name("declarator")) if caught is not None else None
        statements = [c for c in body.named_children if c.type not in self.comment_types] if body else []
        empty = all(self._is_idle(c) for c in statements)
        taken = self.now.taken_out
        place = bisect_left(taken, node.start_byte)
        return Handler(
            line=line_of(node),
            source=text_of(node),
            function=None,
            broad=kind in BROAD,
            technical=kind in TECHNICAL,
            empty=empty,
            error_names={text_of(named)} if named is not None else set(),
            first_statement=self.first_line(statements),
            body_start=body.start_byte if body is not None else node.end_byte,
            accepted=empty and kind in CANCELLED,
            # What a macro in it does is not known.
            uses_error=place < len(taken) and taken[place] < node.end_byte,
        )

    def _is_idle(self, node: Node) -> bool:
        """True for a statement that does nothing, such as `(void)e;` and `Q_UNUSED(e)`."""
        if node.type in IDLE or not node.named_children:
            return node.type in (*IDLE, "expression_statement")
        inner = node.named_children[0]
        if inner.type == "cast_expression":
            return text_of(inner.child_by_field_name("type")) == "void"
        return inner.type == self.call_type and bool(UNUSED.fullmatch(self.split(inner)[1]))

    # What reports an error.

    def visit(self, node: Node, state: State) -> None:
        kind = node.type
        if kind == "binary_expression":
            if text_of(node.child_by_field_name("operator")) == STREAM:
                self._visit_stream(node, state)
        elif kind == "init_declarator":
            named, value = self._declared(node.child_by_field_name("declarator")), node.child_by_field_name("value")
            if named is not None and value is not None:
                self.visit_assignment(node, named, value, state)
        elif kind == "field_initializer":
            self._visit_parent(node, state)
        elif kind == "return_statement":
            self._visit_returned(node, state)
        elif kind == "identifier":
            if self.now.code_names and text_of(node) in self.now.code_names:
                self._visit_code(node, state)
            if not self._is_unused(state):
                super().visit(node, state)
        else:
            super().visit(node, state)

    def _is_unused(self, state: State) -> bool:
        """True inside `(void)e` and `Q_UNUSED(e)`."""
        above = state.above
        if state.handler is None or above is None:
            return False
        if above.node.type == "cast_expression":
            return text_of(above.node.child_by_field_name("type")) == "void"
        around = above.above.node if above.node.type == "argument_list" and above.above is not None else None
        return around is not None and around.type == self.call_type and bool(UNUSED.fullmatch(self.split(around)[1]))

    def _visit_code(self, node: Node, state: State) -> None:
        """Notes whether somebody looks at an error code, or only a call is given it."""
        above, name = state.above, text_of(node)
        scope = above.scope if above is not None else None
        code = self.now.codes.get((scope.id, name)) if scope is not None else None
        if code is None:
            # Another function, or one without a name that uses what is around it.
            for (_, known), one in self.now.codes.items():
                one.is_read = one.is_read or known == name
            return
        around = list(islice(above.nodes(), 3))
        kind = around[0].type
        if kind == "declaration" or (kind == "init_declarator" and around[0].start_byte == node.start_byte):
            return
        kinds = [one.type for one in around]
        if kinds == ["argument_list", self.call_type, "expression_statement"]:
            last = around[0].named_children[-1].start_byte == node.start_byte
            if last and self.split(around[1])[1] in TOLD_BY_CODE:
                code.calls.append((around[1], state.function))
                return
        code.is_read = True

    def split(self, node: Node) -> tuple[str, str]:
        function = node.child_by_field_name("function")
        if function is None:
            return "", ""
        if function.type == "field_expression":
            named = function.child_by_field_name("field")
            on = function.child_by_field_name("argument")
            return (text_of(on) if on.end_byte - on.start_byte <= LONG else "(long)"), plain_name(named)
        before, _, name = plain_name(function).rpartition("::")
        return before, name

    @staticmethod
    def _on_object(node: Node) -> bool:
        """True for a call on something whose class is not known here."""
        function = node.child_by_field_name("function")
        if function is None or function.type != "field_expression":
            return False
        return function.child_by_field_name("argument").type != "this"

    def _shown(self, node: Node, receiver: str, name: str) -> str:
        return plain_name(node.child_by_field_name("function")) or (f"{receiver}.{name}" if receiver else name)

    def visit_call(self, node: Node, state: State) -> None:
        receiver, name = self.split(node)
        state.note_call(node, name)
        arguments = self.arguments(node.child_by_field_name("arguments"))
        if name in TAKES_ERROR or FOR_ERRORS.fullmatch(name) or self._say_failed(arguments.positional):
            state.note_error_use()
        elif name == "rethrow_exception":
            state.note_raise()
        elif THROWER.fullmatch(name) or name == "make_exception_ptr":
            made = next((n for n in arguments.positional if self._made(n)), None)
            if made is not None:
                self._report_made(node, made, name, state)
                return
        shown = self._shown(node, receiver, name)
        receiver = self._told_by(receiver, name, arguments)
        rule = state.rules.find_call(receiver, name, arguments)
        if rule is not None:
            self.note_told(arguments, rule, state)
            if rule.names_item and rule.message:
                # What stands before the text, such as a context, is not the item.
                arguments.positional, rule = arguments.positional[rule.message :], replace(rule, message=0)
            if not self._says_nothing(arguments, rule, state.rules) and not self._is_told_quietly(name, state):
                state.report(node, shown, rule, arguments, self._tells_why(arguments))
            return
        if name in WRITES_TEXT and arguments.positional:
            self._note_written(node, arguments.positional[0], state)
            return
        if not self._on_object(node):
            state.follow_call(node, receiver, name, arguments)
            if receiver != "std" and name not in state.rules.wrappers:
                self._note_given(node, arguments, state)

    def _tells_why(self, arguments: Arguments) -> bool:
        return bool(self.says_why.search(arguments.source))

    def _says_nothing(self, arguments: Arguments, rule: CallRule, rules: Rules) -> bool:
        """True for a format such as `"%02x "`, which writes a value and no word about it."""
        if rule.goes_to != CONSOLE:
            # A log is written to on purpose.
            return False
        picked = self.pick(arguments, rule, rules)
        if picked is None or picked.type != "string_literal" or picked.end_byte - picked.start_byte > MAX_NAME:
            return False
        message = Message()
        self.add_string(picked, message)
        return "%" in message.literal and not WORD.search(CONVERSION.sub("", message.literal))

    @staticmethod
    def _is_told_quietly(name: str, state: State) -> bool:
        """True for `errmsg("...")` inside `ereport(NOTICE, ...)`."""
        if name not in ("errmsg", "errmsg_internal") or state.above is None:
            return False
        around = (text_of(n)[:40] for n in islice(state.above.nodes(), 8) if n.type == "call_expression")
        return any(NOTICE.match(one) for one in around)

    @staticmethod
    def _told_by(receiver: str, name: str, arguments: Arguments) -> str:
        """What is given to a call and says what it is: the stream it writes to, wherever that stands, or its level."""
        if name in TO_STREAM:
            given = [n for n in arguments.positional if GIVEN_STREAM.fullmatch(text_of(n))]
            arguments.positional = [n for n in arguments.positional if n not in given]
            return text_of(given[0]) if given else receiver
        if name in TO_LEVEL:
            for place, one in enumerate(arguments.positional[:2]):
                if level := LEVEL_GIVEN.match(text_of(one)):
                    if one.type != "concatenated_string":
                        arguments.positional = arguments.positional[place + 1 :]
                    return level[0]
        return receiver

    def _note_written(self, node: Node, given: Node, state: State) -> None:
        """`snprintf(text, sizeof text, "Order %d", id)` gives the variable that text."""
        if given.type == "pointer_expression":
            given = given.child_by_field_name("argument") or given
        if given.type == "identifier":
            state.facts.names.put(text_of(given), node, node, state.above)

    @staticmethod
    def _say_failed(given: list[Node]) -> bool:
        return any(SAYS_FAILED.fullmatch(plain_name(one)) for one in given if one.type in VALUES)

    def visit_assignment(self, node: Node, left: Node, right: Node, state: State) -> None:
        super().visit_assignment(node, left, right, state)
        if state.handler is not None and self._say_failed([right]):
            # Whoever looks at the status is told.
            state.note_error_use()

    def pick(self, arguments: Arguments, rule: CallRule, rules: Rules) -> Node | None:
        picked = super().pick(arguments, rule, rules)
        if picked is None or picked.type != "string_literal" or picked.end_byte - picked.start_byte > MAX_NAME:
            return picked
        message = Message()
        self.add_string(picked, message)
        behind = [n for n in arguments.positional if n.start_byte > picked.start_byte]
        if len(behind) == 1 and ONLY_A_PLACE.fullmatch(message.literal) and not IS_VALUE.search(text_of(behind[0])):
            return behind[0]
        only_values = not WORD.search(CONVERSION.sub("", message.literal))
        if len(behind) > 1 and ("%s" in message.literal or "%@" in message.literal) and only_values:
            # `fprintf(stderr, "%s: %s\n", program, message)`
            told = (n for n in behind if self.holds_text(n, rules) or IS_MESSAGE.search(text_of(n)[:MAX_NAME]))
            return next(told, picked)
        return picked

    def _note_given(self, node: Node, arguments: Arguments, state: State) -> None:
        """A function can put another text in a variable it is given."""
        if READS_TEXT.fullmatch(self.split(node)[1]):
            return
        above = state.above or Above(node, None)
        inside = Above(node, state.above, 0, above.owner, above.scope, above.home)
        for given in arguments.positional:
            if given.type == "pointer_expression" and text_of(given)[:1] == "&":
                given = given.child_by_field_name("argument") or given
            elif text_of(given)[:MAX_NAME] not in self.now.changeable:
                continue
            if given.type == "identifier":
                state.facts.names.put(text_of(given), given, None, inside)

    # Errors that are raised.

    def _made(self, node: Node | None) -> tuple[str, Node | None] | None:
        """The class of an error made here, with what it is given: `Error("x")`, `Error{"x"}` or `new Error("x")`."""
        kind = node.type if node is not None else ""
        if kind == self.call_type:
            if self._on_object(node):
                return None
            return plain_name(node.child_by_field_name("function")), node.child_by_field_name("arguments")
        if kind in ("compound_literal_expression", "new_expression"):
            given = node.child_by_field_name("value") or node.child_by_field_name("arguments")
            return plain_name(node.child_by_field_name("type")), given
        return None

    def visit_throw(self, node: Node, state: State) -> None:
        state.note_raise()
        thrown = next((c for c in node.named_children if c.type not in self.comment_types), None)
        while thrown is not None and thrown.type in self.wrapping_types and thrown.named_children:
            thrown = self.unwrap(thrown)
        if thrown is None:
            return
        if thrown.type == "identifier":
            if state.handler is not None and text_of(thrown) == state.handler.caught:
                # What goes on is a copy, which keeps only what the class in the catch knows.
                state.note_unchained(node)
        elif self._made(thrown) is not None:
            self._report_made(node, thrown, "throw", state)
        elif thrown.type in self.string_types or thrown.type == "binary_expression":
            if not mentions(text_of(thrown), state.error_names()):
                state.note_unchained(node)
            state.report(node, "throw", RAISED, Arguments([thrown], {}, text_of(thrown)), False)

    def _report_made(self, node: Node, made: Node, how: str, state: State) -> None:
        name, listed = self._made(made)
        keeps = how == NESTED
        if how != "make_exception_ptr":
            state.note_raise()
            if not keeps and not mentions(text_of(made), state.error_names() | {"current_exception"}):
                state.note_unchained(node)
        before, _, last = name.rpartition("::")
        made_by = name
        if before and not ERROR_CLASS.search(last) and ERROR_CLASS.search(before):
            # `parse_error::create(101, "unexpected end")`
            made_by = before
        arguments = self.arguments(listed)
        rule = state.rules.find_exception(last) or RAISED
        shown = last if made_by == name else f"{last_word(before)}::{last}"
        state.report(node, f"throw {shown}", rule, arguments, keeps, made_by=dotted(made_by))

    def _visit_parent(self, node: Node, state: State) -> None:
        """An error class hands its text to the class it extends, as in `: std::runtime_error("Not saved")`."""
        parent, listed = node.named_children[0], node.named_children[-1]
        name, owner = plain_name(parent), state.above.owner if state.above is not None else None
        extended = self._extended(owner) if owner is not None else ""
        if not ERROR_CLASS.search(last_word(name)) or (last_word(name) != last_word(extended) and "::" not in name):
            # A field of the class can have such a name as well.
            if owner is not None or not ERROR_CLASS.search(last_word(name)) or name[:1].islower():
                return
        arguments = self.arguments(listed)
        if any(self.holds_text(a, state.rules) for a in arguments.positional):
            self._writes_error(node, state)
            state.report(node, last_word(name), PARENT_MESSAGE, arguments, False)

    def _writes_error(self, node: Node, state: State) -> None:
        name = self.class_around(state.above)
        if name and len(name) <= MAX_NAME and state.facts.links.has_room(name):
            state.facts.links.errors.setdefault(name, line_of(node))

    def _visit_returned(self, node: Node, state: State) -> None:
        value = next((c for c in node.named_children if c.type not in self.comment_types), None)
        if value is None:
            return
        if state.function is not None and state.function.name == "what" and self.class_around(state.above):
            # The text that an error class gives to whoever asks for it.
            if self.holds_text(value, state.rules):
                self._writes_error(node, state)
                state.report(node, "what", PARENT_MESSAGE, Arguments([value], {}, text_of(value)), False)
        elif value.type == "compound_literal_expression" and ERROR_CLASS.search(self._made(value)[0]):
            # `return util::Error{"The wallet is locked"};`
            name, listed = self._made(value)
            state.report(node, last_word(name), PARENT_MESSAGE, self.arguments(listed), False)

    # Streams.

    @staticmethod
    def _is_stream(node: Node | None) -> bool:
        return (
            node is not None and node.type == "binary_expression"
            and text_of(node.child_by_field_name("operator")) == STREAM
        )

    def _written(self, node: Node) -> tuple[Node, list[Node]]:
        """What stands before the first `<<`, and everything that is written to it."""
        parts = []
        while self._is_stream(node):
            parts.append(node.child_by_field_name("right"))
            node = node.child_by_field_name("left")
        parts = [p for p in reversed(parts) if not MANIPULATOR.fullmatch(last_word(plain_name(p)))]
        return node, parts

    def _visit_stream(self, node: Node, state: State) -> None:
        above = state.above
        if above is not None and self._is_stream(above.node):
            return
        stream, parts = self._written(node)
        receiver = "".join(text_of(stream).split()) if stream.end_byte - stream.start_byte <= LONG else ""
        if receiver in self.now.streams:
            place = (above.scope.id if above is not None and above.scope is not None else 0, receiver)
            # With a second part added, the whole of it is not known.
            state.facts.names.put(receiver, node, None if place in self.now.begun else node, above)
            self.now.begun.add(place)
            return
        arguments = Arguments(parts, {}, text_of(node))
        rule = state.rules.find_call(receiver, STREAM, arguments)
        if rule is None or not parts or self._goes_on(node, receiver, parts, state):
            return
        kept = len(state.facts.reports)
        shown = plain_name(stream) or receiver
        single = len(parts) == 1
        if single:
            state.report(node, shown, rule, arguments, False)
        else:
            message = Message()
            self._fill_parts(receiver, parts, message, state.rules)
            state.report(node, shown, rule, arguments, False, message=message)
        if len(state.facts.reports) == kept:
            return
        report = state.facts.reports[-1]
        if report.goes_to != "console":
            report.level = report.level or next((level for sign, level in STREAM_LEVELS if sign.search(receiver)), None)
        if report.message is not None and report.message.literal.strip():
            if not single and report.scored:
                state.facts.valued.append(Valued(report, node, parts, above))
            if above is not None and above.node.type == "expression_statement" and above.above is not None:
                self.now.last = above.above.node.id, receiver, above.node.end_byte, report

    def _goes_on(self, node: Node, receiver: str, parts: list[Node], state: State) -> bool:
        """True for a line that writes the rest of the message that the line before it began."""
        above, last = state.above, self.now.last
        if last is None or above is None or above.above is None or above.node.type != "expression_statement":
            return False
        block, stream, end, report = last
        if (block, stream) != (above.above.node.id, receiver) or self.now.source[end : node.start_byte].strip():
            return False
        report.message.add_literal(" ")
        self._fill_parts(receiver, parts, report.message, state.rules)
        report.has_cause = report.has_cause or mentions(text_of(node), state.error_names())
        if report.scored:
            state.facts.valued.append(Valued(report, node, parts, above))
        self.now.last = block, stream, above.node.end_byte, report
        return True

    def _fill_parts(self, receiver: str, parts: list[Node], message: Message, rules: Rules, depth: int = 0) -> None:
        for part in parts:
            if receiver.startswith("q"):
                # Qt puts a space between them.
                message.add_literal(" ")
            self.fill_message(part, message, rules, depth + 1)

    # What a text says.

    def add_string(self, node: Node, message: Message) -> None:
        if node.type == "preproc_arg":
            translated = TRANSLATED.fullmatch(text_of(node)[:LONG * 10])
            for found in STRINGS.finditer(translated[1] if translated else text_of(node)):
                message.add_literal(ESCAPE.sub(lambda sign: '"' if sign[0] == '\\"' else " ", found[1]))
            return
        for child in node.named_children:
            if child.type == "escape_sequence":
                message.add_literal('"' if text_of(child) == '\\"' else " ")
            elif child.type in ("string_content", "raw_string_content"):
                message.add_literal(text_of(child))
            elif child.type in self.string_types:
                self.add_string(child, message)
            elif child.type == "identifier" and not NUMBER_SIGN.fullmatch(text_of(child)):
                message.add_value(text_of(child))

    def _same_text(self, node: Node) -> Node | None:
        """The text in `text.c_str()`, or what stands before `.arg(name)`."""
        function = node.child_by_field_name("function") if node.type == self.call_type else None
        if function is None or function.type != "field_expression":
            return None
        if text_of(function.child_by_field_name("field")) not in SAME_TEXT:
            return None
        return function.child_by_field_name("argument")

    def _put_in(self, node: Node) -> list[str]:
        return self.telling_values(self.arguments(node.child_by_field_name("arguments")).positional)

    def _is_filled(self, node: Node) -> bool:
        """True for `boost::format("Order %1%") % id`."""
        return node.type == "binary_expression" and text_of(node.child_by_field_name("operator")) == "%"

    def values_in(self, node: Node) -> list[str]:
        for _ in range(MAX_DECLARATORS):
            inner = self._same_text(node)
            if inner is None or node.child_by_field_name("arguments").named_child_count:
                break
            node = inner
        text = text_of(node)
        return [] if text in ("nullptr", "this") else [text]

    def _wrapped(self, node: Node, rules: Rules) -> Node | None:
        """What a text is made of in `std::string{"Not saved"}`."""
        if node.type != "compound_literal_expression":
            return None
        made = last_word(plain_name(node.child_by_field_name("type")))
        value = node.child_by_field_name("value")
        return value.named_children[0] if made in rules.wrappers and value.named_children else None

    def holds_text(self, node: Node, rules: Rules, depth: int = 0) -> bool:
        if depth > MAX_DEPTH:
            return False
        inner = self._same_text(node) or self._wrapped(node, rules)
        if inner is None and self._is_filled(node):
            inner = node.child_by_field_name("left")
        if inner is not None:
            return self.holds_text(inner, rules, depth + 1)
        return super().holds_text(node, rules, depth)

    def fill_message(self, node: Node, message: Message, rules: Rules, depth: int = 0) -> None:
        if depth > MAX_DEPTH:
            message.add_value(text_of(node))
            return
        if node.type == "char_literal":
            sign = text_of(node).strip("'")
            message.add_literal(" " if sign.startswith("\\") else sign)
            return
        inner = self._wrapped(node, rules)
        if inner is not None and self.holds_text(inner, rules, depth + 1):
            self.fill_message(inner, message, rules, depth + 1)
            return
        text = self._same_text(node)
        if text is not None and self.holds_text(text, rules, depth + 1):
            self.fill_message(text, message, rules, depth + 1)
            message.values += self._put_in(node)
        elif self._is_filled(node) and self.holds_text(node, rules, depth + 1):
            self.fill_message(node.child_by_field_name("left"), message, rules, depth + 1)
            message.values += self.telling_values([node.child_by_field_name("right")])
        elif self._is_stream(node) and depth < MAX_DEPTH:
            stream, parts = self._written(node)
            if text_of(stream) in self.now.streams:
                self._fill_parts("", parts, message, rules, depth)
            else:
                message.add_value(text_of(node))
        elif node.type == self.call_type and self.split(node)[1] in JOINING:
            for given in self.arguments(node.child_by_field_name("arguments")).positional:
                self.fill_message(given, message, rules, depth + 1)
        elif text is not None:
            # `path.c_str()` is the path.
            message.add_value((self.values_in(node) or [text_of(node)])[0])
        else:
            super().fill_message(node, message, rules, depth)
