"""Administrator rights: detect them and ask for them again.

They are needed because of one switch: the documentation of
`/filesystem NTFS` says that "a UAC prompt will be displayed unless the process
is run with full administrative privileges". On a full collection —
twenty-six sizes, the self-check and the file sets — that is over thirty UAC
prompts in a row, and the collection stops being automatic.

Rights cannot be dropped again — a process that has them keeps them to the
end, so the restart is offered, not done on its own, and the window after it
must say so out loud.
"""

from __future__ import annotations

import sys
from pathlib import Path

from . import system
from .paths import DATA_ARGUMENT, program_dir


def is_admin() -> bool:
    """Whether we run with full administrator rights."""
    return system.is_admin()


def relaunch_arguments(data_dir: Path | None) -> tuple[str, list[str]]:
    """What to relaunch: the exe itself in a build, python -m from source.

    The data folder is passed as an explicit `--data`: the elevated process
    has a different environment, and relying on it to find the same folder by
    itself is not an option — portability would end right there.
    """
    arguments: list[str] = []
    if not getattr(sys, "frozen", False):
        arguments += ["-m", "containerhelper"]
    if data_dir is not None:
        arguments += [DATA_ARGUMENT, str(data_dir)]
    return sys.executable, arguments


def relaunch_as_admin(data_dir: Path | None = None) -> bool:
    """Request a restart with administrator rights.

    True means the request was accepted and the new copy is starting up; the
    caller must close the current one, otherwise two copies will write to the
    same data folder.
    """
    executable, arguments = relaunch_arguments(data_dir)
    return system.launch_elevated(executable, arguments, program_dir())
