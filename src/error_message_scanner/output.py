"""Writes a scan result as text or JSON."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict

from .model import CALLER, CONSOLE, GOOD, LOG, NOT_JUDGED, PROBLEM, SCREEN, SEVERITIES, Finding, MessageEntry
from .scan import PLATFORM_LANGUAGE, UNKNOWN, ScanResult

# Raised when a key changes its name or meaning, so a program reading this can tell.
FORMAT_VERSION = 1

# Build servers act on lines such as `::set-env` and `##vso[...]`, which scanned code could hold.
BUILD_COMMAND = re.compile(r"^:(?=:)|#(?=#(?:\[|vso\[|teamcity\[))", re.IGNORECASE)

PLACES = {
    SCREEN: "a person sees it",
    LOG: "a log",
    CALLER: "passed to the calling code",
    CONSOLE: "the console",
}


def clean(text: str, limit: int = 160) -> str:
    """One printable line. Scanned code must not send control codes to a terminal."""
    line = " ".join(text.split())
    line = "".join(c if c.isprintable() else "?" for c in line)
    line = BUILD_COMMAND.sub(lambda sign: sign.group() + " ", line)
    return line if len(line) <= limit else line[: limit - 3] + "..."


def as_text(
    result: ScanResult, findings: list[Finding], known: int, limit: int, where: bool, all_messages: bool = False
) -> str:
    """One part for each language, the one with the most files first, then what is true of the whole scan."""
    lines: list[str] = []
    for language, files in result.languages.most_common():
        mine = [f for f in findings if f.language == language]
        lines += [language, "=" * len(language), ""]
        lines += _finding_list(mine, limit)
        if where:
            lines.append("Every place an error is reported:")
            lines += [
                f"    {clean(p.path)}:{p.line}  {PLACES[p.goes_to]}  {clean(p.call, 80)}"
                for p in result.places
                if p.language == language
            ]
            lines.append("")
        if all_messages:
            lines += _message_list([m for m in result.messages if m.language == language])
        lines += _language_totals(result, language, files, mine)

    if len(result.languages) > 1:
        lines.append(f"All languages: {_files(sum(result.languages.values()))}, findings: {_severities(findings)}")
    if not result.languages:
        lines.append("No code was checked.")
    if known:
        lines.append(f"Already in the baseline, not shown: {known}")
    if result.partly_read:
        lines.append(f"Read only in part, the syntax was not understood or nests too deep: {len(result.partly_read)}")
        lines += [f"    {clean(path)}" for path in result.partly_read[:10]]
    if result.skipped_folders:
        lines.append(f"Folders left out: {len(result.skipped_folders)} (--format json lists them)")
    if result.links:
        lines.append(f"NOT CHECKED, links are not followed: {len(result.links)}")
        lines += [f"    {clean(path)}" for path in result.links[:10]]
    lines += [f"NOT CHECKED: {clean(problem)}" for problem in result.problems]
    lines += [f"Left out by --language: {_files(n, name)}." for name, n in result.left_out.most_common()]
    lines += [_not_read(name, count) for name, count in result.unchecked.most_common()]
    return "\n".join(lines) + "\n"


def _finding_list(findings: list[Finding], limit: int) -> list[str]:
    lines: list[str] = []
    findings = sorted(findings, key=lambda f: (-SEVERITIES.index(f.severity), f.path, f.line))
    for finding in findings[:limit] if limit else findings:
        lines.append(f"{clean(finding.path)}:{finding.line}  {finding.severity}  {finding.rule}")
        lines.append(f"    {clean(finding.problem, 300)}")
        if finding.written_line:
            lines.append(f"    Its text is written in {clean(finding.written_path)}:{finding.written_line}")
        if finding.goes_to:
            lines.append(f"    Goes to: {PLACES[finding.goes_to]}")
        lines.append(f"    Try: {clean(finding.suggestion, 300)}")
        lines.append("")
    if limit and len(findings) > limit:
        lines += [f"{len(findings) - limit} more not shown. Use --limit 0 to see all of them.", ""]
    return lines


def _language_totals(result: ScanResult, language: str, files: int, findings: list[Finding]) -> list[str]:
    lines = [f"{language}: {_files(files)} checked"]
    platforms = _platforms(result, language)
    if platforms:
        lines.append(f"    Platform rules used: {', '.join(platforms)}")
    places = Counter(p.goes_to for p in result.places if p.language == language)
    lines.append(f"    Places that catch an error: {result.handlers[language]}")
    lines.append(f"    Places that report one: {places.total()}")
    lines += [f"        {words}: {places[key]}" for key, words in PLACES.items() if places[key]]
    lines.append(f"    Error messages: {_statuses(result.statuses[language])}")
    lines.append(f"    Findings: {_severities(findings)}")
    return [*lines, ""]


def _platforms(result: ScanResult, language: str) -> list[str]:
    return [name for name in result.frameworks if PLATFORM_LANGUAGE[name] == language]


def _severities(findings: list[Finding]) -> str:
    counts = Counter(f.severity for f in findings)
    return ", ".join(f"{counts[s]} {s}" for s in reversed(SEVERITIES))


def _statuses(counts: Counter) -> str:
    return (
        f"{counts.total()} ({counts[GOOD]} good, {counts[PROBLEM]} with a problem, "
        f"{counts[NOT_JUDGED]} not judged)"
    )


def _files(count: int, language: str = "") -> str:
    return " ".join(part for part in (f"{count:,}", language, "file" if count == 1 else "files") if part)


def _not_read(language: str, count: int) -> str:
    if language == UNKNOWN:
        return f"Not checked: {_files(count)} in a language this scanner does not know."
    return f"Not checked: {_files(count, language)}. This scanner does not read {language} yet."


def _message_list(messages: list[MessageEntry]) -> list[str]:
    lines = ["Every error message:"]
    path = None
    for message in messages:
        if message.path != path:
            path = message.path
            lines.append(f"  {clean(path)}")
        text = f'"{clean(message.text)}"' if message.text else f"({message.reason or 'no text'})"
        lines.append(f"    {message.line}  {message.status}  {clean(message.call, 80)}  {text}")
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
