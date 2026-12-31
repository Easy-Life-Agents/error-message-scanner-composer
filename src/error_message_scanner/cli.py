from __future__ import annotations

import argparse
import os
import re
import signal
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from . import __version__, baseline, colors, output
from .changed import ChangedError
from .find import MOST_LOOKED_FOR, look, place_of
from .kept import KeptError
from .model import SEVERITIES
from .scan import BY_NAME, MAX_SCAN_SECONDS, ScanResult, scan
from .search import MOST_WANTED, Search
from .workers import end_with_parent

# What is read from another program, in bytes.
MOST_READ = 1_000_000
# Set by the Composer package's launcher, which cannot pass a signal on.
END_WITH_PARENT = "ERROR_MESSAGE_SCANNER_ENDS_WITH_PARENT"


def _count(text: str) -> int:
    if not (text.isascii() and text.isdigit() and len(text) < 10):
        raise argparse.ArgumentTypeError(f"{output.clean(text, 40)!r} is not a whole number of 0 or more")
    return int(text)


def _language(text: str) -> str:
    names = {name.lower(): name for name in BY_NAME}
    if text.lower() not in names:
        raise argparse.ArgumentTypeError(f"{text} is not read yet, choose from {', '.join(sorted(BY_NAME))}")
    return names[text.lower()]


class _Parser(argparse.ArgumentParser):
    """Says what is wrong with a command in one sentence, without the list of all the options."""

    def error(self, message: str) -> None:
        if message.endswith("are required: path"):
            message = "Say which folder or file to scan, for example: error-message-scanner src"
        message = message.removeprefix("argument ")
        message = message.replace("expected one argument", "a value has to follow this option")
        message = output.clean(re.sub(r"^unrecognized arguments:", "Not an option of this scanner:", message), 400)
        self.exit(2, f"{message}\nNothing was scanned. To see every option: error-message-scanner --help\n")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="error-message-scanner",
        description="Finds hidden errors and vague error messages. The code is read and never run or changed.",
        epilog="When it ends, the exit code tells a build what happened. 0: nothing to fix. 1: there are problems, see "
        "--fail-on. 2: not everything could be checked, and the report says why.",
    )
    parser.add_argument(
        "path", type=Path, nargs="+", help="the folder or file to scan; a search can have several of them"
    )
    parser.add_argument(
        "--find", action="append", default=[], metavar="TEXT",
        help="show where this message comes from, instead of the problems: a line of a log or any part of it; may be "
        "repeated, and - reads the lines from another program",
    )
    parser.add_argument(
        "--find-at", action="append", default=[], metavar="FILE:LINE",
        help="show what is reported at this place, as a log or an error names it; may be repeated",
    )
    parser.add_argument(
        "--format", choices=("text", "json", "short"), default="text",
        help="text is for reading, short is one line for each problem, and json is for another program (text)",
    )
    parser.add_argument(
        "--color", choices=("auto", "always", "never"), default="auto",
        help="color the text: auto does so in a terminal and not in a file or in the log of a build (auto)",
    )
    # The report says so without being asked. A build that still gives this option goes on working.
    parser.add_argument("--where", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--all-messages", action="store_true", help="also list every error message, good ones too")
    parser.add_argument(
        "--language", type=_language, action="append", metavar="NAME",
        help="check only this language, such as PHP; may be repeated",
    )
    parser.add_argument(
        "--limit", type=_count, default=50,
        help="how many problems to show for each language, or places for each search, 0 for all (50)",
    )
    parser.add_argument(
        "--exclude", action="append", default=[], metavar="PATTERN",
        help="leave out paths matching this pattern, such as 'tests' or '*/test_*.py'; may be repeated",
    )
    parser.add_argument(
        "--baseline", type=Path, metavar="FILE", help="show only the problems that are not in this file"
    )
    parser.add_argument(
        "--write-baseline", type=Path, metavar="FILE",
        help="save the problems of today in this file, so that --baseline can leave them out later",
    )
    parser.add_argument(
        "--fail-on", choices=(*SEVERITIES, "never"),
        help="how bad a problem has to be for exit code 1: low is minor, medium is important, high is serious (medium)",
    )
    parser.add_argument(
        "--allow-partial", action="store_true",
        help="do not give exit code 2 for a file with code this scanner could not understand",
    )
    parser.add_argument(
        "--changed-since", metavar="COMMIT",
        help="show only the problems in files that changed since this Git commit, branch or tag",
    )
    parser.add_argument(
        "--cache", type=Path, metavar="FOLDER",
        help="keep what was found in this folder, so that the next scan only takes apart what changed; it has to be "
        "outside the project, and holds pieces of the code",
    )
    parser.add_argument(
        "--rounds", type=_count, metavar="N",
        help="how often to go on into other files to follow a message, 0 for not at all (until nothing new is found)",
    )
    parser.add_argument(
        "--time-limit", type=_count, default=MAX_SCAN_SECONDS, metavar="SECONDS",
        help="stop after this many seconds and name the files not reached, 0 for no limit "
        f"({MAX_SCAN_SECONDS})",
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def _why_not_there(path: Path) -> str:
    """What is wrong with the path to scan, or an empty text."""
    shown = output.clean(str(path))
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return f"There is nothing at {shown}. Check the path and try again."
    except (OSError, ValueError) as error:
        why = getattr(error, "strerror", None) or error
        return f"{shown} could not be opened: {why}. Check that you may read it and the folders above it."
    return ""


def _drop_output() -> None:
    """Python writes what is left of the output when it ends, which would fail once more."""
    with open(os.devnull, "w") as nowhere:
        os.dup2(nowhere.fileno(), sys.stdout.fileno())


def _write(text: str) -> bool:
    """Writes the report. False when it could not be written, which has then been said."""
    if sys.stdout is None:
        print("The report could not be written: the output is closed.", file=sys.stderr)
        return False
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:  # error-scan: ok the reader, such as head, closed the pipe on purpose
        _drop_output()
    except OSError as error:
        _drop_output()
        why = f"The report could not be written: {error.strerror}. Free some space or write it elsewhere."
        print(why, file=sys.stderr)
        return False
    return True


def _stop(*_: object) -> None:
    raise KeyboardInterrupt


@contextmanager
def _stopped_by_signals() -> Iterator[None]:
    """Ends the scan as Ctrl-C does when it is told to stop, with code 2 and no worker left behind."""
    before = {}
    if threading.current_thread() is threading.main_thread():
        if os.environ.get(END_WITH_PARENT) and hasattr(signal, "SIGTERM"):
            end_with_parent(signal.SIGTERM)
        for name in ("SIGTERM", "SIGHUP"):
            sign = getattr(signal, name, None)
            # `nohup` has a program pass over SIGHUP.
            if sign is not None and signal.getsignal(sign) == signal.SIG_DFL:
                before[sign] = signal.signal(sign, _stop)
    try:
        yield
    finally:
        for sign, kept in before.items():
            signal.signal(sign, kept)


def main(argv: list[str] | None = None) -> int:
    """Runs one scan. Code 1 means findings, so a fault in here must not end with it."""
    try:
        with _stopped_by_signals():
            return _main(argv)
    except SystemExit:
        # The help and the version are printed by then, which can fail as any output can.
        if not _write(""):
            return 2
        raise
    except KeyboardInterrupt:
        print("The scan was stopped before it finished.", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - said to the person, with the code for a scan that did not finish
        fault = output.clean(f"{type(error).__name__}: {error}".rstrip(": "))
        print(
            f"The scan could not finish because of a fault in the scanner ({fault}). "
            "Try --exclude to leave out the folder it happened in.",
            file=sys.stderr,
        )
        return 2


def _wanted(parser: _Parser, options: argparse.Namespace) -> tuple[list[str], list[tuple[str, int]]]:
    """What to look for, each once. A text of `-` stands for the lines that another program gives."""
    texts: list[str] = []
    for text in options.find:
        if text != "-":
            texts.append(text)
            continue
        if sys.stdin is None:
            parser.error("--find - reads what to look for from another program, and there is nothing to read.")
        # Bytes, as a log can hold anything.
        given = sys.stdin.buffer.read(MOST_READ + 1)
        if len(given) > MOST_READ:
            parser.error("What --find - was given is too long. Give the lines that matter, for example with tail.")
        texts += given.decode("utf-8", "replace").splitlines()
    texts = list(dict.fromkeys(text.strip() for text in texts if text.strip()))
    places = []
    for text in options.find_at:
        place = place_of(text)
        if place is None:
            shown = output.clean(text, 80)
            parser.error(f"--find-at needs a file and a line, as in src/order.php:42, and not {shown!r}")
        places.append(place)
    places = list(dict.fromkeys(places))
    if any(len(text) > MOST_WANTED for text in texts):
        parser.error(f"A text to look for can have {MOST_WANTED:,} characters. Give the part with the message.")
    if not texts and not places:
        parser.error("--find was given no text to look for.")
    if len(texts) + len(places) > MOST_LOOKED_FOR:
        parser.error(
            f"{len(texts) + len(places):,} things to look for are too many, the most is {MOST_LOOKED_FOR}. "
            "For a log, give its last lines, for example with tail."
        )
    return texts, places


def _find(parser: _Parser, options: argparse.Namespace) -> int:
    """Shows where messages come from. Code 0 also when there is nothing, as that is an answer."""
    for name in ("baseline", "write_baseline", "all_messages", "fail_on", "changed_since"):
        if getattr(options, name):
            parser.error(f"--{name.replace('_', '-')} is for a scan and cannot be used in a search.")
    texts, places = _wanted(parser, options)

    def one_folder(folder: Path, search: Search, seconds: float) -> ScanResult:
        return scan(
            folder, options.exclude, languages=options.language, apart=True, seconds=seconds, search=search,
            rounds=options.rounds, cache=options.cache,
        )

    try:
        answer = look(options.path, texts, places, one_folder, options.limit, options.time_limit)
    except KeptError as error:
        print(output.clean(str(error), 400), file=sys.stderr)
        return 2
    unfinished = answer.problems or answer.nothing_read or any(
        result.problems or (result.partly_read and not options.allow_partial) for result in answer.results
    )
    notes: list[str] = []
    if options.format == "json":
        text = output.found_as_json(answer)
    elif options.format == "short":
        text, notes = output.found_as_short(answer)
    else:
        text = output.found_as_text(
            answer, colors.Paint(colors.wanted(options.color), colors.drawn(), colors.width())
        )
        if unfinished:
            why = "Not everything could be checked, so this ends with exit code 2. The lines above say why."
            text += "\n" + "\n".join(output.wrapped(why, colors.width(), "")) + "\n"
    return 2 if not _write_with(text, notes) or unfinished else 0


def _write_with(text: str, notes: list[str]) -> bool:
    """Writes a report, and then what else there is to say, where a program that reads the report does not get it."""
    written = _write(text)
    if notes:
        print("\n".join(notes), file=sys.stderr)
    return written


def _main(argv: list[str] | None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            # Scanned code can hold characters this console cannot show.
            stream.reconfigure(errors="replace")
    parser = _parser()
    # Folders may stand before and after the options.
    options = parser.parse_intermixed_args(argv)
    search = bool(options.find or options.find_at)
    if len(options.path) > 1 and not search:
        parser.error(
            f"Only one folder can be scanned at a time, and there is a second one: {options.path[1]}. "
            "A search with --find or --find-at can have several."
        )
    for path in options.path:
        if wrong := _why_not_there(path):
            print(wrong, file=sys.stderr)
            return 2
    if search:
        return _find(parser, options)
    options.path = options.path[0]

    if options.format == "short" and options.all_messages:
        parser.error("--all-messages has no short form. Use it with --format text or json.")
    if options.write_baseline and (options.changed_since or options.rounds is not None):
        parser.error("--write-baseline saves all problems, so it cannot be used with --changed-since or --rounds.")
    if options.changed_since == "":
        parser.error("--changed-since was given no commit.")
    if options.where:
        print("--where is no longer needed: the report always says who gets a message.", file=sys.stderr)

    def unfinished(result: ScanResult) -> bool:
        return bool(result.problems or result.nothing_read or (result.partly_read and not options.allow_partial))

    try:
        known = baseline.read(options.baseline) if options.baseline else None
        result = scan(
            options.path, options.exclude, all_messages=options.all_messages, languages=options.language, apart=True,
            seconds=options.time_limit, rounds=options.rounds, changed_since=options.changed_since or "",
            cache=options.cache,
        )
        if options.write_baseline:
            baseline.write(options.write_baseline, result.findings, options.path)
            written = _write(
                f"Saved the problems of today, {len(result.findings):,} in all, in "
                f"{output.clean(str(options.write_baseline))}.\nFrom now on, add --baseline with that file to see only "
                "new ones.\n"
            )
            for problem in result.problems:
                print(f"NOT CHECKED: {output.clean(problem)}", file=sys.stderr)
            for path in result.partly_read:
                shown = output.clean(path)
                print(f"NOT FULLY CHECKED: {shown} has code this scanner could not understand.", file=sys.stderr)
            for line in output.unused(result, colors.WIDTH):
                print(line, file=sys.stderr)
            if result.nothing_read:
                print(
                    "No code was checked: none of it is in a language this scanner reads and was asked for.",
                    file=sys.stderr,
                )
            return 2 if unfinished(result) or not written else 0
    except baseline.BaselineError as error:
        print(error, file=sys.stderr)
        return 2
    except (ChangedError, KeptError) as error:
        print(output.clean(str(error), 400), file=sys.stderr)
        return 2
    new = [f for f in result.findings if known is None or not known.has(f)]
    hidden = len(result.findings) - len(new)
    notes: list[str] = []
    if options.format == "json":
        text = output.as_json(result, new, hidden, options.all_messages)
    elif options.format == "short":
        text, notes = output.as_short(result, new, hidden, options.limit, str(options.path))
    else:
        text = output.as_text(
            result, new, hidden, options.limit, options.all_messages,
            colors.Paint(colors.wanted(options.color), colors.drawn(), colors.width()),
        )
        if unfinished(result):
            why = "Not everything could be checked, so this ends with exit code 2. The lines above say why."
            text += "\n" + "\n".join(output.wrapped(why, colors.width(), "")) + "\n"
    if not _write_with(text, notes) or unfinished(result):
        return 2
    if options.fail_on == "never":
        return 0
    floor = SEVERITIES.index(options.fail_on or "medium")
    return int(any(SEVERITIES.index(f.severity) >= floor for f in new))
