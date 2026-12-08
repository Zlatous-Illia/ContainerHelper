"""The main window."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QByteArray, QEvent, QSettings, QTimer, Signal, qVersion
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QSystemTrayIcon,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, charts, jobs, journal, system, updates
from ..fileset import FILE_SETS
from ..formatting import DEFAULT_UNIT, UNITS, unit_by_key
from ..i18n import LANGUAGES, REFERENCE, catalog, current, meta, tr, tr_n
from ..model import CopySlackModel, MetadataModel, SafetyModel
from ..paths import (
    DATA_ARGUMENT,
    DataDirError,
    program_dir,
    records_path,
    resolve_data_dir,
    settings_path,
)
from ..paths import remember_data_dir
from ..records import DEFAULT_PROFILE, Record, profile_of
from .actions import SEPARATOR, Actions, Spec, bind_check, build_menu
from .calc_tab import ADD as CALC_ADD, CLUSTER_CHOICES, PICK as CALC_PICK, CalcTab
from .calibration_tab import COLLECT, RECOMMENDED_MIB, RESET_ALL, CalibrationTab
from .chart_window import (
    CHART_CALC,
    CHART_FORECAST,
    CHART_NTFS,
    CHART_SLACK,
    ChartWindow,
    has_point,
)
from .collect_dialog import CLOSE_BACKGROUND, CLOSE_STOP, CollectDialog
from .instance import SingleInstance, tell_first
from .language import APPLIED, apply_language, load_language, repeated_change
from .path_picker import PickerState
from .model_tab import ModelTab
from .records_tab import CHOOSE as RECORDS_CHOOSE, NEW as RECORDS_NEW, RecordsTab
from .journal_dialog import JournalDialog, stored_keep_days
from .tray import Tray
from .update_check import UpdateCheck, UpdateDialog
from .table import (
    TextComboBox,
    column_widths,
    scrollable,
    set_column_widths,
    set_table_height,
    sort_state,
    restore_sort,
    table_height,
)

UNIT_KEY = "display_unit"
#: The language by its code ("en"), not its name: the name is shown in the
#: language itself and may change with the catalog.
LANGUAGE_KEY = "language"
EXPAND_KEY = "expand_tables"
GEOMETRY_KEY = "window_geometry"
STATE_KEY = "window_state"
ACTIVE_TAB_KEY = "active_tab"
REMEMBER_TAB_KEY = "remember_tab"
SHOW_HIDDEN_KEY = "show_hidden_files"
#: Settings of the file and folder picker. In a group of their own: there are
#: five of them, and scattering them over General would mean forgetting half
#: of them at the next edit. The sixth, the hidden-files key, stayed as it
#: was — it was written before the group existed, and moving it would
#: silently clear the check box for those who have it ticked.
PICKER_REMEMBER_KEY = "picker/remember_dir"
PICKER_DIR_KEY = "picker/directory"
PICKER_WIDTH_KEY = "picker/width"
PICKER_HEIGHT_KEY = "picker/height"
PICKER_LAYOUT_KEY = "picker/layout"
#: The update check. Off unless the person turns it on: the program does
#: not go online by itself. The time of the last check is UTC in ISO form;
#: the last version the automatic check showed, so that it shows each once.
UPDATES_AUTO_KEY = "updates/auto"
UPDATES_LAST_KEY = "updates/last_check"
UPDATES_ANNOUNCED_KEY = "updates/announced"
#: Closing the window quits instead of hiding it to the tray. Off unless the
#: person turns it on. And whether the person was told once that a closed
#: window lives on in the tray.
EXIT_ON_CLOSE_KEY = "window/exit_on_close"
TRAY_TOLD_KEY = "window/tray_told"

#: The tray message's title at the end of a collection, by whether it was
#: cut short.
RUN_ENDED_TITLES = {
    False: "app.tray.collect.done",
    True: "app.tray.collect.stopped",
}

#: Start with the window hidden in the tray: what starting with Windows asks
#: for. Without a tray the window shows all the same.
TRAY_ARGUMENT = "--tray"

#: Tab ids. Kept in constants because the active tab's name goes into the
#: settings: the number used to go there, and one reordering of the tabs was
#: enough for the program to start opening on the wrong page. An id, not the
#: title: the title changes with the language, and the program would open on
#: the first tab after every switch.
TAB_CALC = "calc"
TAB_RECORDS = "records"
TAB_MODEL = "model"
TAB_CALIBRATION = "calibration"

#: Where to open the program when remembering the tab is off. Calculation is
#: what it is opened for nine times out of ten.
DEFAULT_TAB = TAB_CALC

#: Narrower than this, the window stops being usable: form labels get cut and
#: tables collapse into a mess. Beyond that, the tab's horizontal scrolling
#: kicks in.
MIN_WINDOW_WIDTH = 720
MIN_TAB_WIDTH = 680

#: Tab title keys by id, in the order the tabs are added.
TAB_TITLES = {
    TAB_CALC: "tab.calc",
    TAB_RECORDS: "tab.records",
    TAB_MODEL: "tab.model",
    TAB_CALIBRATION: "tab.calibration",
}

#: What each tab does. One-word titles say nothing about the order of work,
#: nor about how Calibration differs from Records.
TAB_TIPS = {
    TAB_CALC: "tab.calc.tip",
    TAB_RECORDS: "tab.records.tip",
    TAB_MODEL: "tab.model.tip",
    TAB_CALIBRATION: "tab.calibration.tip",
}

#: The keys of the chart windows' titles.
CHART_TITLES = {
    CHART_NTFS: "app.chart.ntfs",
    CHART_SLACK: "app.chart.slack",
    CHART_FORECAST: "app.chart.forecast",
    CHART_CALC: "app.chart.calc",
}


#: The menu bar: File, View, Tools, Help — no toolbar. The menus are the
#: home of what has no button on any tab: the charts, the window's settings,
#: and later updates, the log and container creation.
MENUS = ("menu.file", "menu.view", "menu.tools", "menu.help")
CHARTS_MENU = "menu.view.charts"

#: The window's own actions. Select, Add and New record repeat a tab's
#: button, but show that tab first: the picker's result lands on Calculation,
#: and a saved record in the Records table — seen, not somewhere off screen.
FILE_PICK = Spec("action.file.pick", "calc.pick.tip", (QKeySequence.StandardKey.Open,))
FILE_ADD = Spec("action.file.add", "calc.add.tip")
FILE_NEW = Spec("action.file.new", "records.add.tip", (QKeySequence.StandardKey.New,))
FILE_RECORDS = Spec("action.file.records", "records.choose.tip")
#: Quit has no key on Windows (Qt's standard is empty there: Alt+F4 closes
#: the window); elsewhere it is Ctrl+Q.
EXIT = Spec("action.file.exit", "", (QKeySequence.StandardKey.Quit,))
#: The tabs by number, as in a browser. Ctrl+Tab goes through them too: that
#: one is QTabWidget's own.
VIEW_TABS = {
    TAB_CALC: Spec("action.view.calc", "", ("Ctrl+1",)),
    TAB_RECORDS: Spec("action.view.records", "", ("Ctrl+2",)),
    TAB_MODEL: Spec("action.view.model", "", ("Ctrl+3",)),
    TAB_CALIBRATION: Spec("action.view.calibration", "", ("Ctrl+4",)),
}
EXPAND = Spec("action.view.expand", "app.expand_tables.tip", checkable=True)
REMEMBER = Spec("action.view.remember_tab", "", checkable=True)
VIEW_CHARTS = {
    CHART_NTFS: Spec("action.chart.ntfs"),
    CHART_SLACK: Spec("action.chart.slack"),
    CHART_FORECAST: Spec("action.chart.forecast"),
    CHART_CALC: Spec("action.chart.calc"),
}
JOURNAL = Spec("action.tools.journal")
CHECK_UPDATES = Spec("action.help.updates")
AUTO_UPDATES = Spec("action.help.updates.auto", "app.updates.auto.tip", checkable=True)
#: Starting with Windows. Its tooltip says which copy starts when it is not
#: this one, so it has none in the spec: the window sets it.
AUTOSTART = Spec("action.tools.autostart", checkable=True)
EXIT_ON_CLOSE = Spec("action.tools.exit_on_close", "app.exit_on_close.tip", checkable=True)
#: The tray's menu: the window, the collection followed in the background,
#: and Exit — the File menu's own action.
TRAY_SHOW = Spec("action.tray.show")
TRAY_COLLECT = Spec("action.tray.collect")
TRAY_STOP = Spec("action.tray.stop")
ABOUT = Spec("action.help.about")
ABOUT_QT = Spec("action.help.about_qt")


def language_name(code: str) -> str:
    """A language's name in that language, marked if nobody has read it
    through yet.

    The mark is in that language too, not the current one: whoever cannot
    read the current language has to find theirs.
    """
    info = meta(code)
    name = info.get("name", code)
    if info.get("status") == "reviewed":
        return name
    beta = catalog(code).get("app.language.beta") or catalog(REFERENCE)["app.language.beta"]
    return f"{name} {beta}"


def stored_tab_id(stored: str) -> str:
    """The tab id of a stored setting; an old Russian title is migrated.

    Before the language switch the setting held the tab's title, and the
    title was Russian. Compared with the Russian catalog, not with literals:
    the catalog is where that text lives. Anything else comes back as it is
    and, if it is no id, falls back to the default tab.
    """
    russian = catalog("ru")
    for tab_id, key in TAB_TITLES.items():
        if stored == russian.get(key):
            return tab_id
    return stored


def _is_profile_point(record: Record) -> bool:
    """An empty-volume measurement of the profile the Calibration tab shows."""
    return record.is_calibration_point and profile_of(record) == DEFAULT_PROFILE


class MainWindow(QMainWindow):
    #: The window has closed for good, not to the tray: the program ends.
    quitRequested = Signal()

    def __init__(self, data_dir: Path | None = None) -> None:
        super().__init__()
        self.resize(880, 900)
        self.setMinimumWidth(MIN_WINDOW_WIDTH)

        self.data_dir = data_dir or find_data_dir(self)
        # The settings live next to the data, not in the registry: the portable
        # data folder is carried around whole, and there is no reason to leave
        # a trace outside it.
        self.settings = QSettings(str(settings_path(self.data_dir)), QSettings.IniFormat)
        # Before the tabs are built: they set their text in the constructor,
        # and there is no window yet to tell. Without a stored choice, the
        # language of the first launch stays.
        load_language(self.settings.value(LANGUAGE_KEY, current(), type=str))
        # Qt has posted this window its own event for the catalog it just
        # installed; built in this language, the window has nothing to redo.
        self.setProperty(APPLIED, current())

        self._ntfs = MetadataModel()
        self._slack = CopySlackModel()
        self._safety = SafetyModel()
        #: Confirmations go through a replaceable handler, as on the tabs: a
        #: test has no way to close a modal window in the middle of the logic.
        self.confirm = self._ask_confirmation
        #: The same for the About boxes: modal, and nothing to close them with.
        self.show_about = self._show_about
        self.show_about_qt = lambda: QMessageBox.aboutQt(self)
        #: What a check from the menu found when there is nothing to offer.
        self.inform = lambda title, text: QMessageBox.information(self, title, text)
        #: The collection dialog's showing: modal, so replaced in tests.
        self.show_collect_dialog = lambda dialog: dialog.exec()
        #: The collection dialog while it is shown or follows a job hidden,
        #: from the tray; None — no collection is followed.
        self._collect: CollectDialog | None = None
        #: Whether there is a notification area. Offscreen there is none, and
        #: a test that wants the tray says yes here.
        self.tray_available = QSystemTrayIcon.isSystemTrayAvailable
        #: Starting with Windows: the Run key, read and written by hand.
        self.read_autostart = system.autostart_command
        self.write_autostart = system.set_autostart
        #: The window is closing for good: the close event must not hide it.
        self._quitting = False

        self.update_check = UpdateCheck(__version__, self)
        self.update_check.finished.connect(self._on_update_checked)
        self._update_dialog: UpdateDialog | None = None
        #: A release the automatic check found while the window was hidden.
        self._pending_release: updates.Release | None = None

        self.calc_tab = CalcTab(self.models, self.safety)
        self.records_tab = RecordsTab(
            payload_provider=self.calc_tab.current_payload,
            container_provider=self.calc_tab.current_container_mib,
            safety_provider=self.calc_tab.current_safety_mib,
        )
        # The check covers everything the model rests on: copy records, own
        # measurements and factory points. Otherwise the report would be silent
        # about exactly the factory points that hold up the NTFS curve:
        # twenty-six empty volumes and seven more from the copy-slack
        # measurements.
        self.model_tab = ModelTab(
            self.models, lambda: self.records_tab.store.all_for_model()
        )
        # Both kinds of machine measurements live in one file and are told
        # apart by a property: a copy-slack measurement has both data and left
        # space. The tab gets them separately — their tables differ.
        self.calibration_tab = CalibrationTab(
            lambda: self.records_tab.store.calibration_points(),
            lambda: self.records_tab.store.slack_measurements(),
        )

        #: Open chart windows by key. A window is created on first show and
        #: lives until the program closes: rebuilding it on every show would
        #: mean losing both the zoom and the window size.
        self._charts: dict[str, ChartWindow] = {}

        self.records_tab.recordsChanged.connect(self._on_records_changed)
        self.calc_tab.calculationChanged.connect(self._refresh_calc_chart)
        for tab in (
            self.calc_tab,
            self.records_tab,
            self.model_tab,
            self.calibration_tab,
        ):
            tab.chartRequested.connect(self.open_chart)
        self.records_tab.showRequested.connect(self.show_point)
        self.calibration_tab.showRequested.connect(self.show_point)
        self.calc_tab.safetyChanged.connect(self.model_tab.set_safety_mib)
        self.calc_tab.autoSafetyChanged.connect(self.model_tab.set_auto_safety)
        self.calibration_tab.pointRequested.connect(self._take_point)
        self.calibration_tab.collectRequested.connect(self._collect_points)
        self.calibration_tab.disableRequested.connect(self._set_point_disabled)
        self.calibration_tab.resetAllRequested.connect(self._disable_all_points)
        self.calibration_tab.slackRemoveRequested.connect(self._remove_slack)

        self.tabs = QTabWidget()
        #: Tab ids by index; the titles are set in `retranslate`.
        self._tab_ids: list[str] = []
        for tab, tab_id in (
            (self.calc_tab, TAB_CALC),
            (self.records_tab, TAB_RECORDS),
            (self.model_tab, TAB_MODEL),
            (self.calibration_tab, TAB_CALIBRATION),
        ):
            self.tabs.addTab(scrollable(tab, MIN_TAB_WIDTH), "")
            self._tab_ids.append(tab_id)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addLayout(self._build_view_row())
        outer.addWidget(self.tabs)
        self.setCentralWidget(central)
        self._build_menus()
        self.tray = Tray(
            [
                self.commands[TRAY_SHOW.id],
                SEPARATOR,
                self.commands[TRAY_COLLECT.id],
                self.commands[TRAY_STOP.id],
                SEPARATOR,
                self.commands[EXIT.id],
            ],
            self.bring_up,
            self,
        )
        #: Shown here and not by the tray: its own slot for the notice would
        #: be a second copy of the same call.
        self.notify = self.tray.notify
        self.retranslate()
        self._refresh_tray()

        self.records_tab.load_from(records_path(self.data_dir))
        self.model_tab.set_safety_mib(self.calc_tab.safety_spin.value())
        self.model_tab.set_auto_safety(self.calc_tab.auto_safety.isChecked())
        self._restore_preferences()

    # --- models ------------------------------------------------------------

    def models(self) -> tuple[MetadataModel, CopySlackModel]:
        return self._ntfs, self._slack

    def safety(self) -> SafetyModel:
        return self._safety

    def _on_records_changed(self) -> None:
        store = self.records_tab.store
        self._ntfs, self._slack = store.models()
        self._safety = store.safety()
        self.calc_tab.recalculate()
        self.model_tab.refresh()
        self.calibration_tab.refresh()
        self._refresh_charts()
        if self.expand_tables.isChecked():
            self._on_expand_toggled(True)

    # --- chart windows -----------------------------------------------------

    def _chart_specs(self) -> dict:
        """Window kinds: title, builders, whether the X axis is shared.

        Built anew on every show, because the closures must take today's
        store: `records_tab.store` is reopened when the data folder changes,
        and a store captured once would point to the previous one.
        """
        store = lambda: self.records_tab.store
        return {
            CHART_NTFS: (
                CHART_TITLES[CHART_NTFS],
                (
                    # The list of recommended sizes — so that the curve can say
                    # in its caption which of them no measurement covers.
                    lambda: charts.ntfs_curve(store(), RECOMMENDED_MIB),
                    # Share of the volume — the same curve, but in the units
                    # metadata is sized up in by eye.
                    lambda: charts.ntfs_share(store()),
                    lambda: charts.ntfs_residuals(store()),
                    lambda: charts.ntfs_slopes(store()),
                ),
                True,
            ),
            CHART_SLACK: (
                CHART_TITLES[CHART_SLACK],
                (
                    lambda: charts.slack_curve(store()),
                    lambda: charts.slack_residuals(store()),
                ),
                True,
            ),
            CHART_FORECAST: (
                CHART_TITLES[CHART_FORECAST],
                (lambda: charts.forecast_misses(store()),),
                False,
            ),
            CHART_CALC: (
                CHART_TITLES[CHART_CALC],
                (
                    self._breakdown_chart,
                    self._cluster_chart,
                ),
                False,
            ),
        }

    def _breakdown_chart(self):
        solution = self.calc_tab.current_solution()
        if solution is None:
            return charts.empty_chart(
                tr("app.chart.breakdown.title"), tr("app.chart.breakdown.empty")
            )
        return charts.container_breakdown(solution)

    def _cluster_chart(self):
        sizes = self.calc_tab.current_file_sizes()
        if not sizes:
            return charts.empty_chart(
                tr("app.chart.cluster.title"), tr("app.chart.cluster.empty")
            )
        return charts.cluster_tail(sizes, CLUSTER_CHOICES, self.calc_tab.current_cluster())

    def open_chart(self, key: str) -> None:
        """Show a chart window; one already open is raised, not duplicated."""
        specs = self._chart_specs()
        if key not in specs:
            return
        window = self._charts.get(key)
        if window is None:
            title, builders, link_x = specs[key]
            window = ChartWindow(key, title, builders, link_x, self)
            window.set_unit(unit_by_key(self.unit_combo.currentData()))
            # Detached charts come back together with the geometry: a window
            # spread out over the screen is arranged once, not on every launch.
            window.restore_layout(self.settings)
            self._charts[key] = window
        else:
            window.refresh()
        window.show()
        window.raise_()
        window.activateWindow()

    def show_point(self, windows: tuple[str, ...], key: object) -> None:
        """Open the first window that draws the point and describe it there.

        The charts are built to look: whether a window has the point is
        known only from its points — a copy-slack measurement with a
        prediction is not on the forecast chart, which draws copy records.
        None has it: the first window opens anyway, so the request is not
        lost without a trace.
        """
        specs = self._chart_specs()
        for chart in windows:
            if chart not in specs:
                continue
            # An open window already holds today's charts (it is rebuilt on
            # every change): its charts are looked at, not built again.
            opened = self._charts.get(chart)
            built = (
                [view.chart() for view in opened.views if view.chart() is not None]
                if opened is not None
                else [build() for build in specs[chart][1]]
            )
            found = any(has_point(item, key) for item in built)
            if found:
                self.open_chart(chart)
                self._charts[chart].select(key)
                return
        if windows:
            self.open_chart(windows[0])

    def _refresh_charts(self) -> None:
        for window in self._charts.values():
            window.refresh()

    def _refresh_calc_chart(self) -> None:
        """The current-calculation window tracks the calculation, not records.

        Separate from the rest: the calculation changes with every keystroke in
        the size field, and there is no reason to redraw the NTFS curve for
        that.
        """
        window = self._charts.get(CHART_CALC)
        if window is not None and window.isVisible():
            window.refresh()

    # --- calibration points ------------------------------------------------

    def _take_point(self, container_mib: int) -> None:
        self.records_tab.add_calibration_point(container_mib)

    def covered_sizes(self) -> list[int]:
        """Sizes that already have a working own empty-volume measurement."""
        return [
            record.container_mib
            for record in self.records_tab.store.calibration_points()
            if not record.disabled
            and record.mounted_bytes
            and profile_of(record) == DEFAULT_PROFILE
        ]

    def covered_filesets(self) -> list[str]:
        """File sets that already have an **own** copy-slack measurement.

        By file-set key, not by file count: two sets with `n = 1` are made
        different in total size on purpose, and both must be measured —
        comparing them is what checks that copy slack does not depend on file
        size.

        Only own ones, as with the sizes: "missing" means what is absent on
        this machine. A factory measurement covers a set only until there is
        an own one, and offering to measure it is right.
        """
        store = self.records_tab.store
        return sorted(
            {
                record.fileset
                for record in [*store.records, *store.calibration]
                if record.fileset
                and not record.disabled
                and record.copy_slack_measured is not None
                and profile_of(record) == DEFAULT_PROFILE
            }
        )

    def build_collect_dialog(self) -> CollectDialog:
        """Build the automatic collection dialog and connect it to the store.

        The window creates the dialog, not the tab: collection needs both the
        store to put measurements into and the data folder — the worker is
        told it in its plan, and writes its job's files and its log there,
        otherwise portability ends.
        """
        dialog = CollectDialog(
            sizes=RECOMMENDED_MIB,
            covered=self.covered_sizes(),
            settings=self.settings,
            data_dir=self.data_dir,
            parent=self,
            filesets=FILE_SETS,
            slack_covered=self.covered_filesets(),
            models=self.models,
            safety=self.safety,
            forbidden_sizes=RECOMMENDED_MIB,
        )
        dialog.pointMeasured.connect(self.records_tab.store_calibration_point)
        dialog.runEnded.connect(self._on_run_ended)
        dialog.progress.valueChanged.connect(lambda _value: self._refresh_tray())
        # Following on from the tray needs a tray, and a window that goes
        # there when closed; at the program's exit the job is let go.
        dialog.keep_in_background = lambda: not self._quitting and self.hides_to_tray()
        return dialog

    def _collect_points(self) -> None:
        """Show the collection dialog: the one following a job from the tray,
        or a new one."""
        dialog = self._collect
        if dialog is not None and dialog.isVisible():
            # Asked again from the tray while it is open: a second exec of
            # one dialog returns at once, and Qt warns.
            dialog.raise_()
            dialog.activateWindow()
            return
        if dialog is None:
            dialog = self._new_collect_dialog()
            if dialog is None:
                return
            self._collect = dialog
            self._refresh_tray()
        try:
            self.show_collect_dialog(dialog)
        finally:
            # Left in the background, it goes on following the job, hidden;
            # otherwise a hidden child would still hear every language switch
            # and read the disk for its scope.
            if dialog.running():
                self._refresh_tray()
            else:
                self._drop_collect()

    def _new_collect_dialog(self) -> CollectDialog | None:
        store = self.records_tab.store
        if store.unreadable:
            # Hours of measurements would pile up in memory, each refused at
            # its save, and be lost when the file is opened again.
            self.records_tab.report_error(
                tr("records.open_failed"),
                tr("collect.unreadable", path=store.path, error=store.unreadable),
            )
            return None
        dialog = self.build_collect_dialog()
        # A collection running without a window is followed, not refused: it
        # may have been left in the background a minute ago.
        live = jobs.live_jobs(self.data_dir)
        for extra in live[1:]:
            # Two at once is what the start refuses; if they run anyway, the
            # others are carried at a start that finds them dead.
            journal.note(f"collection job {extra.name} also runs, not followed")
        if live and not dialog.attach(live[0]):
            dialog.deleteLater()
            self.records_tab.report_error(
                tr("collect.dialog.busy.title"), tr("collect.dialog.busy")
            )
            return None
        return dialog

    def _drop_collect(self) -> None:
        dialog, self._collect = self._collect, None
        if dialog is not None:
            dialog.deleteLater()
        self._refresh_tray()

    def _on_run_ended(self, interrupted: bool, text: str) -> None:
        """A collection ended. Told from the tray if its dialog is not on
        screen, and a dialog nobody looks at is let go."""
        dialog = self._collect
        if dialog is None or dialog.isVisible():
            self._refresh_tray()
            return
        self.notify(tr(RUN_ENDED_TITLES[interrupted]), text)
        self._drop_collect()

    def _stop_collection(self) -> None:
        dialog = self._collect
        if dialog is None or not dialog.stop_button.isEnabled():
            self._refresh_tray()
            return
        if self.confirm(tr("app.tray.stop.title"), tr("app.tray.stop.text")):
            dialog.stop()
            self._refresh_tray()

    def resume_jobs(self) -> None:
        """What collections did while no window was open, at the start.

        A dead job's measurements not carried yet go into the store, and its
        events are marked as carried. A carried job's folder goes once the
        containers its worker left behind are gone — removed only while no
        worker lives; the plan in the folder is the only record of where they
        lie. A live job opens the collection dialog, following it. An
        unreadable store takes nothing: the measurements would be refused at
        the save, and the events wait for a start that can keep them.
        """
        found = jobs.survey(self.data_dir)
        store = self.records_tab.store
        carried = 0
        finished = list(found.done)
        if found.dead and store.unreadable:
            journal.note(f"{len(found.dead)} collection jobs not carried: the store is unreadable")
        else:
            for files, plan in found.dead:
                records = [
                    measurement.as_record(plan.veracrypt_version)
                    for measurement in jobs.measurements_of(files, plan)
                ]
                if records and not self.records_tab.store_calibration_points(records):
                    # The folder is read-only or the disk full: the next job
                    # would be refused the same way, and said so again.
                    break
                carried += len(records)
                journal.note(f"job {plan.job_id}: {len(records)} measurements carried")
                if files.archive():
                    finished.append((files, plan))
                else:
                    files.mark_carried(len(files.read_events()))
                    journal.note(f"job {plan.job_id}: events not marked as carried")
        if not found.live:
            for files, plan in finished:
                if plan is None or jobs.remove_orphans(plan.workdir):
                    files.discard()
        # Started hidden with Windows, the program says it from the tray and
        # follows a live job hidden: no window pops up at sign-in.
        hidden = not self.isVisible() and self.hides_to_tray()
        if carried:
            say = self.notify if hidden else self.inform
            say(tr("app.jobs.carried.title"), tr_n("app.jobs.carried", carried))
        if found.live:
            if hidden:
                self._follow_hidden()
            else:
                self._collect_points()

    def _follow_hidden(self) -> None:
        """Follow a live job without showing its dialog: Collection
        progress… in the tray shows it."""
        if self._collect is None:
            self._collect = self._new_collect_dialog()
            self._refresh_tray()

    def _remove_slack(self, record) -> None:
        """Remove a copy-slack measurement for good: disabling it is pointless.

        For a calibration point disabling makes sense — under it lies a factory
        value to go back to. A copy-slack measurement may have no factory one
        for the same file count at all, and "disabled" would mean simply hidden
        numbers.
        """
        if not self.confirm(
            tr("app.remove_slack.title"),
            tr("app.remove_slack.text", name=record.name),
        ):
            return
        self.records_tab.remove_calibration(record)

    def _set_point_disabled(self, volume_bytes: int, disabled: bool) -> None:
        """Disable or restore the calibration point on this volume.

        Only the point: copy-slack measurements lie in the same list, and a
        shared pass over volume_bytes would touch them too. The sizes should
        not coincide — the container for a file set is moved off the
        recommended sizes on purpose — but there is no reason to rely on that
        when checking the property is enough. And only the profile's point:
        the table shows one profile, and an exFAT point on the same volume is
        another curve's node.
        """
        store = self.records_tab.store
        for index, record in enumerate(store.calibration):
            if _is_profile_point(record) and record.volume_bytes == volume_bytes:
                store.calibration[index] = replace(record, disabled=disabled)
        self.records_tab.save_store()

    def _disable_all_points(self) -> None:
        """Revert all points to factory. Copy-slack measurements are untouched.

        Those may have no factory measurement for the same file count at all,
        and "disable" would mean losing the copy-slack calibration entirely
        without saying a word about it.
        """
        store = self.records_tab.store
        live = [
            record
            for record in store.calibration
            if _is_profile_point(record) and not record.disabled
        ]
        if not live:
            return
        if not self.confirm(
            tr("app.reset_points.title"),
            tr("app.reset_points.text", n=len(live)),
        ):
            return
        store.calibration = [
            replace(record, disabled=True) if _is_profile_point(record) else record
            for record in store.calibration
        ]
        self.records_tab.save_store()

    # --- menus -------------------------------------------------------------

    def _build_menus(self) -> None:
        """The menu bar. Tab actions are the tabs' own objects, not copies:
        Revert all is greyed out in the menu exactly when its button is."""
        self.commands = Actions(self)
        add = self.commands.add
        file_entries = [
            add(FILE_PICK, lambda: self._on_tab(TAB_CALC, self.calc_tab.commands[CALC_PICK.id])),
            add(FILE_ADD, lambda: self._on_tab(TAB_CALC, self.calc_tab.commands[CALC_ADD.id])),
            SEPARATOR,
            add(FILE_NEW, lambda: self._on_tab(TAB_RECORDS, self.records_tab.commands[RECORDS_NEW.id])),
            add(
                FILE_RECORDS,
                lambda: self._on_tab(TAB_RECORDS, self.records_tab.commands[RECORDS_CHOOSE.id]),
            ),
            SEPARATOR,
            add(EXIT, self.quit_program),
        ]
        view_entries = [
            add(spec, lambda tab_id=tab_id: self._select_tab(tab_id))
            for tab_id, spec in VIEW_TABS.items()
        ]
        expand = add(EXPAND)
        bind_check(self.expand_tables, expand)
        remember = add(REMEMBER)
        bind_check(self.remember_tab, remember)
        view_entries += [SEPARATOR, expand, remember]
        chart_entries = [
            add(spec, lambda key=key: self.open_chart(key))
            for key, spec in VIEW_CHARTS.items()
        ]
        tools_entries = [
            self.calibration_tab.commands[COLLECT.id],
            self.calibration_tab.commands[RESET_ALL.id],
            SEPARATOR,
            add(JOURNAL, self.show_journal),
            SEPARATOR,
            add(AUTOSTART, self._on_autostart_toggled),
            add(EXIT_ON_CLOSE, self._on_exit_on_close_toggled),
        ]
        self.commands[AUTOSTART.id].setVisible(system.IS_WINDOWS)
        add(TRAY_SHOW, self.bring_up)
        add(TRAY_COLLECT, self._collect_points)
        add(TRAY_STOP, self._stop_collection)
        auto_updates = add(AUTO_UPDATES)
        auto_updates.toggled.connect(
            lambda checked: self.settings.setValue(UPDATES_AUTO_KEY, checked)
        )
        help_entries = [
            add(CHECK_UPDATES, lambda: self.update_check.start(manual=True)),
            auto_updates,
            SEPARATOR,
            add(ABOUT, lambda: self.show_about()),
            add(ABOUT_QT, lambda: self.show_about_qt()),
        ]

        bar = self.menuBar()
        self._menus: dict[str, QMenu] = {}
        for key, entries in zip(
            MENUS, (file_entries, view_entries, tools_entries, help_entries)
        ):
            menu = build_menu(bar, entries)
            bar.addMenu(menu)
            self._menus[key] = menu
        charts_menu = build_menu(self._menus["menu.view"], chart_entries)
        self._menus["menu.view"].addSeparator()
        self._menus["menu.view"].addMenu(charts_menu)
        self._menus[CHARTS_MENU] = charts_menu

    def build_journal_dialog(self) -> JournalDialog:
        return JournalDialog(journal.logs_dir(self.data_dir), self.settings, self)

    def show_journal(self) -> None:
        self.build_journal_dialog().exec()

    def _on_tab(self, tab_id: str, action) -> None:
        """Show the tab, then do what its button does."""
        self._select_tab(tab_id)
        action.trigger()

    def _show_about(self) -> None:
        QMessageBox.about(
            self,
            tr("app.about.title"),
            tr(
                "app.about.text",
                version=__version__,
                python=sys.version.split()[0],
                qt=qVersion(),
                data=str(self.data_dir),
            ),
        )

    # --- updates -----------------------------------------------------------

    def check_updates_if_due(self, now: datetime | None = None) -> bool:
        """The automatic check, once a day at most and only if turned on.
        Called after the window is shown; True if a check was started."""
        if not self.settings.value(UPDATES_AUTO_KEY, False, type=bool):
            return False
        now = now or datetime.now(timezone.utc)
        if not updates.auto_due(self._last_update_check(), now):
            return False
        self.update_check.start(manual=False)
        return True

    def _last_update_check(self) -> datetime | None:
        stored = self.settings.value(UPDATES_LAST_KEY, "", type=str)
        try:
            last = datetime.fromisoformat(stored)
        except ValueError:
            return None
        return last if last.tzinfo else last.replace(tzinfo=timezone.utc)

    def _on_update_checked(self, outcome: updates.Outcome, manual: bool) -> None:
        # Any answer counts as the day's check, a failed one too: asking again
        # at every start while offline helps nobody.
        self.settings.setValue(
            UPDATES_LAST_KEY, datetime.now(timezone.utc).isoformat(timespec="seconds")
        )
        announced = self.settings.value(UPDATES_ANNOUNCED_KEY, "", type=str)
        if outcome.status == updates.NEWER and (
            manual or updates.worth_announcing(outcome, announced)
        ):
            self.settings.setValue(UPDATES_ANNOUNCED_KEY, outcome.release.name)
            if manual or self.isVisible() or not self.hides_to_tray():
                self._show_release(outcome.release)
            else:
                # Started hidden with Windows: a window popping up over
                # the desktop at sign-in was not asked for. Shown when the
                # window is.
                self._pending_release = outcome.release
            return
        if not manual:
            # The automatic check is silent about everything else: a person
            # who did not ask is not told that nothing happened.
            return
        title = tr("updates.title")
        if outcome.status == updates.CURRENT:
            self.inform(title, tr("updates.current", current=__version__))
        elif outcome.status == updates.NONE:
            self.inform(title, tr("updates.none", current=__version__))
        else:
            self.inform(title, tr("updates.failed", error=outcome.error))

    def _show_release(self, release: updates.Release) -> None:
        if self._update_dialog is None:
            self._update_dialog = UpdateDialog(release, __version__, self)
        else:
            self._update_dialog.show_release(release)
        self._update_dialog.show()
        self._update_dialog.raise_()
        self._update_dialog.activateWindow()

    # --- view --------------------------------------------------------------

    def _build_view_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(8, 6, 8, 0)

        self.expand_tables = QCheckBox()
        self.expand_tables.toggled.connect(self._on_expand_toggled)
        row.addWidget(self.expand_tables)

        self.remember_tab = QCheckBox()
        self.remember_tab.toggled.connect(self._on_remember_tab_toggled)
        row.addWidget(self.remember_tab)

        row.addStretch(1)
        self.unit_label = QLabel()
        row.addWidget(self.unit_label)
        self.unit_combo = QComboBox()
        for unit in UNITS:
            self.unit_combo.addItem(unit.label, unit.key)
        self.unit_combo.currentIndexChanged.connect(self._on_unit_changed)
        row.addWidget(self.unit_combo)

        self.language_label = QLabel()
        row.addWidget(self.language_label)
        self.language_combo = TextComboBox()
        self.language_combo.setObjectName("language")
        for code in LANGUAGES:
            self.language_combo.addItem(language_name(code), code)
        self.language_combo.setCurrentIndex(max(self.language_combo.findData(current()), 0))
        self.language_combo.currentIndexChanged.connect(self._on_language_changed)
        row.addWidget(self.language_combo)
        return row

    # --- language ----------------------------------------------------------

    def retranslate(self) -> None:
        """Set the window's own text in the current language.

        The tabs retranslate themselves; the chart windows are rebuilt
        through the usual update path, because their titles and series names
        are made by `charts` when a chart is built.
        """
        self.setWindowTitle(tr("app.title"))
        self.commands.retranslate()
        for key, menu in self._menus.items():
            menu.setTitle(tr(key))
        for index, tab_id in enumerate(self._tab_ids):
            self.tabs.setTabText(index, tr(TAB_TITLES[tab_id]))
            self.tabs.setTabToolTip(index, tr(TAB_TIPS[tab_id]))
        self.expand_tables.setText(tr("app.expand_tables"))
        self.expand_tables.setToolTip(tr("app.expand_tables.tip"))
        self.remember_tab.setText(tr("app.remember_tab"))
        self.remember_tab.setToolTip(
            tr("app.remember_tab.tip", tab=tr(TAB_TITLES[DEFAULT_TAB]))
        )
        self.unit_label.setText(tr("app.units"))
        self.unit_combo.setToolTip(tr("app.units.tip"))
        # By index: the item data stays the unit key, and the selection holds.
        for index, unit in enumerate(UNITS):
            self.unit_combo.setItemText(index, unit.label)
        # The language names are not translated: each is in its own language.
        self.language_label.setText(tr("app.language"))
        self.language_combo.setToolTip(tr("app.language.tip"))
        self._refresh_autostart()
        self._refresh_tray()

    def event(self, event) -> bool:
        if repeated_change(self, event):
            return True
        return super().event(event)

    def changeEvent(self, event) -> None:
        if event.type() == QEvent.Type.LanguageChange:
            # The safety advice names the records near it, and a factory
            # record's name is made when the model is built: built again
            # here, before the tabs hear the event and explain the advice.
            self._safety = self.records_tab.store.safety()
            self.retranslate()
        super().changeEvent(event)

    def view_tabs(self):
        return (self.calc_tab, self.records_tab, self.calibration_tab, self.model_tab)

    def all_tables(self) -> dict[str, object]:
        return {
            "sources": self.calc_tab.source_table,
            "calc": self.calc_tab.table,
            "records": self.records_tab.table,
            "calibration": self.calibration_tab.table,
            "slack_measurements": self.calibration_tab.slack_table,
            "ntfs": self.model_tab.ntfs_table,
            "slack": self.model_tab.slack_table,
        }

    def _on_expand_toggled(self, expand: bool) -> None:
        for tab in self.view_tabs():
            tab.set_expand_tables(expand)
        self.settings.setValue(EXPAND_KEY, expand)

    def _on_unit_changed(self) -> None:
        unit = unit_by_key(self.unit_combo.currentData())
        for tab in self.view_tabs():
            tab.set_unit(unit)
        for window in self._charts.values():
            window.set_unit(unit)
        self.settings.setValue(UNIT_KEY, unit.key)

    def _on_language_changed(self) -> None:
        code = self.language_combo.currentData()
        apply_language(code)
        self.settings.setValue(LANGUAGE_KEY, code)

    def _on_remember_tab_toggled(self, remember: bool) -> None:
        self.settings.setValue(REMEMBER_TAB_KEY, remember)

    def _select_tab(self, tab_id: str) -> None:
        """Open a tab by id; an unknown id opens the first tab.

        By name, not by number. The number changes with any reordering of the
        tabs, and the program then silently opens on the wrong page — with no
        way to notice, because it did open successfully. This also survives
        the old setting that held a number: "2" matches no id and honestly
        falls back to the first tab.
        """
        ids = self._tab_ids
        self.tabs.setCurrentIndex(ids.index(tab_id) if tab_id in ids else 0)

    def current_tab_id(self) -> str:
        return self._tab_ids[self.tabs.currentIndex()]

    # --- preferences -------------------------------------------------------

    def _restore_preferences(self) -> None:
        stored = self.settings.value(UNIT_KEY, DEFAULT_UNIT.key, type=str)
        index = self.unit_combo.findData(unit_by_key(stored).key)
        self.unit_combo.setCurrentIndex(max(index, 0))
        self._on_unit_changed()

        expand = self.settings.value(EXPAND_KEY, False, type=bool)
        self.expand_tables.setChecked(expand)
        self._on_expand_toggled(expand)

        geometry = self.settings.value(GEOMETRY_KEY)
        if geometry:
            self.restoreGeometry(geometry)

        self._restore_picker()

        self.commands[AUTO_UPDATES.id].setChecked(
            self.settings.value(UPDATES_AUTO_KEY, False, type=bool)
        )
        self.commands[EXIT_ON_CLOSE.id].setChecked(
            self.settings.value(EXIT_ON_CLOSE_KEY, False, type=bool)
        )

        remember = self.settings.value(REMEMBER_TAB_KEY, True, type=bool)
        self.remember_tab.setChecked(remember)
        stored = stored_tab_id(
            self.settings.value(ACTIVE_TAB_KEY, DEFAULT_TAB, type=str)
        )
        self._select_tab(stored if remember else DEFAULT_TAB)

        for name, table in self.all_tables().items():
            widths = self.settings.value(f"{name}/columns", [], type=list)
            set_column_widths(table, [int(value) for value in widths] if widths else [])
            height = self.settings.value(f"{name}/height", 0, type=int)
            if height:
                set_table_height(table, height)
            section = self.settings.value(f"{name}/sort_section", -1, type=int)
            order = self.settings.value(f"{name}/sort_order", 0, type=int)
            if section >= 0:
                restore_sort(table, section, order)

    def _restore_picker(self) -> None:
        """Give the picker back its view, size and both check boxes.

        All of this is set in the dialog itself, but the window keeps it: the
        dialog lives for one showing, and a setting left inside it would not
        survive even Cancel.
        """
        self.calc_tab.set_picker_state(
            PickerState(
                show_hidden=self.settings.value(SHOW_HIDDEN_KEY, False, type=bool),
                remember_dir=self.settings.value(PICKER_REMEMBER_KEY, True, type=bool),
                directory=self.settings.value(PICKER_DIR_KEY, "", type=str),
                width=self.settings.value(PICKER_WIDTH_KEY, 0, type=int),
                height=self.settings.value(PICKER_HEIGHT_KEY, 0, type=int),
                layout=QByteArray(self.settings.value(PICKER_LAYOUT_KEY, QByteArray())),
            )
        )

    def _store_picker(self) -> None:
        state = self.calc_tab.picker_state
        self.settings.setValue(SHOW_HIDDEN_KEY, state.show_hidden)
        self.settings.setValue(PICKER_REMEMBER_KEY, state.remember_dir)
        self.settings.setValue(PICKER_DIR_KEY, state.directory)
        self.settings.setValue(PICKER_WIDTH_KEY, state.width)
        self.settings.setValue(PICKER_HEIGHT_KEY, state.height)
        self.settings.setValue(PICKER_LAYOUT_KEY, state.layout)

    def _store_preferences(self) -> None:
        self.settings.setValue(GEOMETRY_KEY, self.saveGeometry())
        # With remembering off, the name is not overwritten: in such a session
        # the program opened on Calculation anyway, and writing that would wipe
        # out what was remembered without asking.
        if self.remember_tab.isChecked():
            self.settings.setValue(ACTIVE_TAB_KEY, self.current_tab_id())
        self.settings.setValue(REMEMBER_TAB_KEY, self.remember_tab.isChecked())
        self._store_picker()
        # The chart windows' layout is stored under its own name, not by
        # number: the same rule as for the active tab.
        for window in self._charts.values():
            window.save_layout(self.settings)
        for name, table in self.all_tables().items():
            self.settings.setValue(f"{name}/columns", column_widths(table))
            self.settings.setValue(f"{name}/height", table_height(table))
            section, order = sort_state(table)
            self.settings.setValue(f"{name}/sort_section", section)
            self.settings.setValue(f"{name}/sort_order", order)
        self.settings.sync()

    def _ask_confirmation(self, title: str, text: str) -> bool:
        return QMessageBox.question(self, title, text) == QMessageBox.Yes

    # --- tray and exit -----------------------------------------------------

    def hides_to_tray(self) -> bool:
        """Whether closing the window hides it rather than ends the program."""
        return self.tray_available() and not self.commands[EXIT_ON_CLOSE.id].isChecked()

    def bring_up(self) -> None:
        """Show the window from the tray, or for a second launch."""
        self.showNormal()
        self.raise_()
        self.activateWindow()
        # A modal window open over it keeps the input: that is the one to
        # bring forward.
        modal = QApplication.activeModalWidget()
        if modal is not None:
            modal.raise_()
            modal.activateWindow()
        release, self._pending_release = self._pending_release, None
        if release is not None:
            self._show_release(release)

    def hide_to_tray(self) -> None:
        # Stored now, not at the exit: a program that lives in the tray is
        # often ended by the sign-out, and its window never closes.
        self._store_preferences()
        self.hide()
        if not self.settings.value(TRAY_TOLD_KEY, False, type=bool):
            self.notify(tr("app.tray.hidden.title"), tr("app.tray.hidden"))
            self.settings.setValue(TRAY_TOLD_KEY, True)

    def quit_program(self) -> None:
        """End the program: File, Exit and the tray's Exit.

        Not while a modal window is open — the tray's menu still works then,
        and the question would open inside the one already asked: that
        window is brought forward instead.
        """
        if QApplication.activeModalWidget() is not None:
            self.bring_up()
            return
        if self._may_quit():
            self._quitting = True
            self.close()

    def _may_quit(self) -> bool:
        """Ask about a collection still followed: stop it, leave it running
        without the program, or stay.

        Either way the program ends at once: the worker stops by itself
        between steps, carrying a started VeraCrypt call through, and what it
        measured is carried at the next start.
        """
        dialog = self._collect
        if dialog is None or not dialog.running():
            return True
        # Asked as at a close without the tray: the background no longer
        # means the tray, the program is going.
        self._quitting = True
        try:
            choice = dialog.ask_close()
        finally:
            self._quitting = False
        if choice == CLOSE_STOP:
            if not dialog.stop():
                return False
        elif choice != CLOSE_BACKGROUND:
            return False
        dialog.let_go()
        return True

    def closeEvent(self, event) -> None:
        if not self._quitting:
            if self.hides_to_tray():
                event.ignore()
                self.hide_to_tray()
                return
            if not self._may_quit():
                event.ignore()
                return
        self._quitting = True
        self._store_preferences()
        super().closeEvent(event)
        self.tray.hide()
        self.quitRequested.emit()

    def _refresh_tray(self) -> None:
        """The tray's collection items and its tooltip, from the dialog that
        follows a job."""
        dialog = self._collect
        running = dialog is not None and dialog.running()
        self.commands[TRAY_COLLECT.id].setEnabled(running)
        self.commands[TRAY_STOP.id].setEnabled(running and dialog.stop_button.isEnabled())
        tip = tr("app.title")
        if running:
            bar = dialog.progress
            percent = 100 * bar.value() // max(bar.maximum(), 1)
            tip = tr("app.tray.tip.collecting", title=tip, percent=percent)
        self.tray.set_tooltip(tip)

    # --- starting with Windows -----------------------------------------------

    def autostart_command(self) -> str:
        return autostart_command(self.data_dir)

    def _refresh_autostart(self) -> None:
        """Ticked when the Run key starts this copy. One that starts another
        copy — a portable folder that moved, a second copy — is named in the
        tooltip: ticking the item points the key here."""
        action = self.commands[AUTOSTART.id]
        found = self.read_autostart()
        action.blockSignals(True)
        action.setChecked(found == self.autostart_command())
        action.blockSignals(False)
        elsewhere = found is not None and not action.isChecked()
        action.setToolTip(
            tr("app.autostart.elsewhere", command=found) if elsewhere else tr("app.autostart.tip")
        )

    def _on_autostart_toggled(self, checked: bool) -> None:
        command = self.autostart_command() if checked else None
        if self.write_autostart(command):
            journal.note(f"autostart {'set: ' + command if command else 'removed'}")
        else:
            journal.note("autostart not changed: the registry refused")
            self.records_tab.report_error(tr("app.autostart.failed.title"), tr("app.autostart.failed"))
        self._refresh_autostart()

    def _on_exit_on_close_toggled(self, checked: bool) -> None:
        self.settings.setValue(EXIT_ON_CLOSE_KEY, checked)


def find_data_dir(parent: QWidget | None = None) -> Path:
    """Find the data folder; ask if the program's folder is not writable.

    Quietly moving to some other directory is not allowed: the portable
    data folder would then silently stop being portable, and on another
    machine the data would not travel with it.
    """
    try:
        found, _origin = resolve_data_dir()
    except DataDirError as exc:
        found, _origin = None, str(exc)
    if found is not None:
        return found

    QMessageBox.information(
        parent, tr("app.data_dir.title"), tr("app.data_dir.text")
    )
    chosen = QFileDialog.getExistingDirectory(parent, tr("app.data_dir.pick"))
    target = Path(chosen) if chosen else Path.home() / "ContainerHelper"
    target.mkdir(parents=True, exist_ok=True)
    remember_data_dir(target)
    return target


def autostart_command(data_dir: Path) -> str:
    """What the Run key holds to start this copy on this data folder,
    hidden in the tray.

    The data folder goes in whole: a folder chosen by hand lives outside the
    portable one. From the sources the package is put on the path by the
    command itself — Windows runs the key from no particular folder — and
    pythonw.exe keeps a console from standing open all day.
    """
    # Absolute, not resolved: resolving turns a mapped drive into its UNC
    # path, which the network-drive refusal of the collection cannot see.
    tail = [TRAY_ARGUMENT, DATA_ARGUMENT, os.path.abspath(data_dir)]
    if getattr(sys, "frozen", False):
        return subprocess.list2cmdline([sys.executable, *tail])
    windowless = Path(sys.executable).with_name("pythonw.exe")
    interpreter = str(windowless) if windowless.exists() else sys.executable
    bootstrap = (
        f"import runpy,sys;sys.path.insert(0,{str(program_dir())!r});"
        "runpy.run_module('containerhelper',run_name='__main__')"
    )
    return subprocess.list2cmdline([interpreter, "-c", bootstrap, *tail])


def open_window(
    data_dir: Path,
    argv: list[str],
    inform=lambda title, text: QMessageBox.information(None, title, text),
) -> MainWindow | None:
    """The window for the data folder, or None: another copy holds it.

    A second copy would write over the first one's records, and both would
    take up the same collection job at their start. So the second one asks
    the first to show its window and ends; started hidden (with Windows), it
    asks nothing. Taking up the jobs is scheduled here, after the claim, so
    that only the copy that holds the folder does it.
    """
    instance = SingleInstance(data_dir)
    if not instance.claim():
        if TRAY_ARGUMENT not in argv and not tell_first(data_dir):
            inform(tr("app.instance.title"), tr("app.instance.text", path=data_dir))
        return None
    window = MainWindow(data_dir)
    window.instance = instance
    instance.setParent(window)
    instance.activated.connect(window.bring_up)
    window.quitRequested.connect(instance.release)
    # After the window is painted: following a live collection opens a modal
    # dialog.
    QTimer.singleShot(0, window.resume_jobs)
    return window


def main() -> int:
    app = QApplication(sys.argv)
    # The window ends the program itself (quitRequested): closing it may
    # only hide it to the tray.
    app.setQuitOnLastWindowClosed(False)
    # Qt's catalog before the first dialog: the data-folder question may come
    # before the window knows its stored language.
    load_language(current())
    argv = sys.argv[1:]
    window = open_window(find_data_dir(), argv)
    if window is None:
        return 0
    crash = start_journal(window)
    # The claim came before the log existed: said now.
    if window.instance.unguarded:
        journal.note(window.instance.unguarded)
    window.quitRequested.connect(app.quit)
    # Ended by the sign-out, a program in the tray never closes its window.
    app.aboutToQuit.connect(window._store_preferences)
    tray = window.tray_available()
    if tray:
        window.tray.show()
    if not (tray and TRAY_ARGUMENT in argv):
        window.show()
    window.check_updates_if_due()
    code = app.exec()
    journal.note("exit")
    crash.stop()
    return code


#: How often an idle window checks whether a new day calls for a cleanup.
JOURNAL_TICK_MS = 60 * 60 * 1000


def start_journal(window: MainWindow) -> journal.CrashDump:
    """The log of this process: lines, uncaught errors and a crash dump.

    Here and not in the window: tests build windows by the hundred, and
    each would write a log and take over `faulthandler`.
    """
    directory = journal.logs_dir(window.data_dir)
    running = journal.Journal(directory, keep_days=stored_keep_days(window.settings))
    journal.set_current(running)
    journal.install_hooks()
    crash = journal.CrashDump(directory)
    crash.start()
    running.write(f"start ContainerHelper {__version__}, data {window.data_dir}")
    # The window may live in the tray for weeks: the cleanup cannot wait for
    # the next line to be written.
    timer = QTimer(window)
    timer.setInterval(JOURNAL_TICK_MS)
    timer.timeout.connect(running.tick)
    timer.start()
    return crash
