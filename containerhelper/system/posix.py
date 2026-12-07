"""The side of the system layer for everything that is not Windows.

For now it answers exactly as the program answered off Windows before the
layer existed: no rights, no mounted drives, no cluster, no filesystem, no
version. The program is not meant to run here yet; what this buys is that
the modules above import cleanly, so the suite can be pointed at Linux and
macOS. The real answers — mount points, `statvfs`, `veracrypt --version`,
`pkexec` — come with the Linux and macOS steps of the plan.
"""

from __future__ import annotations

import locale
from pathlib import Path


def root_path(drive: str) -> str:
    """'E', 'E:' or 'E:\\' reduced to 'E:'. There are no letters here."""
    cleaned = drive.strip().rstrip("\\/")
    if not cleaned.endswith(":"):
        cleaned = f"{cleaned[:1]}:"
    return cleaned


def cluster_size(root: str) -> int | None:
    return None


def mounted_drives() -> list[str]:
    return []


def volume_filesystem(root: str) -> str:
    return ""


def file_version(path: Path) -> str:
    return ""


def is_admin() -> bool:
    return False


def launch_elevated(executable: str, arguments: list[str], workdir: Path) -> bool:
    return False


def reveal(path: str) -> bool:
    """There is no one file manager to ask here: could not."""
    return False


def ui_locale() -> str | None:
    """The process locale: there is no separate UI language to ask for."""
    try:
        return locale.getlocale()[0]
    except ValueError:
        return None


def no_window_options() -> dict[str, object]:
    """No console window pops up for a child process here."""
    return {}
