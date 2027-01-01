"""Turns the facts of one file into findings."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import replace

from .languages.follow import GIVEN_BY_CALLER, JUDGED_THERE, TWO_PLACES, WRITTEN_BY_CLASS
from .model import CALLER, GOOD, NOT_JUDGED, PROBLEM, FileFacts, Finding, Function, Handler, MessageEntry, Report
from .scoring import POINTS, can_judge, missing_points, shows_raw_error
from .suggested import better_message, message_for_catch
from .words import left_out, lost_cause, shown_to_a_person, silent_catch, switched_off, thrown_again

GENERIC_EXCEPTIONS = {"Exception", "BaseException", "RuntimeError", "ValueError", "TypeError", "ErrorException"}
GENERIC_ERRORS = GENERIC_EXCEPTIONS | {
    "Error", "Throwable", "RuntimeException", "IllegalStateException", "IllegalArgumentException"
}
IN_A_VARIABLE = "Its text comes from a variable or another call, so it cannot be read here."
NOT_READ = {IN_A_VARIABLE, GIVEN_BY_CALLER, WRITTEN_BY_CLASS}
ACCEPTED = "A comment in the code gives a reason for it."

# `throw e;` in C# and C++, where `throw;` raises the same error again.
THROWN_AGAIN = re.compile(r"throw\s+\w+\s*;?")

# The most of a message that is repeated in a report.
MAX_SHOWN = 2000
# Languages whose plainest error is called Error and not Exception.
# The plainest errors of a language beside those that others have as well.
ALSO_GENERIC = {"C#": {"ApplicationException", "SystemException", "InvalidOperationException"},
                "C++": {"exception", "runtime_error", "logic_error"},
                "Objective-C": {"NSError", "NSException"},
                "Ruby": {"StandardError", "ArgumentError"},
                "Rust": {"panic!"},
                "Go": {"error"}}
TO_ERRORS = {"C": "`stderr`", "Go": "`os.Stderr`", "Rust": "`eprintln!`"}
NAMES_ERRORS = {"JavaScript", "TypeScript", "Java", "Kotlin", "Twig", "HTML", "Svelte", "Vue", "YAML"}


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
        if more.get("written_path") == path and more["written_line"] in facts.accepted:
            return None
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
            better = message_for_catch(handler, language)
            problem, suggestion = silent_catch(handler.broad, language, better, handler.source)
            add(
                "silent-catch", "high" if handler.broad else "medium", *where,
                problem, suggestion=suggestion, suggested_message=better,
            )
        elif not any(r.has_cause for r in handler.reports):
            problem, suggestion = lost_cause(language, handler.caught, handler.source)
            for line, source in handler.unchained:
                again = language in ("C#", "C++") and THROWN_AGAIN.fullmatch(source)
                said, how = thrown_again(language, source) if again else (problem, suggestion)
                add(
                    "lost-cause",
                    # Python only drops the cause when told to with `from None`, and Ruby with `cause: nil`.
                    "medium" if language in ("Python", "Ruby") or again else "high",
                    line, source, handler.function, said, suggestion=how, goes_to=CALLER,
                )

    for hidden in facts.suppressions:
        problem, suggestion = hidden.words or switched_off(language, hidden.source)
        add(
            "suppressed-error", "medium", hidden.line, hidden.source, hidden.function, problem, suggestion=suggestion,
        )

    entries: list[tuple[MessageEntry, list[Finding]]] = []
    # The text of each finding whose own line does not hold it.
    elsewhere: dict[int, str] = {}
    dropped = {(f.line, f.source): f for f in findings if f.rule == "lost-cause"}
    generic = GENERIC_ERRORS if language in NAMES_ERRORS else GENERIC_EXCEPTIONS
    generic = generic | ALSO_GENERIC.get(language, set())
    for report in facts.reports:
        written_path, written_line = report.written or ("", None)
        placed = {"written_path": written_path or path, "written_line": written_line} if written_line else {}
        placed["leads_to"] = report.leads_to
        placed["filled"] = [replace(one, path=one.path or path) for one in report.filled]

        def judged(*given, add=add, placed=placed, accepted=report.accepted, **more) -> Finding | None:
            return add(*given, **more, **placed) if not accepted else None

        finding, reason, score, missing = _judge(report, judged, generic, language)
        lost = dropped.get((report.line, report.source))
        if lost is not None:
            # Some errors are shown to a person by the framework that catches them.
            lost.goes_to = report.goes_to
        if lost is not None and can_judge(report):
            lost.suggested_message = finding.suggested_message if finding else better_message(report, language)
        if finding is not None and written_line and report.message:
            elsewhere[id(finding)] = report.message.text
        if not report.listed:
            continue
        about = [f for f in (finding, lost) if f is not None]
        unread = reason in NOT_READ or (reason == TWO_PLACES and report.message and not report.message.literal.strip())
        text = report.message.text.strip()[:MAX_SHOWN] if report.message and not unread else ""
        entry = MessageEntry(
            text=text or None, source=report.source, language=language, path=path, line=report.line,
            function=report.function.name if report.function else "", call=report.call, level=report.level,
            goes_to=report.goes_to, status=PROBLEM if about else NOT_JUDGED if reason else GOOD,
            reason=None if about else reason, score=score, missing=missing,
            **placed,
        )
        entries.append((entry, about))
    _add_fingerprints(findings, elsewhere)
    for entry, about in entries:
        entry.findings = [f.fingerprint for f in about]
    messages = [entry for entry, _ in entries]
    _add_fingerprints(messages, {id(entry): entry.text or "" for entry in messages if entry.written_line})
    return sorted(findings, key=lambda f: f.line), sorted(messages, key=lambda m: m.line)


def _judge(
    report: Report, add, generic: set[str], language: str
) -> tuple[Finding | None, str | None, int | None, list[str]]:
    """The finding about a report, or why there is none to give, with its score and what it lacks."""
    where = (report.line, report.source, report.function)
    if report.reason in (JUDGED_THERE, TWO_PLACES, WRITTEN_BY_CLASS):
        return None, report.reason, None, []
    if report.message is None and report.call.startswith("exit "):
        finding = add(
            "no-message", "medium", *where,
            f"The {'script' if language == 'Shell' else 'program'} stops here with code {report.call[5:]} and says "
            "nothing. Whoever runs it cannot see why.",
            suggestion="Before this line, write what was wrong and what to do next to the error output "
            f"({TO_ERRORS.get(language, '`>&2`')}).",
            goes_to=report.goes_to, score=0,
        )
        return finding, None if finding else ACCEPTED, 0, []
    if report.message is None:
        raised = report.call.rpartition(" ")[2]
        if report.scored and report.call.startswith(("raise ", "throw ", "new ")):
            if raised not in generic:
                return None, "It has no text of its own, only the name of the error.", None, []
            better = better_message(report, language)
            finding = add(
                "no-message", "medium", *where,
                f"An error is raised here without a message. Whoever gets it only sees the name {raised}, and not what "
                "went wrong.",
                suggestion=better or f"Add a message that says {left_out(POINTS, 'and')}.", suggested_message=better,
                goes_to=report.goes_to, score=0,
            )
            return finding, None if finding else ACCEPTED, 0, []
        return None, "Its text is not written in this call.", None, []
    if not report.scored:
        return None, "This text is only a part of the whole message.", None, []
    if shows_raw_error(report):
        technical = any(h.technical for h in report.handler.chain())
        better = better_message(report, language)
        finding = add(
            "raw-error-on-screen", "medium" if technical else "low", *where,
            "The text of the caught error is shown to the person using the program. It is written for "
            "programmers: that person cannot tell what to do, and it can give away details such as names of files.",
            suggestion=shown_to_a_person(better, report.handler.is_logged),
            suggested_message=better, goes_to=report.goes_to,
        )
        return finding, None if finding else ACCEPTED, None, []
    if not can_judge(report):
        return None, report.reason or IN_A_VARIABLE, None, []
    missing = missing_points(report)
    score = 4 - len(missing)
    if score > 2:
        return None, None, score, missing
    better = better_message(report, language)
    finding = add(
        "vague-message" if score <= 1 else "weak-message", "medium" if score <= 1 else "low", *where,
        f'The message is "{report.message.text.strip()[:MAX_SHOWN]}". It does not say {left_out(missing)}.',
        suggestion=better or f"Say {left_out(missing, 'and')}.", suggested_message=better,
        goes_to=report.goes_to, score=score, missing=missing,
    )
    return finding, None if finding else ACCEPTED, score, missing


def _add_fingerprints(items: list[Finding] | list[MessageEntry], elsewhere: dict[int, str]) -> None:
    """Names each one by what it is, not by its line, so moved code keeps its name.

    A text that is written in another place belongs to the name, for it can change while the call does not.
    """
    seen: Counter[str] = Counter()
    seen_without: Counter[str] = Counter()
    seen_vague: Counter[str] = Counter()

    def name(key: str, seen: Counter[str]) -> str:
        seen[key] += 1
        return hashlib.sha256(f"{key}\0{seen[key]}".encode("utf-8", "surrogateescape")).hexdigest()[:20]

    for item in items:
        source = " ".join(item.source.split())
        kind = item.rule if isinstance(item, Finding) else "message"
        key = "\0".join((kind, item.path, item.function, source))
        if isinstance(item, Finding):
            item.old_fingerprint = name(key, seen_without)
        text = elsewhere.get(id(item))
        item.fingerprint = name(f"{key}\0{text}" if text else key, seen)
        if isinstance(item, Finding) and item.rule in ("vague-message", "weak-message"):
            # What its values hold can be known later, and then it lacks less than it did.
            key = "\0".join(("vague-message", item.path, item.function, source))
            item.vague_fingerprint = name(f"{key}\0{text}" if text else key, seen_vague)
