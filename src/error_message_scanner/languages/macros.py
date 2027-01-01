"""Takes the macros out of C++ that its parser trips over, as only a compiler knows what those stand for.

Spaces take their place, so that everything else stays where it is.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable

from tree_sitter import Node, Tree

# Qt writes its own words where the access to a class is said.
SLOTS = re.compile(rb"\b(?:Q_SLOTS|slots)(?=\s*:)")
SIGNALS = re.compile(rb"^([ \t]*)(Q_SIGNALS|signals)(?=\s*:(?!:))", re.MULTILINE)
MACRO = re.compile(rb"\b[A-Z][A-Z0-9]*_?[A-Z0-9_]+\b")
# The name of one that reports something, which is never taken out.
TELLS = re.compile(
    rb"(?:^|_)(?:[A-Z]?LOG|[A-Z]?ERR|WARN(?!_UNUSED)|THROW|RAISE|[A-Z]?FATAL|FAIL|ASSERT|[A-Z]?CHECK|VERIFY|PRINT|TRACE|CRITICAL"
    rb"|ALERT|MESSAGE)"
)
# Types of Windows and plain values, which look like macros.
VALUES = frozenset(
    b"NULL EOF TRUE FALSE BOOL BYTE WORD DWORD INT UINT LONG ULONG SHORT USHORT CHAR WCHAR TCHAR FLOAT VOID HANDLE "
    b"HWND HINSTANCE HMODULE HDC HMENU HICON HRESULT LRESULT WPARAM LPARAM LPSTR LPCSTR LPWSTR LPCWSTR LPTSTR LPCTSTR "
    b"LPVOID LPCVOID PVOID RECT POINT SIZE MSG FILE DIR SOCKET GUID IID SIZE_T COLORREF LPDWORD LPRECT INT_PTR "
    b"UINT_PTR LONG_PTR DWORD_PTR DWORD64 UINT32 UINT64 INT64".split()
)
# What can stand after a macro that is a part of an expression, or that begins a function.
GOES_ON = (b"<<", b".", b"->", b"=", b"?", b"[")
# How often the file is read again, how many faults are looked at each time, and how long a macro may be.
ROUNDS = 5
MOST_FAULTS = 3000
LONGEST = 600
# Lines before a fault where its cause may stand.
LINES_BEFORE = 3
# A question only a compiler can answer, in `#if __has_include(<optional>)`.
ASKS = re.compile(
    rb"^([ \t]*#[ \t]*(?:el)?if)\b[^\n]*\b\w*_HAS_\w*\([^\n]*"
    rb"|^([ \t]*#[ \t]*(?:el)?if)\b[^\n]*\b__has_\w+[^\n]*", re.MULTILINE | re.IGNORECASE,
)
CONTINUED = re.compile(rb"\\\r?$")
# `extern "C" {` for C++ alone, whose end stands in an `#ifdef` of its own.
FOR_C = re.compile(
    rb"^[ \t]*#[ \t]*(?:ifdef[ \t]+__cplusplus|if[ \t]+defined[ (]+__cplusplus\)?)[^\n]*\n\s{0,200}"
    rb"(?:extern\s{1,20}\"C\"\s{0,20}\{|\})[^\n#]*\n\s{0,200}#[ \t]*endif[^\n]*", re.MULTILINE,
)
# A macro on a line of its own.
LINE = re.compile(
    rb"^[ \t]*([A-Z][A-Z0-9]*_[A-Z0-9_]*)[ \t]*(\([^()\n\"]{0,300}\))?[ \t]*;?[ \t]*(?://[^\n]*)?\r?$", re.MULTILINE
)
# Words for a compiler, such as `__unused`, and a loop that is a macro, such as `TAILQ_FOREACH(item, list, next)`.
FOR_COMPILER = re.compile(
    rb"\b__(?!attribute|extension|typeof|builtin|asm|inline|func|int\d|[us]\d|[lb]e\d|volatile|const|signed|restrict|VA)"
    rb"[a-z]\w*(?=\s+[\w*])"
)
# What shows that code stands inside a macro, which would be lost with it.
HOLDS_CODE = re.compile(rb"[{;]|\b(?:catch|throw|return|goto|exit|abort)\b")
CALLED = re.compile(rb"^[ \t]*+(\w++)(?=[ \t]*+\()", re.MULTILINE)
LOOP = re.compile(rb"for_?each|FOR_?EACH")
DIRECTIVE = re.compile(rb"^[ \t]*#[ \t]*(if|ifdef|ifndef|elif|elifdef|elifndef|else|endif)\b", re.MULTILINE)
# What Apple's own headers add to Objective-C.
IN_OBJECTIVE_C = (
    (re.compile(
        rb"(?:\btypedef[ \t]+)?\b(?:NS|CF)_(?:CLOSED_)?(?:ENUM|OPTIONS|ERROR_ENUM)[ \t]*\([^()\n]{0,300}\)(?=\s{0,9}\{)"
    ), b"enum"),
    (re.compile(
        rb"\b(?:_Nonnull|_Nullable|_Null_unspecified|_Nullable_result|NS_NOESCAPE|NS_REFINED_FOR_SWIFT|IBInspectable)\b"
    ), b""),
    (re.compile(
        rb"\b[A-Z_]{0,40}(?:DEPRECATED|AVAILABLE|SWIFT_NAME|FORMAT_FUNCTION)\w*[ \t]*\((?:[^()\n]|\([^()\n]*\))*+\)"
    ), b""),
    (re.compile(rb"@(?:onExit|weakify|strongify|unsafeify|keypath)\b(?:[ \t]*\([^()\n]{0,300}\)[ \t]*;?)?"), b""),
)
# What can stand on the line before one that is no part of an expression.
BEFORE = (b";", b"{", b"}", b":", b">", b"*/")


def _faults(tree: Tree) -> list[Node]:
    found, stack = [], [tree.root_node]
    while stack and len(found) < MOST_FAULTS:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            found.append(node)
        elif node.has_error:
            stack.extend(node.children)
    return found


def _how_bad(faults: list[Node]) -> tuple[int, int]:
    """How many there are, and how much code is in them: a big one can hide others."""
    return len(faults), sum(node.end_byte - node.start_byte for node in faults)


def _end(source: bytes, at: int) -> int:
    """Where the macro ends whose name ends at `at`: after its parentheses, if it has any. 0 when they do not end."""
    begin = at
    while begin < len(source) and source[begin] in b" \t":
        begin += 1
    if source[begin : begin + 1] != b"(":
        return at
    depth = 0
    for place in range(begin, min(begin + LONGEST, len(source))):
        if source[place] in b"({":
            depth += 1
        elif source[place] in b")}":
            depth -= 1
            if depth == 0:
                return place + 1
    return 0


def _blank(source: bytearray, start: int, end: int) -> None:
    source[start:end] = re.sub(rb"[^\n]", b" ", bytes(source[start:end]))


def _before(source: bytes, at: int) -> bytes:
    """The last line with code before the one that begins at `at`, as far as it can be seen quickly."""
    for line in reversed(source[max(0, at - 1000) : at].split(b"\n")):
        line = line.strip()
        if line and not line.startswith(b"//"):
            return line.split(b"//")[0].rstrip()
    return b""


def _prepared(source: bytes, more: tuple[tuple[re.Pattern[bytes], bytes], ...] = ()) -> bytes:
    """Without what can be told by its looks alone."""
    made = bytearray(source)
    for sign, word in more:
        for found in sign.finditer(source):
            if b"{" in found[0]:
                continue
            _blank(made, *found.span())
            made[found.start() : found.start() + len(word)] = word
    for sign, word in ((SLOTS, b""), (SIGNALS, b"public")):
        for found in sign.finditer(source):
            start, end = found.span(2) if word else found.span()
            made[start:end] = word.ljust(end - start)
    for found in FOR_COMPILER.finditer(source):
        _blank(made, *found.span())
    for found in CALLED.finditer(source):
        if LOOP.search(found[1]):
            made[found.start(1) : found.end(1)] = b"while".ljust(len(found[1]))
    for found in FOR_C.finditer(source):
        _blank(made, *found.span())
    for found in ASKS.finditer(source):
        if not CONTINUED.search(found[0]):
            head = found[1] or found[2]
            made[found.start() : found.end()] = (head + b" 1").ljust(len(found[0]))
    for found in LINE.finditer(source):
        if TELLS.search(found[1]) or found[1] in VALUES or HOLDS_CODE.search(found[2] or b""):
            continue
        before, after = _before(source, found.start()), source[found.end() : found.end() + 300].lstrip()
        if (not before or before.endswith(BEFORE) or before.startswith(b"#") or LINE.match(before)) and not (
            after.startswith((*GOES_ON, b"{", b":", b",", b")"))
        ):
            _blank(made, *found.span())
    return bytes(made)


def _without(source: bytes, faults: list[Node], starts: list[int], keep: bool) -> tuple[bytes, bool]:
    """The code without the macros on the lines of these faults, and whether one of them holds code.

    With `keep` that code stays: of `RUN( f(); )` only the name and the parentheses are taken out.
    """
    made, code = bytearray(source), False
    done = -1
    spans = sorted((max(0, n.start_point[0] - LINES_BEFORE), min(n.end_point[0], n.start_point[0] + 3)) for n in faults)
    for first, last in spans:
        begin, stop = max(starts[first], done), starts[last + 1] if last + 1 < len(starts) else len(source)
        for found in MACRO.finditer(source, begin, max(begin, stop)):
            if found.start() < done or found[0] in VALUES or TELLS.search(found[0]):
                continue
            line = source[source.rfind(b"\n", 0, found.start()) + 1 : found.start()]
            if line.lstrip().startswith((b"#", b"//", b"*")) or line.count(b'"') % 2:
                continue
            end = _end(source, found.end())
            after = source[end : end + 200].lstrip()
            begins_block = after.startswith(b"{")
            if not end or after.startswith(GOES_ON) or (b'"' in source[found.end() : end] and not begins_block):
                continue
            if end > found.end() and begins_block and not line.rstrip().endswith((b")", b"const", b"override")):
                # `TEST(Name) {` begins a function, and one further in is a block that runs on a condition.
                if line and not line.strip():
                    made[found.start() : found.end()] = b"if".ljust(len(found[0]))
                continue
            if HOLDS_CODE.search(source, found.end(), end):
                code = True
                if keep:
                    done = source.index(b"(", found.end()) + 1
                    _blank(made, found.start(), done)
                    _blank(made, end - 1, end)
                    continue
            _blank(made, found.start(), end)
            done = end
    return bytes(made), code


def _one_way(source: bytes, faults: list[Node], starts: list[int], every: bool = False) -> tuple[bytes, bool]:
    """The code with only the first part of each `#if` that cuts a statement or a block in two.

    No parser reads the half of one. With `every`, the lines of all others are taken out as well, and the code in them
    stays. Also tells whether code was left out.
    """
    made, lost = bytearray(source), False
    rows = sorted({node.start_point[0] for node in faults} | {node.end_point[0] for node in faults})
    begun: list[list[tuple[int, int]]] = []
    for found in DIRECTIVE.finditer(source):
        row = bisect_right(starts, found.start()) - 1
        end = row
        while end + 1 < len(starts) and CONTINUED.search(source[starts[end] : starts[end + 1] - 1]):
            end += 1
        place = starts[row], starts[end + 1] if end + 1 < len(starts) else len(source)
        if found[1].startswith(b"if"):
            begun.append([place])
            continue
        if not begun:
            continue
        begun[-1].append(place)
        if found[1] != b"endif":
            continue
        places = begun.pop()
        first = bisect_right(starts, places[0][0]) - 1
        at = bisect_left(rows, first)
        part = source[places[0][1] : places[1][0]]
        cut = True
        if part.count(b"{") == part.count(b"}"):
            last = part.rstrip()[-LONGEST:].split(b"\n")[-1]
            ends = last.endswith((b";", b"}", b"*/", b":", b",")) or b"; //" in last
            ends = ends or last.lstrip().startswith((b"#", b"//"))
            whole = part.count(b"(") == part.count(b")") and ends
            near = every or (at < len(rows) and rows[at] <= row + 1)
            cut = near and not whole and bool(part.strip())
        if not cut and not every:
            continue
        for start, stop in places:
            _blank(made, start, stop)
        if cut and len(places) > 2:
            lost = lost or bool(source[places[1][1] : places[-1][0]].strip())
            _blank(made, places[1][0], places[-1][0])
    return bytes(made), lost


def without_macros(
    source: bytes, parse: Callable[[bytes], Tree], more: tuple[tuple[re.Pattern[bytes], bytes], ...] = ()
) -> tuple[bytes, Tree, bool]:
    """The code as its parser reads the most of it, of the same length, its tree, and whether all of it is there."""
    tree = parse(source)
    if not tree.root_node.has_error:
        return source, tree, True
    starts = [0, *(found.end() for found in re.finditer(rb"\n", source))]
    plain, faults = source, _faults(tree)
    made = _prepared(source, more)
    if made != source and _how_bad(left := _faults(tried := parse(made))) < _how_bad(faults):
        plain, tree, faults = made, tried, left
    whole = True
    for _ in range(ROUNDS):
        if not faults:
            break
        made, code = _without(plain, faults, starts, keep=True)
        if made == plain:
            break
        left = _faults(tried := parse(made))
        if code and _how_bad(left) >= _how_bad(faults):
            made, _ = _without(plain, faults, starts, keep=False)
            left = _faults(tried := parse(made))
            whole = whole and _how_bad(left) >= _how_bad(faults)
        if _how_bad(left) >= _how_bad(faults):
            break
        plain, tree, faults = made, tried, left
    if faults:
        made, lost = _one_way(plain, faults, starts)
        if made != plain and _how_bad(left := _faults(tried := parse(made))) < _how_bad(faults):
            plain, tree, faults, whole = made, tried, left, whole and not lost
    if faults:
        made, lost = _one_way(plain, faults, starts, every=True)
        # One fault can be the whole file, where its classes are no longer known, and several small ones are better.
        if made != plain and _how_bad(left := _faults(tried := parse(made)))[::-1] < _how_bad(faults)[::-1]:
            return made, tried, whole and not lost
    return plain, tree, whole
