"""Dialog for automatic collection of measurements through VeraCrypt.

The collection logic lives in `collect.py` and knows nothing about Qt. Here is
only what the dialog exists for: find VeraCrypt (and ask if it is not found),
show what is going on, and let the user stop it.

The steps run in the collection worker (`jobs.py`), a process of its own
with administrator rights, started through one UAC prompt. The dialog reads
the job's files on a timer, shows the steps, carries each measurement into
the store and asks the worker to stop with a file.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Callable, Sequence

from PySide6.QtCore import QEvent, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from .. import journal, system
from ..collect import (
    INITIAL_RATE_BYTES,
    PHASE_WRITE,
    PHASES,
    Progress,
    Step,
    StepResult,
    free_space,
    phase_share,
    phase_weights,
    plan,
    required_bytes,
    slack_plan,
    slack_step,
    total_bytes,
    written_bytes,
)
from ..fileset import FileSet
from ..formatting import UNIT_AUTO, fmt_both, fmt_with_unit
from ..i18n import Message, current, message, tr, tr_n
from ..jobs import (
    START_GRACE,
    JobFiles,
    Plan,
    error_from_json,
    launch_worker,
    live_jobs,
    new_job_id,
    progress_from,
    result_from_event,
)
from ..model import MIB, CopySlackModel, MetadataModel, SafetyModel
from ..paths import default_data_dir, is_writable
from ..records import UNREAD_VERSION
from .language import repeated_change
from .table import scrollable, wrapped
from ..veracrypt import (
    FORMAT_NAMES,
    MOUNT_NAMES,
    SIGNER,
    find_install,
    install_at,
    missing_report,
    unsigned_files,
    version_notice,
)

#: Keys in settings.ini. Only a VeraCrypt path chosen by hand is remembered:
#: the standard locations are searched anew every time, and there is no point
#: remembering them.
PATH_KEY = "veracrypt/path"
WORKDIR_KEY = "veracrypt/workdir"

def _not_found() -> str:
    return tr(
        "collect.dialog.not_found",
        format_exe=FORMAT_NAMES[0],
        mount_exe=MOUNT_NAMES[0],
    )


#: Line break in tooltips. A constant, as in the other tabs: escaping inside
#: edit templates has already collapsed once.
LINE_BREAK = chr(10)

#: The share of the way after which the remaining-time estimate stops being a
#: guess. Before it, the speed is measured over the first seconds of creating
#: a container and is off several times over.
ETA_AFTER_PERCENT = 5

#: Below this the dialog's content stops being readable: the file set labels
#: collapse and the row of buttons under them slides off the edge. Past it,
#: horizontal scrolling kicks in — the same solution as in the main window's
#: tabs.
MIN_CONTENT_WIDTH = 640

#: Indent of the labels under a check box — the same number as the check
#: boxes themselves.
NOTE_INDENT = 20

#: How often the window reads the job's files and repaints the clock and the
#: bar, in milliseconds. Time used to move only together with progress, and progress
#: comes from the step: during a full format and during mounting there is
#: none at all, and the clock stood still for minutes — the only sign that the
#: program was alive froze exactly when it was needed. A quarter of a second,
#: not a whole one: the bar goes by time through those phases, and moving once
#: a second it moves in jerks.
CLOCK_INTERVAL = 250

#: What the person chose on closing the window mid-collection.
CLOSE_STOP = "stop"
CLOSE_BACKGROUND = "background"
#: What "in the background" means, by whether the dialog stays following the
#: job from the tray.
CLOSE_TEXT = {
    False: "collect.dialog.close.confirm",
    True: "collect.dialog.close.confirm.tray",
}

ModelProvider = Callable[[], "tuple[MetadataModel, CopySlackModel]"]
SafetyProvider = Callable[[], SafetyModel]


def _clock(seconds: float) -> str:
    """Seconds as "m:ss" or "h:mm:ss" — the way the eye reads them."""
    seconds = int(max(seconds, 0))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


class CollectDialog(QDialog):
    """Find VeraCrypt, plan the collection and carry it out."""

    #: A measurement just taken. It goes out at once, one at a time: the
    #: collection runs for hours, and a crash halfway must not cost everything
    #: already measured.
    pointMeasured = Signal(object)
    #: The followed run has ended: whether it was cut short, and the log's
    #: line about it. The window tells it from the tray when the dialog is
    #: not on screen.
    runEnded = Signal(bool, str)

    def __init__(
        self,
        sizes: Sequence[int],
        covered: Sequence[int] = (),
        settings=None,
        data_dir: Path | None = None,
        parent: QWidget | None = None,
        filesets: Sequence[FileSet] = (),
        slack_covered: Sequence[str] = (),
        models: ModelProvider | None = None,
        safety: SafetyProvider | None = None,
        forbidden_sizes: Sequence[int] = (),
    ) -> None:
        super().__init__(parent)
        self.setMinimumWidth(660)

        self._sizes = tuple(sizes)
        self._covered = tuple(covered)
        self._filesets = tuple(filesets)
        #: Keys of the file sets that already have an own measurement. Keys,
        #: not file counts: two sets with n = 1 differ in size, and both
        #: must be measured — comparing them is what checks that copy slack
        #: does not depend on file size.
        self._slack_covered = tuple(slack_covered)
        self._models = models
        self._safety = safety
        #: Sizes a copy-slack measurement must not land on: they are rows of
        #: the coverage table, and the Use factory button in such a row would
        #: disable the copy-slack measurement along with it.
        self._forbidden = tuple(forbidden_sizes)
        #: The steps the scope text was last built from. Read only by the
        #: constructor, right after retranslate built them.
        self._scope_steps: Sequence[Step] = ()
        self._settings = settings
        self._data_dir = data_dir
        #: Set before the widgets are built: redrawing the collection scope
        #: asks for free space, and that happens already during the VeraCrypt
        #: search.
        self._workdir = Path(tempfile.gettempdir())
        self._install = None
        #: Whether the version found is good enough for collection: a very
        #: old one lacks switches the collection cannot run without.
        self._supported = False
        #: The running job's files and plan; None — nothing runs.
        self._job: JobFiles | None = None
        self._plan: Plan | None = None
        #: How many of the job's events have been taken already.
        self._seen = 0
        #: Whether the worker has said anything yet, and when it was started:
        #: a worker without a lock is one that has not started yet only until
        #: it is heard from or START_GRACE runs out.
        self._heard = False
        self._launched = 0.0
        #: Whether the current step is between its start and its result: the
        #: progress file keeps the last tick of a finished step.
        self._step_open = False
        #: Whether the events read are the past of a followed job, not news.
        self._replaying = False
        #: How many events from the first are in the store already, and
        #: whether the event being taken is one of them: its measurement is
        #: shown, not put again — the person may have disabled or removed it
        #: since.
        self._carried = 0
        self._quiet = False
        self._measured = 0
        self._failed = 0
        self._skipped = 0
        #: The window was asked to stop the collection and close: it closes
        #: when the worker ends.
        self._closing = False
        #: Step weights, their phases and their running sum — the denominator
        #: and the reference points for the progress bar.
        self._weights: list[int] = []
        self._phases: list[dict[str, int]] = []
        self._before: list[int] = [0]
        self._total_weight = 0
        #: How fast the run goes, in bytes of weight per second, measured at
        #: phase boundaries — never from the bar, which partly guesses. Both
        #: the remaining time and the pace of the bar through silent phases
        #: come from it. Skipped steps take no time, and their weight is kept
        #: out of the rate.
        self._rate = float(INITIAL_RATE_BYTES)
        self._skipped_weight = 0
        self._started = 0.0
        self._step_started = 0.0
        self._index = 0
        #: The furthest phase the current step has entered, by its place in
        #: PHASES; -1 before the first.
        self._entered = -1
        #: What is running now and since which second. The phase is kept
        #: apart from the detail: "writing files" lasts for minutes, while the
        #: number of bytes written changes ten times a second, and the phase
        #: clock would reset along with it.
        self._phase = ""
        self._detail = ""
        self._phase_started = 0.0
        #: The share of the write done, as the step last reported it.
        self._write_share = 0.0
        #: The largest weight done reached. The bar has no right to move
        #: backwards.
        self._done = 0

        #: The window's clock, and the reading of the job's files. It runs on
        #: its own, not from progress: see CLOCK_INTERVAL.
        self._clock = QTimer(self)
        self._clock.setInterval(CLOCK_INTERVAL)
        self._clock.timeout.connect(self._tick)

        #: Replaceable handlers: a modal window in the middle of the logic
        #: cannot be closed from a test, and a worker started with rights
        #: cannot be taken back.
        self.report_error = self._show_error
        self.confirm = self._ask_confirmation
        self.ask_close = self._ask_close
        #: Whether "in the background" keeps this dialog following the job,
        #: hidden: the window says yes while it lives in the tray. Otherwise
        #: the dialog lets the job go, and the next start carries it.
        self.keep_in_background: Callable[[], bool] = lambda: False
        self.ask_directory = self._ask_directory
        self.find_install = find_install
        self.is_admin = system.is_admin
        self.network_drive = system.network_drive
        self.file_signer = system.file_signer
        self.launch_worker = launch_worker

        # Everything except the buttons lives under scrolling. The window asks
        # for 1178 pixels of height — more than the screen has — and without
        # scrolling Qt squashes the labels: the line with a file set's cost
        # got zero height, and the text vanished entirely. The buttons stay
        # outside: Stop must be at hand without scrolling the window.
        content = QWidget()
        inner = QVBoxLayout(content)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.addWidget(self._build_intro())
        inner.addWidget(self._build_install_box())
        inner.addWidget(self._build_workdir_box())
        inner.addWidget(self._build_scope_box())
        inner.addWidget(self._build_rights_box())
        inner.addWidget(self._build_progress())

        layout = QVBoxLayout(self)
        layout.addWidget(scrollable(content, MIN_CONTENT_WIDTH), 1)
        layout.addLayout(self._build_buttons())
        self.resize(760, 820)

        self._restore_install()
        self._restore_workdir()
        # The text half of the scope is built by retranslate, from the same
        # steps: worked out a second time, they would cost a second pass of
        # the models over the whole plan for nothing.
        self.retranslate()
        self._refresh_scope_controls(self._scope_steps)

    def retranslate(self) -> None:
        """Set the static text in the current language and rebuild the text
        made from data.

        The scope is rebuilt as text only: `_refresh_scope` also resets the
        progress bar, and a language switch mid-collection must not do that.
        Lines already in the log stay as written.
        """
        self.setWindowTitle(tr("collect.dialog.title"))
        self.intro_label.setText(tr("collect.dialog.intro"))
        self.install_button.setText(tr("collect.dialog.install.button"))
        self.install_button.setToolTip(
            tr(
                "collect.dialog.install.button.tip",
                format_exe=FORMAT_NAMES[0],
                mount_exe=MOUNT_NAMES[0],
            )
        )
        self.version_label.setToolTip(tr("collect.dialog.version.tip"))
        self.workdir_group.setTitle(tr("collect.dialog.workdir.group"))
        self.workdir_label.setToolTip(tr("collect.dialog.workdir.tip"))
        self.workdir_button.setText(tr("collect.dialog.workdir.button"))
        self.space_label.setToolTip(tr("collect.dialog.space.tip"))
        self.scope_group.setTitle(tr("collect.dialog.scope.group"))
        self.want_ntfs.setText(tr("collect.dialog.ntfs"))
        self.want_ntfs.setToolTip(tr("collect.dialog.ntfs.tip"))
        self.want_slack.setText(tr("collect.dialog.slack"))
        self.want_slack.setToolTip(tr("collect.dialog.slack.tip"))
        self.everything.setToolTip(tr("collect.dialog.everything.tip"))
        self.with_self_check.setText(tr("collect.dialog.self_check"))
        self.with_self_check.setToolTip(tr("collect.dialog.self_check.tip"))
        for item in self._filesets:
            self.fileset_boxes[item.key].setText(tr(item.title))
        for button, title, tip in self._mark_buttons:
            button.setText(tr(title))
            button.setToolTip(tr(tip))
        self.rights_group.setTitle(tr("collect.dialog.rights.group"))
        self.progress.setToolTip(tr("collect.dialog.progress.tip"))
        self.progress_label.setToolTip(tr("collect.dialog.status.tip"))
        self.log.setToolTip(tr("collect.dialog.log.tip"))
        self.start_button.setText(tr("collect.dialog.start"))
        self.stop_button.setText(tr("collect.dialog.stop"))
        self.stop_button.setToolTip(tr("collect.dialog.stop.tip"))
        self.close_button.setText(tr("collect.dialog.close"))

        self._show_install()
        self._show_workdir()
        self._refresh_rights()
        self._refresh_scope_text(self.steps())
        if self.running():
            self._show_progress()

    def event(self, event) -> bool:
        if repeated_change(self, event):
            return True
        return super().event(event)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            self.retranslate()
        super().changeEvent(event)

    # --- building ----------------------------------------------------------

    def _build_intro(self) -> QLabel:
        text = QLabel()
        text.setWordWrap(True)
        text.setStyleSheet("color: palette(mid);")
        self.intro_label = text
        return text

    def _build_install_box(self) -> QGroupBox:
        group = QGroupBox("VeraCrypt")
        outer = QVBoxLayout(group)
        row = QHBoxLayout()
        outer.addLayout(row)

        self.install_label = QLabel()
        self.install_label.setWordWrap(True)
        self.install_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.install_label, 1)

        self.install_button = QPushButton()
        self.install_button.clicked.connect(self._choose_install)
        row.addWidget(self.install_button)

        self.version_label = QLabel()
        self.version_label.setWordWrap(True)
        self.version_label.setStyleSheet("color: palette(mid);")
        outer.addWidget(self.version_label)
        return group

    def _build_workdir_box(self) -> QGroupBox:
        group = QGroupBox()
        self.workdir_group = group
        outer = QVBoxLayout(group)
        row = QHBoxLayout()
        outer.addLayout(row)

        self.workdir_label = QLabel()
        self.workdir_label.setWordWrap(True)
        self.workdir_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        row.addWidget(self.workdir_label, 1)

        self.workdir_button = QPushButton()
        self.workdir_button.clicked.connect(self._choose_workdir)
        row.addWidget(self.workdir_button)

        self.space_label = QLabel()
        self.space_label.setWordWrap(True)
        self.space_label.setStyleSheet("color: palette(mid);")
        outer.addWidget(self.space_label)
        return group

    def _build_scope_box(self) -> QGroupBox:
        group = QGroupBox()
        self.scope_group = group
        layout = QVBoxLayout(group)

        self.want_ntfs = QCheckBox()
        self.want_ntfs.setChecked(True)
        self.want_ntfs.toggled.connect(self._refresh_scope)
        layout.addWidget(self.want_ntfs)
        layout.addWidget(self._build_ntfs_options())

        self.want_slack = QCheckBox()
        self.want_slack.setChecked(bool(self._filesets))
        self.want_slack.toggled.connect(self._refresh_scope)
        layout.addWidget(self.want_slack)
        layout.addWidget(self._build_slack_options())

        self.scope_summary = QLabel()
        self.scope_summary.setWordWrap(True)
        self.scope_summary.setStyleSheet("color: palette(mid);")
        layout.addWidget(self.scope_summary)
        return group

    def _build_ntfs_options(self) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(NOTE_INDENT, 0, 0, 0)

        self.only_missing = QRadioButton()
        # No tooltip: it retold the radio button's own label.
        self.only_missing.setChecked(True)
        self.only_missing.toggled.connect(self._refresh_scope)
        layout.addWidget(self.only_missing)

        self.everything = QRadioButton()
        layout.addWidget(self.everything)

        self.with_self_check = QCheckBox()
        self.with_self_check.setChecked(True)
        self.with_self_check.toggled.connect(self._refresh_scope)
        layout.addWidget(self.with_self_check)

        self.ntfs_options = box
        return box

    def _build_slack_options(self) -> QWidget:
        """A check box per file set: "measure all" and "measure some".

        A list of check boxes, not a table: a file set is described in one
        line, and the choice is made with the mouse, one at a time — exactly
        when some of the sets are already measured or do not fit on the disk.
        """
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(NOTE_INDENT, 0, 0, 0)

        self.fileset_boxes: dict[str, QCheckBox] = {}
        #: A file set's cost and state go in a separate label under the check
        #: box. They do not belong in the check box itself: QCheckBox does not
        #: wrap lines, and the Russian line "10 000 files of 1 KiB — 10000
        #: files, 39.06 MiB by clusters, 61.5 MiB needed, own measurement
        #: already exists" asks for 1224 pixels in a 660-pixel window and got
        #: cut off exactly at the most important part — at «уже есть».
        self.fileset_notes: dict[str, QLabel] = {}
        for item in self._filesets:
            check = QCheckBox()
            check.setChecked(item.key not in self._slack_covered)
            check.toggled.connect(self._refresh_scope)
            layout.addWidget(check)
            self.fileset_boxes[item.key] = check

            note = wrapped(QLabel())
            note.setStyleSheet("color: palette(mid);")
            note.setContentsMargins(NOTE_INDENT, 0, 0, 0)
            layout.addWidget(note)
            self.fileset_notes[item.key] = note

        row = QHBoxLayout()
        #: The "all" and "none" buttons with the keys of their text.
        self._mark_buttons: list[tuple[QPushButton, str, str]] = []
        for title, wanted, tip in (
            ("collect.dialog.all", True, "collect.dialog.all.tip"),
            ("collect.dialog.none", False, "collect.dialog.none.tip"),
        ):
            button = QPushButton()
            button.clicked.connect(lambda _=False, value=wanted: self._set_all(value))
            row.addWidget(button)
            self._mark_buttons.append((button, title, tip))
        row.addStretch(1)
        layout.addLayout(row)

        self.slack_options = box
        return box

    def _set_all(self, wanted: bool) -> None:
        for check in self.fileset_boxes.values():
            check.blockSignals(True)
            check.setChecked(wanted)
            check.blockSignals(False)
        self._refresh_scope()

    def _build_rights_box(self) -> QGroupBox:
        group = QGroupBox()
        self.rights_group = group
        row = QHBoxLayout(group)

        self.rights_label = QLabel()
        self.rights_label.setWordWrap(True)
        row.addWidget(self.rights_label, 1)
        return group

    def _build_progress(self) -> QWidget:
        box = QWidget()
        layout = QVBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)

        self.progress = QProgressBar()
        layout.addWidget(self.progress)

        self.progress_label = QLabel()
        self.progress_label.setWordWrap(True)
        self.progress_label.setStyleSheet("color: palette(mid);")
        layout.addWidget(self.progress_label)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(160)
        layout.addWidget(self.log)
        return box

    def _build_buttons(self) -> QHBoxLayout:
        row = QHBoxLayout()
        self.start_button = QPushButton()
        self.start_button.clicked.connect(self._start)
        row.addWidget(self.start_button)

        self.stop_button = QPushButton()
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop)
        row.addWidget(self.stop_button)

        row.addStretch(1)
        self.close_button = QPushButton()
        self.close_button.clicked.connect(self.reject)
        row.addWidget(self.close_button)
        return row

    # --- VeraCrypt ---------------------------------------------------------

    def _restore_install(self) -> None:
        remembered = self._stored(PATH_KEY)
        self._install = self.find_install([remembered] if remembered else [])

    def _refresh_install(self) -> None:
        self._show_install()
        self._refresh_scope()

    def _show_install(self) -> None:
        """The install and version labels; also whether the version will do."""
        if self._install is None:
            self.install_label.setText(_not_found())
            self._supported, notice = False, ""
        else:
            self.install_label.setText(self._install.title)
            self._supported, notice = version_notice(self._install)
        self.version_label.setText(notice)
        self.version_label.setVisible(bool(notice))

    def _choose_install(self) -> None:
        chosen = self.ask_directory(
            tr("collect.dialog.install.ask"), self._install_start_dir()
        )
        if not chosen:
            return
        found = install_at(chosen)
        if found is None:
            self.report_error(
                tr("collect.dialog.install.missing"), missing_report(chosen)
            )
            return
        self._install = found
        self._remember(PATH_KEY, str(found.directory))
        self._refresh_install()

    def _install_start_dir(self) -> str:
        if self._install is not None:
            return str(self._install.directory)
        remembered = self._stored(PATH_KEY)
        return remembered or ""

    # --- working folder ----------------------------------------------------

    def _restore_workdir(self) -> None:
        remembered = self._stored(WORKDIR_KEY)
        self._workdir = Path(remembered) if remembered else Path(tempfile.gettempdir())

    def _refresh_workdir(self) -> None:
        self._show_workdir()
        self._refresh_scope()

    def _show_workdir(self) -> None:
        free = self.free_bytes()
        self.workdir_label.setText(
            tr("collect.dialog.workdir.free", path=self._workdir, free=fmt_both(free))
            if free
            else tr("collect.dialog.workdir.unavailable", path=self._workdir)
        )

    def free_bytes(self) -> int:
        return free_space(self._workdir)

    def _choose_workdir(self) -> None:
        chosen = self.ask_directory(
            tr("collect.dialog.workdir.ask"), str(self._workdir)
        )
        if not chosen:
            return
        self._workdir = Path(chosen)
        self._remember(WORKDIR_KEY, chosen)
        self._refresh_workdir()

    # --- permissions -------------------------------------------------------

    def _refresh_rights(self) -> None:
        self.rights_label.setText(
            tr("collect.dialog.rights.admin")
            if self.is_admin()
            else tr("collect.dialog.rights.none")
        )

    def _signature_trusted(self) -> bool:
        """Whether to go on with these exe files: signed by IDRIX, or the
        person was warned and went on all the same.

        A warning, not a refusal: an own build or a new name on IDRIX's
        certificate is not an attack. But the worker runs these files with
        administrator rights, and the folder was chosen by a window without
        them — whoever can write there can put any program in.
        """
        found = unsigned_files(self._install, self.file_signer)
        if not found:
            return True
        lines = LINE_BREAK.join(
            f"{path.name}: {signer or tr('collect.dialog.signature.nobody')}"
            for path, signer in found
        )
        agreed = self.confirm(
            tr("collect.dialog.signature.title"),
            tr("collect.dialog.signature.text", files=lines, signer=SIGNER),
        )
        journal.note(
            "VeraCrypt signature: "
            + "; ".join(f"{path} signed by {signer or 'nobody'}" for path, signer in found)
            + (", the person went on" if agreed else ", the person stopped")
        )
        return agreed

    # --- plan --------------------------------------------------------------

    def current_models(self) -> tuple[MetadataModel, CopySlackModel]:
        return self._models() if self._models is not None else (MetadataModel(), CopySlackModel())

    def chosen_filesets(self) -> list[FileSet]:
        if not self.want_slack.isChecked():
            return []
        return [
            item
            for item in self._filesets
            if self.fileset_boxes[item.key].isChecked()
        ]

    def steps(self) -> list[Step]:
        """The whole plan: empty volumes first, then file sets cheapest first.

        File sets come after the NTFS points on purpose. They cost more space,
        and they are computed more precisely once the metadata model has been
        refined by fresh measurements: it is that model that sizes the
        container for a file set.
        """
        steps: list[Step] = []
        if self.want_ntfs.isChecked():
            covered = () if self.everything.isChecked() else self._covered
            steps.extend(
                plan(
                    self._sizes,
                    covered,
                    self_check=self.with_self_check.isChecked(),
                )
            )

        filesets = self.chosen_filesets()
        if filesets:
            ntfs, slack = self.current_models()
            steps.extend(
                slack_plan(
                    filesets,
                    ntfs=ntfs,
                    slack=slack,
                    safety=self._safety() if self._safety is not None else None,
                    forbidden=self._forbidden,
                )
            )
        return steps

    def _refresh_scope(self) -> None:
        steps = self.steps()
        self._refresh_scope_text(steps)
        self._refresh_scope_controls(steps)

    def _refresh_scope_controls(self, steps: Sequence[Step]) -> None:
        """What the scope shows and allows: the options of the chosen kinds,
        the progress bar's length and the Start button."""
        self.ntfs_options.setVisible(self.want_ntfs.isChecked())

        self.want_slack.setVisible(bool(self._filesets))
        self.slack_options.setVisible(
            bool(self._filesets) and self.want_slack.isChecked()
        )

        if self.running():
            # The bar and Start belong to the run until it ends.
            return
        self.progress.setMaximum(max(self._plan_weight(steps) // MIB, 1))
        self.progress.setValue(0)
        self.start_button.setEnabled(bool(steps) and self._supported)

    def _refresh_scope_text(self, steps: Sequence[Step]) -> None:
        """The scope's text alone: the radio buttons, the file set notes and
        the summary. Leaves the progress bar and the buttons as they are."""
        self._scope_steps = steps
        missing = len([size for size in self._sizes if size not in self._covered])
        self.only_missing.setText(tr("collect.dialog.only_missing", n=missing))
        self.everything.setText(tr("collect.dialog.everything", n=len(self._sizes)))
        self._refresh_fileset_labels()
        self._refresh_scope_summary(steps)

    def _plan_weight(self, steps: Sequence[Step]) -> int:
        ntfs, _slack = self.current_models()
        return total_bytes(steps, ntfs)

    def _refresh_fileset_labels(self) -> None:
        """Add each file set's cost and state to it.

        The file count and volume are what a set is chosen for; the space
        required and "already measured" are what it is turned down for.
        """
        if not self._filesets:
            return
        ntfs, slack = self.current_models()
        free = self.free_bytes()
        for item in self._filesets:
            step = self._preview_step(item, ntfs, slack)
            need = required_bytes(step, ntfs)
            parts = [
                tr_n("collect.dialog.fileset.files", item.file_count),
                tr(
                    "collect.dialog.fileset.alloc",
                    size=fmt_with_unit(item.alloc_bytes(), UNIT_AUTO),
                ),
                tr("collect.dialog.fileset.need", size=fmt_with_unit(need, UNIT_AUTO)),
            ]
            if item.key in self._slack_covered:
                parts.append(tr("collect.dialog.fileset.covered"))
            if free and free < need:
                parts.append(tr("collect.dialog.fileset.short"))
            check = self.fileset_boxes[item.key]
            self._set_note(self.fileset_notes[item.key], ", ".join(parts))
            check.setToolTip(
                tr(
                    "collect.dialog.fileset.tip",
                    container=step.container_mib,
                    predicted=step.predicted_mib,
                    safety=step.predicted_safety_mib,
                )
            )

    @staticmethod
    def _set_note(note: QLabel, text: str) -> None:
        """The label under a file set's check box, with height for wrapping.

        The height has to be set by hand: under scrolling the layout squeezes
        a wrapped label down to one line and below — a QLabel's minimum
        height does not depend on its width — and the second line vanished
        entirely. The width taken is not the current one but the guaranteed
        one: the content will not get narrower than that, past it horizontal
        scrolling kicks in.
        """
        note.setText(text)
        width = max(note.width(), MIN_CONTENT_WIDTH - NOTE_INDENT * 2)
        note.setMinimumHeight(note.heightForWidth(width))

    def _preview_step(self, item: FileSet, ntfs, slack) -> Step:
        return slack_step(
            item, ntfs, slack,
            self._safety() if self._safety is not None else None,
            forbidden=self._forbidden,
        )

    def _refresh_scope_summary(self, steps: Sequence[Step]) -> None:
        ntfs, _slack = self.current_models()
        free = self.free_bytes()
        peak = max((required_bytes(step, ntfs) for step in steps), default=0)
        self.space_label.setText(
            tr(
                "collect.dialog.space.peak",
                peak=fmt_with_unit(peak, UNIT_AUTO),
                free=fmt_with_unit(free, UNIT_AUTO),
            )
            if steps
            else tr("collect.dialog.space.free", free=fmt_with_unit(free, UNIT_AUTO))
        )
        if not steps:
            self.scope_summary.setText(tr("collect.dialog.scope.nothing"))
            return
        text = tr(
            "collect.dialog.scope.summary",
            count=len(steps),
            weight=fmt_with_unit(written_bytes(steps, ntfs), UNIT_AUTO),
            peak=fmt_with_unit(peak, UNIT_AUTO),
        )
        short = [step for step in steps if required_bytes(step, ntfs) > free]
        if free and short:
            text += " " + tr("collect.dialog.scope.short", count=len(short))
        self.scope_summary.setText(text)

    # --- collection run ----------------------------------------------------

    def _start(self) -> None:
        if self.running():
            return
        if self._install is None:
            self.report_error(tr("collect.dialog.install.missing"), _not_found())
            return
        if not is_writable(self._workdir):
            self.report_error(
                tr("collect.dialog.workdir.denied.title"),
                tr("collect.dialog.workdir.denied", path=self._workdir),
            )
            return

        if not self._folders_reachable():
            return

        busy = live_jobs(self._data_dir or default_data_dir())
        if busy:
            journal.note(f"collection not started: job {busy[0].name} still runs")
            self.report_error(tr("collect.dialog.busy.title"), tr("collect.dialog.busy"))
            return
        if not self._signature_trusted():
            return

        steps = self.steps()
        ntfs, _slack = self.current_models()
        if not self.confirm(
            tr("collect.dialog.start.confirm.title"),
            tr(
                "collect.dialog.start.confirm",
                count=len(steps),
                weight=fmt_with_unit(written_bytes(steps, ntfs), UNIT_AUTO),
            ),
        ):
            return

        plan = self._make_plan(steps, ntfs)
        job = JobFiles(plan.directory)
        try:
            started = self.launch_worker(plan, self.is_admin())
        except OSError as exc:
            journal.note_error("collection worker not started", exc)
            started = False
        if not started:
            job.discard()
            journal.note(f"collection worker not started, job {plan.job_id}")
            self.report_error(
                tr("collect.dialog.launch.failed.title"),
                tr("collect.dialog.launch.failed"),
            )
            return

        self._begin(job, plan, time.monotonic())
        self._say(tr("collect.dialog.log.started", install=self._install.title))
        running = journal.current()
        if running is not None:
            running.context["VeraCrypt"] = self._version()
        journal.note(
            f"collection worker started: job {plan.job_id}, {len(steps)} steps,"
            f" VeraCrypt {self._install.title}, working folder {self._workdir}"
        )

    def _folders_reachable(self) -> bool:
        """Whether the worker will see the data folder and the working folder.

        A drive letter mapped to a network share belongs to the logon session
        that mapped it; the worker, started through UAC, lives in another one
        and does not see it. It would fail before writing a single event, and
        the window would learn of it only after START_GRACE, as of a worker
        that never started. Refused before the prompt, naming the folder. A
        window with rights already starts the worker in its own session, and
        the letter is there for both.
        """
        if self.is_admin():
            return True
        folders = (
            (self._data_dir or default_data_dir(), "collect.dialog.network.data"),
            (self._workdir, "collect.dialog.network.workdir"),
        )
        for folder, key in folders:
            drive = self.network_drive(Path(folder))
            if drive:
                journal.note(f"collection not started: {folder} is on network drive {drive}")
                self.report_error(
                    tr("collect.dialog.network.title"), tr(key, path=folder, drive=drive)
                )
                return False
        return True

    def attach(self, directory: Path) -> bool:
        """Follow a job that runs already: one left in the background, or
        one a window start found. False — its plan cannot be read, and its
        events cannot be matched to steps.

        What it did so far is read from the start of its events: the log, the
        bar and the counts come back. Only the measurements past the job's
        `carried` count go out: the ones before are in the store already,
        and put again they would undo what the person did to them since.
        The clock counts from the worker's start (`JobFiles.started`), so the
        pace is the run's own; how long the steps already over took is not
        known and not shown.
        """
        if self.running():
            return False
        job = JobFiles(directory)
        plan = job.read_plan()
        if plan is None:
            journal.note(f"collection job {Path(directory).name} not followed: no plan")
            return False
        made = job.started()
        elapsed = max(time.time() - made, 0.0) if made is not None else 0.0
        self._begin(job, plan, time.monotonic() - elapsed)
        self._carried = job.carried_count()
        # It held its lock when found: it has started.
        self._heard = True
        self._say(tr("collect.dialog.log.attached"))
        journal.note(f"collection followed: job {plan.job_id}")
        self._replaying = True
        try:
            if not self._poll():
                self._show_progress()
        finally:
            self._replaying = False
        return True

    def _begin(self, job: JobFiles, plan: Plan, started: float) -> None:
        """Reset the run's state for the job and start reading it."""
        self._measured = 0
        self._failed = 0
        self._skipped = 0
        self.log.clear()
        ntfs = plan.ntfs
        self._phases = [phase_weights(step, ntfs) for step in plan.steps]
        self._weights = [sum(phases.values()) for phases in self._phases]
        self._before = [0]
        for value in self._weights:
            self._before.append(self._before[-1] + value)
        self._total_weight = self._before[-1]
        self.progress.setMaximum(max(self._total_weight // MIB, 1))
        self.progress.setValue(0)
        self._index = 0
        self._entered = -1
        self._done = 0
        self._rate = float(INITIAL_RATE_BYTES)
        self._skipped_weight = 0
        self._started = started
        self._phase = ""
        self._set_phase("collect.dialog.phase.prepare")

        self._job = job
        self._plan = plan
        self._seen = 0
        self._carried = 0
        self._heard = False
        self._step_open = False
        self._launched = time.monotonic()
        self._set_running(True)
        self._clock.start()

    def _make_plan(self, steps: Sequence[Step], ntfs: MetadataModel) -> Plan:
        """Everything the worker needs, from what the window knows now.

        The paths are made absolute: the worker starts in the program's
        folder, not in this one's working directory, and refuses a relative
        path in its plan.
        """
        return Plan(
            job_id=new_job_id(),
            data_dir=Path(self._data_dir or default_data_dir()).resolve(),
            workdir=Path(self._workdir).resolve(),
            veracrypt_dir=Path(self._install.directory).resolve(),
            veracrypt_version=self._version(),
            steps=tuple(steps),
            ntfs_points=tuple((int(volume), int(overhead)) for volume, overhead in ntfs.points),
            ntfs_base=ntfs.base,
            ntfs_rate=ntfs.rate,
            language=current(),
        )

    def _set_running(self, running: bool) -> None:
        """Lock everything a run is built from while it goes.

        The scope and the working folder too: a click on a scope check box
        rebuilt the plan, reset the bar and enabled Start, and a second
        collection could start on top of the running one. A new working
        folder would also move the disk the space guard of the running
        collection reads.
        """
        self.start_button.setEnabled(
            not running and bool(self._scope_steps) and self._supported
        )
        self.stop_button.setEnabled(running)
        self.install_button.setEnabled(not running)
        self.workdir_button.setEnabled(not running)
        self.scope_group.setEnabled(not running)

    def stop(self) -> bool:
        """Ask the worker to stop: the `cancel` file.

        It is looked for between steps and inside the writing of a file set;
        a running VeraCrypt is carried through to the end, or a mounted
        volume and a terabyte file would be left behind.
        """
        if self._job is None:
            return False
        try:
            self._job.request_cancel()
        except OSError as exc:
            journal.note_error("collection cancel not written", exc)
            self.report_error(tr("collect.dialog.cancel.failed.title"), str(exc))
            return False
        self.stop_button.setEnabled(False)
        self._say(tr("collect.dialog.log.stopping"))
        return True

    # --- reading the job -----------------------------------------------------

    def _poll(self) -> bool:
        """Take what the worker has written since the last reading. True —
        the run ended in it.

        Whether the worker lives is asked before the events are read: a
        worker that was gone at the asking had written everything it ever
        would, and a `done` it wrote is in this very reading.
        """
        job = self._job
        if job is None:
            return False
        alive = job.is_alive()
        for event in job.read_events()[self._seen:]:
            self._quiet = self._seen < self._carried
            self._seen += 1
            self._heard = True
            if self._take(event):
                return True
        found = progress_from(job.read_progress())
        if found is not None and self._step_open and found[0] == self._index:
            self._on_step_progress(*found)
        if alive or not (self._heard or time.monotonic() - self._launched > START_GRACE):
            return False
        journal.note(f"collection worker gone without an end, job {job.directory.name}")
        self._on_done(message("collect.dialog.log.vanished"))
        return True

    def _take(self, event: dict) -> bool:
        """One event of the worker. True — it was the last."""
        kind = event["event"]
        steps = self._plan.steps if self._plan is not None else ()
        index = event.get("index")
        known = type(index) is int and 0 <= index < len(steps)
        if kind == "removed":
            count = event.get("count")
            if type(count) is int:
                self._say(tr("collect.dialog.log.removed", count=count))
        elif kind == "step" and known:
            self._on_step_started(index, steps[index].title)
        elif kind == "result" and known:
            try:
                result = result_from_event(event, steps[index])
            except ValueError as exc:
                journal.note(f"collection result {index} damaged: {exc}")
                return False
            self._on_step_finished(result)
        elif kind == "done":
            self._on_done(error_from_json(event.get("reason", "")))
            return True
        return False

    def _on_step_started(self, index: int, title: str) -> None:
        self._step_open = True
        self._index = index
        self._write_share = 0.0
        self._entered = -1
        # Zero — unknown: a step read back on attaching started before.
        self._step_started = 0.0 if self._replaying else time.monotonic()
        self._set_phase("collect.dialog.phase.step")
        self._advance()
        self._say(f"[{index + 1}/{len(self._weights)}] {title}")

    def _on_step_progress(self, index: int, progress: Progress) -> None:
        self._index = index
        if progress.phase == PHASE_WRITE:
            self._write_share = progress.share
        self._set_phase(progress.phase, progress.detail)
        self._advance()
        self._show_progress()

    def _tick(self) -> None:
        if self._poll():
            return
        self._advance()
        self._show_progress()

    def _set_phase(self, phase: str, detail: str = "") -> None:
        """Remember the phase — its key, translated when shown — and when it
        started.

        The phase clock is needed exactly where there is no progress:
        "creating the container" with a full format lasts for minutes, and
        without a ticking second the window cannot be told from a hung one.
        """
        if phase != self._phase:
            self._phase = phase
            self._phase_started = time.monotonic()
            if phase in PHASES:
                position = PHASES.index(phase)
                self._pass_over(position)
                self._entered = max(self._entered, position)
                self._measure_rate(self._reached(self._index))
        self._detail = detail

    def _pass_over(self, position: int) -> None:
        """Keep the weight of phases the step jumped over out of the pace.

        A failed step goes straight to cleanup, and the bar counts what it
        skipped as done — but no time was spent on it, and counted into the
        pace it would make every later guess too fast: a 4 GiB file set that
        failed at mounting would add 4 GiB of work never done.
        """
        if self._index >= len(self._phases):
            return
        self._skipped_weight += sum(
            weight
            for phase, weight in self._phases[self._index].items()
            if self._entered < PHASES.index(phase) < position
        )

    def _reached(self, index: int) -> int:
        """Weight done for certain when the current phase of step `index`
        began: the steps before it and the step's own phases before this one.

        By the order of PHASES, not by which phases were reported: a failed
        step goes straight to cleanup, and what it skipped will not be
        waited for.
        """
        if index >= len(self._phases):
            return self._total_weight
        done = self._before[index]
        if self._phase not in PHASES:
            return done
        position = PHASES.index(self._phase)
        return done + sum(
            weight
            for phase, weight in self._phases[index].items()
            if PHASES.index(phase) < position
        )

    def _measure_rate(self, reached: int) -> None:
        """The run's pace: weight done for certain over the time it took."""
        seconds = time.monotonic() - self._started
        worked = reached - self._skipped_weight
        if seconds > 0 and worked > 0:
            self._rate = worked / seconds

    def _advance(self) -> None:
        """The bar is the weight done out of the whole plan's weight.

        Phases already over count whole. The current one counts in part: the
        write by what the step reports — bytes written plus an allowance for
        the files, the same weight the plan is weighed by — and every other
        phase by time, at the run's own pace (`phase_share`). Those phases
        report nothing: how far VeraCrypt has got in creating or mounting a
        container is not visible from outside, and with a zero share there the
        bar stood still through every empty volume and then jumped.

        The bar keeps the largest value reached: a phase that went by time
        may end before its guess did, and the bar must not roll back.
        """
        index = self._index
        if index >= len(self._phases):
            return
        done = self._reached(index)
        weight = self._phases[index].get(self._phase, 0)
        if self._phase == PHASE_WRITE:
            done += int(weight * self._write_share)
        elif weight:
            seconds = time.monotonic() - self._phase_started
            # A byte short of the whole: on a long phase the share rounds to
            # exactly one in floating point.
            guess = int(weight * phase_share(seconds, weight, self._rate))
            done += min(guess, weight - 1)
        self._done = max(self._done, min(done, self._before[index + 1]))
        self.progress.setValue(min(self._done // MIB, self.progress.maximum()))

    def _show_progress(self) -> None:
        """Build the line under the bar from what is known right now.

        Takes nothing and is called from anywhere — both from the step's
        progress and from the clock timer: otherwise the clock would
        move only when the step reports on itself, and it is silent exactly in
        the longest places.
        """
        if not self._weights:
            return
        now = time.monotonic()
        phase = tr(self._phase)
        if self._detail:
            phase = f"{phase}, {self._detail}"
        parts = [f"[{self._index + 1}/{len(self._weights)}] {phase}"]
        if self._phase_started:
            parts.append(
                tr("collect.dialog.status.phase", time=_clock(now - self._phase_started))
            )
        elapsed = now - self._started
        parts.append(tr("collect.dialog.status.elapsed", time=_clock(elapsed)))
        # By the measured pace, not by elapsed time over the bar: the bar
        # partly guesses, and skipped steps fill it without taking a second.
        worked = self._done - self._skipped_weight
        if worked > self._total_weight * ETA_AFTER_PERCENT // 100:
            left = (self._total_weight - self._done) / self._rate
            parts.append(tr("collect.dialog.status.left", time=_clock(left)))
        self.progress_label.setText(" · ".join(parts))

    def _on_step_finished(self, result: StepResult) -> None:
        self._step_open = False
        index = self._index
        if index < len(self._weights):
            self._done = max(self._done, self._before[index + 1])
            self.progress.setValue(min(self._done // MIB, self.progress.maximum()))
        if result.skipped:
            self._skipped += 1
            if index < len(self._weights):
                self._skipped_weight += self._weights[index]
            self._say("    " + tr("collect.dialog.log.skipped", error=result.error))
            return
        # A step read back reported no phase, and passing over them all
        # would count its whole weight as skipped: the pace from the worker's
        # start would come out a fraction of the real one.
        if not self._replaying:
            self._pass_over(len(PHASES))
        self._entered = len(PHASES)
        self._measure_rate(self._before[min(index + 1, len(self._weights))])
        # How long the step took — what the bar's weights and the remaining
        # time are to be checked against on a real run.
        if self._step_started:
            self._say(
                "    "
                + tr(
                    "collect.dialog.log.took",
                    time=_clock(time.monotonic() - self._step_started),
                )
            )
        if result.measurement is not None:
            # The measurement goes out even when the self-check fails: it is
            # real, and the second of the pair is precisely the ordinary
            # container. The version is the plan's: a followed job may have
            # been started with another VeraCrypt than the one shown here.
            if not self._quiet:
                self.pointMeasured.emit(
                    result.measurement.as_record(self._plan.veracrypt_version)
                )
                self._job.mark_carried(self._seen)
            self._measured += 1
            self._say(self._measurement_line(result))
        if result.error:
            self._failed += 1
            self._say("    " + tr("collect.dialog.log.error", error=result.error))

    def _measurement_line(self, result: StepResult) -> str:
        measurement = result.measurement
        line = "    " + tr(
            "collect.dialog.log.metadata", size=fmt_both(measurement.metadata_bytes)
        )
        slack = measurement.copy_slack_bytes
        if slack is not None:
            record = measurement.as_record()
            miss = record.miss_mib
            line += f"{LINE_BREAK}    " + tr_n(
                "collect.dialog.log.slack", measurement.file_count, slack=fmt_both(slack)
            )
            if slack < 0:
                # Less is used than the data itself — that cannot happen. Most
                # often it means a small file fit right into its MFT record
                # and got no cluster, while Σ ceil(size / cluster) counted it.
                # The measurement will not go into the copy-slack
                # calibration, but its NTFS point is valid, and there is no
                # reason to throw it away.
                line += f"{LINE_BREAK}    " + tr("collect.dialog.log.negative")
            if miss is not None:
                line += f"{LINE_BREAK}    " + tr(
                    "collect.dialog.log.prediction",
                    predicted=measurement.predicted_mib,
                    minimum=record.minimum_mib,
                    miss=f"{miss:+d}",
                )
        return line

    def _on_done(self, reason: Message | str) -> None:
        """The worker has ended: its measurements are in the store, so the
        events are marked as carried."""
        self._clock.stop()
        job, self._job = self._job, None
        journal.note(
            f"collection {'stopped: ' + str(reason) if reason else 'finished'}:"
            f" {self._measured} measured, {self._failed} failed,"
            f" {self._skipped} skipped"
        )
        if job is not None and not job.archive():
            journal.note(f"collection events not marked as carried, job {job.directory.name}")
        self._set_running(False)
        self._phase = self._detail = ""
        self.progress_label.setText("")
        ended = (
            tr(
                "collect.dialog.log.done",
                measured=self._measured,
                failed=self._failed,
                skipped=self._skipped,
            )
            if not reason
            else tr("collect.dialog.log.interrupted", reason=reason)
        )
        self._say(ended)
        if self._skipped:
            self._say(tr("collect.dialog.log.skipped_later"))
        self._say(
            tr("collect.dialog.log.saved")
            if self._measured
            else tr("collect.dialog.log.nothing")
        )
        # Before the dialog closes itself: the window tells the end from the
        # tray only when the dialog is not on screen, and a Stop the person
        # waits for in front of it needs no message.
        self.runEnded.emit(bool(reason), ended)
        if self._closing:
            super().reject()

    def _version(self) -> str:
        version = self._install.version if self._install else ""
        return version or UNREAD_VERSION

    def _say(self, text: str) -> None:
        self.log.appendPlainText(text)

    # --- housekeeping ------------------------------------------------------

    def running(self) -> bool:
        return self._job is not None

    def reject(self) -> None:
        """Closing mid-collection asks what to do with the worker.

        Stop: the worker is asked to stop, and the window closes when it has
        — cutting VeraCrypt off halfway would leave a mounted volume and a
        terabyte file. In the background: the window closes now and the
        worker goes on. With the tray the dialog only hides and goes on
        following the job, measurements arriving as they come; without it,
        what the worker measures is carried into the store at the window's
        next start. Or the window stays.
        """
        if self.running():
            # Asked again after Stop too: a full format can take minutes,
            # and leaving it to the background must stay possible.
            choice = self.ask_close()
            if choice == CLOSE_STOP:
                if self._closing or self.stop():
                    self._closing = True
                    self.close_button.setEnabled(False)
            elif choice == CLOSE_BACKGROUND:
                if not self.keep_in_background():
                    self.let_go()
                super().reject()
            return
        super().reject()

    def let_go(self) -> None:
        """Stop following the job and let the worker run on alone."""
        self._clock.stop()
        job, self._job = self._job, None
        if job is not None:
            journal.note(f"collection left to run in the background, job {job.directory.name}")

    def _stored(self, key: str) -> str:
        if self._settings is None:
            return ""
        return str(self._settings.value(key, "", type=str))

    def _remember(self, key: str, value: str) -> None:
        # Straight to disk: the VeraCrypt path is found by hand once, and
        # losing it because the program was not closed cleanly would be a
        # shame.
        if self._settings is not None:
            self._settings.setValue(key, value)
            self._settings.sync()

    def _ask_directory(self, title: str, start: str) -> str:
        return QFileDialog.getExistingDirectory(self, title, start)

    def _show_error(self, title: str, text: str) -> None:
        QMessageBox.warning(self, title, text)

    def _ask_confirmation(self, title: str, text: str) -> bool:
        return QMessageBox.question(self, title, text) == QMessageBox.Yes

    def _ask_close(self) -> str | None:
        """Stop, leave in the background, or stay: None."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle(tr("collect.dialog.close.confirm.title"))
        box.setText(tr(CLOSE_TEXT[self.keep_in_background()]))
        # Our own captions with roles, not standard buttons: see CLAUDE.md on
        # button boxes and a language switch.
        stop = box.addButton(tr("collect.dialog.close.stop"), QMessageBox.AcceptRole)
        background = box.addButton(
            tr("collect.dialog.close.background"), QMessageBox.ActionRole
        )
        stay = box.addButton(tr("collect.dialog.close.stay"), QMessageBox.RejectRole)
        box.setDefaultButton(stay)
        box.setEscapeButton(stay)
        box.exec()
        clicked = box.clickedButton()
        if clicked is stop:
            return CLOSE_STOP
        if clicked is background:
            return CLOSE_BACKGROUND
        return None
