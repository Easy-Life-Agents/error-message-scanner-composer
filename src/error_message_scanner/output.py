"""Writes a scan result as text or JSON."""

from __future__ import annotations

import json
import re
import textwrap
from collections import Counter
from dataclasses import asdict

from .colors import LONGEST, Paint
from .model import CALLER, CONSOLE, GOOD, LOG, NOT_JUDGED, PROBLEM, SCREEN, SEVERITIES, Finding, MessageEntry
from .scan import PLATFORM_LANGUAGE, UNKNOWN, ScanResult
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
STATUS_STYLES = {GOOD: "good", PROBLEM: "medium", NOT_JUDGED: "quiet"}
# Lines of code shown for one problem.
MAX_LINES = 6
MAX_PATHS = 10
# The rules whose words repeat a text of the code.
GIVES_TEXT = {"vague-message", "weak-message"}
WIDTH = 100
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
    color: bool = False,
) -> str:
    """One part for each language, the one with the most files first, then what is true of the whole scan."""
    paint = Paint(color)
    unchecked, not_fully = (paint("bold medium", words) for words in ("NOT CHECKED:", "NOT FULLY CHECKED:"))
    lines: list[str] = []
    for language, files in result.languages.most_common():
        mine = [f for f in findings if f.language == language]
        lines += [paint("bold", language), paint("quiet", "=" * len(language)), ""]
        lines += _finding_list(mine, limit, paint)
        if where:
            lines.append(paint("bold", "Every place that reports an error, and who gets the message:"))
            lines += [
                f"    {clean(p.path)}, line {p.line}: {clean(p.call, 80)}, for {PLACES[p.goes_to]}"
                for p in result.places
                if p.language == language
            ]
            lines.append("")
        if all_messages:
            lines += _message_list([m for m in result.messages if m.language == language], paint)
        lines += _language_totals(result, language, files, mine, known, paint)

    if len(result.languages) > 1:
        files = _files(sum(result.languages.values()))
        lines.append(f"{paint('bold', 'All languages:')} {files} checked. {_problems(findings, known)}")
    if not result.languages:
        lines.append("No code was checked.")
    if findings:
        lines += [*([""] if lines[-1] else []), paint("bold", "What the words mean:")]
        lines += [
            paint.part(f"bold {severity}", line, word)
            for severity, (word, meaning) in LEVELS.items() if any(f.severity == severity for f in findings)
            for line in _wrapped(f"{word} (called {severity} in the options): {meaning}.")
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
    return "\n".join(lines) + "\n"


def _finding_list(findings: list[Finding], limit: int, paint: Paint) -> list[str]:
    lines: list[str] = []
    findings = sorted(findings, key=lambda f: (-SEVERITIES.index(f.severity), f.path, f.line))
    for finding in findings[:limit] if limit else findings:
        title, _ = RULES[finding.rule]
        place = paint("bold", f"{clean(finding.path)}, line {finding.line}")
        level = paint(f"bold {finding.severity}", LEVELS[finding.severity][0])
        lines.append(f"{place}   {level}   {title} {paint('quiet', f'({finding.rule})')}")
        lines += ["", *_code(finding, paint), "", *_problem(finding, paint)]
        if finding.written_line:
            lines.append(f"    The message is written in {clean(finding.written_path)}, line {finding.written_line}.")
        if finding.goes_to and finding.rule != "raw-error-on-screen":
            lines.append(f"    Who gets it: {PLACES[finding.goes_to]}.")
        lines += ["", *_fix(finding, paint)]
        better = finding.suggested_message
        if ("{" in better and better in finding.suggestion) or (finding.rule in GIVES_TEXT and "{" in finding.problem):
            lines.append(paint("quiet", VALUES))
        lines.append("")
    if limit and len(findings) > limit:
        lines += [f"{len(findings) - limit} more not shown. Use --limit 0 to see all of them.", ""]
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
    lines = [
        paint("quiet", f"    {number:>{width}} |") + (f" {line}" if line else "")
        for number, line in enumerate(paint.code(finding.language, code), finding.line)
    ]
    if len(rest) >= MAX_LINES:
        more = _count(len(rest) + 1 - MAX_LINES, "more line")
        lines.append(paint("quiet", f"    {'':>{width}} |") + f" ... and {more}")
    return lines


def _some(paths: list[str]) -> list[str]:
    more = [f"    ... and {len(paths) - MAX_PATHS:,} more, see --format json"] if len(paths) > MAX_PATHS else []
    return [f"    {clean(path)}" for path in paths[:MAX_PATHS]] + more


def _wrapped(text: str, start: str = "    ") -> list[str]:
    """Lines short enough to read, with those after the first set in as far as it is.

    Only for the words of this scanner. A text of the scanned code could be cut so that a part of it looks like a line
    of the report, and has to stay on one line.
    """
    lines = textwrap.wrap(
        clean(text, 900), WIDTH - len(start), break_long_words=False, break_on_hyphens=False,
    )
    return [(" " * len(start) if number else start) + clean(line, 900) for number, line in enumerate(lines)]


def _problem(finding: Finding, paint: Paint) -> list[str]:
    message, quote, lacks = finding.problem.rpartition('". It does not say ')
    if not quote:
        return _wrapped(finding.problem)
    message = f"{clean(message, 300)}\""
    shown = paint.part("text", message, message[message.index('"'):])
    return [f"    {shown}.", *_wrapped(f"It does not say {lacks}")]


def _fix(finding: Finding, paint: Paint) -> list[str]:
    better = finding.suggested_message

    def heading(words: str) -> str:
        return "    " + paint("good", words)

    if better and finding.suggestion == better:
        shown = paint("text", clean(better, 700))
        return [heading("To fix it, write a message such as this one:"), f"      {shown}"]
    ways = finding.suggestion.split("\n")
    if finding.rule == "raw-error-on-screen" and (better or len(ways) > 1):
        shown = [paint.part("text", f"      - {clean(way, 700)}", clean(better, 700)) for way in ways]
        return [heading("To fix it, do both of these:" if len(ways) > 1 else "To fix it:"), *shown]
    if len(ways) > 1:
        lines = [heading("To fix it, do one of these:")]
        for way in ways:
            # A message and an example of code stay on one line, for the same reason, and so that they can be copied.
            whole = (better and better in way) or "for example: new " in way
            if whole:
                lines.append(paint.part("text", f"      - {clean(way, 700)}", clean(better, 700)))
            else:
                lines += [paint.reason(line) for line in _wrapped(way, "      - ")]
        return lines
    lines = [heading("To fix it:"), *_wrapped(finding.suggestion, "      ")]
    if finding.rule in ("no-message", "vague-message", "weak-message", "raw-error-on-screen"):
        lines += [heading("An example of a good message:"), f"      {paint('text', EXAMPLE)}"]
    return lines


def _language_totals(
    result: ScanResult, language: str, files: int, findings: list[Finding], known: int, paint: Paint
) -> list[str]:
    lines = [paint("bold", f"{language}: {_files(files)} checked")]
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
    return [*lines, ""]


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


def _message_list(messages: list[MessageEntry], paint: Paint) -> list[str]:
    lines = [paint("bold", "Every error message:")]
    path = None
    for message in messages:
        if message.path != path:
            path = message.path
            lines.append(f"  {paint('bold', clean(path))}")
        if message.text:
            text = paint("text", f'"{clean(message.text)}"')
        else:
            text = f"({message.reason or 'no text'})"
        status = paint(STATUS_STYLES[message.status], STATUSES[message.status])
        lines.append(f"    line {message.line}, {status}: {clean(message.call, 80)}  {text}")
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
