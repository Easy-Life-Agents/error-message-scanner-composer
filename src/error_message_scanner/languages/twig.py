"""Reads Twig templates. A template catches no errors, so this looks for the error text a person is shown.

It needs no parser package: Twig's own marks are few, and the HTML around them
only has to be followed far enough to find the boxes that hold an error.
JavaScript in a `<script>` is read by the JavaScript pack.
"""

from __future__ import annotations

import hashlib
import html
import re
from bisect import bisect_right
from dataclasses import dataclass, field

from ..model import SCREEN, FileFacts, Function, Handler, Message, Report, Suppression
from ..rules import Rules
from ..search import Search
from ..words import MISSING_TEMPLATE
from .base import ACCEPT, PLACEHOLDER, LanguagePack
from .javascript import JavaScriptPack

STRING = r"'[^'\\]*+(?:\\.[^'\\]*+)*+'|\"[^\"\\]*+(?:\\.[^\"\\]*+)*+\""
STRINGS = re.compile(STRING, re.DOTALL)
OPENING = re.compile(r"\{[{%#]")
ENDINGS = {
    "{{": re.compile(rf"(?:[^'\"}}]|{STRING}|\}}(?!\}}))*+\}}\}}", re.DOTALL),
    "{%": re.compile(rf"(?:[^'\"%]|{STRING}|%(?!\}}))*+%\}}", re.DOTALL),
    "{#": re.compile(r"(?:[^#]|#(?!\}))*+#\}"),
}
VERBATIM_END = re.compile(r"\{%[-~]?\s*end(?:verbatim|raw)\s*[-~]?%\}")
# Stands for one piece of Twig while the HTML around it is read.
MARK = "\ue000"
TAG = re.compile(r"<(/?)([A-Za-z][\w:-]*+)((?:\"[^\"]*+\"|'[^']*+'|[^'\">])*+)>")
ATTRIBUTE = re.compile(
    r"""(?<![\w:-])(class|role|type)\s*+=\s*+(?:"([^"]*+)"|'([^']*+)'|([^\s"'>]++))""", re.IGNORECASE
)
COMMENT_END = "-->"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
SCRIPT_TYPES = {"", "module", "text/javascript", "application/javascript", "text/ecmascript"}
# Classes of a box that holds an error. One such as `form-item--error` marks a whole field, with its label.
ERROR_CLASS = re.compile(
    r"error|errors|(?:[\w-]*[-_])?error[-_](?:message|messages|text|msg)|(?:alert|message|messages|notice|callout)"
    r"[-_]+(?:error|danger)|invalid-feedback",
    re.IGNORECASE,
)
TRANSLATED = re.compile(r"\s*\|\s*(?:t|trans)\b")
FILTERS = re.compile(r"\s*(?:\|\s*\w+\s*(?:\([^()]*+\)\s*)?)*+")
# Text that says something failed. "This cannot be undone" is a warning and not an error.
SAYS_ERROR = re.compile(
    r"\b(failed|could not|couldn['’]t|unable to|went wrong|(is|was|are) (invalid|not valid|not found|denied)|"
    r"(access|permission) denied|(page|file|item|content) not found|errors? (occurred|has|have|was|were))\b|"
    r"^\W*(cannot|can['’]t)\b(?! be undone)|"
    r"^\W*(oops|invalid( \w+)?|(unknown|unexpected|general) (error|failure))\W*$|^\W*error\s*:",
    re.IGNORECASE,
)
# Longer text is a page of prose, such as a help topic, that may speak of errors.
MAX_SAID = 300
# Bootstrap gives `role="alert"` to boxes of every kind.
OTHER_KIND = re.compile(
    r"(?:alert|messages?|notice|callout|toast|text|bg)[-_]+(?:success|info|status|primary|secondary|light|dark|warning)",
    re.IGNORECASE,
)
# One word in a box, such as the `*` or the name of a field, says nothing went wrong.
ONE_WORD = re.compile(r"\W*\w*\W*")
BAD_WORD = re.compile(r"fail|err|invalid|wrong|denied|missing|unavailable|oops|required|forbidden", re.IGNORECASE)
# The name of a text kept elsewhere, such as `errors.failed`.
TEXT_KEY = re.compile(r"[\w-]+(?:[.:][\w-]+)+")
MAX_EXPRESSION = 2000
MAX_NAME = 100
# Opening marks and tags that never end, after which the rest is taken as text.
MAX_BROKEN = 20
# Boxes that never end, each of which means reading what follows again.
MAX_NEVER_ENDED = 5
# A variable with one of these names holds the message itself, written somewhere else.
HOLDS_MESSAGE = re.compile(
    r"(?:^|[._])(?:\w*(?:errors?|messages?|msg|exception)|text|description|content|body|children|reason|details?)"
    r"(?:\.\w+|\[[^\]]*\])?$",
    re.IGNORECASE,
)
# A reason given in an HTML comment.
HTML_REASON = re.compile(r"<!--\s*+(error-scan:\s*+ok\b[^\n]{0,500}?)-->", re.IGNORECASE)
REMARK = re.compile(r"<!--.*?(?:-->|\Z)|\{#(?:(?!\{#).)*?#\}", re.DOTALL)
# Twig that writes code of its own into a script. It is kept there as a comment.
WRITES_CODE = {"include", "block", "embed"}
BRANCHES = {"if", "for"}
OTHER_BRANCH = {"else", "elseif"}


class Stand:
    """The names that take the place of Twig in a script, and how to find them again.

    Each name holds a hash of the whole file. A name written in the file itself
    would else be filled in as well, which makes a small file huge.
    """

    def __init__(self, source: str) -> None:
        self.name = "twig" + hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()[:24]
        self.value = re.compile(rf"{self.name}\$(\d+)\$")
        self.code = re.compile(rf"/\*{self.name}\$(\d+)\$\*/")
        self.statement = re.compile(rf"[{{}};\n][^\S\n]*+(?:{self.name}\$\d+\$\s*+[;}}\n]|/\*{self.name}\$)")

    def plain(self, text: str) -> str:
        """The names without the hash, for a function's name and the like, which then stay the same."""
        return text.replace(self.name, "twig")


@dataclass
class Piece:
    """One `{{ }}`, `{% %}` or `{# #}`."""

    kind: str
    body: str
    start: int
    end: int
    # Where its mark stands in the text the HTML is read from.
    at: int = 0

    def word(self) -> str:
        """The name of a `{% %}`, such as `if`."""
        return self.body.split(None, 1)[0] if self.kind == "{%" and self.body else ""


@dataclass
class Gathered:
    """Text being put together for one message."""

    start: int
    tag: str = ""
    depth: int = 1
    message: Message = field(default_factory=Message)
    # False when a variable in it holds the message itself.
    whole: bool = True
    # The depth at the start of each `{% if %}` inside it: every branch starts from the same one.
    branches: list[int] = field(default_factory=list)
    # True in a branch that is shown instead of the one this was opened in.
    paused: bool = False
    # True when only its words can tell that it holds an error.
    doubtful: bool = False


class TwigPack(LanguagePack):
    name = "Twig"
    extensions = (".twig",)
    # For the scripts in a template.
    rule_pack = "javascript"

    def __init__(self) -> None:
        super().__init__()
        self._scripts = JavaScriptPack()

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        return Template(source.decode("utf-8", "replace").replace(MARK, " ")).read(self._scripts, rules)


class Template:
    """One file being read. HTML and Svelte files change the parts that differ."""

    # An opening mark with no end is a fault in a template. In a plain page it is only text.
    marks_must_end = True

    def __init__(self, source: str) -> None:
        self.source = source
        self.facts = FileFacts()
        self.pieces: list[Piece] = []
        self.breaks = [i for i, letter in enumerate(source) if letter == "\n"]
        self.flat = self._take_apart()
        self.marks = [piece.at for piece in self.pieces]
        self.box: Gathered | None = None
        self.translated: Gathered | None = None
        self.scripts: list[tuple[int, int]] = []
        # What was known just after the open box's tag, to go on from there if it never ends.
        self.before_box = (0, 0, 0, 0, 0)
        # Set when a script holds Twig.
        self.stand: Stand | None = None

    def line(self, position: int) -> int:
        return bisect_right(self.breaks, position - 1) + 1

    def _take_apart(self) -> str:
        """The template with one mark in place of each piece of Twig."""
        text, length, place, broken = [], 0, 0, 0

        def keep(part: str) -> None:
            nonlocal length
            text.append(part)
            length += len(part)

        while broken < MAX_BROKEN and (opening := OPENING.search(self.source, place)):
            kind = opening.group()
            ending = ENDINGS[kind].match(self.source, opening.end())
            if ending is None:
                self.facts.partly_read = self.marks_must_end
                broken += 1
                keep(self.source[place : opening.end()])
                place = opening.end()
                continue
            keep(self.source[place : opening.start()])
            body = self.source[opening.end() : ending.end() - 2].strip("-~ \t\r\n")
            self.pieces.append(Piece(kind, body, opening.start(), ending.end(), length))
            keep(MARK)
            place = ending.end()
            if kind == "{%" and body in ("verbatim", "raw"):
                closing = VERBATIM_END.search(self.source, place)
                until = closing.start() if closing else len(self.source)
                keep(self.source[place:until])
                place = until
        self.facts.partly_read |= broken >= MAX_BROKEN
        keep(self.source[place:])
        return "".join(text)

    def original(self, position: int) -> int:
        """Where a place in the marked text stands in the template."""
        index = bisect_right(self.marks, position - 1) - 1
        if index < 0:
            return position
        return self.pieces[index].end + position - self.marks[index] - 1

    def read(self, scripts: JavaScriptPack, rules: Rules) -> FileFacts:
        place, index, broken, never_ended = 0, 0, 0, 0
        while place < len(self.flat) or self.box is not None:
            if place >= len(self.flat):
                # The box may end in another template. What it holds is not known, and the rest is read without it.
                never_ended += 1
                if never_ended > MAX_NEVER_ENDED:
                    self.facts.partly_read = True
                    break
                place, index, reports, hidden, scripts_seen = self.before_box
                del self.facts.reports[reports:], self.facts.suppressions[hidden:], self.scripts[scripts_seen:]
                self.box = self.translated = None
                continue
            tag_at = self.flat.find("<", place)
            until = tag_at if tag_at >= 0 else len(self.flat)
            index = self._read_text(place, until, index)
            if tag_at < 0:
                place = until
                continue
            if self.flat.startswith("<!--", tag_at):
                end = self.flat.find(COMMENT_END, tag_at)
                place = end + len(COMMENT_END) if end >= 0 else len(self.flat)
                index = self._read_aside(tag_at, place, index)
                continue
            follows = self.flat[tag_at + 1 : tag_at + 2]
            may_be_tag = broken < MAX_BROKEN and (follows == "/" or follows.isalpha())
            tag = TAG.match(self.flat, tag_at) if may_be_tag else None
            if tag is None:
                # `</>` is one that browsers pass over.
                broken += may_be_tag and not self.flat.startswith("</>", tag_at)
                self.facts.partly_read |= broken >= MAX_BROKEN
                self._add_text("<")
                place = tag_at + 1
                continue
            place = tag.end()
            index = self._read_tag(tag, index)
            name = tag.group(2).lower()
            if name in ("script", "style") and not tag.group(1):
                closing = re.compile(rf"</{name}", re.IGNORECASE).search(self.flat, place)
                end = closing.start() if closing else len(self.flat)
                if name == "script" and self._attributes(tag).get("type", "").strip().lower() in SCRIPT_TYPES:
                    self.scripts.append((place, end))
                index = self._read_aside(place, end, index)
                place = end
        self._read_scripts(scripts, rules)
        self._read_comments()
        if rules.search is not None and (rules.search.texts or rules.search.everything):
            self._look_for(rules.search)
        self.facts.reports.sort(key=lambda report: report.line)
        return self.facts

    def _read_aside(self, place: int, until: int, index: int) -> int:
        """Reads the Twig in an attribute, a script or a comment, whose text is no part of an open box."""
        translated = None
        while index < len(self.pieces) and self.pieces[index].at < until:
            piece = self.pieces[index]
            self._note_ignored(piece)
            word = piece.word()
            if translated is not None:
                translated.message.add_literal(html.unescape(self.flat[place : piece.at]))
            if word == "trans":
                translated = Gathered(piece.start)
            elif word == "endtrans" and translated is not None:
                self._finish(translated, piece.end, "trans", only_errors=True)
                translated = None
            elif piece.kind == "{{" and translated is not None:
                self._add_expression(piece.body, translated)
            else:
                self._read_translated(piece)
            place = piece.at + 1
            index += 1
        return index

    def _read_text(self, place: int, until: int, index: int) -> int:
        while index < len(self.pieces) and self.pieces[index].at < until:
            piece = self.pieces[index]
            self._add_text(self.flat[place : piece.at])
            self._read_piece(piece)
            place = piece.at + 1
            index += 1
        self._add_text(self.flat[place:until])
        return index

    def _add_text(self, text: str) -> None:
        if text:
            for gathered in (self.box, self.translated):
                if gathered is not None and not gathered.paused:
                    gathered.message.add_literal(html.unescape(text))

    def _read_tag(self, tag: re.Match, index: int) -> int:
        closes, name = bool(tag.group(1)), tag.group(2).lower()
        self._add_text(" ")
        index = self._read_aside(tag.start(), tag.end(), index)
        if self.box is not None:
            if name == self.box.tag and not self.box.paused and not tag.group(3).endswith("/"):
                self.box.depth += -1 if closes else 1
                if self.box.depth == 0:
                    self._finish(self.box, self.original(tag.end()), "error box", only_errors=self.box.doubtful)
                    self.box = None
        elif not closes and name not in VOID and not tag.group(3).endswith("/") and self._is_error_box(tag):
            self.box = Gathered(self.original(tag.start()), name, doubtful=self._is_other_kind(tag))
            facts = self.facts
            self.before_box = (tag.end(), index, len(facts.reports), len(facts.suppressions), len(self.scripts))
        return index

    @staticmethod
    def _attributes(tag: re.Match) -> dict[str, str]:
        found = ATTRIBUTE.finditer(tag.group(3))
        return {a.group(1).lower(): a.group(2) or a.group(3) or a.group(4) or "" for a in found}

    def _is_error_box(self, tag: re.Match) -> bool:
        given = self._attributes(tag)
        return given.get("role", "").strip().lower() == "alert" or any(
            ERROR_CLASS.fullmatch(name) for name in given.get("class", "").split()
        )

    def _is_other_kind(self, tag: re.Match) -> bool:
        names = self._attributes(tag).get("class", "").split()
        return any(OTHER_KIND.fullmatch(n) for n in names) and not any(ERROR_CLASS.fullmatch(n) for n in names)

    def _read_piece(self, piece: Piece) -> None:
        self._note_ignored(piece)
        word = piece.word()
        if self.box is not None:
            self._follow_branch(self.box, word)
        if word == "trans":
            self.translated = Gathered(piece.start)
        elif word == "endtrans" and self.translated is not None:
            if self.box is None:
                self._finish(self.translated, piece.end, "trans", only_errors=True)
            self.translated = None
        elif piece.kind == "{{" and (self.box is not None or self.translated is not None):
            for gathered in (self.box, self.translated):
                if gathered is not None and not gathered.paused:
                    self._add_expression(piece.body, gathered)
        else:
            self._read_translated(piece)

    @staticmethod
    def _follow_branch(box: Gathered, word: str) -> None:
        """Counts a tag that is opened in both branches of an `{% if %}` once."""
        if word in BRANCHES:
            box.branches.append(box.depth)
        elif word in OTHER_BRANCH:
            if box.branches:
                box.depth = box.branches[-1]
            else:
                box.paused = True
        elif word in ("endif", "endfor"):
            if box.branches:
                box.branches.pop()
            else:
                box.paused = False

    def _add_expression(self, body: str, gathered: Gathered) -> None:
        for part in _joined(body):
            text = STRINGS.match(part)
            if text is not None and FILTERS.fullmatch(part, text.end()):
                literal = _unquote(text.group())
                if TEXT_KEY.fullmatch(literal):
                    gathered.message.add_value(part)
                    gathered.whole = False
                    continue
                gathered.message.add_literal(literal)
                gathered.message.values += PLACEHOLDER.findall(literal)
            else:
                gathered.message.add_value(part)
                if HOLDS_MESSAGE.search(part.split("|", 1)[0].strip()[-MAX_NAME:]):
                    gathered.whole = False

    def _read_translated(self, piece: Piece) -> None:
        """Each `'text'|t` in a piece of Twig that says something failed."""
        if piece.kind == "{#" or "|" not in piece.body:
            return
        begins = None
        for text in STRINGS.finditer(piece.body):
            if translated := TRANSLATED.match(piece.body, text.end()):
                if begins is None:
                    begins = self.source.index(piece.body, piece.start)
                found = Gathered(begins + text.start())
                literal = _unquote(text.group())
                if TEXT_KEY.fullmatch(literal):
                    continue
                found.message.add_literal(literal)
                found.message.values += PLACEHOLDER.findall(literal)
                self._finish(found, begins + translated.end(), "|t", only_errors=True)

    def _finish(self, found: Gathered, end: int, call: str, only_errors: bool = False) -> None:
        message = found.message
        message.text = " ".join(message.text.split())
        message.literal = " ".join(message.literal.split())
        if not (message.literal or message.values):
            return
        if only_errors and (len(message.literal) > MAX_SAID or not SAYS_ERROR.search(message.literal)):
            return
        if call == "error box" and not message.values and ONE_WORD.fullmatch(message.literal):
            if not BAD_WORD.search(message.literal):
                return
        if not self.facts.has_room(end - found.start):
            return
        self.facts.reports.append(
            Report(
                self.line(found.start), self.source[found.start : end], call, SCREEN, message, False, None, None,
                scored=found.whole,
            )
        )

    def _note_ignored(self, piece: Piece) -> None:
        if piece.kind == "{#" or "ignore" not in piece.body:
            return
        if re.search(r"\bignore(\s+missing\b|_missing\s*[=:]\s*true\b)", STRINGS.sub("''", piece.body)) and (
            self.facts.has_room(piece.end - piece.start)
        ):
            self.facts.suppressions.append(
                Suppression(
                    self.line(piece.start), self.source[piece.start : piece.end], None,
                    MISSING_TEMPLATE,
                )
            )

    def _look_for(self, search: Search) -> None:
        """Notes the lines that hold a text somebody looks for. A page has text without a mark around it."""
        shown = REMARK.sub(lambda remark: "\n" * remark.group().count("\n"), self.source)
        self.facts.note_page(search, shown)

    def _read_scripts(self, pack: JavaScriptPack, rules: Rules) -> None:
        """Reads every script in one go, each on its own lines."""
        if not self.scripts:
            return
        self.stand = Stand(self.source) if self.pieces else None
        code, line = [], 1
        for start, end in self.scripts:
            first = self.line(self.original(start))
            code.append("\n" * (first - line))
            line = first
            index, place = bisect_right(self.marks, start - 1), start
            while index < len(self.pieces) and self.pieces[index].at < end:
                piece = self.pieces[index]
                code.append(self.flat[place : piece.at])
                if piece.kind == "{{":
                    code.append(f"{self.stand.name}${index}$")
                elif piece.word() in WRITES_CODE:
                    code.append(f"/*{self.stand.name}${index}$*/")
                piece_lines = self.source.count("\n", piece.start, piece.end)
                code.append("\n" * piece_lines)
                line += self.flat.count("\n", place, piece.at) + piece_lines
                place = piece.at + 1
                index += 1
            code.append(self.flat[place:end] + ";")
            line += self.flat.count("\n", place, end)
        self._take_script(pack.read("".join(code).encode("utf-8", "replace"), rules))

    def _take_script(self, found: FileFacts) -> None:
        if self.stand is not None:
            found.reports = [report for report in found.reports if self._restore_report(report)]
            found.handlers = [handler for handler in found.handlers if self._restore_handler(handler)]
        self.facts.reports += found.reports
        self.facts.handlers += found.handlers
        self.facts.accepted |= found.accepted
        self.facts.calls += found.calls
        for told in found.told if self.stand is not None else ():
            told.name, told.text = self.stand.plain(told.name), self._restore(told.text)
        self.facts.told += found.told
        self.facts.around |= found.around
        self.facts.partly_read |= found.partly_read
        if self.stand is None:
            # A script with Twig in it has names that only this program made up.
            self.facts.links = found.links

    def _restore_report(self, report: Report) -> bool:
        """Puts the Twig back. False when there is no room left for it: one long piece can stand in many reports."""
        if self.facts.full:
            return False
        report.source, report.call = self._restore(report.source), self.stand.plain(report.call)
        self._restore_function(report.function)
        size = len(report.source)
        if report.message is not None:
            self._restore_message(report.message)
            size += len(report.message.text)
        return self.facts.has_room(size)

    def _restore_handler(self, handler: Handler) -> bool:
        if self.facts.full:
            return False
        if self.stand.statement.search(handler.source):
            # Twig writes a part of this catch, so what it does cannot be read here.
            handler.uses_error = True
        handler.source = self._restore(handler.source)
        handler.unchained = [(at, self._restore(text)) for at, text in handler.unchained]
        handler.error_names = {self.stand.plain(name) for name in handler.error_names}
        handler.caught = self.stand.plain(handler.caught)
        self._restore_function(handler.function)
        return self.facts.has_room(len(handler.source) + sum(len(text) for _, text in handler.unchained))

    def _restore_function(self, function: Function | None) -> None:
        if function is not None:
            function.name = self.stand.plain(function.name)
            function.parameters = [self.stand.plain(name) for name in function.parameters]

    def _body(self, found: re.Match) -> str:
        return self.pieces[int(found.group(1))].body

    def _restore(self, text: str) -> str:
        text = self.stand.code.sub(lambda found: "{% " + self._body(found) + " %}", text)
        return self.stand.value.sub(lambda found: "{{ " + self._body(found) + " }}", text)

    def _restore_message(self, message: Message) -> None:
        code, value = self.stand.code, self.stand.value
        message.text, message.literal = code.sub("", message.text), code.sub("", message.literal)
        inside = [self._body(found) for found in value.finditer(message.literal)]
        message.text = value.sub(lambda found: "{" + self._body(found) + "}", message.text)
        message.literal = value.sub(" ", message.literal)
        message.values = [value.sub(self._body, one) for one in message.values] + inside

    def _read_comments(self) -> None:
        """A comment giving a reason covers its own line, or the line below when it stands alone."""
        for piece in self.pieces:
            reason = ACCEPT.search(piece.body) if piece.kind == "{#" else None
            if reason is None or not reason.group(1).strip():
                continue
            line = self.line(piece.start)
            begins = self.breaks[line - 2] + 1 if line > 1 else 0
            beside = self.source[begins : piece.start].strip()
            self.facts.accepted.add(line if beside else self.line(piece.end - 1) + 1)
        for found in HTML_REASON.finditer(self.source):
            reason = ACCEPT.search(found.group(1))
            if reason is None or not reason.group(1).strip():
                continue
            line = self.line(found.start())
            begins = self.breaks[line - 2] + 1 if line > 1 else 0
            beside = self.source[begins : found.start()].strip()
            self.facts.accepted.add(line if beside else line + 1)


def _unquote(text: str) -> str:
    return re.sub(r"\\(.)", r"\1", text[1:-1], flags=re.DOTALL)


def _joined(body: str) -> list[str]:
    """The parts of `'Could not save ' ~ title`."""
    if len(body) > MAX_EXPRESSION:
        return [body]
    parts, place = [], 0
    for found in re.finditer(rf"{STRING}|~", body, re.DOTALL):
        if found.group() == "~":
            parts.append(body[place : found.start()].strip())
            place = found.end()
    return [part for part in (*parts, body[place:].strip()) if part]
