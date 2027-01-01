"""The words the reports use, for a reader who has never seen this scanner."""

from __future__ import annotations

import re

from .scoring import ACTION, CAUSE, ITEM, NEXT

# Each kind of finding: what to call it, and what it means.
RULES = {
    "silent-catch": ("Hidden error", "An error is caught, and nobody is told that it happened."),
    "lost-cause": ("Lost cause", "A new error takes the place of the first one, and what really went wrong is lost."),
    "suppressed-error": ("Error switched off", "Errors are switched off here, so nobody is told when this fails."),
    "no-message": ("Error without a message", "The program reports an error and does not say what went wrong."),
    "vague-message": ("Message that says too little", "Whoever reads the message cannot tell what went wrong."),
    "weak-message": ("Message that could say more", "The message says what went wrong and leaves out what would help."),
    "raw-error-on-screen": (
        "Technical text shown to a person",
        "The text of an error is meant for programmers, and here a person using the program gets to see it.",
    ),
}
# How bad it is, in the order of `--fail-on`.
LEVELS = {
    "high": ("SERIOUS", "an error, or what caused it, is lost, so finding out what went wrong is hard"),
    "medium": ("IMPORTANT", "an error can be missed or misunderstood"),
    "low": ("MINOR", "people get a message, and it could be better"),
}
LEFT_OUT = {
    ACTION: "what the program was doing",
    ITEM: "which item it is about",
    CAUSE: "why it failed",
    NEXT: "what to do next",
}
KEEP_IN_LOG = "Write the text of the error in the log, so that it is not lost."
EXAMPLE = "Could not save invoice 412: the database is locked. Try again in a minute."
SIGNS = {"Python": "# {}", "Shell": "# {}", "PHP": "// {}", "JavaScript": "// {}", "TypeScript": "// {}",
         "Java": "// {}", "C#": "// {}", "C++": "// {}", "C": "/* {} */",
         "Objective-C": "// {}", "Go": "// {}", "Kotlin": "// {}", "Ruby": "# {}", "Rust": "// {}",
         "Twig": "{{# {} #}}", "YAML": "# {}"}
# What a catch looks like that gives the error a name.
NAMED = {"PHP": ("$e", "catch (\\Exception $e)"), "Java": ("e", "catch (Exception e)"),
         "Kotlin": ("e", "catch (e: Exception)"), "Ruby": ("error", "rescue => error"),
         "Rust": ("e", "Err(e)"),
         "C#": ("e", "catch (Exception e)"), "C++": ("e", "catch (const std::exception& e)"),
         "Objective-C": ("exception", "@catch (NSException *exception)")}
NAME = re.compile(r"\$?[^\W\d]\w{0,39}")


def join(parts: list[str], last: str = "or") -> str:
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + f" {last} " + parts[-1]


def left_out(missing: list[str], last: str = "or") -> str:
    return join([LEFT_OUT[point] for point in missing], last)


def on_purpose(language: str, source: str = "") -> str:
    """How to say that a finding is meant, in a comment of the language. A page has markup and scripts."""
    sign = SIGNS.get(language) or ("<!-- {} -->" if source.startswith(("{", "<")) else "// {}")
    comment = sign.format("error-scan: ok <your reason>")
    return f"If this is on purpose, say why in a comment here: {comment}"


def silent_catch(broad: bool, language: str, better: str, source: str) -> tuple[str, str]:
    """What is wrong with a catch that says nothing, and the ways to fix it, one on each line."""
    what = "If anything goes wrong here" if broad else "If this error happens"
    log = f"Write the error in the log, for example: {better}" if better else (
        "Write the error in the log, and say what the program was doing."
    )
    leave = "Do not catch it here, or raise it again, so that the code that called this can deal with it."
    return (
        f"{what}, it looks as if nobody is told: this scanner found no message and nothing in the log.",
        "\n".join((log, leave, on_purpose(language, source))),
    )


def shown_to_a_person(better: str, logged: bool) -> str:
    """What to do with the text of an error that a person sees. It must not get lost when it is taken away there."""
    show = f"Show this instead: {better}" if better else "Say in plain words what failed and what to do next."
    return show if logged else f"{show}\n{KEEP_IN_LOG}"


def lost_cause(language: str, caught: str, source: str) -> tuple[str, str]:
    name, like = NAMED.get(language, ("error", "catch (error)"))
    first = "" if NAME.fullmatch(caught) else f"Give the caught error a name, as in `{like}`. "
    name = name if first else caught
    keep = {
        "Python": "Take out `from None`, so that the first error is kept.",
        "Ruby": "Take out `cause: nil`, so that the first error is kept.",
        "PHP": f"{first}Then give it to the new one as its `previous` argument, for example: "
        f"new ...($message, previous: {name})",
        "Java": f"{first}Then give it to the new one as its cause, for example: new ...(message, {name})",
        "Kotlin": f"{first}Then give it to the new one as its cause, for example: ...(message, {name})",
        "C#": f"{first}Then give it to the new one as its inner error, for example: new ...(message, {name})",
        "C++": f"{first}Put `{name}.what()` in the text of the new one, or raise it with "
        "`std::throw_with_nested(...)`, which keeps the first error as well.",
        "Objective-C": f"{first}Put `{name}.reason` in the text of the new one, or write `@throw;`, which raises the "
        "same error again.",
        "Rust": f"{first}Then put it in the new one, for example with `{{{name}}}` in its text, or hand "
        "the first one on with `.context(\"...\")` or `#[source]`.",
        "Go": f"Put the first error in the new one, for example: fmt.Errorf(\"...: %w\", {name})",
    }.get(
        language,
        f"{first}Then give it to the new one as its cause, for example: new Error(message, {{ cause: {name} }})",
    )
    if not first:
        keep = keep.replace("Then give it", "Give the first error")
    return (
        "A new error is raised here and the first one is thrown away. Whoever reads the new one cannot see what really "
        "went wrong.",
        f"{keep}\n{on_purpose(language, source)}",
    )


def thrown_again(language: str, source: str) -> tuple[str, str]:
    if language == "C++":
        return (
            "The error is raised again as a copy, and the copy is of the kind named in the catch. What a more exact "
            "error also holds is lost, and so is its own kind.",
            f"Write `throw;` without the name, which raises the same error again.\n{on_purpose(language, source)}",
        )
    return (
        "The error is raised again in a way that loses the place where it began. Whoever reads it is sent to this "
        "line, and not to the line that failed.",
        f"Write `throw;` without the name, which keeps that place.\n{on_purpose(language, source)}",
    )


def switched_off(language: str, source: str) -> tuple[str, str]:
    how = {"PHP": "The @ sign switches off errors here", "Python": "`suppress` switches off errors here",
           "Ruby": "`suppress` switches off errors here"}
    out = {"PHP": "Take out the @ sign, check the result", "Python": "Catch the error instead",
           "Ruby": "Catch the error instead"}
    return (
        f"{how.get(language, 'Errors are switched off here')}. If this fails, nobody is told.",
        f"{out.get(language, 'Check the result')}, and write in the log what failed.\n{on_purpose(language, source)}",
    )


NOT_CHECKED_COMMAND = (
    "The error text of this command is thrown away, and nothing checks whether it worked. If it fails, nobody is told.",
    "Let the error text through, by taking out the part that throws it away.\n"
    f"Check whether the command worked, and say what failed when it did not.\n{on_purpose('Shell')}",
)
CODE_NOT_READ = (
    "This call says only in an error code that it failed, and nothing reads that code. If it fails, nobody is told.",
    "Check the error code after this line, and write in the log what failed and why, with `.message()` of the code.\n"
    f"{on_purpose('C++')}",
)


def result_not_read(name: str, gives_code: bool) -> tuple[str, str]:
    """About a call in C whose result says whether it worked."""
    why = "`strerror()` of that result" if gives_code else "`strerror(errno)`"
    return (
        f"`{name}` says only in its result that it failed, and nothing looks at that result. If it fails, nobody is "
        "told.",
        f"Check the result, and write what failed and why, with {why}.\n{on_purpose('C')}",
    )


ERROR_GIVEN_NO_NAME = (
    "This call also says why it failed, and the `_` throws that away. If it fails, the code goes on with an empty "
    "value and nobody is told.",
    "Give the error a name, test it with `if err != nil`, and hand it on or write in the log what failed.\n"
    f"{on_purpose('Go')}",
)
ERROR_OF_CALL_NOT_READ = (
    "This call gives back an error when it fails, and nothing looks at it. If it fails, nobody is told.",
    "Test it with `if err := ...; err != nil`, and hand it on or write in the log what failed.\n"
    f"{on_purpose('Go')}",
)
NOBODY_ASKS = (
    "`runCatching` keeps the error, and nobody asks for it here. If this fails, nobody is told.",
    "Add `.onFailure { ... }` and write in the log what failed, or use `.getOrThrow()` to raise it again.\n"
    f"{on_purpose('Kotlin')}",
)
REASON_LEFT_OUT = (
    "This takes the value and leaves out why there is none. If it fails, nobody is told.",
    "Put `.onFailure { ... }` before it and write in the log what failed.\n"
    f"{on_purpose('Kotlin')}",
)
ERROR_THROWN_AWAY = (
    "This call says why it failed, and here that is thrown away. If it fails, nobody is told.",
    "Hand the error on with `?`, or look at it with `if let Err(e) = ...` and write in the log what failed.\n"
    f"{on_purpose('Rust')}",
)
ERROR_REPLACED = (
    "When this call fails, another value takes the place of the result, and why it failed is thrown away. Nobody is "
    "told.",
    "Hand the error on with `?`, or use `.unwrap_or_else(|e| ...)` and write in the log what failed before giving the "
    f"other value.\n{on_purpose('Rust')}",
)
ERROR_LEFT_OUT = (
    "This only says what to do when the call goes well. If it fails, the code goes on and nobody is told.",
    "Use `match` with an arm for `Err(e)`, and write in the log what failed or hand it on.\n"
    f"{on_purpose('Rust')}",
)
LEFT_IN_ENSURE = (
    "A `return` in `ensure` throws away any error that was on its way. If the code above it fails, nobody is told.",
    f"Put the `return` before `ensure`, and keep `ensure` for closing and tidying up.\n{on_purpose('Ruby')}",
)
THREAD_KEPT_QUIET = (
    "With this, a thread that stops on an error says nothing. Nobody is told until somebody asks for its result.",
    f"Take this line out, or catch the error inside the thread and write it in the log.\n{on_purpose('Ruby')}",
)
PANIC_STOPPED = (
    "This stops a panic, and nothing looks at what it was about. If the program breaks here, nobody is told.",
    "Keep what `recover()` gives back, and write it in the log with the place it came from (`debug.Stack()`).\n"
    f"{on_purpose('Go')}",
)


ASK_FOR_ERROR = (
    "Give it a place for the error, as in `NSError *error = nil; ... error:&error`. When it fails, write in the log "
    f"what failed, with `error.localizedDescription`.\n{on_purpose('Objective-C')}"
)
ERROR_NOT_ASKED = (
    "This call can say why it fails, and nobody asks it to. If it fails, the reason is lost.", ASK_FOR_ERROR,
)
ERROR_NOT_READ = (
    "This call puts the reason in a variable when it fails, and nothing reads that variable. If it fails, the reason "
    "is lost.",
    "Check the result of the call, and when it failed, write in the log what failed, with "
    f"`error.localizedDescription`.\n{on_purpose('Objective-C')}",
)
RESULT_NOT_READ = (
    "This call says only in its result that it failed, and nothing looks at that result. If it fails, nobody is told.",
    f"Check the result, and write in the log what failed.\n{on_purpose('Objective-C')}",
)
ERROR_NOT_GIVEN = (
    "Nothing is given here to run when this fails. If it fails, nobody is told.",
    f"Give it a block that writes in the log what failed and why.\n{on_purpose('Objective-C')}",
)
ERROR_NOT_LOOKED_AT = (
    "This block is given the error when the work fails, and never looks at it. If it fails, nobody is told why.",
    "Begin the block with a test on the error, and write in the log what failed, with `error.localizedDescription`.\n"
    f"{on_purpose('Objective-C')}",
)
MISSING_TEMPLATE = (
    "If this template is missing, that part of the page is left out and nobody is told.",
    f"Take out `ignore missing`, so that a missing template is noticed.\n{on_purpose('Twig')}",
)
