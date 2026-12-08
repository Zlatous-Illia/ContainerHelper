"""The collection worker: the steps in a process of their own, talking in files.

Automatic collection needs administrator rights (`/filesystem NTFS` asks UAC
for every container otherwise), and rights cannot be dropped once taken. So
the window stays without them and starts a worker that has them: the same
program with `--worker collect` and the whole plan in its arguments, through
one UAC prompt. A worker started by a window that already has rights needs
no prompt at all.

They talk through files in `data\\jobs\\<id>\\`, never a socket: a file
outlives either side, and a window that closes or dies mid-collection finds
the job again at its next start.

- `lock` — held open, unshared, by the worker for its whole life. Windows
  closes it when the process dies, however it dies, so "cannot open it"
  means "the worker lives". No PID, which Windows hands to the next process,
  and no heartbeat, which a long VeraCrypt call would stop.
- `events.jsonl` — what happened, a JSON line per event, each line flushed
  to disk before the next step: `start`, `removed`, `step`, `result` (with
  the measurement's fields), `done`. Measurements reach `Records.json` only
  through the window, which reads them from here; once it has saved them it
  renames the file to `events.done`.
- `progress.json` — where the current step is, replaced whole at most ten
  times a second.
- `cancel` — made by the window. The worker looks for it where the in-process
  collection looked at its stop flag: between steps and inside the writing of
  a file set. It is the only way from the window into the worker, and there
  is nothing in it to forge.
- `plan.json` — the plan as the window made it.
- `carried` — how many events from the first the window has put into the
  store: one that follows the job again, or a later start, puts only the
  rest.

A window's start goes through the jobs (`survey`): it follows a live one,
carries the measurements of a dead one into the store, and removes what is
carried or never started.

What goes into the files are keys and numbers, never finished text: the
window switches language on the fly and shows the words in the language of
the moment (`i18n.Message`). An OS error's own text is the exception: there
is no key behind it.

No Qt here: everything but the launch through UAC and the reading on a timer
is tested in one process, on a substituted VeraCrypt.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Callable, Sequence

from . import __version__, journal, system
from .collect import PHASES, Collector, Measurement, Progress, Step, StepResult
from .fileset import fileset_by_key
from .i18n import LANGUAGES, Message, message, set_language
from .model import DEFAULT_CLUSTER_BYTES, MetadataModel
from .paths import program_dir
from .veracrypt import VeraCrypt, install_at, orphans, remove_container

#: The folder of jobs inside the data folder, one subfolder per job.
JOBS_DIR_NAME = "jobs"

LOCK_NAME = "lock"
EVENTS_NAME = "events.jsonl"
#: The events once the window has saved their measurements.
DONE_NAME = "events.done"
PROGRESS_NAME = "progress.json"
CANCEL_NAME = "cancel"
PLAN_NAME = "plan.json"
CARRIED_NAME = "carried"

#: The command-line switches of the worker. `--worker` is what `__main__`
#: looks for before Qt is imported: the worker has no window.
WORKER_ARGUMENT = "--worker"
WORKER_COLLECT = "collect"
PLAN_ARGUMENT = "--plan"
PLAN_FILE_ARGUMENT = "--plan-file"
PLAN_HASH_ARGUMENT = "--plan-sha256"

#: The longest plan passed in the arguments themselves, in characters of
#: base64. The plan goes in the arguments and not in a file because a file
#: can be replaced between the UAC prompt and the reading; past this length
#: it goes in a file all the same, and its SHA-256 in the arguments closes
#: that gap. A full plan is about 4 000 characters; a process command line
#: holds 32 767. Whether `ShellExecuteEx` passes this much through `runas`
#: is a live check.
PLAN_ARGUMENT_LIMIT = 8000

#: The version of the plan's format: a worker of another build must refuse a
#: plan it would read wrong rather than measure something else.
PLAN_VERSION = 1

#: How often the progress file is written and the cancel file looked for, in
#: seconds. Ten thousand files would mean ten thousand writes otherwise.
PROGRESS_INTERVAL = 0.1

#: How many times the progress file's replacement is tried. The window holds
#: the file open for a moment while reading it, and Windows refuses to
#: replace an open file; a tick missed after that is no loss, the next one
#: comes a tenth of a second later.
REPLACE_ATTEMPTS = 5
REPLACE_PAUSE = 0.02

#: Exit codes of the worker. Nobody reads them but a person in a console: the
#: window learns everything from the files.
EXIT_OK = 0
EXIT_BAD_PLAN = 2
EXIT_BUSY = 3

#: A job id, exactly as `new_job_id` makes it: it becomes a folder name, so
#: nothing that leads elsewhere and no device name such as `NUL`.
JOB_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")

#: How many times the worker tries to take its lock, and the pause between.
#: The window's liveness check opens the same file for a moment, and while it
#: does, the lock cannot be taken: a worker starting just then must not take
#: that moment for another worker.
HOLD_ATTEMPTS = 20
HOLD_PAUSE = 0.05

#: How long a started worker may go without taking its lock, in seconds,
#: before the window counts it as one that never started. The UAC prompt is
#: answered before the launch returns, so this is only the start of the
#: process: a second from the sources, several for a one-file build that
#: unpacks itself first. A plan the worker refused ends it the same silent
#: way — it has no data folder to say so in.
START_GRACE = 60.0

#: How many times the events file's renaming is tried, and the pause
#: between. An antivirus scanning the fresh file holds it for a moment, and
#: Windows refuses to rename an open file.
RENAME_ATTEMPTS = 10
RENAME_PAUSE = 0.1

#: How old a job without a worker and without an event must be, in seconds,
#: before a window start removes it as a launch that never happened. Not at
#: once: the plan is written before the UAC prompt, and another copy of the
#: program may still have that prompt open — the folder is its job.
STALE_AFTER = 60 * 60.0


class PlanError(ValueError):
    """The plan cannot be read: damaged, forged or of another format."""


def jobs_dir(data_dir: Path) -> Path:
    return Path(data_dir) / JOBS_DIR_NAME


def live_jobs(data_dir: Path) -> list[Path]:
    """The jobs whose worker holds its lock right now.

    A second worker beside a live one would sweep its containers as orphans,
    take the same drive letter and measure the other's volume.
    """
    root = jobs_dir(data_dir)
    try:
        folders = sorted(item for item in root.iterdir() if item.is_dir())
    except OSError:
        return []
    return [folder for folder in folders if JobFiles(folder).is_alive()]


def new_job_id(now: datetime | None = None) -> str:
    """The time, to sort by, and a random tail, so two never collide."""
    now = now or datetime.now()
    return f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"


# --- the plan --------------------------------------------------------------


@dataclass(frozen=True)
class Plan:
    """Everything the worker needs, and nothing it would have to look up.

    The metadata model travels as its numbers: the worker sizes the space a
    step needs by it, and it must be the window's model, not the factory
    one. The language is the window's at the start, for the worker's log:
    an error text there is quoted as the person was shown it.
    """

    job_id: str
    data_dir: Path
    workdir: Path
    veracrypt_dir: Path
    veracrypt_version: str
    steps: tuple[Step, ...]
    ntfs_points: tuple[tuple[int, int], ...] = ()
    ntfs_base: int = MetadataModel().base
    ntfs_rate: float = MetadataModel().rate
    cluster_bytes: int = DEFAULT_CLUSTER_BYTES
    language: str = "en"

    @property
    def ntfs(self) -> MetadataModel:
        return MetadataModel(self.ntfs_points, self.ntfs_base, self.ntfs_rate)

    @property
    def directory(self) -> Path:
        return jobs_dir(self.data_dir) / self.job_id

    def to_json(self) -> dict:
        return {
            "version": PLAN_VERSION,
            "id": self.job_id,
            "data": str(self.data_dir),
            "workdir": str(self.workdir),
            "veracrypt": [str(self.veracrypt_dir), self.veracrypt_version],
            "language": self.language,
            "cluster": self.cluster_bytes,
            "ntfs": {
                "points": [list(point) for point in self.ntfs_points],
                "base": self.ntfs_base,
                "rate": self.ntfs_rate,
            },
            # Arrays, not objects: the plan rides in a command line.
            "steps": [
                [
                    step.container_mib,
                    step.dynamic,
                    step.quick,
                    step.self_check,
                    step.key,
                    step.predicted_mib,
                    step.predicted_safety_mib,
                ]
                for step in self.steps
            ],
        }

    @classmethod
    def from_json(cls, data) -> "Plan":
        """The inverse of `to_json`. Everything is checked, PlanError on
        anything off: the worker runs with rights, and a plan it cannot vouch
        for is refused, not guessed at."""
        try:
            return cls._from_json(data)
        except PlanError:
            raise
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise PlanError(f"malformed plan: {exc}") from exc

    @classmethod
    def _from_json(cls, data) -> "Plan":
        if not isinstance(data, dict) or type(data.get("version")) is not int or (
            data["version"] != PLAN_VERSION
        ):
            raise PlanError("not a plan of this version")
        job_id = _text(data["id"])
        if not JOB_ID.fullmatch(job_id):
            raise PlanError(f"bad job id {job_id!r}")
        veracrypt_dir, version = data["veracrypt"]
        language = _text(data["language"])
        if language not in LANGUAGES:
            raise PlanError(f"unknown language {language!r}")
        ntfs = data["ntfs"]
        rate = ntfs["rate"]
        if (
            isinstance(rate, bool)
            or not isinstance(rate, (int, float))
            or not math.isfinite(rate)
            or rate < 0
        ):
            raise PlanError("bad model rate")
        cluster = _number(data["cluster"])
        if cluster <= 0:
            raise PlanError(f"bad cluster {cluster!r}")
        return cls(
            job_id=job_id,
            data_dir=_absolute(data["data"]),
            workdir=_absolute(data["workdir"]),
            veracrypt_dir=_absolute(veracrypt_dir),
            veracrypt_version=_text(version),
            steps=tuple(_step(item) for item in data["steps"]),
            ntfs_points=tuple(
                (_number(volume), _number(overhead)) for volume, overhead in ntfs["points"]
            ),
            ntfs_base=_number(ntfs["base"]),
            ntfs_rate=float(rate),
            cluster_bytes=cluster,
            language=language,
        )

    def encode(self) -> bytes:
        return json.dumps(
            self.to_json(), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")

    @classmethod
    def decode(cls, raw: bytes) -> "Plan":
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise PlanError(f"plan is not JSON: {exc}") from exc
        return cls.from_json(data)


def _no_constant(name: str):
    raise PlanError(f"{name} is not a number of a plan")


def _text(value) -> str:
    if not isinstance(value, str):
        raise PlanError(f"expected text, got {value!r}")
    return value


def _number(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PlanError(f"expected a whole number, got {value!r}")
    return value


def _flag(value) -> bool:
    if not isinstance(value, bool):
        raise PlanError(f"expected true or false, got {value!r}")
    return value


def _absolute(value) -> Path:
    path = Path(_text(value))
    if not path.is_absolute():
        raise PlanError(f"not an absolute path: {value!r}")
    return path


def _step(item) -> Step:
    mib, dynamic, quick, self_check, key, predicted, safety = item
    fileset = None
    if _text(key):
        fileset = fileset_by_key(key)
        if fileset is None:
            raise PlanError(f"unknown file set {key!r}")
    container_mib = _number(mib)
    if container_mib <= 0:
        raise PlanError(f"bad container size {mib!r}")
    if _number(predicted) < 0 or _number(safety) < 0:
        raise PlanError("negative prediction")
    return Step(
        container_mib=container_mib,
        dynamic=_flag(dynamic),
        quick=_flag(quick),
        self_check=_flag(self_check),
        fileset=fileset,
        predicted_mib=_number(predicted),
        predicted_safety_mib=_number(safety),
    )


# --- launching -------------------------------------------------------------


def worker_arguments(plan: Plan) -> list[str]:
    """Make the job's folder and the worker's arguments for the plan.

    The plan is also left in the folder as `plan.json`: a window that starts
    after this one died finds there what the steps of the events were. When
    the plan is too long for the arguments, that same file is what the
    worker reads, its SHA-256 in the arguments vouching for it.
    """
    directory = plan.directory
    directory.mkdir(parents=True, exist_ok=True)
    raw = plan.encode()
    path = directory / PLAN_NAME
    path.write_bytes(raw)
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    if len(encoded) <= PLAN_ARGUMENT_LIMIT:
        return [WORKER_ARGUMENT, WORKER_COLLECT, PLAN_ARGUMENT, encoded]
    return [
        WORKER_ARGUMENT,
        WORKER_COLLECT,
        PLAN_FILE_ARGUMENT,
        str(path),
        PLAN_HASH_ARGUMENT,
        hashlib.sha256(raw).hexdigest(),
    ]


def worker_command(arguments: Sequence[str]) -> tuple[str, list[str]]:
    """The program to start: the exe itself in a build, python -m from source."""
    prefix = [] if getattr(sys, "frozen", False) else ["-m", "containerhelper"]
    return sys.executable, [*prefix, *arguments]


def launch_worker(plan: Plan, window_is_admin: bool) -> bool:
    """Start the worker for the plan. False — it did not start.

    Without rights, through the UAC prompt: one prompt for the whole run.
    A window that has rights already starts it as a plain child process,
    without a prompt and without a console window. Either way the worker
    lives on its own: closing the window does not end it.
    """
    executable, arguments = worker_command(worker_arguments(plan))
    if not window_is_admin:
        return system.launch_elevated(executable, arguments, program_dir())
    try:
        subprocess.Popen(
            [executable, *arguments],
            cwd=program_dir(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            **system.no_window_options(),
        )
    except OSError:
        return False
    return True


def _value(argv: Sequence[str], name: str) -> str | None:
    for index, item in enumerate(argv):
        if item == name and index + 1 < len(argv):
            return argv[index + 1]
    return None


def plan_from_arguments(argv: Sequence[str]) -> Plan:
    """The plan the worker was started with. PlanError if there is none to
    trust."""
    if _value(argv, WORKER_ARGUMENT) != WORKER_COLLECT:
        raise PlanError("not a collection worker")
    encoded = _value(argv, PLAN_ARGUMENT)
    if encoded is not None:
        try:
            raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
        except (binascii.Error, ValueError) as exc:
            raise PlanError(f"plan is not base64: {exc}") from exc
        return Plan.decode(raw)
    path, wanted = _value(argv, PLAN_FILE_ARGUMENT), _value(argv, PLAN_HASH_ARGUMENT)
    if path is None or wanted is None:
        raise PlanError("no plan given")
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise PlanError(f"plan file unreadable: {exc}") from exc
    if hashlib.sha256(raw).hexdigest() != wanted.lower():
        raise PlanError("plan file does not match its hash")
    return Plan.decode(raw)


# --- the files of a job ----------------------------------------------------


@dataclass
class JobFiles:
    """The files of one job, from either side.

    The worker holds the lock, appends events, replaces the progress file and
    looks for the cancel file; the window reads, asks whether the lock is
    held and makes the cancel file.
    """

    directory: Path
    #: The pause between attempts at replacing the progress file.
    pause: Callable[[float], None] = staticmethod(time.sleep)

    def __post_init__(self) -> None:
        self.directory = Path(self.directory)

    @property
    def lock(self) -> Path:
        return self.directory / LOCK_NAME

    @property
    def events(self) -> Path:
        return self.directory / EVENTS_NAME

    @property
    def progress(self) -> Path:
        return self.directory / PROGRESS_NAME

    @property
    def done(self) -> Path:
        return self.directory / DONE_NAME

    @property
    def cancel(self) -> Path:
        return self.directory / CANCEL_NAME

    # --- the worker's side -------------------------------------------------

    def hold(self) -> int | None:
        """Take the lock for the life of the process. None — not to be had.

        Tried for a second: the window's liveness check holds the file for a
        moment, and a worker that gave up at once would leave its job with
        neither a lock nor an event, which reads as dead.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        for attempt in range(HOLD_ATTEMPTS):
            if attempt:
                self.pause(HOLD_PAUSE)
            handle = system.hold_file(self.lock)
            if handle is not None:
                return handle
        return None

    def append(self, event: dict) -> None:
        """One event, on disk before this returns.

        Open, append, close, as the log does: the window reads the file while
        the worker writes it, and a line flushed is there even if the process
        dies a moment later.
        """
        line = json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(self.events, "a", encoding="utf-8") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())

    def write_progress(self, data: dict) -> bool:
        """Replace the progress file whole. False — this tick is lost."""
        spare = self.progress.with_name(PROGRESS_NAME + ".tmp")
        try:
            spare.write_text(json.dumps(data), encoding="utf-8")
        except OSError:
            return False
        for attempt in range(REPLACE_ATTEMPTS):
            if attempt:
                self.pause(REPLACE_PAUSE)
            try:
                os.replace(spare, self.progress)
                return True
            except PermissionError:
                continue
            except OSError:
                return False
        return False

    def cancel_requested(self) -> bool:
        return self.cancel.exists()

    # --- the window's side -------------------------------------------------

    def request_cancel(self) -> None:
        self.cancel.write_text("", encoding="utf-8")

    def is_alive(self) -> bool:
        """Whether a worker holds this job now."""
        return system.is_held(self.lock)

    def read_events(self) -> list[dict]:
        """The events written so far.

        A line without its end is being written right now and is left for
        the next reading; a line that is not an event is skipped, not
        trusted.
        """
        try:
            raw = self.events.read_bytes()
        except OSError:
            return []
        # Split on the byte the writer ends a line with, not `splitlines`:
        # that one also breaks on U+2028 and its kin, which a path quoted in
        # an OS error may hold, and every event after it would be lost. The
        # last piece is the line being written, perhaps cut inside a
        # character.
        found = []
        for line in raw.split(b"\n")[:-1]:
            try:
                event = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                found.append(event)
        return found

    def read_progress(self) -> dict | None:
        try:
            data = json.loads(self.progress.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def archive(self) -> bool:
        """Mark the events as carried into the store: `events.jsonl` becomes
        `events.done`. False — the file is still there under its old name,
        and the next window start carries its measurements again, which
        supersede themselves and change nothing."""
        for attempt in range(RENAME_ATTEMPTS):
            if attempt:
                self.pause(RENAME_PAUSE)
            try:
                os.replace(self.events, self.done)
                return True
            except PermissionError:
                continue
            except OSError:
                return False
        return False

    def discard(self) -> None:
        """Remove the job's folder: its worker never started, or what it
        measured is in the store and its containers are gone."""
        shutil.rmtree(self.directory, ignore_errors=True)

    @property
    def plan(self) -> Path:
        return self.directory / PLAN_NAME

    @property
    def carried(self) -> Path:
        return self.directory / CARRIED_NAME

    def read_plan(self) -> Plan | None:
        """The plan the window left in the folder. None — missing or not a
        plan: then the events cannot be matched to their steps."""
        try:
            return Plan.decode(self.plan.read_bytes())
        except (OSError, PlanError):
            return None

    def carried_count(self) -> int:
        """How many events from the first a window has taken into the store
        already. Zero for a missing or damaged count: carrying again is safe,
        merely blind to what the person changed since."""
        try:
            value = int(self.carried.read_text(encoding="ascii").strip())
        except (OSError, ValueError, UnicodeDecodeError):
            return 0
        return max(value, 0)

    def mark_carried(self, count: int) -> None:
        """Record that the events up to `count` are in the store. A
        measurement put again would undo what the person did to it since —
        enable a disabled point, bring back a removed one."""
        try:
            self.carried.write_text(str(count), encoding="ascii")
        except OSError as exc:
            journal.note_error(f"job {self.directory.name}: carried count not written", exc)

    def started(self) -> float | None:
        """When the job began, as a wall-clock time: the worker's taking its
        lock, else the plan's writing — that one comes before the UAC
        prompt. None — the folder cannot be read."""
        for path in (self.lock, self.plan, self.directory):
            try:
                return path.stat().st_mtime
            except OSError:
                continue
        return None


# --- a window's start ------------------------------------------------------


@dataclass
class Survey:
    """What a window start found in `data\\jobs`."""

    #: Jobs whose worker runs now.
    live: list[Path] = field(default_factory=list)
    #: Jobs whose worker is gone with its events not carried, each with its
    #: plan.
    dead: list[tuple[JobFiles, Plan]] = field(default_factory=list)
    #: Jobs carried already (`events.done`), each with its plan or None:
    #: removed once no container of theirs is left.
    done: list[tuple[JobFiles, Plan | None]] = field(default_factory=list)
    #: Launches that never happened, removed.
    removed: int = 0


def survey(data_dir: Path, now: float | None = None) -> Survey:
    """Sort the jobs a window finds at its start.

    A folder whose name is not a job id is not ours and is left alone. One
    with neither a worker nor an event is removed once it is older than
    STALE_AFTER. A dead job whose plan cannot be read keeps its events:
    nothing else says what was measured.
    """
    now = time.time() if now is None else now
    found = Survey()
    root = jobs_dir(data_dir)
    try:
        folders = sorted(item for item in root.iterdir() if item.is_dir())
    except OSError:
        return found
    for folder in folders:
        if not JOB_ID.fullmatch(folder.name):
            continue
        files = JobFiles(folder)
        if files.is_alive():
            found.live.append(folder)
        elif files.events.exists():
            plan = files.read_plan()
            if plan is None:
                journal.note(f"job {folder.name}: events kept, the plan cannot be read")
            else:
                found.dead.append((files, plan))
        elif files.done.exists():
            found.done.append((files, files.read_plan()))
        else:
            started = files.started()
            if started is not None and now - started > STALE_AFTER:
                journal.note(f"job {folder.name}: never started, removed")
                files.discard()
                found.removed += 1
    return found


def measurements_of(files: JobFiles, plan: Plan) -> list[Measurement]:
    """The measurements of a job's events not carried yet, in their order.
    A damaged result is skipped and noted, as the dialog does."""
    found = []
    steps = plan.steps
    for event in files.read_events()[files.carried_count():]:
        index = event.get("index")
        if event["event"] != "result" or type(index) is not int:
            continue
        if not 0 <= index < len(steps):
            continue
        try:
            result = result_from_event(event, steps[index])
        except ValueError as exc:
            journal.note(f"job {plan.job_id}: result {index} damaged: {exc}")
            continue
        if result.measurement is not None:
            found.append(result.measurement)
    return found


def remove_orphans(workdir: Path) -> bool:
    """Remove the containers a dead worker left in its working folder. True
    — none is left.

    Only with no worker alive: a live one may share the folder, and its
    container would be taken for an orphan. One that cannot be removed — its
    volume still mounted — keeps its job's folder, the only record of where
    it lies, for the next start. So does a folder not to be seen now — a
    removable or network drive not attached.
    """
    if not Path(workdir).is_dir():
        journal.note(f"working folder {workdir} not found, its containers not swept")
        return False
    clean = True
    for path in orphans(workdir):
        if remove_container(path):
            journal.note(f"removed orphaned container {path}")
        else:
            clean = False
            journal.note(f"orphaned container not removed: {path}")
    return clean


# --- events ----------------------------------------------------------------


def progress_from(data: dict | None) -> tuple[int, Progress] | None:
    """The step number and its progress back from the progress file. None
    for anything that is not what the worker writes."""
    if not data:
        return None
    phase = data.get("phase")
    if phase not in PHASES:
        return None
    numbers = {}
    for name in ("index", "files_done", "files_total", "bytes_done", "bytes_total"):
        value = data.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        numbers[name] = value
    index = numbers.pop("index")
    return index, Progress(phase, **numbers)


def error_to_json(error: Message | str) -> dict | str:
    return error.to_json() if isinstance(error, Message) else error


def error_from_json(data) -> Message | str:
    """A damaged error stays an error: shown as the JSON it is, not lost."""
    if isinstance(data, str):
        return data
    try:
        return Message.from_json(data)
    except (ValueError, RecursionError):
        return json.dumps(data, ensure_ascii=False)[:500]


def result_event(index: int, result: StepResult) -> dict:
    measurement = result.measurement
    return {
        "event": "result",
        "index": index,
        "measurement": asdict(measurement) if measurement is not None else None,
        "error": error_to_json(result.error),
        "fatal": result.fatal,
        "skipped": result.skipped,
        "required_bytes": result.required_bytes,
        "free_bytes": result.free_bytes,
    }


MEASUREMENT_FIELDS = tuple(item.name for item in fields(Measurement))

#: The measurement's fields that may be None, and the text ones; the rest are
#: whole numbers. A float must not reach a byte counter on its way from the
#: file into `Records.json`.
OPTIONAL_FIELDS = ("file_bytes", "file_count", "file_alloc_bytes", "left_bytes")
TEXT_FIELDS = ("filesystem", "fileset")


def _field(name: str, value):
    if name in TEXT_FIELDS:
        if not isinstance(value, str):
            raise ValueError(f"{name} is not text")
        return value
    if value is None and name in OPTIONAL_FIELDS:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} is not a whole number")
    return value


def result_from_event(event: dict, step: Step) -> StepResult:
    """The step's result back from its event. ValueError on a damaged one."""
    raw = event.get("measurement")
    measurement = None
    if raw is not None:
        if not isinstance(raw, dict):
            raise ValueError("measurement is not an object")
        missing = [name for name in MEASUREMENT_FIELDS if name not in raw]
        if missing:
            raise ValueError(f"measurement lacks {', '.join(missing)}")
        measurement = Measurement(
            **{name: _field(name, raw[name]) for name in MEASUREMENT_FIELDS}
        )
    return StepResult(
        step,
        measurement,
        error=error_from_json(event.get("error", "")),
        fatal=event.get("fatal") is True,
        skipped=event.get("skipped") is True,
        required_bytes=_field("required_bytes", event.get("required_bytes", 0)),
        free_bytes=_field("free_bytes", event.get("free_bytes", 0)),
    )


# --- the worker ------------------------------------------------------------


@dataclass
class Runner:
    """Runs a plan's steps and tells the job's files about each.

    The loop the in-window thread ran, with the files in place of signals.
    """

    plan: Plan
    files: JobFiles
    make_veracrypt: Callable[..., VeraCrypt] = VeraCrypt
    #: The host's free space; None — the working folder's. Replaced in tests.
    free_bytes: Callable[[], int] | None = None
    clock: Callable[[], float] = staticmethod(time.monotonic)

    def __post_init__(self) -> None:
        self._index = 0
        self._last_phase = ""
        self._last_sent = float("-inf")
        self._last_looked = float("-inf")
        self._cancelled = False
        self.measured = self.failed = self.skipped = 0

    def stopping(self, now: bool = False) -> bool:
        """Whether the window asked to stop. Inside a file set's writing this
        is asked per file, and the disk is asked at most ten times a second."""
        moment = self.clock()
        if not self._cancelled and (now or moment - self._last_looked >= PROGRESS_INTERVAL):
            self._last_looked = moment
            self._cancelled = self.files.cancel_requested()
        return self._cancelled

    def _on_progress(self, progress: Progress) -> None:
        moment = self.clock()
        if progress.phase == self._last_phase and moment - self._last_sent < PROGRESS_INTERVAL:
            return
        self._last_sent = moment
        self._last_phase = progress.phase
        self.files.write_progress({"index": self._index, **asdict(progress)})

    def run(self) -> None:
        reason: Message | str = ""
        try:
            reason = self._run()
        except Exception as exc:  # noqa: BLE001
            # Whatever it was, the window must hear the end: otherwise it
            # waits for a worker that is gone, until the lock tells it so.
            journal.note_error("collection worker failed", exc)
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            journal.note(
                f"collection {'stopped: ' + str(reason) if reason else 'finished'}:"
                f" {self.measured} measured, {self.failed} failed,"
                f" {self.skipped} skipped"
            )
            self.files.append({"event": "done", "reason": error_to_json(reason)})

    def _run(self) -> Message | str:
        plan = self.plan
        install = install_at(plan.veracrypt_dir)
        if install is None:
            journal.note(f"VeraCrypt not found in {plan.veracrypt_dir}")
            return message("collect.dialog.install.missing")
        collector = Collector(
            veracrypt=self.make_veracrypt(install),
            workdir=plan.workdir,
            steps=list(plan.steps),
            ntfs=plan.ntfs,
            cluster_bytes=plan.cluster_bytes,
            free_bytes=self.free_bytes,
            progress=self._on_progress,
            should_stop=self.stopping,
        )
        journal.note(
            f"collection started: {len(plan.steps)} steps, VeraCrypt"
            f" {install.directory} {install.version or plan.veracrypt_version},"
            f" working folder {plan.workdir}"
        )
        self.files.append({"event": "start", "steps": len(plan.steps)})
        removed = collector.prepare()
        if removed:
            self.files.append({"event": "removed", "count": len(removed)})

        for index, step in enumerate(collector.steps):
            if self.stopping(now=True):
                return message("collect.dialog.log.stopped")
            self._index = index
            self._last_phase = ""
            self.files.append({"event": "step", "index": index})
            result = collector.run_step(step)
            self.files.append(result_event(index, result))
            if result.skipped:
                self.skipped += 1
            elif self._cancelled and result.measurement is None:
                # Cut off by the cancel inside its file set: not a failure.
                pass
            else:
                self.measured += result.measurement is not None
                self.failed += bool(result.error)
            if result.fatal:
                return result.error
        return ""


def worker_main(argv: Sequence[str]) -> int:
    """`--worker collect`: run the plan, tell the files, exit.

    No window, so no other place for an error but the log; the log is
    started as the window starts its own, in the data folder the plan names.
    """
    try:
        plan = plan_from_arguments(argv)
    except PlanError:
        # No plan, no data folder: nowhere to say it. The window sees a job
        # whose worker never held the lock.
        return EXIT_BAD_PLAN
    set_language(plan.language)
    running = journal.Journal(journal.logs_dir(plan.data_dir))
    running.context["VeraCrypt"] = plan.veracrypt_version
    journal.set_current(running)
    journal.install_hooks()
    crash = journal.CrashDump(journal.logs_dir(plan.data_dir))
    crash.start()
    running.write(
        f"start ContainerHelper {__version__} worker, job {plan.job_id},"
        f" data {plan.data_dir}, administrator {system.is_admin()}"
    )
    files = JobFiles(plan.directory)
    handle = None
    try:
        handle = files.hold()
        if handle is None:
            running.error(f"job {plan.job_id} is held by another worker")
            return EXIT_BUSY
        Runner(plan, files).run()
        return EXIT_OK
    finally:
        system.release_file(handle)
        running.write("worker exit")
        crash.stop()
