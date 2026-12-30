from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from . import __version__, baseline, output
from .model import SEVERITIES
from .scan import BY_NAME, ScanResult, scan


def _count(text: str) -> int:
    number = int(text)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def _language(text: str) -> str:
    names = {name.lower(): name for name in BY_NAME}
    if text.lower() not in names:
        raise argparse.ArgumentTypeError(f"{text} is not read yet, choose from {', '.join(sorted(BY_NAME))}")
    return names[text.lower()]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="error-message-scanner",
        description="Finds hidden errors and vague error messages. The code is read and never run or changed.",
        epilog="Exit codes: 0 nothing to fix, 1 findings at or above --fail-on, 2 the scan could not finish.",
    )
    parser.add_argument("path", type=Path, help="the folder or file to scan")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--where", action="store_true", help="also list every place an error is reported")
    parser.add_argument("--all-messages", action="store_true", help="list every error message, good ones too")
    parser.add_argument(
        "--language", type=_language, action="append", metavar="NAME",
        help="check only this language, such as PHP; may be repeated",
    )
    parser.add_argument(
        "--limit", type=_count, default=50, help="findings to show as text for each language, 0 for all (50)"
    )
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="PATTERN",
        help="leave out paths matching this pattern, such as 'tests' or '*/test_*.py'; may be repeated",
    )
    parser.add_argument("--baseline", type=Path, metavar="FILE", help="show only findings not in this file")
    parser.add_argument("--write-baseline", type=Path, metavar="FILE", help="record today's findings and stop")
    parser.add_argument(
        "--fail-on", choices=(*SEVERITIES, "never"), default="medium", help="exit with 1 from here up (medium)"
    )
    parser.add_argument(
        "--allow-partial", action="store_true", help="do not exit with 2 for files whose syntax was not understood"
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            # Scanned code can hold characters this console cannot show.
            stream.reconfigure(errors="replace")
    options = _parser().parse_args(argv)
    if not options.path.exists():
        print(f"There is nothing at {options.path}. Check the path and try again.", file=sys.stderr)
        return 2

    def unfinished(result: ScanResult) -> bool:
        return bool(result.problems or result.nothing_read or (result.partly_read and not options.allow_partial))

    try:
        known = baseline.read(options.baseline) if options.baseline else set()
        result = scan(
            options.path, options.exclude, all_messages=options.all_messages, languages=options.language
        )
        if options.write_baseline:
            baseline.write(options.write_baseline, result.findings)
            print(f"Recorded {len(result.findings)} findings in {options.write_baseline}.")
            for problem in result.problems:
                print(f"NOT CHECKED: {output.clean(problem)}", file=sys.stderr)
            for path in result.partly_read:
                shown = output.clean(path)
                print(f"Read only in part, the syntax was not understood or nests too deep: {shown}", file=sys.stderr)
            if result.nothing_read:
                print("No code was checked: none of it is in a language asked for and read here.", file=sys.stderr)
            return 2 if unfinished(result) else 0
    except baseline.BaselineError as error:
        print(error, file=sys.stderr)
        return 2
    new = [f for f in result.findings if f.fingerprint not in known]
    hidden = len(result.findings) - len(new)
    if options.format == "json":
        text = output.as_json(result, new, hidden, options.all_messages)
    else:
        text = output.as_text(result, new, hidden, options.limit, options.where, options.all_messages)
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:  # error-scan: ok the reader, such as head, closed the pipe on purpose
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    if unfinished(result):
        return 2
    if options.fail_on == "never":
        return 0
    floor = SEVERITIES.index(options.fail_on)
    return int(any(SEVERITIES.index(f.severity) >= floor for f in new))
