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
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from .files import first_bytes, itself, read_file, shown_name
from .findings import find
from .languages import BY_EXTENSION, PACKS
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


def language_of(file: Path, links: bool = True) -> str | None:
    """The language of a file, from its extension or its first line. None when it is not code."""
    suffix = file.suffix.lower()
    if suffix == ".ts":
        first = first_bytes(file, links)
        # Videos and Qt's translations have the same extension.
        if b"\0" in first or first.lstrip(b"\xef\xbb\xbf \r\n\t").startswith((b"<?xml", b"<!DOCTYPE TS")):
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
    pack = BY_NAME[language] if language else BY_EXTENSION[Path(path).suffix.lower()]
    # Framework packs so far belong to PHP.
    extra = frameworks if pack.rule_pack == "php" else ()
    facts = pack.read(source, _rules((*extra, pack.rule_pack)), Path(path).suffix.lower())
    findings, messages = find(path, facts, pack.name)
    return FileResult(
        path=path,
        language=pack.name,
        findings=findings,
        messages=messages,
        places=[Place(path, r.line, r.call, r.goes_to, pack.name) for r in facts.reports],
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


def _scan_file(job: Job) -> FileResult:
    try:
        with _time_limit():
            return _scan_file_apart(job)
    except _TooSlow:
        return _lost(job, TOO_SLOW)


def _scan_file_apart(job: Job) -> FileResult:
    """Scans one file. The time limit is kept by whoever calls this."""
    full, shown, frameworks, language, keep_messages = job
    try:
        # A link put in its place since the folder was listed is not followed.
        result = scan_source(shown, read_file(full, MAX_BYTES, links=False), frameworks, language)
        if not keep_messages:
            result.messages = []
        result.size = _size(result)
        if result.size > MAX_FOUND_IN_FILE:
            return FileResult(shown, problem=f"{shown}: {TOO_MUCH_IN_FILE}")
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
    seconds = MAX_SCAN_SECONDS if seconds is None else seconds
    until = time.monotonic() + seconds if seconds else None
    work: list[Job] = []
    exclude = exclude or []

    def left_out(shown: str) -> bool:
        # The slash lets `*/name` match at the top of the folder too.
        return any(
            fnmatch.fnmatch(name, pattern)
            for p in exclude
            for name, pattern in ((shown, p), (f"/{shown}", p), (shown, p.rstrip("/") + "/*"))
        )

    def cannot_open(error: OSError) -> None:
        result.problems.append(f"{shown_name(error.filename)}: could not be opened ({error.strerror})")

    def take(file: Path, shown: str, drupal: bool) -> None:
        try:
            language = language_of(file, links=file == root)
        except OSError as error:
            # Its name does not say it is code, so it only matters when it can be run.
            if os.access(file, os.X_OK) or file == root:
                result.problems.append(f"{shown}: could not be read ({error.strerror})")
            return
        if language in BY_NAME and languages and language not in languages:
            result.left_out[language] += 1
        elif language in BY_NAME:
            full = itself(file) if file == root else file
            work.append((str(full), shown, ("drupal",) if drupal else (), language, all_messages))
        elif language is not None:
            result.skip(language, shown)

    if root.is_file():
        drupal = _inside_drupal(root)
        # The person named this one, so a link is followed here and nowhere else.
        take(root, shown_name(root.name), drupal)
        if not (work or result.unchecked or result.left_out or result.problems):
            result.skip(UNKNOWN, shown_name(root.name))
    else:
        drupal_roots: set[Path] = {root} if _inside_drupal(root) else set()
        for folder, folders, names in os.walk(root, onerror=cannot_open):
            here = Path(folder)
            if here in drupal_roots or here.parent in drupal_roots or _is_drupal(here, names):
                drupal_roots.add(here)
            kept = []
            for name in sorted(folders):
                shown = shown_name((here / name).relative_to(root).as_posix())
                core = name == "core" and _is_drupal_core(here / name)
                if (here / name).is_symlink():
                    result.links.append(shown)
                elif (
                    name.startswith(".")
                    or (name in SKIPPED_FOLDERS and not _is_java_package(root, here, name))
                    or core
                    or left_out(shown)
                ):
                    result.skipped_folders.append(shown)
                else:
                    kept.append(name)
            folders[:] = kept
            for name in sorted(names):
                full = here / name
                shown = shown_name(full.relative_to(root).as_posix())
                suffix = full.suffix.lower()
                if left_out(shown):
                    continue
                try:
                    kind = os.lstat(full).st_mode
                except OSError as error:
                    # The names in this folder can be listed, and nothing in it can be opened.
                    result.problems.append(f"{shown}: could not be read ({error.strerror})")
                    continue
                if stat.S_ISLNK(kind):
                    if suffix in BY_EXTENSION or suffix in UNCHECKED:
                        result.links.append(shown)
                    continue
                if not stat.S_ISREG(kind):
                    continue
                take(full, shown, here in drupal_roots)

    if any(job[2] for job in work):
        result.frameworks.append("Drupal")
    workers = jobs or min(4, os.cpu_count() or 1)
    many = len(work) >= PARALLEL_FROM
    if work and (apart or (many and workers > 1)):
        files = run(_scan_file_apart, work, workers if many else 1, MAX_SECONDS, _lost, _scan_file, until)
    else:
        files = (
            _lost(job, NOT_REACHED) if until is not None and time.monotonic() >= until else _scan_file(job)
            for job in work
        )
    found = 0
    for place, file in enumerate(files):
        found += file.size
        if found > MAX_FOUND:
            # Nothing more can be added, so the files after it are not read either.
            result.problems += [f"{job[1]}: {TOO_MUCH}" for job in work[place:]]
            files.close()
            break
        if file.problem:
            result.problems.append(file.problem)
            continue
        result.languages[file.language] += 1
        result.findings += file.findings
        result.places += file.places
        result.handlers[file.language] += file.handlers
        result.statuses.setdefault(file.language, Counter()).update(file.statuses)
        result.messages += file.messages
        if file.partly_read:
            result.partly_read.append(file.path)
    return result
