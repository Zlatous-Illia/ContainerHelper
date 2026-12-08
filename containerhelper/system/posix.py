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


def network_drive(path: Path) -> str | None:
    """No drive letters, so none mapped to a share."""
    return None


def volume_filesystem(root: str) -> str:
    return ""


def file_version(path: Path) -> str:
    return ""


def is_admin() -> bool:
    return False


def file_signer(path: Path) -> str | None:
    """None: there is no Authenticode here to ask, so nothing to check."""
    return None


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


def autostart_command() -> str | None:
    """No Run key here; the Linux and macOS steps bring their own."""
    return None


def set_autostart(command: str | None) -> bool:
    return False


# --- a file held open as a sign of life ------------------------------------
#
# `flock` stands in for Windows' unshared open: the lock goes with the
# process, however it ends.


def hold_file(path: Path) -> int | None:
    import fcntl
    import os

    try:
        handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        return None
    return handle


def release_file(handle: int | None) -> None:
    import os

    if handle is not None:
        try:
            os.close(handle)
        except OSError:
            pass


def is_held(path: Path) -> bool:
    import fcntl
    import os

    try:
        handle = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(handle)
    return False
