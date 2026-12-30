# Error Message Scanner for Composer

Finds errors that are hidden and error messages that are too vague to debug, in PHP, Twig, JavaScript, TypeScript,
Svelte, HTML, Python, Java and shell code. It knows Drupal's own calls. It only reads the code. It never runs it, changes it or sends it anywhere.

    composer require --dev easy-life-agents/error-message-scanner
    vendor/bin/error-message-scanner web/modules/custom

## What it needs

- PHP 8.1 or newer, with `proc_open` allowed.
- Python 3.11 to 3.14 on the same computer. Composer cannot install Python. The scanner says so when it is missing.
- Linux (x86_64 or aarch64), Alpine Linux (x86_64) or macOS (Intel or Apple silicon).

Everything else comes with the package. If Python is not on the path, or is not the one you want, name it:

    ERROR_MESSAGE_SCANNER_PYTHON=/opt/python3.12/bin/python3 vendor/bin/error-message-scanner src

On a Drupal site it goes into `libraries/error-message-scanner`. In any other project it goes into `vendor`. The command
above works in both.

## From PHP

    $folder = \Composer\InstalledVersions::getInstallPath('easy-life-agents/error-message-scanner');
    $command = [PHP_BINARY, $folder . '/bin/error-message-scanner', $path, '--format', 'json'];

Exit code 0 means no findings, 1 means there are findings, and 2 means the scan is not complete.

The JSON holds pieces of the code that was scanned. Escape every value before you show it on a page, and give the
process a time limit.

## More

The rules, the options and the source are at https://github.com/Easy-Life-Agents/error-message-scanner. Please report
problems there. This repository is filled from it, so a change made here is lost with the next version.

## Licence

GPL-2.0-or-later. The parser packages in `vendor` are MIT, and their licences are in `vendor/licenses`.
