"""Reads Svelte components: the scripts, the code in the markup, and the text a person is shown."""

from __future__ import annotations

import re
from bisect import bisect_left

from ..model import FileFacts, Handler
from ..rules import Rules
from .base import ACCEPT
from .javascript import JavaScriptPack
from .twig import MARK, MAX_BROKEN, STRING, TAG, Gathered, Piece, Template, TwigPack, _unquote
from .typescript import TypeScriptPack

BEGINS = re.compile(r"<!--|<(?=(script|style)\b)|\{", re.IGNORECASE)
TYPED = re.compile(r"""\blang\s*=\s*["']?(ts|typescript)\b""", re.IGNORECASE)
# What decides where an expression ends. A slash after one of these signs begins a pattern.
IN_CODE = re.compile(
    rf"{STRING}|//[^\n]*|/\*.*?\*/|(?:(?<=[(,=:\[!&|?{{;>])|(?<=return))\s*/(?![*/])(?:[^/\\\n\[]|\\.|\[(?:[^\]\\\n]|\\.){{0,80}}+\]){{1,200}}+/|/\*|[`{{}}'\"]",
    re.DOTALL,
)
TAG_WORD = re.compile(r"\s*[#:@](else\s+if\b|\w+)")
CLOSING = re.compile(r"/[a-z]+\s*+\}")
IN_TEXT = re.compile(r"\\.|`|\$\{", re.DOTALL)
HAS_FUNCTION = re.compile(r"=>|\bfunction\b")
# `$t('...')`, `$_('...')` and `$i18n.t('...')`.
TRANSLATES = re.compile(rf"(?<![\w$])(?:\$?\w+\.)?\$?(?:t|_)\(\s*+({STRING})(?:\s*+\))?", re.DOTALL)
OPENS = {"if": "if", "each": "for", "await": "if", "key": "if"}
CLOSES = {"if": "endif", "each": "endfor", "await": "endif", "key": "endif"}
# What stands between the word and the end of a tag that may hold a function: `{#each list as item}`.
AS_ITEM = re.compile(r"(.*)\sas\s", re.DOTALL)
THEN = re.compile(r"\s(?:then|catch)\b")
SHORT_CATCH = re.compile(r"\{#await\b.*\scatch\b\s*+([\w$]*+)\s*+\}", re.DOTALL)
CATCHES = re.compile(r"catch\b\s*([\w$]*)")
NOTHING = re.compile(r"(?:\s|<!--.{0,2000}?-->)*+", re.DOTALL)


class SveltePack(TwigPack):
    name = "Svelte"
    extensions = (".svelte",)

    def __init__(self) -> None:
        super().__init__()
        self._typed = TypeScriptPack()

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        component = Component(source.decode("utf-8", "replace").replace(MARK, " "))
        return component.read(self._typed if component.typed else self._scripts, rules)


class Component(Template):
    def __init__(self, source: str) -> None:
        self.typed = False
        # Code in the markup, such as `on:click={() => save()}`.
        self.functions: list[tuple[int, int]] = []
        # The caught error's name for each `{:catch error}` being read.
        self.caught: Handler | None = None
        super().__init__(source)

    def _take_apart(self) -> str:
        source, text, length, place, broken = self.source, [], 0, 0, 0
        look = 0
        while broken < MAX_BROKEN and (begins := BEGINS.search(source, look)):
            if begins.group() == "<!--":
                end = source.find("-->", begins.end())
                look = end + 3 if end >= 0 else len(source)
                continue
            if begins.group() == "<":
                after = self._pass_over(begins)
                broken += after is None
                look = after or begins.end()
                continue
            end = _expression_end(source, begins.end())
            if end is None:
                self.facts.partly_read = True
                broken += 1
                look = begins.end()
                continue
            text.append(source[place : begins.start()])
            length += begins.start() - place
            self.pieces.append(self._piece(begins.start(), end, length))
            text.append(MARK)
            length += 1
            place = look = end
        self.facts.partly_read |= broken >= MAX_BROKEN
        text.append(source[place:])
        return "".join(text)

    def _pass_over(self, begins: re.Match) -> int | None:
        """The end of a script or a style, whose braces are its own. None when its tag never ends."""
        tag = TAG.match(self.source, begins.start())
        if tag is None:
            return None
        name = begins.group(1).lower()
        self.typed = self.typed or (name == "script" and TYPED.search(tag.group(3)) is not None)
        closing = re.compile(rf"</{name}", re.IGNORECASE).search(self.source, tag.end())
        return closing.start() if closing else len(self.source)

    def _note_function(self, start: int, end: int) -> None:
        """Keeps the code of a tag such as `{#if list.some((a) => a.b)}` to be read as script."""
        word = TAG_WORD.match(self.source, start + 1, end - 1)
        place = word.end() if word else start + 1
        until = end - 1
        if word and word.group(1) == "each" and (inside := AS_ITEM.match(self.source, place, until)):
            until = inside.end(1)
        elif word and word.group(1) == "await":
            # The first `then` or `catch` that no bracket follows, as a function may hold one too.
            after = max(place, *(self.source.rfind(bracket, place, until) + 1 for bracket in "()"))
            if inside := THEN.search(self.source, after, until):
                until = inside.start()
        if HAS_FUNCTION.search(self.source, place, until):
            self.functions.append((place, until))

    def _piece(self, start: int, end: int, at: int) -> Piece:
        body = self.source[start + 1 : end - 1].strip()
        self._note_function(start, end)
        kind = "{{"
        if body[:1] in ("#", ":", "/"):
            word, _, rest = body[1:].partition(" ")
            if body[0] == "#":
                word = OPENS.get(word, word)
            elif body[0] == "/":
                word, rest = CLOSES.get(word, word), ""
            elif word == "else" and rest.startswith("if"):
                word = "elseif"
            elif word in ("then", "catch"):
                word, rest = "elseif", f"{word} {rest}"
            kind, body = "{%", f"{word} {rest}".strip()
        elif body.startswith("@"):
            word, _, rest = body[1:].partition(" ")
            kind, body = ("{{", rest.strip()) if word == "html" else ("{#", "")
        elif HAS_FUNCTION.search(body):
            kind, body = "{#", ""
        return Piece(kind, body, start, end, at)

    def _read_piece(self, piece: Piece) -> None:
        word = piece.word()
        if self.caught is not None and self.box is not None and not self.box.tag:
            if word == "endif" and not self.box.branches:
                self._finish_catch(piece)
                return
        elif self.box is None and word == "if" and (
            caught := SHORT_CATCH.fullmatch(self.source, piece.start, piece.end)
        ):
            self._open_catch(piece, caught.group(1))
            return
        elif self.box is None and word == "elseif":
            caught = CATCHES.match(piece.body.partition(" ")[2])
            if caught is not None:
                self._open_catch(piece, caught.group(1))
                return
        super()._read_piece(piece)

    def _open_catch(self, piece: Piece, name: str) -> None:
        inside = NOTHING.match(self.source, piece.end).end()
        empty = self.source.startswith("{/await", inside)
        self.caught = Handler(
            self.line(piece.start), self.source[piece.start : inside if empty else piece.end], None, True, empty,
            technical=True, error_names={name} if name else set(), uses_error=not empty,
        )
        reason = ACCEPT.search(self.source[piece.end : inside].replace("-->", " ")) if empty else None
        self.caught.accepted = reason is not None and bool(reason.group(1).strip())
        self.facts.handlers.append(self.caught)
        if empty:
            self.caught = None
            return
        self.box = Gathered(piece.start)
        facts = self.facts
        self.before_box = (
            piece.at + 1, bisect_left(self.marks, piece.at) + 1, len(facts.reports), len(facts.suppressions),
            len(self.scripts),
        )

    def _finish_catch(self, piece: Piece) -> None:
        box, caught, self.box, self.caught = self.box, self.caught, None, None
        names = caught.error_names
        uses = any(
            re.search(rf"(?<![\w$.]){re.escape(name)}(?![\w$])", value)
            for name in names for value in box.message.values
        )
        box.whole = box.whole or uses
        before = len(self.facts.reports)
        self._finish(box, piece.start, "{:catch}")
        for report in self.facts.reports[before:]:
            report.handler, report.has_cause = caught, uses
            caught.reports.append(report)

    def _note_ignored(self, piece: Piece) -> None:
        """`ignore missing` is Twig's."""

    def _read_translated(self, piece: Piece) -> None:
        if piece.kind == "{#":
            return
        for call in TRANSLATES.finditer(self.source, piece.start, piece.end):
            found = Gathered(call.start())
            found.message.add_literal(_unquote(call.group(1)))
            self._finish(found, call.end(), "t", only_errors=True)

    def _add_expression(self, body: str, gathered: Gathered) -> None:
        text = TRANSLATES.match(body)
        super()._add_expression(text.group(1) if text is not None else body, gathered)

    def _as_statement(self, start: int, end: int) -> tuple[int, int, str, str]:
        """How an expression is written as a statement. `{...rest}` is one that only a call can hold."""
        spread = self.source[start:end].lstrip().startswith("...")
        return start, end, "f(" if spread else "(", ");"

    def _code(self, start: int, end: int) -> str:
        """The code of a script or a function as its language has it."""
        return self.source[start:end]

    def _read_scripts(self, pack: JavaScriptPack, rules: Rules) -> None:
        """Reads the scripts and the functions in the markup in one go, each on its own lines."""
        code, line = [], 1
        scripts = [(self.original(start), self.original(end), "", ";") for start, end in self.scripts]
        for start, end, before, after in sorted(scripts + [self._as_statement(*place) for place in self.functions]):
            part = "\n" * (self.line(start) - line) + before + self._code(start, end) + after
            code.append(part)
            line += part.count("\n")
        if code:
            self._take_script(pack.read("".join(code).encode("utf-8", "replace"), rules))


def _expression_end(source: str, place: int) -> int | None:
    """Where the `}` of an expression ends, past the braces, strings and comments inside it."""
    if closing := CLOSING.match(source, place):
        return closing.end()
    inside = ["{"]
    while found := (IN_CODE if inside[-1] == "{" else IN_TEXT).search(source, place):
        place, sign = found.end(), found.group()
        if sign in ("'", '"', "/*"):
            # A string or a comment that never ends.
            return None
        if sign in ("{", "${"):
            inside.append("{")
        elif sign == "`" and inside[-1] == "{":
            inside.append("`")
        elif sign in ("}", "`"):
            inside.pop()
            if not inside:
                return place
    return None
