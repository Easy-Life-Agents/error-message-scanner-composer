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
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cache, partial
from pathlib import Path

from .files import first_bytes, itself, read_file, shown_name, walk
from .findings import find
from .languages import BY_EXTENSION, PACKS
from .linked import Known, Links, PassedOn, TooMuchWork
from .model import NOT_JUDGED, Finding, MessageEntry
from .rules import load_rules
from .workers import NOT_REACHED, TOO_SLOW, run

SKIPPED_FOLDERS = {
    "venv", "env", "node_modules", "vendor", "bower_components", "__pycache__",
    "site-packages", "dist", "build", "contrib",
}
PACKAGE_NAMES = {"build", "contrib", "dist", "env", "vendor"}
# Code this version has no pack for. Named in the report, never passed over.
UNCHECKED = {
    ".vue": "Vue", ".kt": "Kotlin", ".cs": "C#", ".go": "Go",
    ".rb": "Ruby", ".rs": "Rust", ".swift": "Swift", ".c": "C", ".h": "C", ".cc": "C++", ".cpp": "C++",
    ".hpp": "C++", ".scala": "Scala", ".pl": "Perl", ".ps1": "PowerShell",
    ".dart": "Dart", ".lua": "Lua", ".groovy": "Groovy",
    ".ex": "Elixir", ".exs": "Elixir", ".erl": "Erlang", ".clj": "Clojure", ".fs": "F#", ".vb": "Visual Basic",
    ".m": "Objective-C", ".mm": "Objective-C", ".r": "R", ".jl": "Julia", ".pyx": "Cython",
    ".zsh": "Zsh", ".psm1": "PowerShell", ".bat": "Batch", ".cmd": "Batch", ".sql": "SQL", ".asp": "ASP",
    ".aspx": "ASP.NET", ".cshtml": "Razor", ".jsp": "JSP", ".cfm": "ColdFusion",
}
UNKNOWN = "unknown"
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
    problem: str = ""
    # The size of what it adds to a report.
    size: int = 0
    # The processor time it took, for all the times it was read.
    seconds: float = 0
    # What it defines for the messages in other files, only kept during a scan.
    links: Links = field(default_factory=Links)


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
        return bool(self.unchecked or self.left_out) and not self.languages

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
    if suffix in BY_EXTENSION:
        return BY_EXTENSION[suffix].name
    if suffix in UNCHECKED:
        return UNCHECKED[suffix]
    first = first_bytes(file, links).split(b"\n")[0].decode("utf-8", "replace")
    if first.startswith("<?php"):
        return "PHP"
    if not first.startswith("#!"):
        return None
    words = [w.rsplit("/", 1)[-1] for w in first[2:].split() if not w.startswith("-") and "=" not in w]
    program = next((w for w in words if w != "env"), "")
    return INTERPRETERS.get(program.rstrip("0123456789."), UNKNOWN)


def scan_source(
    path: str, source: bytes, frameworks: tuple[str, ...] = (), language: str | None = None
) -> FileResult:
    """Scans one file, with what it defines itself and nothing from other files."""
    files = [_scan_once(path, source, frameworks, language)]
    _follow(files, lambda known, places: [_scan_once(path, source, frameworks, language, known) for _ in places])
    return files[0]


def _family(language: str) -> str:
    """The languages that can use each other's functions and constants share a rule pack."""
    return BY_NAME[language].rule_pack


def _follow(
    files: list[FileResult], read: Callable[[dict[str, Known], list[int]], Iterable[FileResult | None]],
    above: str = "", until: float | None = None,
) -> tuple[int, str]:
    """Reads the files again whose messages are held in another place, and puts the new results in `files`.

    `read` gives the result for each place in the list, or None when it has
    none. Returns how many files that was so for, and why it stopped early if
    it did. `above` is the folder they are in, and `until` the moment to stop.
    """
    known: dict[str, Known] = {}
    for file in files:
        if file.language:
            family = _family(file.language)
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
                return len(missed), "the time limit of the whole scan was over"
            family = _family(file.language)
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
        if turn == MAX_ROUNDS:
            return len(missed), f"one is handed on through more than {MAX_ROUNDS} functions"
        passing: list[tuple[FileResult, set[PassedOn]]] = []
        for place, found in zip(places, read(known, places), strict=False):
            if found is None:
                missed.add(place)
                continue
            found.seconds += files[place].seconds
            before, files[place] = files[place], found
            passing.append((found, found.links.passed_on))
            found.links = before.links
        changed = {family: set() for family in known}
        # Only now, so that every file of a round is read knowing the same.
        for found, passed_on in passing:
            family = _family(found.language)
            changed[family] |= known[family].pass_on(found.path, passed_on)
        turn += 1
    return len(missed), ""


def _scan_once(
    path: str, source: bytes, frameworks: tuple[str, ...], language: str | None,
    known: dict[str, Known] | None = None,
) -> FileResult:
    pack = BY_NAME[language] if language else BY_EXTENSION[Path(path).suffix.lower()]
    # Framework packs so far belong to PHP.
    extra = frameworks if pack.rule_pack == "php" else ()
    rules = replace(
        _rules((*extra, pack.rule_pack)), path=path, known=known[pack.rule_pack] if known is not None else None
    )
    facts = pack.read(source, rules, Path(path).suffix.lower())
    findings, messages = find(path, facts, pack.name)
    return FileResult(
        path=path,
        language=pack.name,
        findings=findings,
        messages=messages,
        places=[
            Place(path, r.line, r.call, r.goes_to, pack.name)
            for r in facts.reports if not (r.passes or r.again)
        ],
        links=facts.links,
        handlers=len(facts.handlers),
        statuses=Counter(m.status for m in messages),
        partly_read=facts.partly_read,
    )


def _size(result: FileResult) -> int:
    """How long the JSON of this is. A path is repeated in each record, and one letter can take 12 characters."""
    size = 0
    for record in (*result.findings, *result.places, *result.messages):
        text = json.dumps(vars(record))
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


def _scan_file(job: Job, known: dict[str, Known] | None = None) -> FileResult:
    try:
        with _time_limit():
            return _scan_file_apart(job, known)
    except _TooSlow:
        return _lost(job, TOO_SLOW)


def _scan_file_apart(job: Job, known: dict[str, Known] | None = None) -> FileResult:
    """Scans one file. The time limit is kept by whoever calls this."""
    full, shown, frameworks, language, keep_messages = job
    begun = time.process_time()
    try:
        # A link put in its place since the folder was listed is not followed.
        result = _scan_once(shown, read_file(full, MAX_BYTES, links=False), frameworks, language, known)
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
        return FileResult(shown, problem=f"{shown}: not reached before the time limit of the whole scan")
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
) -> ScanResult:
    """Scans a folder or one file. The code scanned is read and never run.

    `languages` keeps only the languages named, and None keeps them all.
    `apart` reads the files in other processes, however few there are, so that
    one written to crash its parser cannot end this one. Many files are always
    read that way unless `jobs` is 1. A program that asks for it needs the
    usual `if __name__ == "__main__":`.
    `seconds` is the time the whole scan may take, 0 for as long as it needs.
    The files not reached by then are named in `problems`.
    """
    result = ScanResult()
    # Every path opened is a real one, so that a link found in it later was put there during the scan.
    top = itself(root)
    seconds = MAX_SCAN_SECONDS if seconds is None else seconds
    until = time.monotonic() + seconds if seconds else None
    work: list[Job] = []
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
        if language in BY_NAME and languages and language not in languages:
            result.left_out[language] += 1
        elif language in BY_NAME:
            work.append((str(file), shown, ("drupal",) if drupal else (), language, all_messages))
        elif language is not None:
            result.skip(language, shown)

    if root.is_file():
        drupal = _inside_drupal(root)
        # The person named this one, so a link is followed here and nowhere else.
        take(top, shown_name(root.name), drupal)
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
                    if suffix in BY_EXTENSION or suffix in UNCHECKED:
                        result.name(result.links, shown)
                    continue
                if not stat.S_ISREG(kind):
                    continue
                take(full, shown, here in drupal_roots)

    if not root.is_file():
        result.unused_exclude = [p for p in dict.fromkeys(exclude) if p not in used]
    if any(job[2] for job in work):
        result.frameworks.append("Drupal")
    workers = jobs or min(4, os.cpu_count() or 1)

    def read(given: list[Job], known: dict[str, Known] | None = None) -> Iterator[FileResult]:
        many = len(given) >= PARALLEL_FROM
        if given and (apart or (many and workers > 1)):
            do, here = partial(_scan_file_apart, known=known), partial(_scan_file, known=known)
            return run(do, given, workers if many else 1, MAX_SECONDS, _lost, here, until)
        return (
            _lost(job, NOT_REACHED) if until is not None and time.monotonic() >= until else _scan_file(job, known)
            for job in given
        )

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
    missed, stopped = _follow(files, read_again, folder.as_posix().strip("/"), until)
    not_linked += missed
    if not_linked:
        which = f"{not_linked:,} files: not every message in them"
        if not_linked == 1:
            which = "1 file: not every message in it"
        result.problems.append(f"{which} was looked up in the other files")
    if stopped:
        result.problems.append(f"Not every message was followed to where it is written, {stopped}")
    for file in files:
        if file.problem:
            result.name(result.problems, file.problem)
            continue
        result.languages[file.language] += 1
        result.findings += file.findings
        result.places += file.places
        result.handlers[file.language] += file.handlers
        result.statuses.setdefault(file.language, Counter()).update(file.statuses)
        result.messages += file.messages
        if file.partly_read:
            result.name(result.partly_read, file.path)
    if result.not_named:
        result.problems.append(f"{result.not_named:,} more paths are not named here, the list was already too long")
    return result
