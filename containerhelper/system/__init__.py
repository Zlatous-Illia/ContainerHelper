"""Calls into the operating system, behind one interface.

Everything the program asks of the OS by hand — a volume's cluster size and
filesystem, the mounted drives, an exe's version and who signed it,
administrator rights, an elevated launch, a mapped network drive, starting
with Windows, the UI language, showing a file in
Explorer — lives here
and only here. The modules above call these functions and never `ctypes`
themselves; that is what lets
the suite import them, and some day run, on a machine that is not Windows.

The implementation is chosen once, at import, by `sys.platform`: `windows`
on Windows, `posix` everywhere else. The POSIX one answers as the program
answered off Windows before this layer existed — no rights, no drives, no
cluster — and the Linux and macOS work fills it in.

The package is not called `platform`: a module of ours that needs the
standard `platform` too (the environment fingerprint will) would have to tell
the two apart by import form alone.

Tests substitute the names the calling modules import
(`measure_dialog.cluster_size`, `CollectDialog.is_admin`), as they always did; this layer itself is tested on
the machine it runs on.
"""

from __future__ import annotations

import sys

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    from .windows import (
        autostart_command,
        cluster_size,
        file_signer,
        file_version,
        hold_file,
        is_admin,
        is_held,
        launch_elevated,
        mounted_drives,
        network_drive,
        no_window_options,
        release_file,
        reveal,
        root_path,
        set_autostart,
        ui_locale,
        volume_filesystem,
    )
else:
    from .posix import (
        autostart_command,
        cluster_size,
        file_signer,
        file_version,
        hold_file,
        is_admin,
        is_held,
        launch_elevated,
        mounted_drives,
        network_drive,
        no_window_options,
        release_file,
        reveal,
        root_path,
        set_autostart,
        ui_locale,
        volume_filesystem,
    )

__all__ = [
    "IS_WINDOWS",
    "autostart_command",
    "cluster_size",
    "file_signer",
    "file_version",
    "hold_file",
    "is_admin",
    "is_held",
    "launch_elevated",
    "mounted_drives",
    "network_drive",
    "no_window_options",
    "release_file",
    "reveal",
    "root_path",
    "set_autostart",
    "ui_locale",
    "volume_filesystem",
]
