"""Turns the facts of one file into findings."""

from __future__ import annotations

import hashlib
from collections import Counter

from .model import GOOD, NOT_JUDGED, PROBLEM, FileFacts, Finding, Function, Handler, MessageEntry, Report
from .scoring import can_judge, missing_points, shows_raw_error, suggest

GENERIC_EXCEPTIONS = {"Exception", "BaseException", "RuntimeError", "ValueError", "TypeError", "ErrorException"}
GENERIC_ERRORS = GENERIC_EXCEPTIONS | {
    "Error", "Throwable", "RuntimeException", "IllegalStateException", "IllegalArgumentException"
}
IN_A_VARIABLE = "Its text is held in a variable or made by another call."
ACCEPTED = "A comment in the code gives a reason for it."

# The most of a message that is repeated in a report.
MAX_SHOWN = 2000
# Languages whose plainest error is called Error and not Exception.
NAMES_ERRORS = {"JavaScript", "TypeScript", "Java", "Twig", "HTML", "Svelte"}


def _is_silent(handler: Handler) -> bool:
    if handler.reports or handler.raises or handler.uses_error:
        return False
    return handler.empty or handler.broad


def _last_line(line: int, source: str) -> int:
    return line + source.count("\n")


def find(path: str, facts: FileFacts, language: str = "") -> tuple[list[Finding], list[MessageEntry]]:
    """The findings in a file, and every error message in it."""
    findings: list[Finding] = []

    def add(
        rule: str, severity: str, line: int, source: str, function: Function | None, problem: str, **more
    ) -> Finding | None:
        # A catch has been asked about already. A reason inside it may be for one line only.
        if rule != "silent-catch" and not facts.accepted.isdisjoint(range(line, _last_line(line, source) + 1)):
            return None
        findings.append(
            Finding(
                rule, severity, path, line, function.name if function else "", source, problem,
                language=language, **more,
            )
        )
        return findings[-1]

    for handler in facts.handlers:
        where = (handler.line, handler.source, handler.function)
        if _is_silent(handler):
            if handler.accepted or handler.line in facts.accepted:
                continue
            caught = "Every kind of error is" if handler.broad else "This error is"
            add(
                "silent-catch", "high" if handler.broad else "medium", *where,
                f"{caught} caught here and nothing is reported.",
                suggestion="Log it with its cause, pass it on, or add a comment: error-scan: ok <reason>",
            )
        elif not any(r.has_cause for r in handler.reports):
            for line, source in handler.unchained:
                add(
                    "lost-cause",
                    # Python only drops the cause when told to with `from None`.
                    "medium" if language == "Python" else "high",
                    line, source, handler.function,
                    "A new error is raised here and the one that caused it is dropped.",
                    suggestion="Pass the caught error along as the cause of the new one.",
                )

    for hidden in facts.suppressions:
        add(
            "suppressed-error", "medium", hidden.line, hidden.source, hidden.function, hidden.problem,
            suggestion=hidden.suggestion,
        )

    entries: list[tuple[MessageEntry, list[Finding]]] = []
    dropped = {(f.line, f.source): f for f in findings if f.rule == "lost-cause"}
    generic = GENERIC_ERRORS if language in NAMES_ERRORS else GENERIC_EXCEPTIONS
    for report in facts.reports:
        finding, reason, score, missing = _judge(report, add, generic)
        if not report.listed:
            continue
        about = [f for f in (finding, dropped.get((report.line, report.source))) if f is not None]
        text = report.message.text.strip()[:MAX_SHOWN] if report.message and reason != IN_A_VARIABLE else ""
        entry = MessageEntry(
            text=text or None, source=report.source, language=language, path=path, line=report.line,
            function=report.function.name if report.function else "", call=report.call, level=report.level,
            goes_to=report.goes_to, status=PROBLEM if about else NOT_JUDGED if reason else GOOD,
            reason=None if about else reason, score=score, missing=missing,
        )
        entries.append((entry, about))
    _add_fingerprints(findings)
    for entry, about in entries:
        entry.findings = [f.fingerprint for f in about]
    messages = [entry for entry, _ in entries]
    _add_fingerprints(messages)
    return sorted(findings, key=lambda f: f.line), sorted(messages, key=lambda m: m.line)


def _judge(report: Report, add, generic: set[str]) -> tuple[Finding | None, str | None, int | None, list[str]]:
    """The finding about a report, or why there is none to give, with its score and what it lacks."""
    where = (report.line, report.source, report.function)
    if report.message is None and report.call.startswith("exit "):
        finding = add(
            "no-message", "medium", *where, f"The script stops here with code {report.call[5:]} and says nothing.",
            suggestion="Say what was wrong and what to do next, on the error output, before the exit.",
            goes_to=report.goes_to, score=0,
        )
        return finding, None if finding else ACCEPTED, 0, []
    if report.message is None:
        raised = report.call.rpartition(" ")[2]
        if report.scored and report.call.startswith(("raise ", "throw ", "new ")):
            if raised not in generic:
                return None, "It has no text, only the name of its type.", None, []
            finding = add(
                "no-message", "medium", *where, f"{raised} is raised with no message.",
                suggestion=suggest(report), goes_to=report.goes_to, score=0,
            )
            return finding, None if finding else ACCEPTED, 0, []
        return None, "Its text is not in this call.", None, []
    if not report.scored:
        return None, "Its text is only part of what is reported.", None, []
    if shows_raw_error(report):
        technical = any(h.technical for h in report.handler.chain())
        finding = add(
            "raw-error-on-screen", "medium" if technical else "low", *where,
            "The text of a caught error is shown to a person as it is.",
            suggestion=suggest(report), goes_to=report.goes_to,
        )
        return finding, None if finding else ACCEPTED, None, []
    if not can_judge(report):
        return None, IN_A_VARIABLE, None, []
    missing = missing_points(report)
    score = 4 - len(missing)
    if score > 2:
        return None, None, score, missing
    finding = add(
        "vague-message" if score <= 1 else "weak-message", "medium" if score <= 1 else "low", *where,
        f'"{report.message.text.strip()[:MAX_SHOWN]}" does not say {_join(missing)}.',
        suggestion=suggest(report), goes_to=report.goes_to, score=score, missing=missing,
    )
    return finding, None if finding else ACCEPTED, score, missing


def _join(parts: list[str]) -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " or " + parts[-1]


def _add_fingerprints(items: list[Finding] | list[MessageEntry]) -> None:
    """Names each one by what it is, not by its line, so moved code keeps its name."""
    seen: Counter[str] = Counter()
    for item in items:
        source = " ".join(item.source.split())
        kind = item.rule if isinstance(item, Finding) else "message"
        key = "\0".join((kind, item.path, item.function, source))
        seen[key] += 1
        item.fingerprint = hashlib.sha256(f"{key}\0{seen[key]}".encode("utf-8", "surrogateescape")).hexdigest()[:20]
