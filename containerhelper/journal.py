"""The log on disk: what the program did with files and data, and its errors.

Three kinds of file, all in `data\\logs\\`:

- `journal-YYYY-MM-DD.log` — the work: collection steps, VeraCrypt commands,
  what was added to, changed in and removed from the records and the
  measurements. One line per event, the time first;
- `errors-YYYY-MM-DD.log` — errors only: the text, the traceback and a
  header about the environment (program version, Windows build, VeraCrypt).
  Plain text, to be read by eye and attached to an issue. The work journal
  gets one line in the error's place that points here, with its time;
- `crash-<time>.txt` — the Python stack of every thread, written by
  `faulthandler` when the process itself dies (Qt or `ctypes`), which no
  Python handler sees. Created at start and removed at a clean exit if
  empty, so only a crash leaves one behind.

A minidump was turned down: unreadable without a debugger and symbols, no
Python stack in it, tens of MiB, and in a memory snapshot a password may lie.

**A password never reaches the disk.** Every line goes through `redact`:
the value after `/password`, `/p`, `/pim` and `/tokenpin` is replaced,
whether it comes as a command list, a command line or a traceback that
quotes either.

The log's own words are English whatever the interface speaks: a log is
read by whoever answers an issue. An error text the person was shown is
quoted as shown, in the interface language — rewording it would lose what
the person saw.

No Qt: the window, the elevated worker and the tests write through the same
object. The clock and the folder are fields, so a test sets both.
"""

from __future__ import annotations

import faulthandler
import platform
import re
import sys
import threading
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Sequence, TextIO

LOGS_DIR_NAME = "logs"

#: The longest term a person can set, in days. Zero keeps every file — the
#: default: a log nobody asked to trim is not trimmed.
MAX_KEEP_DAYS = 365

JOURNAL_PREFIX = "journal-"
ERRORS_PREFIX = "errors-"
CRASH_PREFIX = "crash-"

#: Switches whose next argument is a secret. `/keyfile` is a path, not the
#: key itself, and stays.
SECRET_SWITCHES = ("/password", "/p", "/pim", "/tokenpin")

MASK = "***"

#: A secret switch in free text and the value after it. The switch stands at
#: the start or after a space, a quote, a bracket or a comma — so `/p` inside
#: a path is not taken for one — and the value runs to the next quote, space,
#: comma or bracket. Separators cover a command line (`/p secret`), a list's
#: repr (`'/p', 'secret'`) and `=`.
_SECRET = re.compile(
    r"""(?<![^\s'"\[(,])([/-](?:password|pim|tokenpin|p))\b(['"]?[\s,=:]+)"""
    r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^'"\s,\])]+)""",
    re.IGNORECASE,
)

#: Dated names a cleanup may delete. Anything else in the folder is not ours.
_DATED = re.compile(
    r"^(?:journal-|errors-)(\d{4}-\d{2}-\d{2})\.log$|^crash-(\d{4}-\d{2}-\d{2})_[\d-]+\.txt$"
)


def logs_dir(data_dir: Path) -> Path:
    return Path(data_dir) / LOGS_DIR_NAME


def redact(text: str) -> str:
    """The text with every secret switch's value masked."""

    def masked(found: re.Match) -> str:
        value = found.group(3)
        quote = value[0] if value[0] in "'\"" else ""
        return found.group(1) + found.group(2) + quote + MASK + quote

    return _SECRET.sub(masked, text)


def redact_command(command: Sequence[str]) -> list[str]:
    """A command with the argument after each secret switch masked."""
    shown: list[str] = []
    secret_next = False
    for argument in command:
        shown.append(MASK if secret_next else argument)
        secret_next = argument.lower() in SECRET_SWITCHES
    return shown


_PLATFORM: list[str] = []


def environment(extra: dict[str, str] | None = None) -> str:
    """One line about where the program runs, for the errors file.

    The platform is asked once: on Windows it is a WMI query, slow, and an
    error is the worst moment to wait for it.
    """
    from . import __version__

    if not _PLATFORM:
        try:
            _PLATFORM.append(platform.platform())
        except Exception:  # noqa: BLE001 — the header must not fail the error
            _PLATFORM.append("platform unknown")
    parts = [
        f"ContainerHelper {__version__}",
        _PLATFORM[0],
        f"Python {platform.python_version()}",
    ]
    parts += [f"{name} {value}" for name, value in dict(extra or {}).items() if value]
    return " · ".join(parts)


def file_date(name: str) -> date | None:
    """The date in a log file's name; None for a file that is not ours."""
    found = _DATED.match(name)
    if found is None:
        return None
    try:
        return date.fromisoformat(found.group(1) or found.group(2))
    except ValueError:
        return None


@dataclass
class Journal:
    """Appends lines to the day's files in one folder. Safe across threads.

    Each line opens, appends and closes the file: the window and the
    elevated worker write into the same folder, a file held open would keep
    the other out, and a line written is on disk even if the process dies a
    moment later.
    """

    directory: Path
    clock: Callable[[], datetime] = datetime.now
    #: Keep files for this many days; zero keeps everything — the default.
    keep_days: int = 0
    #: Facts for the errors header that only the caller knows: the VeraCrypt
    #: version. Shown when not empty.
    context: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)
    #: The day of the last cleanup: one per day is enough, and a window that
    #: lives in the tray for a week must still do it.
    _cleaned: date | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.directory = Path(self.directory)

    def path(self, prefix: str, day: date | None = None) -> Path:
        day = day or self.clock().date()
        return self.directory / f"{prefix}{day.isoformat()}.log"

    def write(self, text: str) -> None:
        """One line of the work journal. A failing disk loses the line, not
        the work: logging must not be what breaks a collection."""
        now = self.clock()
        self._append(self.path(JOURNAL_PREFIX, now.date()), _stamp(now, text))
        self.tick()

    def error(self, text: str, exc: BaseException | None = None) -> None:
        """An error: in full to the errors file, a pointer to the journal.

        Never raises: it runs inside the exception hooks, and an error
        there would hide the one being reported.
        """
        try:
            self._error(text, exc)
        except Exception:  # noqa: BLE001
            pass

    def _error(self, text: str, exc: BaseException | None) -> None:
        now = self.clock()
        errors = self.path(ERRORS_PREFIX, now.date())
        lines = [
            f"==== {now:%Y-%m-%d %H:%M:%S} ====",
            text,
            environment(self.context),
        ]
        if exc is not None:
            lines.append(
                "".join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)
                ).rstrip()
            )
        self._append(errors, "\n".join(lines) + "\n\n")
        first = text.splitlines()[0] if text else type(exc).__name__ if exc else ""
        self._append(
            self.path(JOURNAL_PREFIX, now.date()),
            _stamp(now, f"ERROR {first} (see {errors.name}, {now:%H:%M:%S})"),
        )
        self.tick()

    def _append(self, path: Path, text: str) -> None:
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "a", encoding="utf-8") as stream:
                    stream.write(redact(text))
            except OSError:
                pass

    def tick(self) -> list[Path]:
        """Clean up once a day. Called on every write and by the window's
        timer, so that an idle window still cleans up."""
        today = self.clock().date()
        if self._cleaned == today:
            return []
        self._cleaned = today
        return self.clean_up()

    def clean_up(self) -> list[Path]:
        """Delete our dated files older than `keep_days`. Returns them.

        By the date in the name, not the file time: a copied folder gets new
        times, and the name says which day the file is about. A file still
        open — another process's crash file — is left alone.
        """
        if self.keep_days <= 0:
            return []
        oldest = self.clock().date() - timedelta(days=self.keep_days)
        removed: list[Path] = []
        try:
            entries = list(self.directory.iterdir())
        except OSError:
            return []
        for path in entries:
            day = file_date(path.name)
            if day is None or day >= oldest:
                continue
            try:
                path.unlink()
                removed.append(path)
            except OSError:
                pass
        return removed

    def set_keep_days(self, days: int) -> None:
        """A new term takes effect at once, not tomorrow."""
        self.keep_days = max(0, min(days, MAX_KEEP_DAYS))
        self._cleaned = None
        self.tick()


def _stamp(now: datetime, text: str) -> str:
    head = f"{now:%Y-%m-%d %H:%M:%S}.{now.microsecond // 1000:03d}  "
    # A message of several lines stays one entry: the following lines are
    # indented under the first.
    return head + text.replace("\n", "\n" + " " * len(head)) + "\n"


# --- the journal of this process ------------------------------------------
#
# One per process: the store, VeraCrypt and the collection write into it
# without each being handed it. Before `start` there is none, and writing is
# a no-op — the tests write nothing to disk unless they ask to.

_current: Journal | None = None


def current() -> Journal | None:
    return _current


def set_current(journal: Journal | None) -> None:
    global _current
    _current = journal


def note(text: str) -> None:
    """A line in this process's journal, if there is one."""
    if _current is not None:
        _current.write(text)


def note_error(text: str, exc: BaseException | None = None) -> None:
    if _current is not None:
        _current.error(text, exc)


_hooked = False


def install_hooks() -> None:
    """Send uncaught exceptions, in any thread, to the errors file.

    The previous hooks still run after: the console, when there is one,
    keeps showing the traceback. A second call does nothing, or every
    error would be written twice.
    """
    global _hooked
    if _hooked:
        return
    _hooked = True
    previous = sys.excepthook

    def on_exception(kind, value, trace) -> None:
        if value is not None and value.__traceback__ is None:
            value = value.with_traceback(trace)
        note_error("Uncaught exception", value)
        previous(kind, value, trace)

    previous_thread = threading.excepthook

    def on_thread_exception(arguments) -> None:
        # SystemExit ends a thread quietly, as Python's own hook has it.
        if arguments.exc_type is not SystemExit:
            name = arguments.thread.name if arguments.thread else "?"
            note_error(f"Uncaught exception in thread {name}", arguments.exc_value)
        previous_thread(arguments)

    sys.excepthook = on_exception
    threading.excepthook = on_thread_exception


@dataclass
class CrashDump:
    """`faulthandler` into `crash-<time>.txt` for the life of the process."""

    directory: Path
    clock: Callable[[], datetime] = datetime.now
    path: Path | None = field(default=None, init=False)
    _stream: TextIO | None = field(default=None, init=False)

    def start(self) -> Path | None:
        self.directory = Path(self.directory)
        self._remove_empty()
        now = self.clock()
        base = f"{CRASH_PREFIX}{now:%Y-%m-%d_%H-%M-%S}"
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f"{base}.txt"
            number = 2
            # The window and the worker may start in the same second.
            while path.exists():
                path = self.directory / f"{base}-{number}.txt"
                number += 1
            self._stream = open(path, "w", encoding="utf-8")
        except OSError:
            return None
        self.path = path
        faulthandler.enable(self._stream, all_threads=True)
        return path

    def stop(self) -> None:
        """A clean exit: the file stays only if something was written.

        On Windows `faulthandler` also writes for exceptions the process
        survives — a COM or RPC error inside a shell call — so a file with
        a stack may outlive a clean exit. It says so at its end, or it
        would read as a crash.
        """
        if self._stream is None:
            return
        faulthandler.disable()
        try:
            self._stream.flush()
            written = self.path is not None and self.path.stat().st_size > 0
            if written:
                self._stream.write(
                    "\nThe process exited normally after this: the stack above"
                    " is of an exception it survived, not of a crash.\n"
                )
        except OSError:
            written = True
        self._stream.close()
        self._stream = None
        try:
            if not written and self.path is not None:
                self.path.unlink()
        except OSError:
            pass

    def _remove_empty(self) -> None:
        """Empty crash files of processes that were killed, not crashed.

        One still held by a running process cannot be deleted on Windows,
        and is left alone.
        """
        try:
            entries = list(self.directory.glob(f"{CRASH_PREFIX}*.txt"))
        except OSError:
            return
        for path in entries:
            try:
                if path.stat().st_size == 0:
                    path.unlink()
            except OSError:
                pass
