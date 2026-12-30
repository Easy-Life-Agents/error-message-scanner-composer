"""Finds the files, picks the packs for each one and scans them."""

from __future__ import annotations

import fnmatch
import json
import os
import re
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from .findings import find
from .languages import BY_EXTENSION, PACKS
from .model import NOT_JUDGED, Finding, MessageEntry
from .rules import load_rules

SKIPPED_FOLDERS = {
    "venv", "env", "node_modules", "vendor", "bower_components", "__pycache__",
    "site-packages", "dist", "build", "contrib",
}
PACKAGE_NAMES = {"build", "contrib", "dist", "env", "vendor"}
# Code this version has no pack for. Named in the report, never passed over.
UNCHECKED = {
    ".ts": "TypeScript",
    ".tsx": "TypeScript", ".vue": "Vue", ".kt": "Kotlin", ".cs": "C#", ".go": "Go",
    ".rb": "Ruby", ".rs": "Rust", ".swift": "Swift", ".c": "C", ".h": "C", ".cc": "C++", ".cpp": "C++",
    ".hpp": "C++", ".scala": "Scala", ".pl": "Perl", ".sh": "Shell", ".ps1": "PowerShell", ".html": "HTML",
    ".htm": "HTML", ".svelte": "Svelte", ".dart": "Dart", ".lua": "Lua", ".groovy": "Groovy",
    ".ex": "Elixir", ".exs": "Elixir", ".erl": "Erlang", ".clj": "Clojure", ".fs": "F#", ".vb": "Visual Basic",
    ".m": "Objective-C", ".mm": "Objective-C", ".r": "R", ".jl": "Julia", ".pyx": "Cython", ".bash": "Shell",
    ".zsh": "Shell", ".psm1": "PowerShell", ".bat": "Batch", ".cmd": "Batch", ".sql": "SQL", ".asp": "ASP",
    ".aspx": "ASP.NET", ".cshtml": "Razor", ".jsp": "JSP", ".cfm": "ColdFusion",
}
UNKNOWN = "unknown"
# Programs named on the first line of a script.
INTERPRETERS = {
    "sh": "Shell", "bash": "Shell", "zsh": "Shell", "dash": "Shell", "ksh": "Shell", "node": "JavaScript",
    "deno": "TypeScript", "ruby": "Ruby", "perl": "Perl", "pwsh": "PowerShell", "lua": "Lua", "groovy": "Groovy",
    "Rscript": "R", "julia": "Julia", "python": "Python", "pypy": "Python", "php": "PHP",
}
EXAMPLES = 5
MAX_BYTES = 2_000_000
PARALLEL_FROM = 200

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


def language_of(file: Path) -> str | None:
    """The language of a file, from its extension or its first line. None when it is not code."""
    suffix = file.suffix.lower()
    if suffix in BY_EXTENSION:
        return BY_EXTENSION[suffix].name
    if suffix in UNCHECKED:
        return UNCHECKED[suffix]
    with file.open("rb") as opened:
        first = opened.read(200).split(b"\n")[0].decode("utf-8", "replace")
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
    facts = pack.read(source, _rules((*extra, pack.rule_pack)))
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


def _scan_file(job: Job) -> FileResult:
    full, shown, frameworks, language, keep_messages = job
    try:
        if os.path.getsize(full) > MAX_BYTES:
            return FileResult(shown, problem=f"{shown}: larger than {MAX_BYTES:,} bytes")
        result = scan_source(shown, Path(full).read_bytes(), frameworks, language)
        if not keep_messages:
            result.messages = []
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
        data = json.loads((folder / "composer.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):  # error-scan: ok an unreadable composer.json only means no Drupal clue here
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
    languages: list[str] | None = None,
) -> ScanResult:
    """Scans a folder or one file. The code scanned is read and never run.

    `languages` keeps only the languages named, and None keeps them all.
    """
    result = ScanResult()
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
        result.problems.append(f"{error.filename}: could not be opened ({error.strerror})")

    def take(file: Path, shown: str, drupal: bool) -> None:
        try:
            language = language_of(file)
        except OSError as error:
            # Its name does not say it is code, so it only matters when it can be run.
            if os.access(file, os.X_OK) or file == root:
                result.problems.append(f"{shown}: could not be read ({error.strerror})")
            return
        if language in BY_NAME and languages and language not in languages:
            result.left_out[language] += 1
        elif language in BY_NAME:
            work.append((str(file), shown, ("drupal",) if drupal else (), language, all_messages))
        elif language is not None:
            result.skip(language, shown)

    if root.is_file():
        drupal = _inside_drupal(root)
        take(root, root.name, drupal)
        if not (work or result.unchecked or result.left_out or result.problems):
            result.skip(UNKNOWN, root.name)
    else:
        drupal_roots: set[Path] = {root} if _inside_drupal(root) else set()
        for folder, folders, names in os.walk(root, onerror=cannot_open):
            here = Path(folder)
            if here in drupal_roots or here.parent in drupal_roots or _is_drupal(here, names):
                drupal_roots.add(here)
            kept = []
            for name in sorted(folders):
                shown = (here / name).relative_to(root).as_posix()
                core = name == "core" and (here / name / "lib" / "Drupal.php").is_file()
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
                shown = full.relative_to(root).as_posix()
                suffix = full.suffix.lower()
                if left_out(shown):
                    continue
                if full.is_symlink():
                    if suffix in BY_EXTENSION or suffix in UNCHECKED:
                        result.links.append(shown)
                    continue
                if not full.is_file():
                    continue
                take(full, shown, here in drupal_roots)

    if any(job[2] for job in work):
        result.frameworks.append("Drupal")
    workers = jobs or min(4, os.cpu_count() or 1)
    if workers > 1 and len(work) >= PARALLEL_FROM:
        with ProcessPoolExecutor(workers) as pool:
            files = list(pool.map(_scan_file, work, chunksize=16))
    else:
        files = [_scan_file(job) for job in work]
    for file in files:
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
