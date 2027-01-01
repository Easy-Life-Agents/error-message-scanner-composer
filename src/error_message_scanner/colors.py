"""The colors of the report in a terminal. Code looks as it does in the Dark+ theme of VS Code.

Color is only ever added around a text that is finished and cleaned. Without the color, the report is the same.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import unicodedata

from .model import SEVERITIES

# The color itself, and a near one of the 256 colors for a terminal that has no others.
STYLES = {
    "control": ((197, 134, 192), 176),
    "keyword": ((86, 156, 214), 74),
    "text": ((206, 145, 120), 173),
    "regex": ((209, 105, 105), 167),
    "comment": ((106, 153, 85), 65),
    "number": ((181, 206, 168), 151),
    "function": ((220, 220, 170), 187),
    "type": ((78, 201, 176), 79),
    "variable": ((156, 220, 254), 117),
    "high": ((241, 76, 76), 203),
    "medium": ((209, 134, 22), 172),
    "low": ((55, 148, 255), 69),
    "quiet": ((133, 133, 133), 102),
    "line": ((90, 90, 90), 240),
}
# Bold has the color the terminal gives its text, so it can be read on white as well.
BOLD = "1"
# The lines of the report, and what stands for them where these characters cannot be written.
DRAWN = {"part": "\u2501", "file": "\u2500", "code": "\u2502", "way": "\u2022", "here": "\u2190"}
PLAIN = {"part": "=", "file": "-", "code": "|", "way": "-", "here": "<-"}

# The words of each language, those that steer the program first.
CURLY_CONTROL = "if else for while do switch case default break continue return try catch finally throw"
SCRIPT = (
    f"{CURLY_CONTROL} yield await with as import export from",
    "function new null true false undefined const let var static extends class typeof instanceof this super in of void "
    "delete async get set debugger",
)
WORDS_OF = {
    "Python": (
        "if elif else for while break continue return try except finally raise yield await with as import from pass "
        "assert async match case",
        "def class lambda and or not is in None True False global nonlocal del self",
    ),
    "PHP": (
        f"{CURLY_CONTROL} elseif foreach goto yield match endif endforeach endfor endwhile endswitch include require "
        "include_once require_once from",
        "function fn new null true false const static public private protected final abstract readonly extends "
        "implements interface trait enum class namespace use echo print void int float bool string array mixed never "
        "self parent and or xor instanceof as global unset isset empty clone",
    ),
    "Java": (
        f"{CURLY_CONTROL} assert",
        "new null true false void int long short byte char double float boolean var static public private protected "
        "final abstract extends implements interface enum record class import package this super instanceof throws "
        "synchronized native transient volatile",
    ),
    "Kotlin": (
        "if else for while do when break continue return throw try catch finally",
        "null true false val var fun class object interface enum data sealed companion package import this super is as "
        "in out by constructor init get set private protected internal public open abstract final override lateinit "
        "const inline suspend operator infix vararg typealias annotation reified tailrec external expect actual where",
    ),
    "C#": (
        f"{CURLY_CONTROL} foreach goto yield await when",
        "new null true false void int uint long ulong short ushort byte sbyte char decimal double float bool string "
        "object dynamic var const static public private protected internal sealed abstract override virtual partial "
        "readonly required async interface enum record struct class namespace using this base is as in out ref "
        "params get set init value lock checked unchecked fixed unsafe delegate event operator implicit explicit "
        "typeof nameof default extern volatile global where",
    ),
    "C++": (
        f"{CURLY_CONTROL} goto co_await co_return co_yield",
        "new delete nullptr NULL true false void bool char char8_t char16_t char32_t wchar_t short int long float "
        "double signed unsigned size_t auto const constexpr consteval constinit static inline extern mutable volatile "
        "register thread_local explicit virtual override final public private protected friend class struct union enum "
        "namespace using typedef typename template concept requires operator this sizeof alignof alignas decltype "
        "noexcept static_cast dynamic_cast const_cast reinterpret_cast static_assert and or not",
    ),
    "C": (
        f"{CURLY_CONTROL} goto",
        "NULL true false void bool char short int long float double signed unsigned size_t const static inline extern "
        "volatile register restrict struct union enum typedef sizeof",
    ),
    "Objective-C": (
        f"{CURLY_CONTROL} goto in",
        "nil Nil NULL YES NO true false void bool BOOL char short int long float double signed unsigned id SEL IMP "
        "instancetype NSInteger NSUInteger const static inline extern volatile struct union enum typedef sizeof self "
        "super interface implementation protocol property synthesize dynamic selector end import autoreleasepool "
        "synchronized nonatomic atomic strong weak copy assign retain readonly readwrite nullable nonnull",
    ),
    "Go": (
        "if else for range switch case default break continue return goto fallthrough select defer go",
        "nil true false iota var const type struct interface func map chan package import error string bool byte rune "
        "any int int8 int16 int32 int64 uint uint8 uint16 uint32 uint64 uintptr float32 float64 complex64 complex128",
    ),
    "Ruby": (
        "if elsif else unless case when in then end for while until do break next redo return begin rescue ensure "
        "retry raise fail throw catch yield",
        "nil true false def class module self super and or not alias undef defined? include extend prepend private "
        "protected public attr_reader attr_writer attr_accessor lambda proc loop require require_relative",
    ),
    "Rust": (
        "if else match for while loop in break continue return yield await",
        "true false let mut ref const static fn async move unsafe extern pub crate self Self super mod use as where "
        "impl trait struct enum union type dyn box macro_rules bool char str i8 i16 i32 i64 i128 isize u8 u16 u32 u64 "
        "usize f32 f64",
    ),
    "JavaScript": SCRIPT,
    "TypeScript": (
        SCRIPT[0],
        f"{SCRIPT[1]} any unknown never number string boolean object symbol bigint type interface enum namespace "
        "declare readonly public private protected abstract implements keyof infer is satisfies",
    ),
    "Shell": ("if then elif else fi for while until do done case esac in select return break continue", ""),
    "YAML": ("", "true false null"),
}
WORDS = {
    name: dict.fromkeys(control.split(), "control") | dict.fromkeys(other.split(), "keyword")
    for name, (control, other) in WORDS_OF.items()
}

# The longest line of code that is shown. A longer one is cut and ends with three dots.
LONGEST = 160
WIDTH = 100
LEAST_WIDTH = 60
# A text whose other end is missing ends with the lines given, or with its own line when it cannot be longer.
TEXT = (
    r"""(?P<text>\"{3}.*?(?:\"{3}|\Z)|'{3}.*?(?:'{3}|\Z)"""
    r"""|"(?:[^"\\\n]|\\.)*+"?|'(?:[^'\\\n]|\\.)*+'?|`(?:[^`\\]|\\.)*+`?)"""
)
NUMBER = r"(?P<number>\b\d[\w.]*)"
NAME = r"(?P<name>\$?[^\W\d]\w*)(?P<call>(?=\s?\())?"
SLASHES = r"(?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z))"


def _tokens(*parts: str) -> re.Pattern[str]:
    return re.compile("|".join(parts), re.DOTALL)


CURLY = _tokens(
    SLASHES,
    # Between slashes, where a value can start. After a value the slash divides.
    r"(?P<regex>(?:(?<=[(=,:\[!&|?;{}])|(?<=[(=,:\[!&|?;{}]\s)|(?<=return\s))"
    r"/(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*+\])++/[a-z]*)",
    # The sign in `don't` starts no text.
    TEXT.replace("|'(?:", r"|(?<![A-Za-z])'(?:"), NUMBER, NAME,
)
CODE = {
    "Python": _tokens(r"(?P<comment>\#[^\n]*)", TEXT, NUMBER, NAME),
    "Ruby": _tokens(
        r"(?P<comment>(?:(?<=\s)|(?<![\s\S]))\#(?!\{)[^\n]*)", TEXT,
        r"(?P<variable>@{1,2}\w+|(?<!:):[^\W\d]\w*[?!]?)",
        NUMBER, r"(?P<name>\$?[^\W\d]\w*[?!]?(?!=))(?P<call>(?=\s?\())?", r"(?P<word>[^\W\d]\w*)",
    ),
    "PHP": _tokens(r"(?P<comment>//[^\n]*|/\*.*?(?:\*/|\Z)|\#(?!\[)[^\n]*)", TEXT, NUMBER, NAME),
    "Shell": _tokens(
        r"(?P<comment>(?:(?<=\s)|(?<![\s\S]))\#[^\n]*)", TEXT, r"(?P<variable>\$(?:\{[^}\n]*\}?|\w+|[?!@*\#$-]))",
        r"(?P<function>(?:(?<=[|&;(]\s)|(?<=\n)|(?<![\s\S]))[^\W\d][\w.-]*(?![\w.=-]))", r"(?P<word>[\w./-]+)",
    ),
    "YAML": _tokens(
        r"(?P<comment>(?:(?<=\s)|(?<![\s\S]))\#[^\n]*)", r"(?P<variable>(?:(?<=[\s{,])|(?<![\s\S]))[\w.-]+(?=:\s))",
        r"""(?P<text>"(?:[^"\\]|\\.)*+"?|'(?:[^']|'')*+'?)""", NUMBER, r"(?P<word>[^\s'\"#{},]+)",
    ),
    "Java": CURLY,
    "Kotlin": CURLY,
    "C#": CURLY,
    "C++": CURLY,
    "C": CURLY,
    "Objective-C": CURLY,
    "Go": CURLY,
    "Rust": _tokens(
        SLASHES,
        r"""(?P<text>\bb?r(?P<marks>\#{0,10})".*?(?:"(?P=marks)|\Z)|"(?:[^"\\]|\\.)*+"?"""
        r"""|'(?:[^'\\\n]|\\[^\n][^'\n]{0,10})')""",
        r"(?P<variable>'[a-z_]\w*)", NUMBER, r"(?P<name>[^\W\d]\w*)(?P<call>(?=!?\())?",
    ),
    "JavaScript": CURLY,
    "TypeScript": CURLY,
}
MARKUP = _tokens(
    r"(?P<comment><!--.*?(?:-->|\Z)|\{\#.*?(?:\#\}|\Z))", r"(?P<control>\{%-?\s*\w+|\{[\#:/@]\w+)",
    r"(?P<keyword></?[A-Za-z][\w:.-]*>?)", r"(?P<variable>(?<=\s)[\w:@.-]+(?==))",
    r"""(?P<text>(?<==)(?:"[^"]*"?|'[^']*'?))""",
)
# Their code is markup or a script.
PAGES = {"HTML", "Twig", "Svelte", "Vue"}


def _exact() -> bool:
    """Whether the terminal shows every color. Windows Terminal does and does not say so inside Linux."""
    return os.environ.get("COLORTERM") in ("truecolor", "24bit") or "WT_SESSION" in os.environ


def wanted(choice: str) -> bool:
    """Whether to color the report: always, never, or only where a person reads it in a terminal."""
    if choice != "auto":
        return choice == "always"
    # The log of a build is a file in the end, also when the build has a terminal.
    if os.environ.get("NO_COLOR") or os.environ.get("CI"):
        return False
    # An old console of Windows would show the codes themselves.
    able = "WT_SESSION" in os.environ if os.name == "nt" else os.environ.get("TERM", "dumb") != "dumb"
    if not able:
        return False
    return sys.stdout is not None and sys.stdout.isatty()


def width() -> int:
    """How wide the report is: as the terminal, and no wider than is easy to read."""
    if sys.stdout is None or not sys.stdout.isatty():
        return WIDTH
    return max(LEAST_WIDTH, min(WIDTH, shutil.get_terminal_size((WIDTH, 24)).columns))


def columns(text: str) -> int:
    """The place a text takes in a terminal, where a Chinese character takes two columns and an accent none."""
    wide = sum(unicodedata.east_asian_width(c) in "WF" for c in text)
    return len(text) + wide - sum(unicodedata.combining(c) > 0 for c in text)


def drawn() -> dict[str, str]:
    """The lines that the output can take. Some encodings, such as that of a file on Windows, have only simple ones."""
    try:
        "".join(DRAWN.values()).encode(getattr(sys.stdout, "encoding", None) or "ascii")
    except (UnicodeEncodeError, LookupError):  # error-scan: ok the simple lines are for this
        return PLAIN
    return DRAWN


class Paint:
    """Puts a color around a text, or leaves the text alone when there are to be no colors."""

    def __init__(self, on: bool, signs: dict[str, str] = DRAWN, wide: int = WIDTH) -> None:
        self.on = on
        self.signs = signs
        self.width = wide
        exact = on and _exact()
        self.codes = {
            name: "38;2;{};{};{}".format(*color) if exact else f"38;5;{near}" for name, (color, near) in STYLES.items()
        }
        self.codes["bold"] = BOLD
        self.codes |= {f"bold {severity}": f"{BOLD};{self.codes[severity]}" for severity in SEVERITIES}

    def __call__(self, style: str, text: str) -> str:
        return f"\x1b[{self.codes[style]}m{text}\x1b[0m" if self.on and text else text

    def part(self, style: str, line: str, part: str) -> str:
        """The line with a color around the first place where the part stands."""
        before, found, after = line.partition(part) if part else (line, "", "")
        return before + self(style, found) + after

    def code(self, language: str, lines: list[str]) -> list[str]:
        """Lines of code that belong together, as a text can go on over several of them."""
        if language in PAGES:
            markup = "\n".join(lines).lstrip().startswith(("<", "{"))
            tokens, language = (MARKUP, language) if markup else (CURLY, "JavaScript")
        else:
            tokens = CODE.get(language)
        if not self.on or tokens is None:
            return lines
        shown, together = [], []
        for number, line in enumerate(lines, 1):
            together.append(line)
            # The end of a text can be in the part that was cut off, so the next line starts afresh.
            if number == len(lines) or (line.endswith("...") and len(line.lstrip()) >= LONGEST):
                shown += tokens.sub(lambda found: self._token(language, found), "\n".join(together)).split("\n")
                together = []
        return shown

    def _token(self, language: str, found: re.Match[str]) -> str:
        kind, text = found.lastgroup, found.group()
        words = WORDS.get(language, {})
        # PHP reads NULL and null as the same word.
        word = words.get(text.lower() if language == "PHP" else text)
        before = found.string[max(0, found.start() - 3) : found.start()]
        if before.endswith((".", "->", "::")) and before != "...":
            word = None
        if kind in ("name", "call", "word", "function"):
            if kind in ("word", "function"):
                # A shell calls nearly everything a command.
                kind = word or kind.replace("word", "")
            elif word:
                kind = word
            elif text[0].isupper() and not text.isupper():
                kind = "type"
            else:
                kind = "function" if kind == "call" else "variable"
        # Every line has a color of its own, so that none runs on into the rest of the report.
        return "\n".join(self(kind, line) for line in text.split("\n")) if kind else text
