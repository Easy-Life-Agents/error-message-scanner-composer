"""Writes a scan result as text or JSON."""

from __future__ import annotations

import json
import re
import textwrap
from collections import Counter
from dataclasses import asdict
from itertools import groupby

from .colors import LONGEST, Paint, columns
from .model import CALLER, CONSOLE, GOOD, LOG, NOT_JUDGED, PROBLEM, SCREEN, SEVERITIES, Finding, MessageEntry
from .scan import PLATFORM_LANGUAGE, UNKNOWN, Place, ScanResult
from .words import EXAMPLE, LEVELS, RULES, join

# Raised when a key changes its name or meaning, so a program reading this can tell.
FORMAT_VERSION = 1

# Build servers act on lines such as `::set-env` and `##vso[...]`, which scanned code could hold.
BUILD_COMMAND = re.compile(r"^:(?=:)|#(?=#(?:\[|vso\[|teamcity\[))", re.IGNORECASE)

# Who gets a message.
PLACES = {
    SCREEN: "the person using the program",
    LOG: "whoever reads the log",
    CALLER: "another part of the program, which can show it or log it",
    CONSOLE: "whoever looks at the console",
}
STATUSES = {GOOD: "good", PROBLEM: "with a problem", NOT_JUDGED: "could not be judged"}
# Lines of code shown for one problem.
MAX_LINES = 6
MAX_PATHS = 10
# The rules whose words repeat a text of the code.
GIVES_TEXT = {"vague-message", "weak-message"}
# Those that a good message is an answer to.
NEEDS_WORDS = {"no-message", "raw-error-on-screen", *GIVES_TEXT}
VALUES = "    Each { } stands for a value that your code puts in."
CLOSING = re.compile(r"[)}\]]")


def clean(text: str, limit: int = LONGEST) -> str:
    """One printable line. Scanned code must not send control codes to a terminal."""
    line = " ".join(text.split())
    line = "".join(c if c.isprintable() else "?" for c in line)
    line = BUILD_COMMAND.sub(lambda sign: sign.group() + " ", line)
    return line if len(line) <= limit else line[: limit - 3] + "..."


def as_text(
    result: ScanResult, findings: list[Finding], known: int, limit: int, where: bool, all_messages: bool = False,
    paint: Paint | None = None,
) -> str:
    """One part for each language, the one with the most files first, then what is true of the whole scan."""
    paint = paint or Paint(False)
    unchecked, not_fully = (paint("bold", words) for words in ("NOT CHECKED:", "NOT FULLY CHECKED:"))
    # What a baseline holds back is not in any of the numbers.
    what = "new problem" if known else "problem"
    lines: list[str] = []
    for language, files in result.languages.most_common():
        mine = [f for f in findings if f.language == language]
        lines += [_bar(paint, "part", language, _count(len(mine), what)), ""]
        lines += _finding_list(mine, limit, what, paint)
        if where:
            lines += _place_list([p for p in result.places if p.language == language], paint)
        if all_messages:
            lines += _message_list([m for m in result.messages if m.language == language], paint)
        lines += _language_totals(result, language, files, mine, known, paint)

    whole = _whole_scan(result, findings, known, unchecked, not_fully, paint)
    if whole and result.languages:
        whole = [_bar(paint, "part", "The whole scan"), "", *whole]
    return "\n".join([*lines, *whole]).rstrip("\n") + "\n"


def _bar(paint: Paint, kind: str, name: str, right: str = "") -> str:
    """A line across the report with a name in it, which begins a language, a file or a list."""
    sign = paint.signs[kind]
    end = f" {right} {sign * 2}" if right else ""
    fill = sign * max(3, paint.width - columns(name) - 4 - len(end))
    end = f" {paint('quiet', right)} {paint('line', sign * 2)}" if right else ""
    return f"{paint('line', sign * 2)} {paint('bold', name)} {paint('line', fill)}{end}"


def _whole_scan(
    result: ScanResult, findings: list[Finding], known: int, unchecked: str, not_fully: str, paint: Paint
) -> list[str]:
    lines: list[str] = []
    if len(result.languages) > 1:
        files = _files(sum(result.languages.values()))
        lines += [f"{paint('bold', 'All languages:')} {files} checked. {_problems(findings, known)}", ""]
    if not result.languages:
        lines.append("No code was checked.")
    if findings:
        lines.append(paint("bold", "What the words mean:"))
        lines += [
            paint.part(f"bold {severity}", line, word)
            for severity, (word, meaning) in LEVELS.items() if any(f.severity == severity for f in findings)
            for line in _wrapped(f"{word} (called {severity} in the options): {meaning}.", paint.width)
        ]
        lines.append("")
    if known:
        lines.append(f"Not shown: {_count(known, 'older problem')} that the baseline already has.")
    if result.partly_read:
        lines.append(
            f"{not_fully} {_files(len(result.partly_read))} with code this scanner could not understand. It may "
            "have missed something there:"
        )
        lines += _some(result.partly_read)
    if result.skipped_folders:
        lines.append(
            f"Not checked: {_count(len(result.skipped_folders), 'folder')}. The scanner leaves out hidden folders, "
            "code of others such as vendor and node_modules, and what you name with --exclude. To see which, use "
            "--format json."
        )
    if result.links:
        lines.append(
            f"{unchecked} {_count(len(result.links), 'link')} to a file or folder somewhere else. To check one, scan "
            "the real file or folder:"
        )
        lines += _some(result.links)
    lines += [f"{unchecked} {clean(problem)}" for problem in result.problems]
    lines += [
        f"Not checked: {_files(n, name)}, because --language asks for something else."
        for name, n in result.left_out.most_common()
    ]
    lines += [_not_read(name, count) for name, count in result.unchecked.most_common()]
    return lines


def _finding_list(findings: list[Finding], limit: int, what: str, paint: Paint) -> list[str]:
    """The problems of each file together, the file with the worst one first."""
    findings = sorted(findings, key=lambda f: (-SEVERITIES.index(f.severity), f.path, f.line))
    totals = Counter(f.path for f in findings)
    files: dict[str, list[Finding]] = {}
    for finding in findings[:limit] if limit else findings:
        files.setdefault(finding.path, []).append(finding)
    lines: list[str] = []
    for path, shown in files.items():
        count = _count(totals[path], what)
        some = f"{len(shown):,} of {count}" if len(shown) < totals[path] else count
        lines += [_bar(paint, "file", clean(path), some), ""]
        for finding in shown:
            lines += [*_finding(finding, paint), "", ""]
    if limit and len(findings) > limit:
        lines += [f"{len(findings) - limit:,} more not shown. Use --limit 0 to see all of them.", "", ""]
    return lines


def _finding(finding: Finding, paint: Paint) -> list[str]:
    title, _ = RULES[finding.rule]
    level = paint(f"bold {finding.severity}", LEVELS[finding.severity][0])
    lines = [f"  {level}  {paint('bold', title)}  {paint('quiet', f'line {finding.line}, {finding.rule}')}"]
    lines += ["", *_code(finding, paint), "", *_problem(finding, paint.width)]
    if finding.written_line:
        lines.append(f"    The message is written in {clean(finding.written_path)}, line {finding.written_line}.")
    if finding.goes_to and finding.rule != "raw-error-on-screen":
        lines.append(f"    Who gets it: {PLACES[finding.goes_to]}.")
    lines += ["", *_fix(finding, paint)]
    better = finding.suggested_message
    if ("{" in better and better in finding.suggestion) or (finding.rule in GIVES_TEXT and "{" in finding.problem):
        lines.append(paint("quiet", VALUES))
    return lines


def _code(finding: Finding, paint: Paint) -> list[str]:
    """The code of a finding with its line numbers, set in as it is in the file."""
    first, *rest = finding.source.expandtabs(4).split("\n")
    # The first line comes without the space before it, so the others are moved by what they have in common.
    indents = [len(line) - len(line.lstrip()) for line in rest if line.strip()]
    move = min(indents, default=0)
    if rest and not CLOSING.match(rest[-1].lstrip()):
        move = max(0, move - 4)
    shown = [first, *(line[move:] if line.strip() else "" for line in rest)][:MAX_LINES]
    width = len(str(finding.line + len(shown) - 1))
    code = [" " * min(len(line) - len(line.lstrip()), 40) + clean(line) if line.strip() else "" for line in shown]
    side = paint.signs["code"]
    lines = [
        paint("quiet", f"      {number:>{width}} {side}") + (f" {line}" if line else "")
        for number, line in enumerate(paint.code(finding.language, code), finding.line)
    ]
    if len(rest) >= MAX_LINES:
        more = _count(len(rest) + 1 - MAX_LINES, "more line")
        lines.append(paint("quiet", f"      {'':>{width}} {side}") + f" ... and {more}")
    return lines


def _some(paths: list[str]) -> list[str]:
    more = [f"      ... and {len(paths) - MAX_PATHS:,} more, see --format json"] if len(paths) > MAX_PATHS else []
    return [f"      - {clean(path)}" for path in paths[:MAX_PATHS]] + more


def _wrapped(text: str, width: int, start: str = "    ") -> list[str]:
    """Lines short enough to read, with those after the first set in as far as it is.

    Only for the words of this scanner. A text of the scanned code could be cut so that a part of it looks like a line
    of the report, and has to stay on one line.
    """
    lines = textwrap.wrap(
        clean(text, 900), width - len(start), break_long_words=False, break_on_hyphens=False,
    )
    return [(" " * len(start) if number else start) + clean(line, 900) for number, line in enumerate(lines)]


def _problem(finding: Finding, width: int) -> list[str]:
    message, quote, lacks = finding.problem.rpartition('". It does not say ')
    if not quote:
        return _wrapped(finding.problem, width)
    return [f"    {clean(message, 300)}\".", *_wrapped(f"It does not say {lacks}", width)]


def _fix(finding: Finding, paint: Paint) -> list[str]:
    better = finding.suggested_message
    dot = f"      {paint.signs['way']} "
    if better and finding.suggestion == better:
        return ["    How to fix it, with a message such as this one:", f"{dot}{clean(better, 700)}"]
    ways = finding.suggestion.split("\n")
    both = finding.rule == "raw-error-on-screen"
    lines = [f"    How to fix it{'' if len(ways) == 1 else ', do both of these' if both else ', one of these'}:"]
    for way in ways:
        # A message and an example of code stay on one line, for the same reason, and so that they can be copied.
        if (better and better in way) or "for example: new " in way:
            lines.append(f"{dot}{clean(way, 700)}")
            continue
        # The comment is there to be copied, so it is not cut either.
        words, here, comment = way.partition(" here: ")
        lines += _wrapped(words + here.rstrip(), paint.width, dot)
        if comment:
            fits = len(lines[-1]) + 1 + len(comment) <= paint.width
            lines += [f"{lines.pop()} {paint('comment', comment)}" if fits else f"        {paint('comment', comment)}"]
    if len(ways) == 1 and not better and finding.rule in NEEDS_WORDS:
        lines.append(f"        For example: {EXAMPLE}")
    return lines


def _language_totals(
    result: ScanResult, language: str, files: int, findings: list[Finding], known: int, paint: Paint
) -> list[str]:
    lines = [_bar(paint, "file", f"{language}: {_files(files)} checked"), ""]
    platforms = _platforms(result, language)
    if platforms:
        lines.append(f"    Platform rules used: {', '.join(platforms)}")
    places = Counter(p.goes_to for p in result.places if p.language == language)
    lines.append(f"    {_problems(findings, known)}")
    lines.append(f"    Errors are caught in {_count(result.handlers[language], 'place')}.")
    lines.append(f"    Errors are reported in {_count(places.total(), 'place')}{':' if places else '.'}")
    lines += [f"        {places[key]:,} for {words}" for key, words in PLACES.items() if places[key]]
    counts = result.statuses[language]
    lines.append(f"    {_count(counts.total(), 'error message')}{':' if counts.total() else '.'}")
    lines += [f"        {counts[key]:,} {words}" for key, words in STATUSES.items() if counts[key]]
    return [*lines, "", ""]


def _platforms(result: ScanResult, language: str) -> list[str]:
    return [name for name in result.frameworks if PLATFORM_LANGUAGE[name] == language]


def _problems(findings: list[Finding], known: int) -> str:
    """How many there are. `known` is the number that a baseline holds back."""
    if not findings:
        return "No new problems found." if known else "No problems found."
    counts = Counter(f.severity for f in findings)
    each = join([f"{counts[s]:,} {LEVELS[s][0].lower()}" for s in reversed(SEVERITIES) if counts[s]], "and")
    return f"{_count(len(findings), 'new problem' if known else 'problem')} found: {each}."


def _count(number: int, what: str) -> str:
    return f"{number:,} {what}" if number == 1 else f"{number:,} {what}s"


def _files(count: int, language: str = "") -> str:
    return " ".join(part for part in (f"{count:,}", language, "file" if count == 1 else "files") if part)


def _not_read(language: str, count: int) -> str:
    if language == UNKNOWN:
        return f"Not checked: {_files(count)} in a language this scanner does not know."
    return f"Not checked: {_files(count, language)}. This scanner does not read {language} yet."


# In both lists a word stands before the path. A file can be called "No problems found." or as a line of the report.
def _place_list(places: list[Place], paint: Paint) -> list[str]:
    lines = [_bar(paint, "file", "Every place that reports an error, and who gets the message"), ""]
    for path, here in groupby(places, key=lambda place: place.path):
        lines.append(f"  In {paint('bold', clean(path))}:")
        lines += [f"    line {place.line}: {clean(place.call, 80)}, for {PLACES[place.goes_to]}" for place in here]
        lines.append("")
    return [*lines, ""] if places else []


def _message_list(messages: list[MessageEntry], paint: Paint) -> list[str]:
    lines = [_bar(paint, "file", "Every error message"), ""]
    for path, here in groupby(messages, key=lambda message: message.path):
        lines.append(f"  In {paint('bold', clean(path))}:")
        for message in here:
            text = f'"{clean(message.text)}"' if message.text else f"({message.reason or 'no text'})"
            lines.append(f"    line {message.line}, {STATUSES[message.status]}: {clean(message.call, 80)}  {text}")
        lines.append("")
    return [*lines, ""] if messages else []


def _language(result: ScanResult, language: str, files: int, findings: list[Finding]) -> dict:
    severities = Counter(f.severity for f in findings if f.language == language)
    statuses = result.statuses[language]
    return {
        "name": language,
        "files": files,
        "platforms": _platforms(result, language),
        "catches": result.handlers[language],
        "findings": {s: severities[s] for s in reversed(SEVERITIES)},
        "messages": {s: statuses[s] for s in (GOOD, PROBLEM, NOT_JUDGED)},
    }


def as_json(result: ScanResult, findings: list[Finding], known: int, all_messages: bool = False) -> str:
    text = json.dumps(
        {
            "format_version": FORMAT_VERSION,
            "findings": [asdict(f) for f in findings],
            # What each kind of finding is, said once.
            "rules": {
                rule: {"title": title, "meaning": meaning}
                for rule, (title, meaning) in RULES.items() if any(f.rule == rule for f in findings)
            },
            "in_baseline": known,
            "reported_at": [asdict(p) for p in result.places],
            **({"messages": [asdict(m) for m in result.messages]} if all_messages else {}),
            "languages": [_language(result, n, c, findings) for n, c in result.languages.most_common()],
            "languages_left_out": dict(result.left_out),
            "languages_not_supported": [
                {"name": n, "files": c, "examples": result.unchecked_examples[n]}
                for n, c in result.unchecked.most_common()
            ],
            "files_checked": dict(result.languages),
            "platforms": result.frameworks,
            "catches": result.handlers.total(),
            "messages_not_judged": result.not_judged,
            "not_checked": dict(result.unchecked),
            "partly_read": result.partly_read,
            "folders_left_out": result.skipped_folders,
            "links_not_followed": result.links,
            "problems": result.problems,
        },
        indent=2,
    )
    # Some build servers look for `##[` and `##vso[` anywhere in a line. A `#` only stands inside a text here.
    return text.replace("#", "\\u0023") + "\n"
