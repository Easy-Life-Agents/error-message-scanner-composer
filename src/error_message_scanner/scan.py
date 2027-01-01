"""Finds the files, picks the packs for each one and scans them."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import signal
import stat
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cache, partial
from pathlib import Path

from .changed import files_at, is_changed
from .files import first_bytes, itself, read_file, shown_name, walk
from .findings import find
from .kept import Kept
from .languages import BY_EXTENSION, PACKS
from .languages.yaml import is_schema
from .linked import Known, Links, PassedOn, Step, TooMuchWork, Written
from .model import NOT_JUDGED, Call, Filled, Finding, MessageEntry, PlainText, Told
from .rules import load_rules
from .search import LEAST_WORDS_PLAIN, MOST, PLACE, Hit, Search
from .ways import Ways
from .workers import NOT_REACHED, TOO_SLOW, run

SKIPPED_FOLDERS = {
    "venv", "env", "node_modules", "vendor", "bower_components", "__pycache__",
    "site-packages", "dist", "build", "contrib",
}
PACKAGE_NAMES = {"build", "contrib", "dist", "env", "vendor"}
# Code this version has no pack for. Named in the report, never passed over.
UNCHECKED = {
    ".go": "Go",
    ".erb": "ERB", ".haml": "Haml", ".slim": "Slim", ".swift": "Swift",
    ".scala": "Scala", ".pl": "Perl", ".ps1": "PowerShell",
    ".dart": "Dart", ".lua": "Lua", ".groovy": "Groovy",
    ".ex": "Elixir", ".exs": "Elixir", ".erl": "Erlang", ".clj": "Clojure", ".fs": "F#", ".vb": "Visual Basic",
    ".mm": "Objective-C++", ".r": "R", ".jl": "Julia", ".pyx": "Cython",
    ".zsh": "Zsh", ".psm1": "PowerShell", ".bat": "Batch", ".cmd": "Batch", ".sql": "SQL", ".asp": "ASP",
    ".aspx": "ASP.NET", ".cshtml": "Razor", ".razor": "Razor", ".jsp": "JSP", ".cfm": "ColdFusion",
}
UNKNOWN = "unknown"
# Files of code that are known by their name alone.
BY_FILE_NAME = dict.fromkeys(
    ("Rakefile", "Gemfile", "Capfile", "Vagrantfile", "Guardfile", "Fastfile", "Appfile", "Podfile", "Dangerfile",
     "Brewfile", "Berksfile", "Thorfile"), "Ruby",
)
# C and C++ share this extension. In a file of its own, these words say that it is C++.
HEADER = ".h"
C, CPP, OBJECTIVE_C = "C", "C++", "Objective-C"
# The mix of the last two, which no parser here reads.
OBJECTIVE_CPP = "Objective-C++"
# Files of MATLAB end in `.m` as well, and begin with a remark or a function.
IN_MATLAB = re.compile(rb"\A(?:\xef\xbb\xbf)?\s*(?:%|function\b|classdef\b|clear\b|clc\b|close all\b)")
IN_CPP = re.compile(
    rb"^[ \t]*(?:class\s+\w++[^;()]{0,300}\{|namespace\b[^;{]{0,200}\{|template\s*<|(?:public|private|protected)\s*:"
    rb"|using\s+(?:namespace\b|\w+\s*=|[\w:]+;))"
    rb"|\bstd::|^#[ \t]*include[ \t]*<(?:string|vector|memory|map|iostream|stdexcept|functional)>", re.MULTILINE,
)
IN_OBJECTIVE_C = re.compile(rb"^[ \t]*(?:@(?:interface|protocol|class|import)\b|#[ \t]*import\b)", re.MULTILINE)
# What stands behind a name that is called, where that is not only a bracket. Shell and Ruby need nothing there.
CALLED_AS = {
    "shell": rb"(?![\w-])",
    "ruby": rb"(?!\w)",
    # Also `load?.(id)` and `load<Order>(id)`.
    "javascript": rb"\s{0,20}(?:\(|\?\.\s{0,9}[(<]|<)",
    "csharp": rb"\s{0,20}[(<]",
    "cpp": rb"\s{0,20}[(<]",
    "kotlin": rb"\s{0,20}[(<{]",
    "go": rb"\s{0,20}[(\[]",
    "rust": rb"\s{0,20}(?:\(|::\s{0,9}<)",
}
# Programs named on the first line of a script.
INTERPRETERS = {
    "sh": "Shell", "bash": "Shell", "zsh": "Zsh", "dash": "Shell", "ksh": "Shell", "node": "JavaScript",
    "deno": "TypeScript", "ruby": "Ruby", "perl": "Perl", "pwsh": "PowerShell", "lua": "Lua", "groovy": "Groovy",
    "Rscript": "R", "julia": "Julia", "python": "Python", "pypy": "Python", "php": "PHP",
}
EXAMPLES = 5
MAX_BYTES = 2_000_000
PARALLEL_FROM = 200
# Processor time for one file. Ordinary files take a fraction of a second, and one near the size limit about two.
MAX_SECONDS = 20
# Time on the clock for a whole scan, so that many odd files cannot keep it busy for hours.
MAX_SCAN_SECONDS = 1800
# What one file and a whole scan may add to a report, in characters of JSON.
MAX_FOUND_IN_FILE = 20_000_000
MAX_FOUND = 100_000_000
MAX_MANIFEST = 1_000_000
# How often a file is read again. A text is handed on from function to function a few times in real code.
MAX_ROUNDS = 50
# What all files may define for each other, in characters.
MAX_LINKED = 100_000_000
# The paths of all files listed, and what the report may use to name those not checked, in characters.
MAX_LISTED = 100_000_000
MAX_NAMED = 50_000_000
# What it may use to name the files that `exclude` left out.
MAX_EXCLUDED = 5_000_000
LATE = "not reached before the time limit of the whole scan"
TOO_MUCH = "the report was already too large to add more"
TOO_MUCH_IN_FILE = "what was found in it is too large for a report"

# The file, the path to show, its platforms, its language, and whether to keep its messages.
Job = tuple[str, str, tuple[str, ...], str, bool]


@dataclass
class Place:
    path: str
    line: int
    call: str
    goes_to: str
    language: str


@dataclass
class FileResult:
    path: str
    language: str = ""
    findings: list[Finding] = field(default_factory=list)
    places: list[Place] = field(default_factory=list)
    handlers: int = 0
    messages: list[MessageEntry] = field(default_factory=list)
    statuses: Counter = field(default_factory=Counter)
    partly_read: bool = False
    by_program: bool = False
    problem: str = ""
    # The size of what it adds to a report.
    size: int = 0
    # The processor time it took, for all the times it was read.
    seconds: float = 0
    # What it defines for the messages in other files, only kept during a scan.
    links: Links = field(default_factory=Links)
    # Only for a search: texts that are no error message, the functions around the lines looked for, and calls.
    texts: list[PlainText] = field(default_factory=list)
    # The function that each line is in, and its code.
    around: dict[int, tuple[str, str]] = field(default_factory=dict)
    # Each line looked for in it, after its place in the list of what is looked for.
    wanted: list[tuple[int, int]] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    # What the comments say about the functions and classes around the lines asked about.
    told: list[Told] = field(default_factory=list)
    # How often each name asked about seems to be called, before the file is taken apart.
    named: Counter = field(default_factory=Counter)
    # True when there was no room for every text, which then are not kept for another search.
    texts_full: bool = False
    # Why this could not be kept for the next scan.
    not_kept: str = ""


@dataclass
class ScanResult:
    findings: list[Finding] = field(default_factory=list)
    places: list[Place] = field(default_factory=list)
    languages: Counter = field(default_factory=Counter)
    frameworks: list[str] = field(default_factory=list)
    # Each of these is counted by language.
    handlers: Counter = field(default_factory=Counter)
    statuses: dict[str, Counter] = field(default_factory=dict)
    messages: list[MessageEntry] = field(default_factory=list)
    # Languages this program reads that the person did not ask for.
    left_out: Counter = field(default_factory=Counter)
    unchecked: Counter = field(default_factory=Counter)
    unchecked_examples: dict[str, list[str]] = field(default_factory=dict)
    partly_read: list[str] = field(default_factory=list)
    # Files that say a program wrote them, so that what they report is listed and not judged.
    by_program: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    skipped_folders: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    # How many of the folders above are always left out.
    usual_folders: int = 0
    # What `exclude` left out, by "folder" and "file": how many, and their names as long as there is room for them.
    excluded: Counter = field(default_factory=Counter)
    excluded_names: dict[str, list[str]] = field(default_factory=lambda: {"folder": [], "file": []})
    # What of `exclude` matched nothing.
    unused_exclude: list[str] = field(default_factory=list)
    # Only for a search: the files with something in them, and all that were read.
    files: list[FileResult] = field(default_factory=list)
    jobs: list[Job] = field(default_factory=list)
    # The commit that the files are compared with, and how many are as they were then.
    changed_since: str = ""
    unchanged: int = 0
    # True when `rounds` ended the search for messages in other files before it was done.
    more_rounds: bool = False
    # How many results could not be kept for the next scan, and why.
    not_kept: int = 0
    why_not_kept: str = ""

    # How much room the names of what was not checked take, and how many did not fit.
    named: int = 0
    not_named: int = 0
    excluded_named: int = 0

    def name(self, listed: list[str], text: str) -> None:
        """Adds a line to one of the lists above. Files with long names could fill the memory with them."""
        self.named += len(json.dumps(text))
        if self.named > MAX_NAMED:
            self.not_named += 1
        else:
            listed.append(text)

    def leave_out(self, what: str, path: str) -> None:
        """Counts a folder or file that `exclude` left out. That was asked for, so no name of it has to be there."""
        self.excluded[what] += 1
        self.excluded_named += len(json.dumps(path))
        if self.excluded_named <= MAX_EXCLUDED:
            self.excluded_names[what].append(path)

    def skip(self, language: str, path: str) -> None:
        self.unchecked[language] += 1
        examples = self.unchecked_examples.setdefault(language, [])
        if len(examples) < EXAMPLES:
            examples.append(path)

    @property
    def nothing_read(self) -> bool:
        """True when there is code here and none of it could be read."""
        return bool(self.unchecked or self.left_out) and not (self.languages or self.unchanged)

    @property
    def not_judged(self) -> int:
        return sum(counts[NOT_JUDGED] for counts in self.statuses.values())


# The language each platform adds its rules to.
PLATFORM_LANGUAGE = {"Drupal": "PHP"}
BY_NAME = {pack.name: pack for pack in PACKS}


@cache
def _rules(names: tuple[str, ...]):
    return load_rules(list(names))


def _is_video(first: bytes) -> bool:
    """True for an MPEG stream: packets of 188 bytes, or 192 with the time before each, that all begin with a G."""
    return b"\0" in first and any(
        len(first) > start + 4 * size and all(first[start + n * size] == 0x47 for n in range(5))
        for start, size in ((0, 188), (4, 192))
    )


def language_of(file: Path, links: bool = True) -> str | None:
    """The language of a file, from its extension or its first line. None when it is not code."""
    suffix = file.suffix.lower()
    if suffix == ".ts":
        first = first_bytes(file, links)
        # Videos and Qt's translations have the same extension.
        if _is_video(first) or first.lstrip(b"\xef\xbb\xbf \r\n\t").startswith((b"<?xml", b"<!DOCTYPE TS")):
            return None
    if suffix == ".m" and IN_MATLAB.match(first_bytes(file, links)):
        return "MATLAB"
    if is_schema(file):
        return "YAML"
    if suffix in BY_EXTENSION:
        language = BY_EXTENSION[suffix].name
        # Drupal has scripts called `.sh` that are PHP.
        return _named_first(file, links) or language if suffix == ".sh" else language
    if suffix in UNCHECKED:
        return UNCHECKED[suffix]
    if file.name in BY_FILE_NAME:
        return BY_FILE_NAME[file.name]
    first = first_bytes(file, links).split(b"\n")[0].decode("utf-8", "replace")
    if first.startswith("<?php"):
        return "PHP"
    if not first.startswith("#!"):
        return None
    return _interpreter(first)


def _interpreter(first: str) -> str:
    """The language of the program that the first line of a script names."""
    words = [w.rsplit("/", 1)[-1] for w in first[2:].split() if not w.startswith("-") and "=" not in w]
    program = next((w for w in words if w != "env"), "")
    return INTERPRETERS.get(program.rstrip("0123456789."), UNKNOWN)


def _named_first(file: Path, links: bool) -> str | None:
    """PHP, when a script says on its first line that this runs it."""
    first = first_bytes(file, links).split(b"\n")[0].decode("utf-8", "replace")
    return "PHP" if first.startswith("#!") and _interpreter(first) == "PHP" else None


def _header_language(file: Path, beside: dict[Path, set[str]], links: bool) -> str:
    """What a header is written in, which its name does not tell. `beside` holds the languages in each folder."""
    source = read_file(str(file), MAX_BYTES, links=links)
    if IN_OBJECTIVE_C.search(source):
        return OBJECTIVE_CPP if IN_CPP.search(source) else OBJECTIVE_C
    if IN_CPP.search(source):
        return CPP
    near = next((beside[folder] for folder in file.parents if folder in beside), {C})
    # One that both of them use has to be C.
    return C if C in near else CPP


def scan_source(
    path: str, source: bytes, frameworks: tuple[str, ...] = (), language: str | None = None
) -> FileResult:
    """Scans one file, with what it defines itself and nothing from other files."""
    files = [_scan_once(path, source, frameworks, language)]
    _follow(files, lambda known, places: [_scan_once(path, source, frameworks, language, known) for _ in places])
    return files[0]


def family_of(language: str) -> str:
    """The languages that can use each other's functions and constants share a rule pack."""
    return BY_NAME[language].rule_pack


def _follow(
    files: list[FileResult], read: Callable[[dict[str, Known], list[int]], Iterable[FileResult | None]],
    above: str = "", until: float | None = None, rounds: int | None = None,
) -> tuple[int, str, bool, bool]:
    """Reads the files again whose messages are held in another place, and puts the new results in `files`.

    `read` gives the result for each place in the list, or None when it has
    none. Returns how many files that was so for, and why it stopped early if
    it did, whether there was no room to say of each message where it goes,
    and whether `rounds` ended it before everything was known.
    `above` is the folder they are in, and `until` the moment to stop.
    """
    ways: dict[str, Ways] = defaultdict(Ways)
    for file in files:
        if file.language:
            ways[family_of(file.language)].put(file.path, file.links.steps)
    missed, why, more = _read_until_known(files, read, above, until, ways, rounds)
    for file in files:
        if file.language:
            ways[family_of(file.language)].fill([*file.findings, *file.messages], until)
    return missed, why, any(one.full for one in ways.values()), more


def _read_until_known(
    files: list[FileResult], read: Callable[[dict[str, Known], list[int]], Iterable[FileResult | None]],
    above: str, until: float | None, ways: dict[str, Ways], rounds: int | None,
) -> tuple[int, str, bool]:
    known: dict[str, Known] = {}
    for file in files:
        if file.language:
            family = family_of(file.language)
            known.setdefault(family, Known(BY_NAME[file.language].finds_by, above)).add(file.path, file.links)
    changed = {family: set(one.names) for family, one in known.items()}
    # The files given up, by their place.
    missed: set[int] = set()
    turn = 0
    while not turn or any(changed.values()):
        places = []
        for place, file in enumerate(files):
            if not file.language or place in missed:
                continue
            if until is not None and time.monotonic() >= until:
                return len(missed), "the time limit of the whole scan was over", False
            family = family_of(file.language)
            try:
                if not known[family].helps(file.path, file.links, changed[family], not turn):
                    continue
            except TooMuchWork:  # error-scan: ok the files given up are counted in the report
                missed.add(place)
                continue
            if file.seconds > MAX_SECONDS:
                missed.add(place)
            else:
                places.append(place)
        if not places:
            break
        if turn == rounds:
            return len(missed), "", True
        if turn == MAX_ROUNDS:
            return len(missed), f"one is handed on through more than {MAX_ROUNDS} functions", False
        passing: list[tuple[FileResult, set[PassedOn]]] = []
        for place, found in zip(places, read(known, places), strict=False):
            if found is None:
                missed.add(place)
                continue
            found.seconds += files[place].seconds
            before, files[place] = files[place], found
            passing.append((found, found.links.passed_on))
            ways[family_of(found.language)].put(found.path, found.links.steps)
            found.links = before.links
        changed = {family: set() for family in known}
        # Only now, so that every file of a round is read knowing the same.
        for found, passed_on in passing:
            family = family_of(found.language)
            changed[family] |= known[family].pass_on(found.path, passed_on)
        turn += 1
    return len(missed), "", False


def _scan_once(
    path: str, source: bytes, frameworks: tuple[str, ...], language: str | None,
    known: dict[str, Known] | None = None, search: Search | None = None,
) -> FileResult:
    language = language or ("YAML" if is_schema(Path(path)) else BY_EXTENSION[Path(path).suffix.lower()].name)
    pack = BY_NAME[language]
    # Framework packs so far belong to PHP.
    extra = frameworks if pack.rule_pack == "php" else ()
    rules = replace(
        _rules((*extra, pack.rule_pack)), path=path, known=known[pack.rule_pack] if known is not None else None,
        search=search,
    )
    facts = pack.read(source, rules, Path(path).suffix.lower())
    findings, messages = find(path, facts, pack.name)
    result = FileResult(
        path=path,
        language=pack.name,
        findings=findings,
        messages=messages,
        places=[
            Place(path, r.line, r.call, r.goes_to, pack.name)
            for r in facts.reports if not (r.passes or r.again)
        ] if search is None else [],
        links=facts.links,
        handlers=len(facts.handlers),
        statuses=Counter(m.status for m in messages),
        partly_read=facts.partly_read,
        by_program=facts.by_program,
        texts=facts.texts,
        around=_around(path, source, facts.around, search),
        wanted=[(place, line) for place, file, line in search.places if file == path] if search is not None else [],
        texts_full=facts.texts_full,
    )
    if search is not None and not search.everything:
        _keep_what_is_looked_for(result, search)
    return result


def _around(
    path: str, source: bytes, functions: dict[int, str], search: Search | None
) -> dict[int, tuple[str, str]]:
    wanted = search.lines(path) if search is not None else {}
    code = source.decode("utf-8", "replace").split("\n") if wanted else []
    return {line: (functions.get(line, ""), code[line - 1].strip()[:MOST]) for line in wanted if line <= len(code)}


def _keep_what_is_looked_for(result: FileResult, search: Search) -> None:
    lines = search.lines(result.path)

    def places(one: Finding | MessageEntry) -> list[int]:
        """What is looked for on the lines of a record, or where its text is written."""
        last = one.line + one.source.count("\n")
        found = [place for line, here in lines.items() if one.line <= line <= last for place in here]
        written = search.lines(one.written_path).get(one.written_line, []) if one.written_line else []
        return list(dict.fromkeys([*found, *written]))

    for text in result.texts:
        text.hits = search.hits(text.text)
    result.texts = [text for text in result.texts if text.hits]
    for one in result.messages:
        one.hits = search.hits(one.text) if one.text else []
        for filled in one.filled:
            # Somebody may only have seen what was put into it.
            had = {hit.looked_for for hit in one.hits}
            one.hits += [hit for hit in search.hits(filled.text) if hit.looked_for not in had]
        # What is judged of a text can be less than all of it, and a text in the same call was reported with it.
        known, last = {hit.looked_for for hit in one.hits}, one.line + one.source.count("\n")
        for text in result.texts:
            if one.line <= text.line <= last and text.source.strip() in one.source:
                new = [hit for hit in text.hits if hit.looked_for not in known]
                known |= {hit.looked_for for hit in new}
                one.hits += new
        one.hits += [Hit(place, PLACE, 0) for place in places(one)]
    result.messages = [one for one in result.messages if one.hits]
    about = {name for one in result.messages for name in one.findings}
    result.findings = [one for one in result.findings if one.fingerprint in about or places(one)]
    for text in result.texts:
        text.hits = search.hits(text.text, LEAST_WORDS_PLAIN)
    result.texts = [text for text in result.texts if text.hits]


def _only_written_in(file: FileResult, paths: set[str]) -> FileResult:
    """The same with only what is about a text written in one of these files."""
    messages = [one for one in file.messages if one.written_path in paths]
    return FileResult(
        file.path, file.language, [one for one in file.findings if one.written_path in paths], messages=messages,
        statuses=Counter(one.status for one in messages),
    )


def _size(result: FileResult) -> int:
    """How long the JSON of this is. A path is repeated in each record, and one letter can take 12 characters."""
    size = 0
    for record in (*result.findings, *result.places, *result.messages, *result.texts):
        text = json.dumps(vars(record), default=vars)
        # A number sign is written as six characters, and each key stands on a line of its own.
        size += len(text) + 5 * text.count("#") + 10 * len(vars(record))
        if size > MAX_FOUND_IN_FILE:
            break
    return size


class _TooSlow(BaseException):
    """A file took longer than any real one does."""


@contextmanager
def _time_limit() -> Iterator[None]:
    """Stops work on one file after `MAX_SECONDS` of processor time, where the system can do that."""
    if not hasattr(signal, "setitimer") or threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(*_: object) -> None:
        raise _TooSlow

    before = signal.signal(signal.SIGPROF, stop)
    signal.setitimer(signal.ITIMER_PROF, MAX_SECONDS)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_PROF, 0)
        signal.signal(signal.SIGPROF, before)


def _here(do: Callable[[Job], FileResult], job: Job) -> FileResult:
    """Does the work on one file in this process, within the time for one."""
    try:
        with _time_limit():
            return do(job)
    except _TooSlow:
        return _lost(job, TOO_SLOW)


# What a kept result is made of.
KINDS = {
    kind.__name__: kind
    for kind in (FileResult, Finding, Place, MessageEntry, Filled, PlainText, Links, Written, PassedOn, Step)
}


def _scan_or_look_up(job: Job, source: bytes, kept: Kept, search: Search | None) -> FileResult:
    """What an earlier scan found in this file, or what is found now, which is then kept."""
    _, shown, frameworks, language, _ = job
    about = (shown, frameworks, language, search is not None)
    result = kept.get(about, source, KINDS)
    if not isinstance(result, FileResult):
        everything = Search(everything=True) if search is not None else None
        result = _scan_once(shown, source, frameworks, language, search=everything)
        if result.texts_full:
            return _scan_once(shown, source, frameworks, language, search=search)
        result.not_kept = kept.put(about, source, result)
    if search is not None:
        _keep_what_is_looked_for(result, search)
    return result


def _scan_file_apart(
    job: Job, known: dict[str, Known] | None = None, search: Search | None = None, kept: Kept | None = None
) -> FileResult:
    """Scans one file. The time limit is kept by whoever calls this."""
    full, shown, frameworks, language, keep_messages = job
    begun = time.process_time()
    try:
        # A link put in its place since the folder was listed is not followed.
        source = read_file(full, MAX_BYTES, links=False)
        # What other files tell is not a part of what is kept, and neither is what stands on a line.
        if kept is not None and known is None and not (search is not None and search.lines(shown)):
            result = _scan_or_look_up(job, source, kept, search)
        else:
            result = _scan_once(shown, source, frameworks, language, known, search)
        if not keep_messages:
            result.messages = []
        result.size = _size(result)
        if result.size > MAX_FOUND_IN_FILE:
            return FileResult(shown, problem=f"{shown}: {TOO_MUCH_IN_FILE}")
        result.seconds = time.process_time() - begun
        return result
    except OSError as error:
        return FileResult(shown, problem=f"{shown}: could not be read ({error.strerror})")
    except Exception as error:  # noqa: BLE001 - one odd file must not end the scan, and it is named
        return FileResult(shown, problem=f"{shown}: could not be checked ({type(error).__name__}: {error})")


def _named_in_objective_c(source: bytes, names: frozenset[str]) -> Counter[str]:
    """How often functions, and methods such as `save:error:`, are named. Of a method the first word is looked for."""
    named: Counter[str] = Counter()
    for name in names:
        first, colon, _ = name.partition(":")
        end = rb"\s{0,20}:" if colon else rb"\s{0,20}[(\]]"
        if count := len(re.findall(rb"(?<!\w)" + re.escape(first.encode()) + end, source)):
            named[name] = count
    return named


def _calls_in(job: Job, names: frozenset[str], apart: bool) -> FileResult:
    """The calls in one file to functions of these names, or only about how many there are of each."""
    full, shown, _, language, _ = job
    try:
        source = read_file(full, MAX_BYTES, links=False)
        pack = BY_NAME[language]
        if not apart:
            any_of = b"|".join(re.escape(name.encode()) for name in sorted(names))
            end = CALLED_AS.get(pack.rule_pack, rb"\s{0,20}\(")
            if pack.name == OBJECTIVE_C:
                return FileResult(shown, language, named=_named_in_objective_c(source, names))
            found = re.findall(rb"(?<!\w)(" + any_of + rb")" + end, source)
            return FileResult(shown, language, named=Counter(name.decode() for name in found))
        rules = replace(_rules((pack.rule_pack,)), path=shown, calls_to=names)
        return FileResult(shown, language, calls=pack.read(source, rules, Path(shown).suffix.lower()).calls)
    except OSError as error:
        return FileResult(shown, problem=f"{shown}: could not be read ({error.strerror})")
    except Exception as error:  # noqa: BLE001 - one odd file must not end the search, and it is named
        return FileResult(shown, problem=f"{shown}: could not be checked ({type(error).__name__}: {error})")


def callers(
    jobs: list[Job], names: frozenset[str], apart: bool, until: float | None = None
) -> Iterator[FileResult]:
    """Each of the files with its calls to functions of these names. They are read in other processes.

    Without `apart` a file is not taken apart, and only `named` is known.
    """
    return _each(partial(_calls_in, names=names, apart=apart), jobs, _workers(None), True, until)


def _told_in(job: Job, lines: dict[str, frozenset[int]]) -> FileResult:
    """What is written in one file about the functions and classes around these lines."""
    full, shown, _, language, _ = job
    try:
        pack = BY_NAME[language]
        rules = replace(_rules((pack.rule_pack,)), path=shown, told_at=lines[shown])
        facts = pack.read(read_file(full, MAX_BYTES, links=False), rules, Path(shown).suffix.lower())
        return FileResult(shown, language, told=facts.told)
    except OSError as error:
        return FileResult(shown, problem=f"{shown}: could not be read ({error.strerror})")
    except Exception as error:  # noqa: BLE001 - one odd file must not end the search, and it is named
        return FileResult(shown, problem=f"{shown}: could not be checked ({type(error).__name__}: {error})")


def comments(
    jobs: list[Job], lines: dict[str, frozenset[int]], until: float | None = None
) -> Iterator[FileResult]:
    """Each file that `lines` names, with the comments about what is around those lines. Read in other processes."""
    return _each(partial(_told_in, lines=lines), [job for job in jobs if job[1] in lines], _workers(None), True, until)


def _workers(jobs: int | None) -> int:
    return jobs or min(4, os.cpu_count() or 1)


def _each(
    do: Callable[[Job], FileResult], given: list[Job], workers: int, apart: bool, until: float | None
) -> Iterator[FileResult]:
    many = len(given) >= PARALLEL_FROM
    here = partial(_here, do)
    if given and (apart or (many and workers > 1)):
        return run(do, given, workers if many else 1, MAX_SECONDS, _lost, here, until)
    return (
        _lost(job, NOT_REACHED) if until is not None and time.monotonic() >= until else here(job) for job in given
    )


def _is_drupal(folder: Path, names: list[str]) -> bool:
    if any(name.endswith(".info.yml") for name in names):
        return True
    if any(name.endswith(".info") for name in names) and any(name.endswith(".module") for name in names):
        return True
    if "composer.json" not in names:
        return False
    try:
        data = json.loads(read_file(folder / "composer.json", MAX_MANIFEST))
    except (OSError, ValueError, RecursionError):  # error-scan: ok then it gives no clue
        return False
    if not isinstance(data, dict):
        return False
    required = data.get("require")
    return str(data.get("type", "")).startswith("drupal-") or (
        isinstance(required, dict) and any(str(name).startswith("drupal/") for name in required)
    )


def _inside_drupal(path: Path) -> bool:
    """True when a folder above `path` holds Drupal code."""
    for folder in path.resolve().parents:
        try:
            if _is_drupal(folder, os.listdir(folder)):
                return True
        except OSError:  # error-scan: ok a parent that cannot be listed gives no clue either way
            continue
    return False


def _lost(job: Job, why: str) -> FileResult:
    shown = job[1]
    if why == TOO_SLOW:
        return FileResult(shown, problem=f"{shown}: stopped after {MAX_SECONDS} seconds")
    if why == NOT_REACHED:
        return FileResult(shown, problem=f"{shown}: {LATE}")
    return FileResult(shown, problem=f"{shown}: could not be checked (its parser crashed or ran out of memory)")


def _is_drupal_core(folder: Path) -> bool:
    try:
        return (folder / "lib" / "Drupal.php").is_file()
    except OSError:  # error-scan: ok a folder that cannot be opened is named when its files are listed
        return False


def _is_below(pattern: str, folder: str) -> bool:
    """True when the pattern is for something inside this folder, as `vendor/old` and `*/vendor/*` are for `vendor`."""
    parts = pattern.split("/")
    above = ["/".join(parts[:end]) for end in range(1, len(parts))]
    # Stars alone say nothing about this folder.
    return any(
        fnmatch.fnmatch(name, start) for start in above if start.strip("*/") for name in (folder, f"/{folder}")
    )


def _is_java_package(root: Path, folder: Path, name: str) -> bool:
    """True below `src/main/java`, where a folder named `build` is a package and not a build's output."""
    if name not in PACKAGE_NAMES:
        return False
    inside = folder.relative_to(root).as_posix()
    # Above the folder scanned, only the two usual names count: a project may live in `~/src/java`.
    return bool(re.search(r"(^|/)src/[^/]+/java(/|$)", inside)) or bool(
        re.search(r"/src/(main|test)/java(/|$)", root.resolve().as_posix())
    )


def scan(
    root: Path, exclude: list[str] | None = None, jobs: int | None = None, all_messages: bool = False,
    languages: list[str] | None = None, apart: bool = False, seconds: float | None = None,
    search: Search | None = None, rounds: int | None = None, changed_since: str = "", cache: Path | None = None,
) -> ScanResult:
    """Scans a folder or one file. The code scanned is read and never run.

    `languages` keeps only the languages named, and None keeps them all.
    `apart` reads the files in other processes, however few there are, so that
    one written to crash its parser cannot end this one. Many files are always
    read that way unless `jobs` is 1. A program that asks for it needs the
    usual `if __name__ == "__main__":`.
    `seconds` is the time the whole scan may take, 0 for as long as it needs.
    The files not reached by then are named in `problems`.
    `search` keeps only what somebody looks for.
    `rounds` is how often the files may be read again to follow a message into
    others, and None goes on until nothing new is found.
    `changed_since` names a Git commit. Every file is read, as a message can go
    through any of them, and only those that changed are in the result.
    `cache` is a folder to keep what was found in, for the next scan.
    """
    result = ScanResult(changed_since=changed_since)
    earlier = Kept.open(cache, itself(root)) if cache is not None else None
    # Every path opened is a real one, so that a link found in it later was put there during the scan.
    top = itself(root)
    seconds = MAX_SCAN_SECONDS if seconds is None else seconds
    until = time.monotonic() + seconds if seconds else None
    before = files_at(top.parent if root.is_file() else top, changed_since, until) if changed_since else {}
    work: list[Job] = []
    headers: list[tuple[int, Path, str, bool]] = []
    beside: dict[Path, set[str]] = {}
    exclude = [pattern for pattern in exclude or [] if pattern]
    used: set[str] = set()

    def left_out(shown: str) -> bool:
        # The slash lets `*/name` match at the top of the folder too.
        matched = [
            p for p in exclude
            if any(
                fnmatch.fnmatch(name, pattern)
                for name, pattern in ((shown, p), (f"/{shown}", p), (shown, p.rstrip("/") + "/*"))
            )
        ]
        used.update(matched)
        return bool(matched)

    def not_opened(shown: str) -> None:
        """What is meant for something inside a folder that is not opened is no mistake."""
        used.update(p for p in exclude if _is_below(p, shown))

    def cannot_open(error: OSError) -> None:
        folder = Path(error.filename)
        shown = shown_name(root if folder == top else folder.relative_to(top).as_posix())
        result.name(result.problems, f"{shown}: could not be opened ({error.strerror})")

    def take(file: Path, shown: str, drupal: bool) -> None:
        try:
            language = language_of(file, links=file == top)
        except OSError as error:
            # Its name does not say it is code, so it only matters when it can be run.
            if os.access(file, os.X_OK) or file == top or file.suffix.lower() in BY_EXTENSION:
                result.name(result.problems, f"{shown}: could not be read ({error.strerror})")
            return
        if file.suffix.lower() == HEADER:
            headers.append((len(work), file, shown, drupal))
            return
        if language in (C, CPP, OBJECTIVE_C):
            for folder in file.parents:
                beside.setdefault(folder, set()).add(CPP if language == CPP else C)
                if folder == top:
                    break
        sort(file, shown, drupal, language, len(work))

    def sort(file: Path, shown: str, drupal: bool, language: str | None, place: int) -> None:
        if language in BY_NAME and languages and language not in languages:
            result.left_out[language] += 1
        elif language in BY_NAME:
            keep_messages = all_messages or search is not None
            work.insert(place, (str(file), shown, ("drupal",) if drupal else (), language, keep_messages))
        elif language is not None:
            result.skip(language, shown)

    def take_headers() -> None:
        """What a header is depends on the files beside it, which are only known once all of them are listed."""
        # From the last one to the first, so that each place is still the one it was.
        for place, file, shown, drupal in reversed(headers):
            try:
                if until is not None and time.monotonic() >= until:
                    result.name(result.problems, f"{shown}: {LATE}")
                    continue
                language = _header_language(file, beside, file == top)
            except OSError as error:
                result.name(result.problems, f"{shown}: could not be read ({error.strerror})")
                continue
            sort(file, shown, drupal, language, place)

    if root.is_file():
        drupal = _inside_drupal(root)
        # The person named this one, so a link is followed here and nowhere else.
        take(top, shown_name(root.name), drupal)
        take_headers()
        if not (work or result.unchecked or result.left_out or result.problems):
            result.skip(UNKNOWN, shown_name(root.name))
    else:
        drupal_roots: set[Path] = {top} if _inside_drupal(root) else set()
        listed = 0
        for here, folders, names in walk(top, cannot_open):
            why = "its files have too many long names" if listed > MAX_LISTED else ""
            if until is not None and time.monotonic() >= until:
                why = "the time limit of the whole scan was over"
            if why:
                # What was not listed could match as well.
                used.update(exclude)
                shown = shown_name(root if here == top else here.relative_to(top).as_posix())
                result.name(result.problems, f"{shown}: this folder and those after it were not listed, {why}")
                break
            listed += sum(len(name) + len(str(here)) for name in names)
            if here in drupal_roots or here.parent in drupal_roots or _is_drupal(here, names):
                drupal_roots.add(here)
            kept = []
            for name in sorted(folders):
                shown = shown_name((here / name).relative_to(top).as_posix())
                core = name == "core" and _is_drupal_core(here / name)
                asked = left_out(shown)
                if (here / name).is_symlink():
                    not_opened(shown)
                    result.name(result.links, shown)
                elif (
                    name.startswith(".")
                    or (name in SKIPPED_FOLDERS and not _is_java_package(top, here, name))
                    or core
                ):
                    not_opened(shown)
                    result.usual_folders += 1
                    result.name(result.skipped_folders, shown)
                elif asked:
                    not_opened(shown)
                    result.leave_out("folder", shown)
                    result.name(result.skipped_folders, shown)
                else:
                    kept.append(name)
            folders[:] = kept
            for name in sorted(names):
                full = here / name
                shown = shown_name(full.relative_to(top).as_posix())
                suffix = full.suffix.lower()
                if left_out(shown):
                    result.leave_out("file", shown)
                    continue
                try:
                    kind = os.lstat(full).st_mode
                except OSError as error:
                    # The names in this folder can be listed, and nothing in it can be opened.
                    result.name(result.problems, f"{shown}: could not be read ({error.strerror})")
                    continue
                if stat.S_ISLNK(kind):
                    if suffix in BY_EXTENSION or suffix in UNCHECKED or full.name in BY_FILE_NAME or is_schema(full):
                        result.name(result.links, shown)
                    continue
                if not stat.S_ISREG(kind):
                    continue
                take(full, shown, here in drupal_roots)
        take_headers()

    if not root.is_file():
        result.unused_exclude = [p for p in dict.fromkeys(exclude) if p not in used]
    if any(job[2] for job in work):
        result.frameworks.append("Drupal")
    workers = _workers(jobs)
    if search is not None:
        search = search.settled(job[1] for job in work)

    def read(given: list[Job], known: dict[str, Known] | None = None) -> Iterator[FileResult]:
        return _each(partial(_scan_file_apart, known=known, search=search, kept=earlier), given, workers, apart, until)

    files: list[FileResult] = []
    found = linked = not_linked = 0
    first = read(work)
    for place, file in enumerate(first):
        found += file.size
        if found > MAX_FOUND:
            # Nothing more can be added, so the files after it are not read either.
            for job in work[place:]:
                result.name(result.problems, f"{job[1]}: {TOO_MUCH}")
            first.close()
            break
        linked += file.links.size
        if linked > MAX_LINKED:
            not_linked += 1
            linked -= file.links.size
            file.links = Links()
        files.append(file)

    def read_again(known: dict[str, Known], places: list[int]) -> Iterator[FileResult | None]:
        nonlocal found
        for place, file in zip(places, read([work[place] for place in places], known), strict=True):
            more = file.size - files[place].size
            if file.problem or found + more > MAX_FOUND:
                yield None
                continue
            found += more
            yield file

    folder = top.parent if root.is_file() else top
    missed, stopped, no_room, result.more_rounds = _follow(
        files, read_again, folder.as_posix().strip("/"), until, rounds
    )
    not_linked += missed
    if not_linked:
        which = f"{not_linked:,} files: not every message in them"
        if not_linked == 1:
            which = "1 file: not every message in it"
        result.problems.append(f"{which} was looked up in the other files")
    if stopped:
        result.problems.append(f"Not every message was followed to where it is written, {stopped}")
    read_as = {job[1]: job for job in work}
    if no_room:
        result.problems.append("There was no room or no time to list the files every message passes through")
    changed: set[str] = set()
    late = False
    for file in files if changed_since else ():
        if not late and until is not None and time.monotonic() >= until:
            late = True
            result.problems.append("Not every file was compared with the commit, the time limit of the scan was over")
        if not file.problem and (late or is_changed(read_as[file.path][0], before.get(file.path), MAX_BYTES)):
            changed.add(file.path)
    for file in files:
        if file.problem:
            result.name(result.problems, file.problem)
            continue
        if file.not_kept:
            result.not_kept += 1
            result.why_not_kept = file.not_kept
        if changed_since and file.path not in changed:
            # A text that was changed can be reported by a file that was not.
            file = _only_written_in(file, changed)
            if not (file.findings or file.messages):
                result.unchanged += 1
                continue
        result.languages[file.language] += 1
        result.findings += file.findings
        result.places += file.places
        result.handlers[file.language] += file.handlers
        result.statuses.setdefault(file.language, Counter()).update(file.statuses)
        result.messages += file.messages
        if search is not None:
            result.jobs.append(read_as[file.path])
            if file.messages or file.findings or file.texts or file.around:
                result.files.append(file)
        if file.partly_read:
            result.name(result.partly_read, file.path)
        if file.by_program:
            result.name(result.by_program, file.path)
    if result.not_named:
        result.problems.append(f"{result.not_named:,} more paths are not named here, the list was already too long")
    if earlier is not None:
        earlier.clear_old()
    return result
