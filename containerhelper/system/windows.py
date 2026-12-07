"""The Windows side of the system layer: Win32 through `ctypes`.

A failed call answers "could not tell" — an empty string, None, False — not
an exception, because the callers already treat that as a normal outcome: an
unread version is shown as unread, an unread filesystem as unknown.
"""

from __future__ import annotations

import ctypes
import locale
import os
import string
import subprocess
from ctypes import wintypes
from pathlib import Path

#: The ShellExecuteW verb that raises the UAC prompt.
RUNAS = "runas"

#: Anything ShellExecuteW returns that is not greater than this is an error.
#: That is how the function's own documentation puts it: success returns a
#: "pseudo-HINSTANCE" greater than 32.
SHELL_EXECUTE_OK = 32

#: ShellExecuteW's last argument: show the started window as usual.
SW_SHOWNORMAL = 1

#: Buffer length for GetVolumeInformationW: MAX_PATH + 1, as its
#: documentation asks.
NAME_BUFFER = 261


def root_path(drive: str) -> str:
    """Turn 'E', 'E:' or 'E:\\' into the root path of the volume."""
    cleaned = drive.strip().rstrip("\\/")
    if not cleaned.endswith(":"):
        cleaned = f"{cleaned[:1]}:"
    return f"{cleaned}\\"


def cluster_size(root: str) -> int | None:
    """Cluster size of the volume. None if it could not be determined."""
    sectors_per_cluster = wintypes.DWORD()
    bytes_per_sector = wintypes.DWORD()
    free_clusters = wintypes.DWORD()
    total_clusters = wintypes.DWORD()

    ok = ctypes.windll.kernel32.GetDiskFreeSpaceW(
        ctypes.c_wchar_p(root),
        ctypes.byref(sectors_per_cluster),
        ctypes.byref(bytes_per_sector),
        ctypes.byref(free_clusters),
        ctypes.byref(total_clusters),
    )
    if not ok:
        return None
    return sectors_per_cluster.value * bytes_per_sector.value


def mounted_drives() -> list[str]:
    """Letters of the mounted volumes, for example ['C:', 'E:']."""
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [
        f"{letter}:"
        for index, letter in enumerate(string.ascii_uppercase)
        if mask & (1 << index)
    ]


def volume_filesystem(root: str) -> str:
    """Volume filesystem name: 'NTFS', 'exFAT', 'FAT32'. Empty — it failed."""
    name = ctypes.create_unicode_buffer(NAME_BUFFER)
    filesystem = ctypes.create_unicode_buffer(NAME_BUFFER)
    serial = wintypes.DWORD()
    max_component = wintypes.DWORD()
    flags = wintypes.DWORD()

    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        ctypes.c_wchar_p(root),
        name,
        ctypes.sizeof(name) // ctypes.sizeof(ctypes.c_wchar),
        ctypes.byref(serial),
        ctypes.byref(max_component),
        ctypes.byref(flags),
        filesystem,
        ctypes.sizeof(filesystem) // ctypes.sizeof(ctypes.c_wchar),
    )
    return filesystem.value if ok else ""


class _FixedFileInfo(ctypes.Structure):
    """VS_FIXEDFILEINFO: the numeric part of an exe's version resource."""

    _fields_ = [
        ("dwSignature", wintypes.DWORD),
        ("dwStrucVersion", wintypes.DWORD),
        ("dwFileVersionMS", wintypes.DWORD),
        ("dwFileVersionLS", wintypes.DWORD),
        ("dwProductVersionMS", wintypes.DWORD),
        ("dwProductVersionLS", wintypes.DWORD),
        ("dwFileFlagsMask", wintypes.DWORD),
        ("dwFileFlags", wintypes.DWORD),
        ("dwFileOS", wintypes.DWORD),
        ("dwFileType", wintypes.DWORD),
        ("dwFileSubtype", wintypes.DWORD),
        ("dwFileDateMS", wintypes.DWORD),
        ("dwFileDateLS", wintypes.DWORD),
    ]


def file_version(path: Path) -> str:
    """The file version from the exe resources. Empty means unreadable."""
    try:
        version_dll = ctypes.windll.version
        name = ctypes.c_wchar_p(str(path))
        size = version_dll.GetFileVersionInfoSizeW(name, None)
        if not size:
            return ""
        buffer = ctypes.create_string_buffer(size)
        if not version_dll.GetFileVersionInfoW(name, 0, size, buffer):
            return ""
        block = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version_dll.VerQueryValueW(
            buffer, ctypes.c_wchar_p("\\"), ctypes.byref(block), ctypes.byref(length)
        ):
            return ""
        info = ctypes.cast(block, ctypes.POINTER(_FixedFileInfo)).contents
    except (OSError, AttributeError, ValueError):
        return ""

    parts = [
        info.dwFileVersionMS >> 16,
        info.dwFileVersionMS & 0xFFFF,
        info.dwFileVersionLS >> 16,
        info.dwFileVersionLS & 0xFFFF,
    ]
    # VeraCrypt's fourth number is always zero and never comes up.
    while len(parts) > 3 and parts[-1] == 0:
        parts.pop()
    return ".".join(str(part) for part in parts)


def is_admin() -> bool:
    """Whether we run with full administrator rights."""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (OSError, AttributeError):
        return False


def quote(arguments: list[str]) -> str:
    """Join the arguments into one string: ShellExecuteW accepts only that."""
    return " ".join(
        f'"{item}"' if " " in item or not item else item for item in arguments
    )


def launch_elevated(executable: str, arguments: list[str], workdir: Path) -> bool:
    """Start a program with administrator rights, through the UAC prompt.

    True means the request was accepted and the program is starting; it says
    nothing about how the program will fare. Any program, not "ourselves
    again": the elevated worker of the automatic collection is the next user
    of this, and the restart of the whole window is only the current one.
    """
    try:
        result = ctypes.windll.shell32.ShellExecuteW(
            None,
            RUNAS,
            executable,
            quote(arguments),
            str(workdir),
            SW_SHOWNORMAL,
        )
    except (OSError, AttributeError):
        return False
    return int(result) > SHELL_EXECUTE_OK


def reveal(path: str) -> bool:
    """Open Explorer on the folder holding the path, with the path selected.

    One string, not a list: Explorer reads `/select,` and the path as a single
    argument, and the list form quotes the comma part apart from the path.
    Explorer's exit code says nothing (it is 1 even on success), so True
    means only that it was started.
    """
    try:
        subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
    except OSError:
        return False
    return True


def ui_locale() -> str | None:
    """The Windows UI language as a locale name, or the process locale.

    The UI language, not the regional format: a Russian Windows set to
    German number formats still speaks Russian in its menus.
    """
    try:
        langid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
        name = locale.windows_locale.get(langid)
        if name:
            return name
    except (AttributeError, OSError):
        pass
    try:
        return locale.getlocale()[0]
    except ValueError:
        return None


def no_window_options() -> dict[str, object]:
    """`subprocess` options that keep a console window from flashing up.

    Without them every VeraCrypt call of a collection — twenty-six sizes, the
    self-check and the file sets — would blink a console on the screen.
    """
    return {"creationflags": subprocess.CREATE_NO_WINDOW}
