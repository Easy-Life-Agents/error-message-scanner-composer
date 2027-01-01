from __future__ import annotations

import re

import tree_sitter_c
from tree_sitter import Node

from ..model import CONSOLE, FileFacts, Function, Suppression
from ..rules import CallRule, Rules
from ..words import result_not_read
from .base import Arguments, State, line_of, text_of
from .cpp import CppPack

# Calls that fail for reasons outside the program and say so only in what they give back, with their arguments.
# One that only tidies up, such as `close` and `unlink`, is left out.
RESULT_MATTERS = {
    "write": 3, "pwrite": 4, "fwrite": 4, "rename": 2, "truncate": 2, "ftruncate": 2, "fsync": 1, "fdatasync": 1,
    "chdir": 1, "fchdir": 1, "chroot": 1, "setuid": 1, "setgid": 1, "seteuid": 1, "setegid": 1, "setgroups": 2,
    "initgroups": 2, "bind": 3, "listen": 2, "connect": 3, "pipe": 1, "dup2": 2, "mkdir": 2, "link": 2,
    "symlink": 2, "chmod": 2, "fchmod": 2, "chown": 3, "fchown": 3, "mount": 5, "system": 1, "pthread_create": 4,
    "sem_init": 3, "mprotect": 3, "scanf": 2,
}
# These give back the number of the error and do not set `errno`.
GIVES_CODE = re.compile(r"pthread_\w+")
# Nobody can be told when writing to the error output fails.
TO_PEOPLE = re.compile(r"\bstd(?:err|out)\b|STD(?:ERR|OUT)_FILENO|^\(\s*[12]\s*,")
TO_LOG = re.compile(r"(?i)err|log|out|stream|trace|dump|debug")
# What looks at all that was written to a file before, in one question.
ASKED_LATER = b"ferror"
# Calls of the system and of C itself, which print nothing when they fail.
SAYS_NOTHING = {
    *RESULT_MATTERS, "setsockopt", "malloc", "calloc", "realloc", "reallocarray", "strdup", "strndup", "asprintf",
    "fopen", "fdopen", "freopen", "open", "openat", "creat", "fclose", "close", "read", "pread", "fread", "fgets",
    "getline", "fgetc", "fseek", "ftell", "lseek", "fork", "vfork", "setsid", "socket", "socketpair", "accept",
    "select", "poll", "dup", "stat", "lstat", "fstat", "access", "opendir", "readdir", "unlink", "rmdir", "mmap",
    "munmap", "sigaction", "signal", "sigprocmask", "waitpid", "wait", "kill", "getenv", "setenv", "putenv",
    "getcwd", "realpath", "atoi", "atol", "strtol", "strtoul", "strlen", "strcmp", "strncmp", "strcasecmp",
    "strncasecmp", "strchr", "strrchr", "strstr", "memcmp", "isdigit", "isalpha", "isspace", "sscanf", "getpwnam",
    "getpwuid", "getgrnam", "gethostbyname", "getaddrinfo", "inet_pton", "inet_aton", "pthread_join",
    "epoll_create", "epoll_create1", "epoll_ctl", "kqueue", "mkstemp", "mkdtemp", "tcgetattr", "tcsetattr", "ioctl",
    "fcntl", "getrlimit", "setrlimit", "gettimeofday", "isatty",
}
STOPS = {"exit", "_exit", "_Exit"}
FAILED = re.compile(r"[1-9]\d{0,2}|-\d{1,3}|EXIT_FAILURE|EX_(?!OK)[A-Z]+")
STOPPED = CallRule(names=frozenset(), goes_to=CONSOLE, message=None)
MAX_TEST = 2000


class CPack(CppPack):
    name = "C"
    extensions = (".c", ".h")
    class_types = frozenset({"struct_specifier"})

    def __init__(self) -> None:
        super().__init__()
        self._unread: list[tuple[str, Node, Function | None]] = []

    def grammar(self, extension: str = "") -> object:
        return tree_sitter_c.language()

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        self._unread = []
        facts = super().read(source, rules, extension)
        written_here = {name for owner, name, _ in facts.links.functions if not owner}
        for name, node, function in self._unread:
            if name not in written_here and facts.has_room(node.end_byte - node.start_byte):
                words = result_not_read(name, bool(GIVES_CODE.fullmatch(name)))
                facts.suppressions.append(Suppression(line_of(node), text_of(node), function, words))
        self._unread = []
        return facts

    def visit(self, node: Node, state: State) -> None:
        if node.type == "expression_statement":
            self._visit_result(node, state)
        elif node.type == "if_statement":
            self._visit_silent_stop(node, state)
        super().visit(node, state)

    def _visit_result(self, node: Node, state: State) -> None:
        """A call that stands alone. `(void)write(...)` says that it is meant."""
        call = node.named_children[0] if node.named_children else None
        if call is None or call.type != self.call_type or state.above is None or state.above.scope is None:
            return
        name = text_of(call.child_by_field_name("function"))
        listed = call.child_by_field_name("arguments")
        if RESULT_MATTERS.get(name) != len(self.arguments(listed).positional) or TO_PEOPLE.search(text_of(listed)):
            return
        if name == "fwrite" and (ASKED_LATER in self.now.source or TO_LOG.search(text_of(listed).rpartition(",")[2])):
            return
        self._unread.append((name, call, state.function))

    def _visit_silent_stop(self, node: Node, state: State) -> None:
        """`if (!data) exit(1);` after a call that prints nothing itself."""
        condition, body = node.child_by_field_name("condition"), node.child_by_field_name("consequence")
        if condition is None or body is None or condition.end_byte - condition.start_byte > MAX_TEST:
            return
        inside = body.named_children if body.type == "compound_statement" else [body]
        # A comment beside it says why to whoever reads the code, and not to whoever runs the program.
        inside = [c for c in inside if c.type not in self.comment_types]
        stop = inside[0].named_children[0] if len(inside) == 1 and inside[0].named_children else None
        if stop is None or stop.type != self.call_type or text_of(stop.child_by_field_name("function")) not in STOPS:
            return
        code = text_of(stop.child_by_field_name("arguments")).strip("() ")
        if FAILED.fullmatch(code) and self._is_told_by_nobody(node, condition):
            state.report(stop, "exit " + code, STOPPED, Arguments([], {}, ""), False)

    def _is_told_by_nobody(self, node: Node, condition: Node) -> bool:
        """True when what is asked here comes from a call known to print nothing, or from what the user typed."""
        called, names = self._asked(condition)
        if called or "argc" in names:
            return called <= SAYS_NOTHING
        before = node.prev_named_sibling
        while before is not None and before.type in self.comment_types:
            before = before.prev_named_sibling
        if before is None or before.type not in ("expression_statement", "declaration"):
            return False
        if before.end_byte - before.start_byte > MAX_TEST:
            return False
        made = before.named_children[-1] if before.named_children else None
        given = made.child_by_field_name("left") or made.child_by_field_name("declarator") if made is not None else None
        named = self._declared(given) if given is not None and given.type != "call_expression" else None
        called, _ = self._asked(before)
        return named is not None and text_of(named) in names and bool(called) and called <= SAYS_NOTHING

    def _asked(self, node: Node) -> tuple[set[str], set[str]]:
        """The functions called in an expression, and the other names in it."""
        called, names, stack = set(), set(), [node]
        while stack:
            one = stack.pop()
            if one.type == self.call_type:
                called.add(text_of(one.child_by_field_name("function")))
                stack.append(one.child_by_field_name("arguments"))
                continue
            if one.type == "identifier":
                names.add(text_of(one))
            stack.extend(one.named_children)
        return called, names
