"""Reads the schema of Drupal's settings, where a check of a value can have an error text of its own.

    constraints:
      Regex:
        pattern: '/^[a-z]+$/'
        message: 'The %value machine name is not valid.'

It needs no parser package: only names, how far they stand to the right, and texts matter here.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..model import SCREEN, FileFacts, Message, Report
from ..rules import Rules
from .base import ACCEPT, PLACEHOLDER, LanguagePack

ENDING = ".schema.yml"
# `message:`, also after the dash of a list. A name can have marks around it.
NAME = re.compile(
    r"(?P<before>[ ]*+(?:-[ ]++)*+)(?P<name>'[^'\n]*+'|\"[^\"\n]*+\"|[^\s'\"#&*!|>%@`{}\[\],-][^\s:#]*+)"
    r"[ ]*+:(?=\s|$)[ ]*+"
)
TEXT = re.compile(r"'(?:[^']|'')*+'|\"(?:[^\"\\]|\\.)*+\"", re.DOTALL)
# A text on the lines below, `>` with its lines joined and `|` as it stands.
BELOW = re.compile(r"[|>][-+\d]{0,2}[ ]*+(?:#.*+)?")
REMARK = re.compile(r"(?:(?<=\s)|^)#.*")
IS_MESSAGE = re.compile(r"(?:\w*M|m)essage")
CHECKS = "constraints"
# `{ pattern: '/a/', message: 'It is not valid.' }` on one line: each name with its text, or with what it holds, and
# what else a name could seem to stand in. A text that goes on below is not read.
IN_BRACES = re.compile(
    rf"(?<![\w'\"-])(?P<name>\w++|{TEXT.pattern})\s*+:\s*+(?:(?P<text>{TEXT.pattern}|[^\s'\"{{}}\[\],][^{{}}\[\],\n]*+)"
    rf"|(?P<holds>[{{\[]))|(?<!\w)(?:{TEXT.pattern})|(?P<remark>(?<=\s)#[^\n]*+)|(?P<open>(?<!\w)['\"])", re.DOTALL,
)
ESCAPED = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U(00(?:0[0-9a-fA-F]|10)[0-9a-fA-F]{4})|(.))", re.DOTALL)


def is_schema(file: Path) -> bool:
    """True for `config/schema/shop.schema.yml`, the one place where Drupal looks for these."""
    return file.name.lower().endswith(ENDING) and file.absolute().parts[-3:-1] == ("config", "schema")


def _unescaped(found: re.Match) -> str:
    code = found[1] or found[2] or found[3]
    if code:
        # Half of a character is none.
        return "?" if 0xD800 <= int(code, 16) < 0xE000 else chr(int(code, 16))
    return " " if found[4] in "nrt\n" else found[4]


def _plain(text: str) -> str:
    """A text without the marks around it, as somebody gets to see it."""
    if text[:1] == "'":
        return text[1:-1].replace("''", "'")
    if text[:1] == '"':
        return ESCAPED.sub(_unescaped, text[1:-1])
    return text


class YamlPack(LanguagePack):
    name = "YAML"
    # Found by the whole name, as most files that end in `.yml` hold no messages.
    extensions = ()
    rule_pack = "yaml"

    def read(self, source: bytes, rules: Rules, extension: str = "") -> FileFacts:
        return _Schema(source.decode("utf-8-sig", "replace").replace("\r\n", "\n")).read(rules)


class _Schema:
    def __init__(self, source: str) -> None:
        self.source = source
        self.facts = FileFacts()
        # The names around this line: how far each stands to the right, and whether it is a check or in one.
        self.around: list[tuple[int, bool]] = []
        self.line = 1

    def read(self, rules: Rules) -> FileFacts:
        place = 0
        while place < len(self.source):
            end = self._end(place)
            after = self._read_line(place, end)
            self.line += self.source.count("\n", place, after)
            place = after
        if rules.search is not None and (rules.search.texts or rules.search.everything):
            self.facts.note_page(rules.search, "\n".join(REMARK.sub("", one) for one in self.source.split("\n")))
        return self.facts

    def _end(self, place: int) -> int:
        """Where the next line begins."""
        found = self.source.find("\n", place)
        return found + 1 if found >= 0 else len(self.source)

    def _read_line(self, place: int, end: int) -> int:
        """Reads the line from `place` to `end`. Gives back where to go on, which is later after a long text."""
        found = NAME.match(self.source, place, end)
        if found is None:
            line = self.source[place:end]
            begin = len(line) - len(line.lstrip(" "))
            if line[begin : begin + 1] in "-{[" and line.strip():
                # `- { message: 'It is not valid.' }`
                inside = next((checks for at, checks in reversed(self.around) if at <= begin), False)
                self._read_braces(place, end, inside)
            else:
                self._note_reason(line, alone=line.lstrip()[:1] == "#")
            return end
        at = len(found["before"])
        while self.around and self.around[-1][0] >= at:
            self.around.pop()
        inside = bool(self.around) and self.around[-1][1]
        name = _plain(found["name"])
        value = found.end()
        self.around.append((at, inside or name == CHECKS))
        text = TEXT.match(self.source, value)
        if text is not None:
            said, after = _plain(text[0]), text.end()
            end = self._end(max(after - 1, value))
        elif self.source[value : value + 1] in ("'", '"'):
            # It is never closed, so what follows is not known.
            self.facts.partly_read = True
            return len(self.source)
        elif self.source[value : value + 1] in ("{", "["):
            self.around[-1] = at, self._read_braces(value, end, self.around[-1][1])
            return end
        else:
            said, after, end = self._read_plain(value, end, at)
        self._note_reason(self.source[after:end])
        if inside and IS_MESSAGE.fullmatch(name):
            self._add(name, said, self.source[place + at : after].rstrip())
        return end

    def _read_braces(self, place: int, end: int, inside: bool) -> bool:
        """Reads what stands between braces on one line. True when that is a check, for the lines that go on with it."""
        for one in IN_BRACES.finditer(self.source, place, end):
            name = _plain(one["name"] or "")
            if one["holds"]:
                inside = inside or name == CHECKS
            elif one["remark"]:
                self._note_reason(one["remark"])
            elif one["open"]:
                # It goes on below this line, so the rest of this one is not known.
                self.facts.partly_read |= inside or CHECKS in self.source[one.start() : end]
                break
            elif inside and IS_MESSAGE.fullmatch(name):
                self._add(name, _plain(one["text"].rstrip()), one[0].rstrip())
        return inside

    def _read_plain(self, value: int, end: int, at: int) -> tuple[str, int, int]:
        """A text without marks around it, where it ends, and where the line after it begins."""
        first = self.source[value:end].strip()
        below = BELOW.fullmatch(first) is not None
        if not (first and REMARK.sub("", first)):
            # What belongs to this name are names of their own.
            return "", value, end
        lines = [] if below else [REMARK.sub("", first).strip()]
        after = value + len(self.source[value:end].rstrip()) if below else value + len(lines[0])
        while end < len(self.source):
            until = self._end(end)
            line = self.source[end:until].rstrip()
            if line and len(line) - len(line.lstrip(" ")) <= at:
                break
            if line:
                lines.append(line.strip())
                after = end + len(line)
            end = until
        return " ".join(lines), after, end

    def _note_reason(self, rest: str, alone: bool = False) -> None:
        """A reason in a remark is for its own line, or for the line below when it stands alone."""
        remark = REMARK.search(rest)
        reason = ACCEPT.search(remark[0]) if remark is not None else None
        if reason is not None and reason[1].strip():
            self.facts.accepted.add(self.line + alone)

    def _add(self, name: str, said: str, source: str) -> None:
        message = Message()
        message.add_literal(" ".join(said.split()))
        message.values += PLACEHOLDER.findall(said)
        if said.strip() and self.facts.has_room(len(source) + len(said)):
            self.facts.reports.append(Report(self.line, source, name, SCREEN, message, False, None, None))
