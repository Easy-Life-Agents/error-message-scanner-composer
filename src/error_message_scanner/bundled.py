"""Finds the parser packages that come with the zip download.

The zip holds them for several systems, in `vendor/<system>` beside `src`. A
copy installed with pip has no such folder and is left as it is.
"""

from __future__ import annotations

import os
import platform
import sys
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path

VENDOR = Path(__file__).resolve().parents[2] / "vendor"
# The zip's own mark, so that no other project's `vendor` folder is taken for it.
MARK = "error-message-scanner-packages.txt"


def system_name() -> str:
    """The name of this system's folder, such as `linux-x86_64-glibc`."""
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    if sys.platform == "darwin":
        return f"macos-{machine}"
    if sys.platform == "linux":
        return f"linux-{machine}-{'glibc' if _has_glibc() else 'musl'}"
    return f"{sys.platform}-{machine}"


def _has_glibc() -> bool:
    try:
        return (os.confstr("CS_GNU_LIBC_VERSION") or "").startswith("glibc")
    except (AttributeError, OSError, ValueError):  # error-scan: ok only glibc knows this name
        return False


def packages_folder(vendor: Path = VENDOR) -> Path | None:
    """The folder with the packages for this system and this Python, or None when the zip has none."""
    parser = vendor / system_name() / "tree_sitter"
    if (vendor / MARK).is_file() and any((parser / f"_binding{suffix}").is_file() for suffix in EXTENSION_SUFFIXES):
        return parser.parent
    return None


def use_packages() -> None:
    folder = packages_folder()
    if folder is not None and str(folder) not in sys.path:
        # First, so that the versions this zip was tested with are the ones used.
        sys.path.insert(0, str(folder))


def missing_packages(error: ImportError, vendor: Path = VENDOR) -> str:
    """What to tell a person when the parser packages could not be loaded."""
    here = f"{system_name()} with Python {sys.version_info.major}.{sys.version_info.minor}"
    install = "Install them with: python3 -m pip install"
    try:
        held = (vendor / MARK).read_text(encoding="utf-8").strip()
    except OSError:  # error-scan: ok not the zip, so there is no list to show
        return (
            f"The scanner could not load the packages it reads code with on {here} ({error}). "
            f"{install} git+https://github.com/Easy-Life-Agents/error-message-scanner.git"
        )
    needed = " ".join(line.split()[1] for line in held.splitlines() if line.startswith("package "))
    systems = ", ".join(line.split(" ", 1)[1] for line in held.splitlines() if line.startswith("system "))
    return (
        f"The scanner could not load the packages it reads code with on {here} ({error}). "
        f"This download has them for: {systems}. {install} {needed}"
    )
