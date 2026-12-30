"""Records today's findings so that later runs show only new ones."""

from __future__ import annotations

import json
from pathlib import Path

from .model import Finding

VERSION = 1


class BaselineError(Exception):
    """The baseline file cannot be used. The message is for the person running the scan."""


def write(path: Path, findings: list[Finding]) -> None:
    entries = [
        {"fingerprint": f.fingerprint, "rule": f.rule, "path": f.path, "function": f.function}
        for f in sorted(findings, key=lambda f: (f.path, f.line, f.rule))
    ]
    text = json.dumps({"version": VERSION, "findings": entries}, indent=1) + "\n"
    try:
        path.write_text(text, encoding="utf-8")
    except OSError as error:
        raise BaselineError(f"Could not write the baseline {path}: {error.strerror}.") from error


def read(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["version"] != VERSION:
            raise BaselineError(f"The baseline {path} has version {data['version']}. Write it again.")
        return {entry["fingerprint"] for entry in data["findings"]}
    except OSError as error:
        raise BaselineError(f"Could not read the baseline {path}: {error.strerror}.") from error
    except (ValueError, KeyError, TypeError) as error:
        raise BaselineError(f"{path} is not a baseline file. Write it again with --write-baseline.") from error
