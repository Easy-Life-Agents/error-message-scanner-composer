# Error Message Scanner for Composer

Finds errors that are hidden and error messages that are too vague to debug, in any folder of code.

"Save failed" tells you very little. "Could not save invoice 412: the database is locked. Try again in a minute."
tells you what was being done, to what, why it failed and what to do next. This program reads code and shows where the
first kind is, and where an error is caught and never reported at all.

It only reads the code. It never runs it, changes it or sends it anywhere.

    composer require --dev easy-life-agents/error-message-scanner
    vendor/bin/error-message-scanner web/modules/custom

## Languages

| Language | Also knows |
|---|---|
| PHP | PSR-3 loggers, `trigger_error`, Drupal |
| Twig | Translated text, error boxes, `ignore missing` |
| JavaScript | `console`, `alert`, promises, Express, page text set in a `catch` |
| TypeScript | All that JavaScript has |
| Svelte | Scripts, error boxes, `{:catch}` blocks |
| Vue | Scripts, error boxes, `$t('…')`, `$message.error`, `errorCaptured` |
| HTML | Error boxes and scripts |
| Python | `logging`, FastAPI, Django messages |
| Java | SLF4J, Log4j, Spring, Android |
| Kotlin | `require`, `check`, `error`, `runCatching`, Flow, Android `Log`, Timber, Ktor |
| Ruby | `Logger`, `warn`, `raise`, Rails answers, `errors.add`, `rescue nil` |
| C# | `ILogger`, Serilog, NLog, ASP.NET, `MessageBox` |
| C++ | `std::cerr`, `spdlog`, `LOG(ERROR)`, Qt, `MessageBox`, a `std::error_code` nobody reads |
| C | `fprintf(stderr, …)`, `perror`, `err`, `syslog`, macros that report, results nobody reads, `exit(1)` with no message |
| Objective-C | `NSError`, `NSException`, `NSLog`, CocoaLumberjack, alerts, `error:nil`, errors a block never looks at |
| Rust | `Err`, `anyhow`, `thiserror`, `tracing`, `panic!`, `map_err`, `let _ =`, `.ok()` |
| Go | `errors.New`, `fmt.Errorf`, `log`, `slog`, zap, `http.Error`, `panic`, an error left unread with `_` |
| Shell | `die` and similar, `exit` with no message, `2>/dev/null` |
| YAML | Error texts in Drupal's `config/schema/*.schema.yml` |

The list stays open. Swift and PowerShell come next. [The full list](https://github.com/Easy-Life-Agents/error-message-scanner#languages) says what follows, and how to
ask for a language or add one. Code in a language that is not read yet is counted and named, never passed over.

## What it needs

- PHP 8.1 or newer, with `proc_open` allowed.
- Python 3.11 to 3.14 on the same computer. Composer cannot install Python. The scanner says so when it is missing.
- Linux (x86_64 or aarch64), Alpine Linux (x86_64) or macOS (Intel or Apple silicon).

Everything else comes with the package. If Python is not on the path, or is not the one you want, name it:

    ERROR_MESSAGE_SCANNER_PYTHON=/opt/python3.12/bin/python3 vendor/bin/error-message-scanner src

On a Drupal site it goes into `libraries/error-message-scanner`. In any other project it goes into `vendor`. The command
above works in both.

## What it finds

    ── src/Invoices.php ─────────────────────────────────────────────────────────────────── 1 problem ──

      SERIOUS  Hidden error  line 6, silent-catch

          6 │ catch (\Exception $e) {
          7 │ }

        If anything goes wrong here, it looks as if nobody is told: this scanner found no message and
        nothing in the log.
        Who gets it: nobody, as far as this scanner can see.

        How to fix it, one of these:
          • Write the error in the log, for example:
            Could not load the invoice {$invoice_id}: {$e->getMessage()}.
          • Do not catch it here, or raise it again, so that the code that called this can deal with it.
          • If this is on purpose, say why in a comment here: // error-scan: ok <your reason>
        Each { } stands for a value that your code puts in.

| Rule | What it means |
|---|---|
| `silent-catch` | An error is caught and nothing is reported. |
| `lost-cause` | A new error is raised and the one that caused it is dropped. |
| `suppressed-error` | An error is switched off, as with `@` in PHP. |
| `no-message` | A general error is raised with no message. |
| `vague-message`, `weak-message` | The message leaves out what was being done, which item, the cause or what to do next. |
| `raw-error-on-screen` | The text of a caught error is shown to a person as it is. |

A text kept in a variable, a constant or a parameter is followed to where it is written, also in another file. The
rules come from [Error messages that can be acted on](https://github.com/Easy-Life-Agents/error-message-scanner/blob/main/STANDARD.md), a draft that is open for discussion.

## Find where a message comes from

Give a line from the log, or what somebody saw on the screen:

    vendor/bin/error-message-scanner web/modules/custom --find "Order 12 was not paid"

It shows where the message is written, each file it passes through, where its function may be called and how to make it
better. The values in it, such as `12`, can be anything. `--find-at src/Order.php:42` shows what is reported at a line,
and `--find -` reads the lines of another program. [More about it](https://github.com/Easy-Life-Agents/error-message-scanner#find-where-a-message-comes-from).

## Options

| Option | What it does |
|---|---|
| `--find TEXT`, `--find-at FILE:LINE` | Shows where a message comes from, see above |
| `--format json` | Output for another program |
| `--format short` | One line for each problem |
| `--cache FOLDER` | Keeps what was found there, so that the next scan is faster. It has to be outside the project, and holds pieces of the code |
| `--changed-since main` | Reports only on files that changed since a Git commit, branch or tag |
| `--rounds 1` | How often to go on into other files to follow a message |
| `--color never` | Leaves out the color that a terminal gets |
| `--all-messages` | Lists every error message, the good ones too |
| `--language PHP` | Checks one language, and may be repeated |
| `--exclude '*/tests'` | Leaves out every folder named `tests`, and may be repeated |
| `--write-baseline errors.json` | Records the findings of today |
| `--baseline errors.json` | Shows only what is new since then |
| `--fail-on high` | Exit code 1 from this severity up |
| `--time-limit 600` | Stops after ten minutes |

Exit code 0 means no findings, or a search that read everything, 1 means there are findings, and 2 means the scan is not complete.

## In a build

    "scripts": {
        "check-errors": "error-message-scanner src --baseline errors.json"
    }

`composer check-errors` then fails only for findings that are new.

The report shows the lines of code it is about, which can include a password written in them. Keep it, and the log of a
build that prints it, as private as the code.

## From PHP

    $folder = \Composer\InstalledVersions::getInstallPath('easy-life-agents/error-message-scanner');
    $command = [PHP_BINARY, $folder . '/bin/error-message-scanner', $path, '--format', 'json'];

The JSON holds pieces of the code that was scanned. Escape every value before you show it on a page, and give the
process a time limit. Its keys are in [the documentation](https://github.com/Easy-Life-Agents/error-message-scanner#the-json-report).

## More

The source and the full documentation are at https://github.com/Easy-Life-Agents/error-message-scanner. Please report problems there. This repository is filled from it, so a
change made here is lost with the next version.

## Licence

GPL-2.0-or-later. The parser packages in `vendor` are MIT, and their licences are in `vendor/licenses`.
