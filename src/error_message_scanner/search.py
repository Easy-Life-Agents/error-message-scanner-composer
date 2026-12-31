"""Compares a message somebody has seen, in a log or on a screen, with the texts in the code."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import cache

# The names of values in a text: `%s`, `%-10s`, `%(name)s`, `@name`, `%name`, `:name`, `$name` and `${name}`.
FORMAT = r"[-+ #0,(]{0,5}(?:\d{1,4}\$)?[-+ #0,(]{0,5}\*?\d{0,4}(?:\.(?:\d{1,4}|\*))?(?:hh?|ll?|[zjt])?[a-zA-Z]\b"
NAMED = re.compile(rf"%\(\w+\){FORMAT}|%{FORMAT}|[@%:!$][A-Za-z_]\w*|\$\{{[^{{}}]*\}}")
VALUE = re.compile(r"\{[^{}]*\}")
WORD = re.compile(r"[^\W_]+")
# How the code writes a letter that it cannot or does not write as it is.
ESCAPE = re.compile(r"\\(?:u\{([0-9a-fA-F]{1,6})\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|([abefnrtv0]))")
QUOTED = re.compile(r'"([^"\n]*)"|\'([^\'\n]*)\'|`([^`\n]*)`')
TAG = re.compile(r"<[^<>\n]*>")
# How much of a text has to be its own words before finding them says anything.
LEAST_LETTERS = 8
LEAST_WORDS = 2
# The same for a text that is no error message.
LEAST_WORDS_PLAIN = 3
# A part of the text that somebody looks for. One letter is in every text.
LEAST_PART = 4
# A text can end with a value and be cut off there, so this many words may be left over.
WORDS_LEFT = 3
# Fixed parts of one text that are compared.
MOST_PARTS = 40
# What is compared of a text in the code.
MOST = 2000
# The longest text that can be looked for.
MOST_WANTED = 20_000


@dataclass(frozen=True)
class Hit:
    """How well a text fits. `looked_for` is the place in the list of what was looked for."""

    looked_for: int
    match: str
    # The number of letters that are the same.
    score: int


EXACT, PART, PLACE = "exact", "part", "place"


def plain(text: str) -> str:
    """The words of a text alone. Capitals, quotes and line ends can differ between the code and what somebody saw."""
    return " ".join(WORD.findall(text.casefold()))


def _letter(found: re.Match[str]) -> str:
    number = found[1] or found[2] or found[3]
    return " " if number is None or int(number, 16) > 0x10FFFF else chr(int(number, 16))


def _without_values(text: str) -> str:
    """The text with a line break, which is nowhere else in it then, in place of each value in braces."""
    parts, depth = [], 0
    for letter in text:
        if letter == "{":
            depth += 1
            if depth == 1:
                parts.append("\n")
        elif letter == "}" and depth:
            depth -= 1
        elif not depth:
            parts.append(" " if letter == "\n" else letter)
    # A brace that is never closed is a part of the text.
    return "".join(parts) if not depth else VALUE.sub("\n", text.replace("\n", " "))


def pieces(text: str) -> list[str]:
    """The fixed parts of a text, between its values."""
    fixed = (plain(part) for part in NAMED.sub("\n", _without_values(text)).split("\n"))
    return [part for part in fixed if part][:MOST_PARTS]


@cache
def _vocabulary(text: str) -> frozenset[str]:
    return frozenset(WORD.findall(text))


@dataclass(frozen=True)
class Search:
    """What to look for in one folder: texts, and lines of a file by its path as the report shows it."""

    texts: tuple[str, ...] = ()
    # The place in the list of what is looked for, the file and the line.
    places: tuple[tuple[int, str, int], ...] = ()
    # Those of the paths that are really in this folder, so that no other file is meant.
    real: frozenset[str] = frozenset()
    # True to note every text, so that what is found can be kept for another search.
    everything: bool = False

    def settled(self, paths: Iterable[str]) -> Search:
        """The same with the files that are really there in place of the paths given.

        A path in a log is often that of another computer, so the files that
        end the same count as well.
        """
        paths = list(paths) if self.places else []
        return replace(self, places=tuple(
            (place, path, line) for place, given, line in self.places
            for path in ([given] if given in self.real else same_file(given, paths))
        ))

    def lines(self, path: str) -> dict[int, list[int]]:
        """The lines looked for in a file, each with its places in the list."""
        lines: dict[int, list[int]] = {}
        for place, file, line in self.places:
            if file == path:
                lines.setdefault(line, []).append(place)
        return lines

    def hits(self, text: str, least_words: int = LEAST_WORDS) -> list[Hit]:
        text = ESCAPE.sub(_letter, text[:MOST])
        whole = plain(text)
        if not whole:
            return []
        words = frozenset(whole.split())
        parts: list[str] | None = None
        found = []
        for place, wanted in enumerate(_all_plain(self.texts)):
            if wanted not in whole:
                # Only then are the parts between the values needed, once for all that is looked for.
                if _vocabulary(wanted).isdisjoint(words):
                    continue
                parts = pieces(text) if parts is None else parts
            fits = _compare(wanted, whole, parts or [], least_words)
            if fits is not None:
                found.append(Hit(place, *fits))
        return found


@cache
def _all_plain(texts: tuple[str, ...]) -> list[str]:
    return [plain(text) for text in texts]


def _compare(wanted: str, whole: str, parts: list[str], least_words: int) -> tuple[str, int] | None:
    """How well a text of the code fits the one somebody has seen.

    `whole` is the words of the text in the code, and `parts` those between its
    values.
    """
    if not wanted:
        return None
    if whole == wanted:
        return EXACT, len(whole)
    if wanted in whole:
        return (PART, len(wanted)) if len(wanted) >= LEAST_PART else None
    best = 0
    for first, part in enumerate(parts):
        # What was given can begin in the middle of the text, in a part of it or in a value.
        at = _find(part, wanted, 0)
        whole_part = at >= 0 and (not first or wanted.count(" ", 0, at) <= WORDS_LEFT)
        same = part if whole_part else _shared(part, wanted)
        if not same:
            continue
        place = (at if whole_part else 0) + len(same)
        letters, words, missing = len(same), same.count(" ") + 1, False
        for other in parts[first + 1 :]:
            at = _find(other, wanted, place)
            if at < 0:
                # It can also end in the middle of one.
                same = _shared(wanted[place:].lstrip(), other)
                place = len(wanted) if same else place
                letters, words, missing = letters + len(same), words + (same.count(" ") + 1 if same else 0), True
                break
            place = at + len(other)
            letters, words = letters + len(other), words + other.count(" ") + 1
        if letters < LEAST_LETTERS or words < least_words:
            continue
        left = len(wanted[place:].split())
        if (missing or not whole_part) and left > WORDS_LEFT:
            continue
        # A few words at one end say little when most of what was given is not in the text.
        if (first or not whole_part) and letters * 2 < len(wanted):
            continue
        best = max(best, letters)
    return (PART, best) if best else None


def _find(part: str, text: str, start: int) -> int:
    """Where whole words stand in a text, or -1."""
    at = text.find(part, start)
    while at >= 0:
        end = at + len(part)
        if (not at or text[at - 1] == " ") and (end == len(text) or text[end] == " "):
            return at
        at = text.find(part, at + 1)
    return -1


def _shared(ends: str, begins: str) -> str:
    """The most words that one text ends with and the other begins with."""
    # It cannot be longer than the other text, and trying each word of a long line would take too long.
    cut = len(ends) - len(begins)
    if cut > 0:
        at = ends.find(" ", cut - 1)
        ends = ends[at + 1 :] if at >= 0 else ""
    words = ends.split(" ")
    first = begins.split(" ", 1)[0]
    for place, word in enumerate(words):
        if word == first:
            same = " ".join(words[place:])
            if _find(same, begins[: len(same) + 1], 0) == 0:
                return same
    return ""


def same_file(given: str, paths: list[str]) -> list[str]:
    """The paths that a path from somewhere else can mean: those with the most names at the end in common.

    A name alone says too little, unless it is all there is on one of the two sides.
    """
    if given in paths:
        return [given]
    names = [name for name in given.replace("\\", "/").split("/") if name not in ("", ".")]
    best, found = 0, []
    for path in paths:
        mine = path.split("/")
        same = 0
        while same < min(len(mine), len(names)) and mine[-1 - same] == names[-1 - same]:
            same += 1
        if not same or (same == 1 and len(mine) > 1 and len(names) > 1):
            continue
        if same > best:
            best, found = same, []
        if same == best:
            found.append(path)
    return found


def texts_on_line(line: str) -> list[str]:
    """What a line of a page or a script says: between its tags, and in quotes."""
    found = [part.strip() for part in TAG.split(line)]
    if len(found) > 1:
        # The whole of it, where a tag or a value inside it stands for anything.
        found.append(TAG.sub("{}", line).strip())
    found += [next(filter(None, one), "").strip() for one in QUOTED.findall(line)]
    return list(dict.fromkeys(html.unescape(part) for part in found if part))
